import AppKit
import Foundation
import WebKit
import UniformTypeIdentifiers

let previewPort = Bundle.main.object(forInfoDictionaryKey: "CollabPreviewPort") as? Int
let appBundleID = (previewPort == nil ? ProcessInfo.processInfo.environment["COLLAB_BUNDLE_ID"] : nil)?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
    ?? Bundle.main.bundleIdentifier?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
    ?? "io.github.collab.overlay"
let launchAgentLabel = (previewPort == nil ? ProcessInfo.processInfo.environment["COLLAB_LAUNCH_LABEL"] : nil)?.trimmingCharacters(in: .whitespacesAndNewlines).nilIfEmpty
    ?? appBundleID
let defaultPort = previewPort ?? Int(ProcessInfo.processInfo.environment["COLLAB_OVERLAY_PORT"] ?? "") ?? 18790
let workspaceRoot: String = {
    if previewPort == nil, let envRoot = ProcessInfo.processInfo.environment["COLLAB_ROOT"]?.trimmingCharacters(in: .whitespacesAndNewlines),
       !envRoot.isEmpty {
        return envRoot
    }
    let bundleURL = URL(fileURLWithPath: Bundle.main.bundlePath).standardizedFileURL
    let parent = bundleURL.deletingLastPathComponent()
    let grandParent = parent.deletingLastPathComponent()
    if bundleURL.pathExtension == "app", parent.lastPathComponent == "build", grandParent.lastPathComponent == "macos" {
        return grandParent.deletingLastPathComponent().path
    }
    if previewPort != nil {
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/share/collab/preview").path
    }
    return FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".local/share/collab/workspace")
        .path
}()
let appBundlePath: String = {
    let bp = Bundle.main.bundlePath
    if bp.hasSuffix(".app") {
        return bp
    }
    return (workspaceRoot as NSString).appendingPathComponent("macos/build/CollabOverlay.app")
}()
let floatingLevel = NSWindow.Level(rawValue: NSWindow.Level.floating.rawValue + 1)
let reopenNote = Notification.Name("\(appBundleID).reopen")

private extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

// MARK: - LaunchAgent (开机自启)

final class LaunchAtLoginManager {
    static let shared = LaunchAtLoginManager()

    let label = launchAgentLabel
    private let fm = FileManager.default
    private var homeURL: URL { fm.homeDirectoryForCurrentUser }
    var launchAgentsDir: URL { homeURL.appendingPathComponent("Library/LaunchAgents", isDirectory: true) }
    var plistURL: URL { launchAgentsDir.appendingPathComponent("\(label).plist") }
    var helperDir: URL { homeURL.appendingPathComponent(".local/share/\(label)", isDirectory: true) }
    var loginScriptURL: URL { helperDir.appendingPathComponent("login-start.sh") }
    var guiDomain: String { "gui/\(getuid())" }
    var serviceTarget: String { "\(guiDomain)/\(label)" }

