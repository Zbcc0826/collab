import AppKit
import Foundation
import LocalAuthentication

// No HTTP endpoint, URL handler, CLI switch or saved credential can approve a request.
// The parent owns this process and terminates it if the peer has already responded.
private struct Request: Decodable {
    let id: String
    let title: String
    let body: String
    let expires: Int
    let review: Bool

    private enum Keys: CodingKey { case id, title, body, expires, review }

    init(from decoder: Decoder) throws {
        let fields = try decoder.container(keyedBy: Keys.self)
        id = try fields.decode(String.self, forKey: .id)
        title = try fields.decode(String.self, forKey: .title)
        body = try fields.decode(String.self, forKey: .body)
        expires = try fields.decode(Int.self, forKey: .expires)
        review = fields.contains(.review) ? try fields.decode(Bool.self, forKey: .review) : false
    }

    // Even a fully JSON-escaped 14 KiB message fits. Never render a truncated prefix.
    static let wireLimit = 96 * 1024

    static func parse(_ input: Data, now: TimeInterval) -> Request? {
        guard input.count <= wireLimit, let item = try? JSONDecoder().decode(Request.self, from: input),
              item.id.range(of: #"\Apermit_[a-f0-9]{32}\z"#, options: .regularExpression) != nil,
              TimeInterval(item.expires) > now else { return nil }
        if !item.review { return input.count < 16384 ? item : nil }
        guard item.title.utf8.count <= 256, item.body.utf8.count <= 14 * 1024 else { return nil }
        for text in [item.title, item.body] {
            guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  text.range(of: #"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F-\x9F\u200E\u200F\u202A-\u202E\u2066-\u2069]"#,
                             options: .regularExpression) == nil else { return nil }
        }
        return item
    }
}

private func respond(_ text: String) {
    FileHandle.standardOutput.write(Data((text + "\n").utf8))
}

// The owner must see the entire unmodified text in a native control. Neither
// HTML nor message content can create controls or set the initial response.
private final class ReviewDialog: NSObject, NSWindowDelegate {
    private let panel: NSWindow
    private let scroll = NSScrollView()
    private let text = NSTextView()
    private let allow = NSButton()
    private let item: Request
    private var shown = false