    @discardableResult
    private func runLaunchctl(_ args: [String]) -> (Int32, String) {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        proc.arguments = args
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        proc.standardInput = FileHandle.nullDevice
        do {
            try proc.run()
            proc.waitUntilExit()
        } catch {
            return (1, error.localizedDescription)
        }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        let text = String(data: data, encoding: .utf8) ?? ""
        return (proc.terminationStatus, text.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    private func isDisabledInLaunchd() -> Bool {
        let (code, out) = runLaunchctl(["print-disabled", guiDomain])
        guard code == 0 else { return false }
        let key = "\"\(label)\""
        for rawLine in out.split(separator: "\n") {
            let line = String(rawLine)
            if line.contains(key) && (line.contains("=> disabled") || line.contains("=> true")) {
                return true
            }
        }
        return false
    }

    private func isLoadedInLaunchd() -> Bool {
        let (code, _) = runLaunchctl(["print", serviceTarget])
        return code == 0
    }

    func isEnabled() -> Bool {
        guard fm.fileExists(atPath: plistURL.path),
              let data = try? Data(contentsOf: plistURL),
              let obj = try? PropertyListSerialization.propertyList(from: data, options: [], format: nil),
              let dict = obj as? [String: Any] else {
            return false
        }
        let runAtLoad = (dict["RunAtLoad"] as? Bool) ?? false
        return runAtLoad && !isDisabledInLaunchd()
    }

    func setEnabled(_ enable: Bool) throws {
        if enable {
            try fm.createDirectory(at: helperDir, withIntermediateDirectories: true)
            try fm.createDirectory(at: launchAgentsDir, withIntermediateDirectories: true)

            let shEscape: (String) -> String = { $0.replacingOccurrences(of: "'", with: "'\\''") }
            let escapedAppPath = shEscape(appBundlePath)
            let binaryPath = (appBundlePath as NSString).appendingPathComponent("Contents/MacOS/CollabOverlay")
            let escapedBinPath = shEscape(binaryPath)
            let escapedRoot = shEscape(workspaceRoot)
            let escapedBundleID = shEscape(appBundleID)
            let escapedLabel = shEscape(label)
            let script = """
            #!/bin/zsh
            # 登录后打开本实例协作台浮层。脚本放在「文稿」外面，避免 launchd 直接执行 Documents 里的程序。
            # 仅按当前实例的可执行文件路径整行匹配，避免 grep 自匹配或误伤其他 collab 副本。
            if /bin/ps -axo args= | TARGET='\(escapedBinPath)' /usr/bin/awk 'BEGIN{t=ENVIRON["TARGET"]} $0==t || index($0, t " ")==1 {f=1} END{exit !f}'; then
              exit 0
            fi
            sleep 3
            if /bin/ps -axo args= | TARGET='\(escapedBinPath)' /usr/bin/awk 'BEGIN{t=ENVIRON["TARGET"]} $0==t || index($0, t " ")==1 {f=1} END{exit !f}'; then
              exit 0
            fi
            exec /usr/bin/open -a '\(escapedAppPath)' --env 'COLLAB_ROOT=\(escapedRoot)' --env 'COLLAB_OVERLAY_PORT=\(defaultPort)' --env 'COLLAB_BUNDLE_ID=\(escapedBundleID)' --env 'COLLAB_LAUNCH_LABEL=\(escapedLabel)'
            """ + "\n"
            try script.write(to: loginScriptURL, atomically: true, encoding: .utf8)
            try fm.setAttributes([.posixPermissions: NSNumber(value: 0o755)], ofItemAtPath: loginScriptURL.path)

            let plistDict: [String: Any] = [
                "Label": label,
                "ProgramArguments": ["/bin/zsh", "-f", loginScriptURL.path],
                "RunAtLoad": true,
                "LimitLoadToSessionType": "Aqua",
                "ProcessType": "Interactive",
                "StandardOutPath": helperDir.appendingPathComponent("login.log").path,
                "StandardErrorPath": helperDir.appendingPathComponent("login.err.log").path,
                "EnvironmentVariables": [
                    "HOME": homeURL.path,
                    "PATH": "\(homeURL.path)/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                    "COLLAB_ROOT": workspaceRoot,
                    "COLLAB_OVERLAY_PORT": "\(defaultPort)",
                    "COLLAB_BUNDLE_ID": appBundleID,
                    "COLLAB_LAUNCH_LABEL": label,
                ],
            ]
            let plistData = try PropertyListSerialization.data(fromPropertyList: plistDict, format: .xml, options: 0)
            try plistData.write(to: plistURL, options: .atomic)

            _ = runLaunchctl(["enable", serviceTarget])
            _ = runLaunchctl(["bootout", serviceTarget])
            let (code, msg) = runLaunchctl(["bootstrap", guiDomain, plistURL.path])
            if code != 0 && !isLoadedInLaunchd() {
                throw NSError(
                    domain: appBundleID,
                    code: Int(code),
                    userInfo: [NSLocalizedDescriptionKey: msg.isEmpty ? "launchctl bootstrap 失败 (\(code))" : msg]
                )
            }
        } else {
            _ = runLaunchctl(["bootout", serviceTarget])
            _ = runLaunchctl(["disable", serviceTarget])
            if fm.fileExists(atPath: plistURL.path) {
                try fm.removeItem(at: plistURL)
            }
        }
    }
}

// MARK: - Floating NSPanel & WKWebView

// WebKit 只判断按下的位置能否拖动。位移始终相对同一次原生按下事件，
// 不在异步回调中猜测当前事件，也不让鼠标跟踪循环吞掉抬起事件。
struct OverlayDrag {
    let start: NSPoint
    let origin: NSPoint
    var enabled = false
    var moved = false

    mutating func update(to point: NSPoint, grip: NSRect, screen: NSRect) -> NSPoint? {
        guard enabled else { return nil }
        let dx = point.x - start.x, dy = point.y - start.y
        guard moved || hypot(dx, dy) >= 4 else { return nil }
        moved = true
        // 允许窗口部分跨屏，但始终留出可抓取的标题区域。用量窗打开时胶囊可能位于底角。
        let width = min(96, grip.width)
        return NSPoint(
            x: min(max(origin.x + dx, screen.minX - grip.minX), screen.maxX - width - grip.minX),
            y: min(max(origin.y + dy, screen.minY - grip.minY), screen.maxY - grip.maxY)
        )
    }
}

final class FloatingOverlayPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    var gripRect: () -> NSRect = { .zero }
    private var drag: OverlayDrag?
    private var lastWasDrag = false
    private(set) var canToggleFromTitle = true

    func enableDrag(x: Double, y: Double) {
        guard let down = drag else { return }
        // 丢弃已经松开或属于其他位置的迟到消息。网页坐标从左上角起算。
        guard abs(down.start.x - down.origin.x - x) < 2,
              abs(frame.height - (down.start.y - down.origin.y) - y) < 2 else { return }
        drag?.enabled = true
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown:
            canToggleFromTitle = !lastWasDrag || event.clickCount == 1
            lastWasDrag = false
            drag = OverlayDrag(start: convertPoint(toScreen: event.locationInWindow), origin: frame.origin)
        case .leftMouseDragged, .leftMouseUp:
            if let down = drag, down.enabled {
                let point = convertPoint(toScreen: event.locationInWindow)
                let grip = gripRect()
                // 跨屏时跟随标题所在的屏幕，避免鼠标先过边界就把整个窗口拉过去。
                let title = NSPoint(x: point.x - (down.start.x - down.origin.x) + grip.minX + 48,
                                    y: point.y - (down.start.y - down.origin.y) + grip.midY)
                let target = NSScreen.screens.first { $0.frame.contains(title) } ?? screen ?? NSScreen.main
                if let visible = target?.visibleFrame,
                   let next = drag?.update(to: point, grip: grip, screen: visible) {
                    lastWasDrag = true
                    canToggleFromTitle = false
                    if frame.origin != next { setFrameOrigin(next) }
                }
            }
            if event.type == .leftMouseUp { drag = nil }
        default: break
        }
        super.sendEvent(event)
    }
}

final class OverlayWebView: WKWebView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

// MARK: - Local Collab HTTP Backend Manager

final class CollabBackend {
    private var process: Process?
    private var ensureAttempt: UUID?
    private(set) var isTerminating = false
    private(set) var autoRecoveryPaused = false
    private var consecutiveCrashCount = 0
    private var waiters: [() -> Void] = []
    var onRecovered: (() -> Void)?
    var onUnavailable: (() -> Void)?
    let port: Int

    init(port: Int) {
        self.port = port
    }

    func ensureRunning(explicitUserAction: Bool = false, completion: @escaping () -> Void) {
        DispatchQueue.main.async { [weak self] in
            guard let self, !self.isTerminating else { return }
            if explicitUserAction {
                self.autoRecoveryPaused = false
                self.consecutiveCrashCount = 0
            } else if self.autoRecoveryPaused {
                return
            }
            self.waiters.append(completion)
            guard self.ensureAttempt == nil else { return }
            let attempt = UUID()
            self.ensureAttempt = attempt
            self.checkAlive { [weak self] alive in
                guard let self, self.ensureAttempt == attempt else { return }
                if alive {
                    self.consecutiveCrashCount = 0
                    self.finishEnsure()
                    return
                }
                self.startLocalServer()
                self.waitUntilAlive(retries: 30, attempt: attempt)
            }
        }
    }

    private func finishEnsure() {
        ensureAttempt = nil
        let callbacks = waiters
        waiters.removeAll()
        for cb in callbacks {
            cb()
        }
    }

    private func checkAlive(completion: @escaping (Bool) -> Void) {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/health") else {
            DispatchQueue.main.async { completion(false) }
            return
        }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 1.0)
        req.httpMethod = "GET"
        let expectedRoot = URL(fileURLWithPath: workspaceRoot).resolvingSymlinksInPath().path
        URLSession.shared.dataTask(with: req) { data, resp, _ in
            guard (resp as? HTTPURLResponse)?.statusCode == 200 else {
                DispatchQueue.main.async { completion(false) }
                return
            }
            var ok = false
            if let data,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let srvWs = obj["workspace"] as? String {
                let actualRoot = URL(fileURLWithPath: srvWs).resolvingSymlinksInPath().path
                ok = (actualRoot == expectedRoot)
            }
            DispatchQueue.main.async { completion(ok) }
        }.resume()
    }

    private func openBackendLogHandle() -> FileHandle {
        let logPath = (workspaceRoot as NSString).appendingPathComponent(".collab_overlay.log")
        let fd = open(logPath, O_WRONLY | O_CREAT | O_APPEND, 0o644)
        if fd >= 0 {
            return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        }
        return FileHandle.nullDevice
    }

    private func startLocalServer() {
        // Let the termination handler record why the previous process exited first.
        guard process == nil else { return }
        let binPath = (workspaceRoot as NSString).appendingPathComponent("bin/collab")
        guard FileManager.default.isExecutableFile(atPath: binPath) else { return }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: binPath)
        proc.arguments = ["overlay", "serve", "--root", workspaceRoot, "--port", String(port)]
        proc.currentDirectoryURL = URL(fileURLWithPath: workspaceRoot)
        var env = ProcessInfo.processInfo.environment
        env["COLLAB_ROOT"] = workspaceRoot
        if previewPort != nil {
            env["COLLAB_OVERLAY_PORT"] = String(port)
            env["COLLAB_CODEX_SESSIONS_DIR"] = (workspaceRoot as NSString).appendingPathComponent(".preview-sessions")
            env["COLLAB_CODEX_PROBE"] = "0"
            env["COLLAB_AGY_LIVE_QUOTA_DISABLE"] = "1"
        }
        if env["COLLAB_MEDIA_BIN"] == nil,
           let mediaBin = Bundle.main.object(forInfoDictionaryKey: "CollabMediaBin") as? String {
            env["COLLAB_MEDIA_BIN"] = mediaBin
        }
        let stdPrefix = "\(FileManager.default.homeDirectoryForCurrentUser.path)/.local/bin:/opt/homebrew/bin:/usr/local/bin"
        if let curPath = env["PATH"], !curPath.isEmpty {
            env["PATH"] = "\(stdPrefix):\(curPath)"
        } else {
            env["PATH"] = "\(stdPrefix):/usr/bin:/bin:/usr/sbin:/sbin"
        }
        proc.environment = env
        proc.standardInput = FileHandle.nullDevice
        let logHandle = openBackendLogHandle()
        proc.standardOutput = logHandle
        proc.standardError = logHandle
        proc.terminationHandler = { [weak self] finishedProc in
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if self.process === finishedProc {
                    self.process = nil
                }
                let status = finishedProc.terminationStatus
                let stoppedByUserSignal = finishedProc.terminationReason == .uncaughtSignal
                    && (status == SIGTERM || status == SIGINT)
                let cleanExit = finishedProc.terminationReason == .exit && status == 0
                if stoppedByUserSignal || cleanExit {
                    self.autoRecoveryPaused = true
                    self.ensureAttempt = nil
                    self.waiters.removeAll()
                    return
                }
                guard !self.isTerminating, self.consecutiveCrashCount < 3 else { return }
                self.consecutiveCrashCount += 1
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { [weak self] in
                    guard let self else { return }
                    self.ensureRunning(explicitUserAction: false) { [weak self] in
                        self?.onRecovered?()
                    }
                }
            }
        }
        do {
            try proc.run()
            self.process = proc
        } catch {
            self.process = nil
        }
    }

    private func waitUntilAlive(retries: Int, attempt: UUID) {
        guard ensureAttempt == attempt else { return }
        checkAlive { [weak self] alive in
            guard let self, self.ensureAttempt == attempt else { return }
            if alive {
                self.consecutiveCrashCount = 0
                self.finishEnsure()
            } else if retries <= 0 {
                // 不把占用同端口的其他工作区载入本窗口。
                self.ensureAttempt = nil
                self.waiters.removeAll()
                self.onUnavailable?()
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self] in
                    self?.waitUntilAlive(retries: retries - 1, attempt: attempt)
                }
            }
        }
    }

    func stopIfOwned() {
        precondition(Thread.isMainThread)
        isTerminating = true
        ensureAttempt = nil
        waiters.removeAll()
        if let proc = process, proc.isRunning {
            proc.terminate()
        }
        process = nil
    }
}

// MARK: - Workbench route

struct WorkbenchTarget: Equatable {
    let parameters: [String: String]