    init?(_ item: Request) {
        guard let screen = NSScreen.main ?? NSScreen.screens.first else { return nil }
        let style: NSWindow.StyleMask = [.titled, .closable]
        let area = screen.visibleFrame
        let available = NSWindow.contentRect(forFrameRect: area.insetBy(dx: 12, dy: 12), styleMask: style)
        guard available.width >= 260, available.height >= 300 else { return nil }
        let size = NSSize(width: min(648, available.width), height: min(592, available.height))
        panel = NSWindow(contentRect: NSRect(origin: .zero, size: size), styleMask: style,
                         backing: .buffered, defer: false)
        self.item = item
        super.init()
        panel.title = "Collab · 核对消息"
        panel.isReleasedWhenClosed = false
        panel.level = .modalPanel
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        panel.delegate = self
        panel.setFrameOrigin(NSPoint(x: area.midX - panel.frame.width / 2, y: area.midY - panel.frame.height / 2))
        guard let root = panel.contentView else { return nil }
        let header = NSTextField(wrappingLabelWithString: "请核对目标、正文和权限。滚动到末尾后可验证身份。")
        header.font = NSFont.systemFont(ofSize: 14, weight: .medium)
        let later = NSButton(title: "稍后", target: self, action: #selector(later))
        later.keyEquivalent = "\r"
        let deny = NSButton(title: "拒绝", target: self, action: #selector(denied))
        allow.title = "验证并允许"
        allow.bezelStyle = .rounded
        allow.target = self
        allow.action = #selector(authorize)
        allow.isEnabled = false
        let actions = NSStackView(views: [later, deny, allow])
        actions.orientation = size.width < 380 ? .vertical : .horizontal
        actions.spacing = 8
        scroll.borderType = .bezelBorder
        scroll.hasVerticalScroller = true
        scroll.hasHorizontalScroller = false
        scroll.autohidesScrollers = false
        scroll.contentView.postsBoundsChangedNotifications = true
        for view in [header, scroll, actions] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            root.addSubview(view)
        }
        NSLayoutConstraint.activate([
            header.topAnchor.constraint(equalTo: root.topAnchor, constant: 16),
            header.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 16),
            header.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -16),
            scroll.topAnchor.constraint(equalTo: header.bottomAnchor, constant: 12),
            scroll.leadingAnchor.constraint(equalTo: header.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: header.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: actions.topAnchor, constant: -12),
            actions.trailingAnchor.constraint(equalTo: header.trailingAnchor),
            actions.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -16)
        ])
        root.layoutSubtreeIfNeeded()
        let viewport = scroll.contentSize
        guard viewport.width > 100, viewport.height >= 64,
              let container = text.textContainer, let layout = text.layoutManager else { return nil }
        text.isEditable = false
        text.isSelectable = true
        text.isRichText = false
        text.isHorizontallyResizable = false
        text.isVerticallyResizable = true
        text.textContainerInset = NSSize(width: 8, height: 8)
        text.font = NSFont.systemFont(ofSize: 14)
        text.textColor = .textColor
        text.setAccessibilityLabel("消息目标、权限与完整正文")
        text.maxSize = NSSize(width: viewport.width, height: CGFloat.greatestFiniteMagnitude)
        text.frame = NSRect(origin: .zero, size: viewport)
        text.autoresizingMask = [.width]
        container.widthTracksTextView = true
        container.lineBreakMode = .byCharWrapping
        container.containerSize = NSSize(width: viewport.width - 16, height: CGFloat.greatestFiniteMagnitude)
        text.string = item.title + "\n\n" + item.body
        layout.ensureLayout(for: container)
        let height = ceil(layout.usedRect(for: container).maxY) + 16
        guard height > 16, NSMaxRange(layout.glyphRange(for: container)) == layout.numberOfGlyphs else { return nil }
        text.setFrameSize(NSSize(width: viewport.width, height: max(height, viewport.height)))
        scroll.documentView = text
        text.setSelectedRange(NSRange(location: 0, length: 0))
    }

    private var visible: Bool {
        panel.isVisible && panel.screen?.visibleFrame.contains(panel.frame) == true
            && scroll.documentVisibleRect.height >= 64 && text.string == item.title + "\n\n" + item.body
    }

    @objc private func boundsChanged(_ notification: Notification) { updateGate() }

    private func updateGate() {
        allow.isEnabled = shown && visible && scroll.documentVisibleRect.maxY + 1 >= text.bounds.maxY
    }

    @objc private func later() { NSApp.stopModal(withCode: .cancel) }
    @objc private func denied() { NSApp.stopModal(withCode: .alertSecondButtonReturn) }
    @objc private func authorize() {
        updateGate()
        guard allow.isEnabled else { return }
        NSApp.stopModal(withCode: .alertThirdButtonReturn)
    }

    func windowDidMove(_ notification: Notification) { updateGate() }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        later()
        return false
    }

    func run() -> NSApplication.ModalResponse {
        NotificationCenter.default.addObserver(self, selector: #selector(boundsChanged(_:)),
                                               name: NSView.boundsDidChangeNotification, object: scroll.contentView)
        defer {
            NotificationCenter.default.removeObserver(self)
            panel.orderOut(nil)
        }
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(text)
        text.scrollToBeginningOfDocument(nil)
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            guard self.visible else { self.later(); return }
            self.shown = true
            respond("shown")
            self.updateGate()
        }
        return NSApp.runModal(for: panel)
    }
}

private func legacyDialog(_ item: Request) -> NSApplication.ModalResponse {
    let alert = NSAlert()
    alert.alertStyle = .informational
    alert.messageText = "Collab · " + item.title
    alert.informativeText = item.body
    alert.addButton(withTitle: "稍后")
    alert.addButton(withTitle: "拒绝")
    alert.addButton(withTitle: "验证并允许")
    alert.buttons[0].keyEquivalent = "\r"
    alert.window.level = .floating
    alert.window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    alert.window.center()
    DispatchQueue.main.async {
        if alert.window.isVisible { respond("shown") }
    }
    return alert.runModal()
}

private func main() {
    var input = Data()
    while input.count <= Request.wireLimit {
        let data = FileHandle.standardInput.readData(ofLength: min(8192, Request.wireLimit + 1 - input.count))
        if data.isEmpty { break }
        input.append(data)
    }
    guard let item = Request.parse(input, now: Date().timeIntervalSince1970) else { return }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let result = item.review ? ReviewDialog(item)?.run() : legacyDialog(item)
    if result == .alertSecondButtonReturn {
        respond("denied " + item.id)
        return
    }
    guard result == .alertThirdButtonReturn, TimeInterval(item.expires) > Date().timeIntervalSince1970 else { return }
    let context = LAContext()
    context.touchIDAuthenticationAllowableReuseDuration = 0
    context.localizedCancelTitle = "取消"
    guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: nil) else { return }
    let reason = "Collab · \(item.title) 申请 \(item.id.dropFirst(7).prefix(8))"
    context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { ok, _ in
        DispatchQueue.main.async {
            if ok && TimeInterval(item.expires) > Date().timeIntervalSince1970 {
                respond("approved " + item.id)
            }
            exit(0)
        }
    }
    app.run()
}

main()