    init?(_ message: [String: Any]) {
        guard message.count == 4, message["type"] as? String == "openWorkbench",
              let view = message["view"] as? String, ["tasks", "trees", "messages"].contains(view),
              let project = message["project"] as? String, project.utf8.count <= 32,
              project.isEmpty || project.range(of: #"\A[a-z][a-z0-9-]{0,31}\z"#, options: .regularExpression) != nil,
              let agent = message["agent"] as? String, agent.utf8.count <= 32,
              agent.isEmpty || agent.range(of: #"\A[a-z][a-z0-9_-]{1,31}\z"#, options: .regularExpression) != nil
        else { return nil }
        parameters = ["view": view, "project": project, "agent": agent]
    }

    static func isHUD(_ url: URL?, port: Int) -> Bool {
        url?.absoluteString == "http://127.0.0.1:\(port)/?desktop=1"
    }

    func url(port: Int) -> URL? {
        guard (1...65535).contains(port) else { return nil }
        var base = URLComponents()
        base.scheme = "http"
        base.host = "127.0.0.1"
        base.port = port
        base.path = "/workbench"
        base.queryItems = ["view", "project", "agent"].map { URLQueryItem(name: $0, value: parameters[$0]) }
        return base.url
    }

    static func initialSize(in screen: NSSize) -> NSSize {
        NSSize(width: min(1260, max(260, screen.width - 32)),
               height: min(800, max(420, screen.height - 64)))
    }
}

// MARK: - Independent workbench window

// This accessory app has no normal application menu. Preserve the standard
// close and editing shortcuts in the workbench without changing HUD events.
private final class WorkbenchPage: WKWebView {
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        let flags = event.modifierFlags.intersection([.command, .control, .option, .shift])
        let key = event.charactersIgnoringModifiers?.lowercased() ?? ""
        if flags == .command && key == "w" {
            window?.performClose(nil)
            return true
        }
        if super.performKeyEquivalent(with: event) { return true }
        if flags == [.command, .shift] && key == "z" {
            return NSApp.sendAction(Selector(("redo:")), to: nil, from: self)
        }
        let commands = ["a": "selectAll:", "c": "copy:", "v": "paste:", "x": "cut:", "z": "undo:"]
        guard flags == .command, let command = commands[key] else { return false }
        return NSApp.sendAction(NSSelectorFromString(command), to: nil, from: self)
    }
}

// The new page gets no script message handler, media picker or download delegate.
final class WorkbenchWindow: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    private weak var owner: AppDelegate?
    let window: NSWindow
    private let page: WKWebView
    private let initialURL: URL
    private var ready = false
    private var pending: WorkbenchTarget?
    private var loadFailed = false

    init?(owner: AppDelegate, target: WorkbenchTarget) {
        guard let url = target.url(port: defaultPort),
              let screen = owner.panel.screen ?? NSScreen.main ?? NSScreen.screens.first else { return nil }
        self.owner = owner
        initialURL = url
        let area = screen.visibleFrame
        let rect = NSRect(origin: .zero, size: WorkbenchTarget.initialSize(in: area.size))
        window = NSWindow(contentRect: rect, styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        let config = WKWebViewConfiguration()
        config.websiteDataStore = owner.webView.configuration.websiteDataStore
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        page = WorkbenchPage(frame: rect, configuration: config)
        super.init()
        window.title = "Collab · 工作台"
        window.contentMinSize = NSSize(width: 260, height: 420)
        window.level = .normal
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.setFrameOrigin(NSPoint(x: area.midX - window.frame.width / 2,
                                      y: area.midY - window.frame.height / 2))
        page.autoresizingMask = [.width, .height]
        page.navigationDelegate = self
        page.uiDelegate = self
        window.contentView = page
        load()
    }

    private func load() {
        loadFailed = false
        ready = false
        page.load(URLRequest(url: initialURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 12))
    }

    func present(_ target: WorkbenchTarget? = nil) {
        if let target { pending = target }
        if loadFailed { load() }
        owner?.setPanelLevel(workbenchActive: true)
        NSApp.activate(ignoringOtherApps: true)
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        sendPending()
    }

    private func sendPending() {
        guard ready, page.url == initialURL, let target = pending else { return }
        pending = nil
        // Pass structured values through WebKit. Only the most recent route can
        // win while the workbench is still initializing its JavaScript.
        page.callAsyncJavaScript("""
            const token = {};
            window.__collabPendingOpen = token;
            for (let attempt = 0; attempt < 60; ++attempt) {
                if (window.__collabPendingOpen !== token) return;
                if (typeof window.__collabOpen === 'function') {
                    delete window.__collabPendingOpen;
                    window.__collabOpen(route);
                    return;
                }
                await new Promise(resolve => setTimeout(resolve, 100));
            }
            if (window.__collabPendingOpen === token) delete window.__collabPendingOpen;
            """, arguments: ["route": target.parameters], in: nil, in: .page, completionHandler: nil)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let allowed = action.targetFrame?.isMainFrame == true && !action.shouldPerformDownload
            && action.request.httpMethod == "GET" && action.request.url == initialURL
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let allowed = response.isForMainFrame && response.response.url == initialURL
            && (response.response as? HTTPURLResponse)?.statusCode == 200
            && response.response.mimeType == "text/html"
        if !allowed && response.isForMainFrame && !ready { failed() }
        decisionHandler(allowed ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        completionHandler(nil)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard webView.url == initialURL, !loadFailed else { return }
        ready = true
        window.title = "Collab · 工作台"
        sendPending()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        if !ready { failed() }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        if !ready { failed() }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { failed() }

    private func failed() {
        loadFailed = true
        ready = false
        window.title = "工作台未加载，请从浮层重新打开"
    }

    func windowDidBecomeKey(_ notification: Notification) { owner?.setPanelLevel(workbenchActive: true) }
    func windowDidResignKey(_ notification: Notification) { owner?.setPanelLevel(workbenchActive: false) }

    func windowWillClose(_ notification: Notification) {
        pending = nil
        page.navigationDelegate = nil
        page.stopLoading()
        owner?.workbenchClosed(self)
    }
}

// MARK: - AppDelegate

final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, NSMenuDelegate {
    var statusItem: NSStatusItem!
    var showHideItem: NSMenuItem!
    var collapseItem: NSMenuItem!
    var alwaysOnTopItem: NSMenuItem!
    var launchAtLoginItem: NSMenuItem!
    var opacityItems: [(Double, NSMenuItem)] = []
    var opacitySlider: NSSlider?
    var opacityLabel: NSTextField?

    var panel: FloatingOverlayPanel!
    var webView: OverlayWebView!
    private var workbench: WorkbenchWindow?
    let backend = CollabBackend(port: defaultPort)

    var alwaysOnTop = true
    var isCollapsed = false
    var expandedSize = NSSize(width: 430, height: 620)
    let pillSize = NSSize(width: 310, height: 48)
    // 最近一次展开前的胶囊位置，以及展开后的窗口位置。窗口没被挪动或改尺寸时，收起会精确回到这个胶囊位置。
    var pillFrameBeforeExpand: NSRect?
    var frameAfterExpand: NSRect?
    // 收起状态下的用量面板：窗口从胶囊朝展开方向临时长出，只放用量窗；关闭后缩回胶囊。
    let quotaPanelSize = NSSize(width: 380, height: 470)
    var quotaPanelOpen = false
    var quotaGrowUp = false
    var quotaGrowRight = false
    var pillFrameBeforeQuota: NSRect?
    var frameAfterQuota: NSRect?
    var outsideClickMonitor: Any?
    var currentOpacity: Double = 0.96
    var lockFD: Int32 = -1
    var reopenObserver: NSObjectProtocol?
    var lastRecoveryAttempt = Date.distantPast

    func applicationDidFinishLaunching(_ notification: Notification) {
        let lockPath = (workspaceRoot as NSString).appendingPathComponent(".collab_overlay_app.lock")
        lockFD = open(lockPath, O_CREAT | O_RDWR, 0o644)
        if lockFD < 0 || flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
            DistributedNotificationCenter.default().postNotificationName(
                reopenNote, object: nil, userInfo: nil, deliverImmediately: true
            )
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { exit(0) }
            return
        }

        setupMenu()
        setupPanel()

        backend.onRecovered = { [weak self] in
            self?.loadOverlayURL()
        }
        backend.onUnavailable = { [weak self] in
            self?.webView.loadHTMLString(
                "<p style='font:14px -apple-system;padding:18px;color:#344e69'>未连上当前工作区，请检查本机端口，再从菜单栏重新加载。</p>",
                baseURL: nil)
        }

        reopenObserver = DistributedNotificationCenter.default().addObserver(
            forName: reopenNote, object: nil, queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            self.backend.ensureRunning(explicitUserAction: true) { [weak self] in
                self?.showPanel()
                self?.loadOverlayURL()
            }
        }

        backend.ensureRunning(explicitUserAction: true) { [weak self] in
            self?.loadOverlayURL()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let obs = reopenObserver {
            DistributedNotificationCenter.default().removeObserver(obs)
        }
        backend.stopIfOwned()
        if lockFD >= 0 {
            flock(lockFD, LOCK_UN)
            close(lockFD)
        }
    }

    // MARK: - Panel & WebView Setup

    func setupPanel() {
        let screenFrame = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let margin: CGFloat = 18
        let peerPreview = appBundleID == "io.github.collab.overlay.peers"
        let initialRect = NSRect(
            x: peerPreview ? screenFrame.minX + margin : screenFrame.maxX - expandedSize.width - margin,
            y: screenFrame.minY + margin,
            width: expandedSize.width,
            height: expandedSize.height
        )

        panel = FloatingOverlayPanel(
            contentRect: initialRect,
            styleMask: [.borderless, .nonactivatingPanel, .resizable],
            backing: .buffered,
            defer: false
        )
        panel.isFloatingPanel = true
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.isReleasedWhenClosed = false
        panel.level = floatingLevel
        panel.alphaValue = CGFloat(currentOpacity)
        panel.minSize = NSSize(width: 260, height: 44)
        panel.maxSize = NSSize(width: 960, height: 1000)
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .ignoresCycle]

        let cfg = WKWebViewConfiguration()
        if peerPreview { cfg.websiteDataStore = .nonPersistent() }
        cfg.userContentController.add(self, name: "collabMac")

        webView = OverlayWebView(frame: NSRect(origin: .zero, size: initialRect.size), configuration: cfg)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.setValue(false, forKey: "drawsBackground")

        panel.gripRect = { [weak self] in
            guard let self else { return .zero }
            let size = self.panel.frame.size
            let width = self.quotaPanelOpen ? self.pillSize.width : size.width
            let x = self.quotaPanelOpen && !self.quotaGrowRight ? size.width - width : 0
            let top = self.quotaPanelOpen && self.quotaGrowUp ? self.pillSize.height : size.height
            return NSRect(x: x, y: top - 38, width: width, height: 38)
        }
        panel.contentView = webView
        panel.orderFront(nil)
    }

    func loadOverlayURL() {
        guard let url = URL(string: "http://127.0.0.1:\(defaultPort)/?desktop=1") else { return }
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10))
    }

    private func localOverlayURL(_ url: URL?) -> Bool {
        guard let url else { return false }
        return url.scheme == "http" && url.host == "127.0.0.1" && url.port == defaultPort
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        guard frame.isMainFrame, localOverlayURL(frame.request.url) else { completionHandler(nil); return }
        // Keep the media picker restricted. Only the explicit peer composer accepts arbitrary bytes.
        webView.evaluateJavaScript("document.querySelector('#modal.open input[type=file]')?.id || ''") { [weak self] value, _ in
            guard let self else { completionHandler(nil); return }
            let input = value as? String
            let peerTask = input == "peer-attachments"
            let peerFile = input == "peer-file"
            let chooser = NSOpenPanel()
            chooser.allowedContentTypes = peerFile || peerTask ? [.data] : [.mpeg4Movie]
            chooser.allowsMultipleSelection = peerTask && parameters.allowsMultipleSelection
            chooser.canChooseDirectories = false
            chooser.message = peerTask ? "最多 8 个 UTF-8 文本文件。含任务合计 48 KiB，对方批准后会发送给 Cursor。"
                : (peerFile ? "选择交给目标设备检查的文件，最大 512 KiB，确认后才发送" : "选择仅在本机读取参数的 MP4，最大 8 MiB")
            chooser.beginSheetModal(for: self.panel) { result in
                completionHandler(result == .OK ? chooser.urls : nil)
            }
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if action.request.url?.absoluteString == "about:blank" { decisionHandler(.allow); return }
        guard let url = action.request.url, localOverlayURL(url) else { decisionHandler(.cancel); return }
        if action.shouldPerformDownload {
            decisionHandler(["/api/scene-file", "/api/peer-file"].contains(url.path) ? .download : .cancel)
        } else {
            decisionHandler(url.path == "/" || url.path == "/index.html" ? .allow : .cancel)
        }
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        guard localOverlayURL(response.url), let path = response.url?.path,
              ["/api/scene-file", "/api/peer-file"].contains(path),
              response.mimeType == "application/zip",
              suggestedFilename.range(of: #"^dlv_[0-9a-f]{32}\.zip$"#, options: .regularExpression) != nil
        else { completionHandler(nil); return }
        let chooser = NSSavePanel()
        chooser.allowedContentTypes = [.zip]
        chooser.nameFieldStringValue = suggestedFilename
        chooser.message = "将本轮交付包存为新文件"
        chooser.beginSheetModal(for: panel) { result in
            guard result == .OK, let url = chooser.url else { completionHandler(nil); return }
            guard !FileManager.default.fileExists(atPath: url.path) else {
                completionHandler(nil)
                let alert = NSAlert()
                alert.messageText = "文件已存在，请换一个名称重新下载。"
                alert.beginSheetModal(for: self.panel)
                return
            }
            completionHandler(url)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        // 页面重新加载后网页侧的用量面板状态已丢失，窗口也要缩回胶囊
        closeQuotaPanel()
        syncCollapsedStateToWeb()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard !backend.isTerminating && !backend.autoRecoveryPaused else { return }
        let now = Date()
        guard now.timeIntervalSince(lastRecoveryAttempt) >= 3.0 else { return }
        lastRecoveryAttempt = now
        backend.ensureRunning(explicitUserAction: false) { [weak self] in
            self?.loadOverlayURL()
        }
    }

    // MARK: - JS Bridge

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "collabMac",
              let dict = message.body as? [String: Any],
              let type = dict["type"] as? String else { return }

        switch type {
        case "openWorkbench":
            let frame = message.frameInfo
            let origin = frame.securityOrigin
            guard message.webView === webView, frame.isMainFrame,
                  origin.protocol == "http", origin.host == "127.0.0.1", origin.port == defaultPort,
                  WorkbenchTarget.isHUD(frame.request.url, port: defaultPort),
                  WorkbenchTarget.isHUD(webView.url, port: defaultPort),
                  let target = WorkbenchTarget(dict) else { return }
            if let workbench {
                workbench.present(target)
            } else if let newWindow = WorkbenchWindow(owner: self, target: target) {
                workbench = newWindow
                newWindow.present()
            }
        case "startDrag":
            if let x = dict["x"] as? Double, let y = dict["y"] as? Double {
                panel.enableDrag(x: x, y: y)
            }
        case "toggleCollapse":
            if panel.canToggleFromTitle { toggleCollapse() }
        case "quotaPanel":
            if (dict["open"] as? Bool) == true {
                openQuotaPanel()
            } else {
                closeQuotaPanel()
            }
        case "hide":
            panel.orderOut(nil)
            refreshMenuStates()
        case "openBrowser":
            openInBrowser()
        case "setOpacity":
            if let val = (dict["value"] as? NSNumber)?.doubleValue {
                applyOpacity(val)
            }
        default:
            break
        }
    }

    // MARK: - Window Actions

    func setPanelLevel(workbenchActive: Bool) {
        let floating = alwaysOnTop && !workbenchActive
        panel.isFloatingPanel = floating
        panel.level = floating ? floatingLevel : .normal
    }

    func workbenchClosed(_ closed: WorkbenchWindow) {
        guard workbench === closed else { return }
        workbench = nil
        setPanelLevel(workbenchActive: false)
        if panel.isVisible && !backend.isTerminating { panel.orderFront(nil) }
    }

    func showPanel() {
        panel.orderFront(nil)
        refreshMenuStates()
    }

    @objc func toggleShowHide() {
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            panel.orderFront(nil)
        }
        refreshMenuStates()
    }

    /// 把矩形整体平移进屏幕可见区域（四周留 margin）；比可见区域还大时贴左/下边。
    func clampToScreen(_ rect: NSRect, _ screen: NSRect, margin: CGFloat = 8) -> NSRect {
        var r = rect
        r.origin.x = max(min(r.origin.x, screen.maxX - r.width - margin), screen.minX + margin)
        r.origin.y = max(min(r.origin.y, screen.maxY - r.height - margin), screen.minY + margin)
        return r
    }

    /// 收起/展开切换。
    /// 展开：从胶囊朝屏幕上空间更大的一侧长出（胶囊在下半屏就往上长，在左半屏就往右长）。
    /// 收起：窗口自展开后没动过就回到原胶囊位置；动过则贴到窗口离屏幕边最近的那个角，避免胶囊停在屏幕中间。
    @objc func toggleCollapse() {
        // 用量面板开着时先缩回胶囊，后面的展开/收起计算都以胶囊位置为准
        closeQuotaPanel()
        let cur = panel.frame
        let screenFrame = (panel.screen ?? NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        if !isCollapsed {
            expandedSize = cur.size
            isCollapsed = true
            var next: NSRect
            if let pill = pillFrameBeforeExpand, let opened = frameAfterExpand,
               abs(opened.minX - cur.minX) < 1, abs(opened.minY - cur.minY) < 1,
               abs(opened.width - cur.width) < 1, abs(opened.height - cur.height) < 1 {
                next = NSRect(origin: pill.origin, size: pillSize)
            } else {
                let nearRight = screenFrame.maxX - cur.maxX <= cur.minX - screenFrame.minX
                let nearBottom = cur.minY - screenFrame.minY <= screenFrame.maxY - cur.maxY
                next = NSRect(
                    x: nearRight ? cur.maxX - pillSize.width : cur.minX,
                    y: nearBottom ? cur.minY : cur.maxY - pillSize.height,
                    width: pillSize.width,
                    height: pillSize.height
                )
            }
            next = clampToScreen(next, screenFrame)
            pillFrameBeforeExpand = nil
            frameAfterExpand = nil
            panel.setFrame(next, display: true, animate: !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
        } else {
            isCollapsed = false
            let w = min(max(expandedSize.width, 360), screenFrame.width - 16)
            let h = min(max(expandedSize.height, 420), screenFrame.height - 16)
            let growRight = cur.midX < screenFrame.midX
            let growUp = cur.midY < screenFrame.midY
            let raw = NSRect(
                x: growRight ? cur.minX : cur.maxX - w,
                y: growUp ? cur.minY : cur.maxY - h,
                width: w,
                height: h
            )
            let next = clampToScreen(raw, screenFrame)
            pillFrameBeforeExpand = cur
            panel.setFrame(next, display: true, animate: !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
            // 取窗口实际落定的位置（最小尺寸等约束可能微调 next），用于收起时判断窗口是否被动过
            frameAfterExpand = panel.frame
        }
        syncCollapsedStateToWeb()
        refreshMenuStates()
    }

    /// 收起状态下打开用量面板：胶囊留在窗口一角，窗口朝展开会走的方向（空间更大的一侧）长出。
    func openQuotaPanel() {
        guard isCollapsed, !quotaPanelOpen else { return }
        let cur = panel.frame
        let screenFrame = (panel.screen ?? NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let w = min(max(quotaPanelSize.width, cur.width), screenFrame.width - 16)
        let h = min(quotaPanelSize.height, screenFrame.height - 16)
        let growRight = cur.midX < screenFrame.midX
        let growUp = cur.midY < screenFrame.midY
        let raw = NSRect(
            x: growRight ? cur.minX : cur.maxX - w,
            y: growUp ? cur.minY : cur.maxY - h,
            width: w,
            height: h
        )
        let next = clampToScreen(raw, screenFrame)
        quotaPanelOpen = true
        quotaGrowUp = growUp
        quotaGrowRight = growRight
        pillFrameBeforeQuota = cur
        // 先让网页把胶囊钉到对应的角，再放大窗口，避免胶囊在放大瞬间被拉伸或跳动
        webView.evaluateJavaScript(
            "window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('open', \(growUp), \(growRight));"
        ) { [weak self] _, _ in
            guard let self, self.quotaPanelOpen else { return }
            self.panel.setFrame(next, display: true, animate: false)
            self.frameAfterQuota = self.panel.frame
            self.panel.invalidateShadow()
        }
        // 点到其他应用或桌面时关闭。全局监听只收到本应用以外的鼠标事件，窗口内的点击由网页处理。
        if outsideClickMonitor == nil {
            outsideClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
                DispatchQueue.main.async { self?.closeQuotaPanel() }
            }
        }
    }

    /// 关闭用量面板并缩回胶囊。窗口没被拖动过就回到原胶囊位置，拖动过则取胶囊在当前窗口里所在的那个角。
    func closeQuotaPanel() {
        guard quotaPanelOpen else { return }
        quotaPanelOpen = false
        if let monitor = outsideClickMonitor {
            NSEvent.removeMonitor(monitor)
            outsideClickMonitor = nil
        }
        let cur = panel.frame
        var next = NSRect(
            x: quotaGrowRight ? cur.minX : cur.maxX - pillSize.width,
            y: quotaGrowUp ? cur.minY : cur.maxY - pillSize.height,
            width: pillSize.width,
            height: pillSize.height
        )
        if let pill = pillFrameBeforeQuota, let opened = frameAfterQuota,
           abs(opened.minX - cur.minX) < 1, abs(opened.minY - cur.minY) < 1 {
            next = NSRect(origin: pill.origin, size: pillSize)
        }
        pillFrameBeforeQuota = nil
        frameAfterQuota = nil
        webView.evaluateJavaScript("window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('closing');", completionHandler: nil)
        panel.setFrame(next, display: true, animate: false)
        panel.invalidateShadow()
        webView.evaluateJavaScript("window.__collabSetQuotaPanel && window.__collabSetQuotaPanel('closed');", completionHandler: nil)
    }

    func syncCollapsedStateToWeb() {
        let flag = isCollapsed ? "true" : "false"
        webView.evaluateJavaScript("window.__collabSetCollapsed && window.__collabSetCollapsed(\(flag));", completionHandler: nil)
    }

    @objc func toggleAlwaysOnTop() {
        alwaysOnTop.toggle()
        setPanelLevel(workbenchActive: workbench?.window.isKeyWindow == true)
        if panel.isVisible {
            panel.orderFront(nil)
        }
        refreshMenuStates()
    }

    @objc func toggleLaunchAtLogin() {
        let target = !LaunchAtLoginManager.shared.isEnabled()
        do {
            try LaunchAtLoginManager.shared.setEnabled(target)
        } catch {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "开机自启设置失败"
            alert.informativeText = error.localizedDescription
            alert.addButton(withTitle: "好")
            alert.runModal()
        }
        refreshMenuStates()
    }

    @objc func snapBottomRight() {
        let screenFrame = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame
            ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let margin: CGFloat = 18
        let sz = panel.frame.size
        let rect = NSRect(
            x: screenFrame.maxX - sz.width - margin,
            y: screenFrame.minY + margin,
            width: sz.width,
            height: sz.height
        )
        panel.setFrame(rect, display: true, animate: true)
        panel.orderFront(nil)
    }

    func applyOpacity(_ value: Double) {
        currentOpacity = min(1.0, max(0.35, value))
        panel.alphaValue = CGFloat(currentOpacity)
        refreshMenuStates()
    }

    @objc func opacitySliderChanged(_ sender: NSSlider) {
        applyOpacity(sender.doubleValue)
    }

    @objc func selectOpacity(_ sender: NSMenuItem) {
        if let val = sender.representedObject as? Double {
            applyOpacity(val)
        }
    }

    @objc func openInBrowser() {
        if let url = URL(string: "http://127.0.0.1:\(defaultPort)") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc func reloadWeb() {
        backend.ensureRunning(explicitUserAction: true) { [weak self] in
            self?.loadOverlayURL()
        }
    }

    @objc func quitApp() {
        NSApp.terminate(nil)
    }

    // MARK: - Menu Bar

    private func makeSplitPrismTrayIcon() -> NSImage {
        let img = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
            let scale = CGFloat(18.0 / 24.0)

            func fillPolygon(_ vertices: [(CGFloat, CGFloat)]) {
                let points = vertices.map { x, y in NSPoint(x: x * scale, y: y * scale) }
                guard let first = points.first else { return }
                let path = NSBezierPath()
                path.move(to: first)
                for point in points.dropFirst() {
                    path.line(to: point)
                }
                path.close()
                path.fill()
            }

            NSColor.black.setFill()
            let reply: [(CGFloat, CGFloat)] = [
                (3, 12), (7.5, 4.5), (12, 4.5), (10.5, 7.5), (9, 7.5),
                (6, 12), (9, 16.5), (10.5, 16.5), (9, 19.5), (7.5, 19.5),
            ]
            let call: [(CGFloat, CGFloat)] = [
                (21, 12), (16.5, 19.5), (12, 19.5), (13.5, 16.5), (15, 16.5),
                (18, 12), (15, 7.5), (13.5, 7.5), (15, 4.5), (16.5, 4.5),
            ]
            let core: [(CGFloat, CGFloat)] = [(12, 9.75), (14.25, 12), (12, 14.25), (9.75, 12)]
            fillPolygon(reply)
            fillPolygon(call)
            fillPolygon(core)
            return true
        }
        img.isTemplate = true
        img.accessibilityDescription = "Collab 协作台浮层"
        return img
    }

    func setupMenu() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem.button?.image = makeSplitPrismTrayIcon()

        let menu = NSMenu()
        menu.delegate = self

        let previewName = Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "Collab 2.0 · 本机预览"
        let header = NSMenuItem(title: previewPort == nil ? "Collab 协作台浮层" : previewName,
                                action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)
        menu.addItem(.separator())

        showHideItem = addItem("显示浮层", #selector(toggleShowHide), menu)
        collapseItem = addItem("折叠为悬浮胶囊", #selector(toggleCollapse), menu)
        alwaysOnTopItem = addItem("始终置顶（跨桌面）", #selector(toggleAlwaysOnTop), menu)
        launchAtLoginItem = addItem("开机自启", #selector(toggleLaunchAtLogin), menu)
        launchAtLoginItem.isHidden = previewPort != nil
        menu.addItem(.separator())

        let opRoot = NSMenuItem(title: "窗口透明度", action: nil, keyEquivalent: "")
        let opMenu = NSMenu()
        for (val, label) in [(1.0, "100% 不透明"), (0.96, "96% 推荐"), (0.85, "85% 半透"), (0.70, "70% 轻透")] {
            let item = NSMenuItem(title: label, action: #selector(selectOpacity(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = val
            opMenu.addItem(item)
            opacityItems.append((val, item))
        }
        opMenu.addItem(.separator())
        let sliderItem = NSMenuItem()
        let sliderView = NSView(frame: NSRect(x: 0, y: 0, width: 220, height: 30))
        let slider = NSSlider(value: currentOpacity, minValue: 0.35, maxValue: 1.0, target: self, action: #selector(opacitySliderChanged(_:)))
        slider.frame = NSRect(x: 14, y: 5, width: 150, height: 20)
        slider.isContinuous = true
        let pctLabel = NSTextField(labelWithString: "\(Int((currentOpacity * 100).rounded()))%")
        pctLabel.frame = NSRect(x: 172, y: 6, width: 42, height: 18)
        pctLabel.alignment = .right
        pctLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        sliderView.addSubview(slider)
        sliderView.addSubview(pctLabel)
        sliderItem.view = sliderView
        opMenu.addItem(sliderItem)
        opacitySlider = slider
        opacityLabel = pctLabel
        opRoot.submenu = opMenu
        menu.addItem(opRoot)

        addItem("停靠到右下角", #selector(snapBottomRight), menu)
        menu.addItem(.separator())
        addItem("在浏览器中打开…", #selector(openInBrowser), menu)
        addItem("重新加载", #selector(reloadWeb), menu)
        menu.addItem(.separator())
        addItem("退出协作台浮层", #selector(quitApp), menu)

        statusItem.menu = menu
        refreshMenuStates()
    }

    @discardableResult
    func addItem(_ title: String, _ sel: Selector, _ m: NSMenu) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: sel, keyEquivalent: "")
        item.target = self
        m.addItem(item)
        return item
    }

    func menuWillOpen(_ menu: NSMenu) {
        refreshMenuStates()
    }

    func refreshMenuStates() {
        showHideItem.state = (panel?.isVisible ?? false) ? .on : .off
        collapseItem.title = isCollapsed ? "展开群聊浮层" : "折叠为悬浮胶囊"
        alwaysOnTopItem.state = alwaysOnTop ? .on : .off
        launchAtLoginItem.state = LaunchAtLoginManager.shared.isEnabled() ? .on : .off
        for (val, item) in opacityItems {
            item.state = abs(currentOpacity - val) < 0.02 ? .on : .off
        }
        if let slider = opacitySlider, abs(slider.doubleValue - currentOpacity) > 0.001 {
            slider.doubleValue = currentOpacity
        }
        opacityLabel?.stringValue = "\(Int((currentOpacity * 100).rounded()))%"
    }
}

let args = CommandLine.arguments
if args.contains("--autostart-status") {
    print(LaunchAtLoginManager.shared.isEnabled() ? "enabled" : "disabled")
    exit(0)
}
if let idx = args.firstIndex(of: "--autostart-set") {
    let val = idx + 1 < args.count ? args[idx + 1] : ""
    guard val == "on" || val == "off" else {
        fputs("usage: --autostart-set <on|off>\n", stderr)
        exit(2)
    }
    do {
        try LaunchAtLoginManager.shared.setEnabled(val == "on")
        print(LaunchAtLoginManager.shared.isEnabled() ? "enabled" : "disabled")
        exit(0)
    } catch {
        fputs("\(error.localizedDescription)\n", stderr)
        exit(1)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
