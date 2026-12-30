// Compiled in a temporary directory after the candidate's desktop classes.
// This test has no owner confirmation handler. It never starts the live service.
extension AppDelegate {
    var testBoard: WorkbenchWindow? { workbench }
}
struct Step: Codable {
    var name: String
    var action: String
    var code: String
    var shot: String
    var hud: Bool
}
struct Failed: Error { let name: String }

@MainActor
func verifyUI(_ app: AppDelegate) async throws {
    let env = ProcessInfo.processInfo.environment
    guard appBundleID == "io.github.collab.overlay.peers", defaultPort != 18790,
          workspaceRoot == env["COLLAB_ROOT"], let dir = env["TEST_OUTPUT"],
          let stepsPath = env["TEST_STEPS"], !workspaceRoot.isEmpty else { throw Failed(name: "fixture") }
    let steps = try JSONDecoder().decode([Step].self, from: Data(contentsOf: URL(fileURLWithPath: stepsPath)))
    app.showHideItem = NSMenuItem()
    app.alwaysOnTopItem = NSMenuItem()
    app.collapseItem = NSMenuItem()
    app.launchAtLoginItem = NSMenuItem()
    app.setupPanel()
    app.loadOverlayURL()
    let start = app.panel.frame
    var board: WorkbenchWindow?
    var openFrame = start
    for step in steps {
        let end = Date().addingTimeInterval(18)
        var ok = false
        while !ok, Date() < end {
            try await Task.sleep(nanoseconds: 80_000_000)
            let page = step.hud ? app.webView : app.testBoard?.window.contentView as? WKWebView
            switch step.action {
            case "window":
                guard let w = app.testBoard else { continue }
                board = w
                openFrame = app.panel.frame
                ok = w.window.isVisible && w.window.styleMask.contains(.resizable) && w.window.contentMinSize.width == 260
            case "close":
                guard let w = app.testBoard, w === board else { throw Failed(name: "window replaced") }
                w.window.close()
                ok = app.testBoard == nil && app.panel.isVisible && app.panel.frame == openFrame && app.panel.level == floatingLevel
                if !ok { throw Failed(name: "HUD visibility, level or frame") }
            case "narrow", "restore":
                guard let w = app.testBoard, w === board else { throw Failed(name: "window replaced") }
                w.window.setContentSize(step.action == "narrow" ? NSSize(width: 260, height: 620) : NSSize(width: 900, height: 720))
                ok = true
            default:
                guard let view = page, !view.isLoading else { continue }
                let js = "Boolean(\(step.code))"
                ok = try await view.evaluateJavaScript(js) as? Bool ?? false
            }
            if ok, !step.shot.isEmpty, let view = page {
                try await Task.sleep(nanoseconds: 300_000_000)
                let config = WKSnapshotConfiguration()
                config.afterScreenUpdates = true
                config.snapshotWidth = NSNumber(value: Double(view.bounds.width / (view.window?.backingScaleFactor ?? 1)))
                let image = try await view.takeSnapshot(configuration: config)
                guard let data = image.tiffRepresentation,
                      let rep = NSBitmapImageRep(data: data),
                      let png = rep.representation(using: .png, properties: [:]) else { throw Failed(name: step.shot) }
                try png.write(to: URL(fileURLWithPath: dir).appendingPathComponent(step.shot + ".png"))
                print("PNG", step.shot, rep.pixelsWide, rep.pixelsHigh)
            }
        }
        if !ok {
            if let view = (step.hud ? app.webView : app.testBoard?.window.contentView as? WKWebView) {
                let diag = try? await view.evaluateJavaScript("JSON.stringify([innerWidth,innerHeight,document.body?.innerText.slice(0,320)])")
                print(diag ?? "no page")
            }
            throw Failed(name: step.name)
        }
        print("PASS", step.name)
        fflush(stdout)
    }
    app.panel.orderOut(nil)
}

let app = NSApplication.shared
let hud = AppDelegate()
app.setActivationPolicy(.accessory)
Task { @MainActor in
    do {
        try await verifyUI(hud)
        exit(0)
    } catch {
        print("FAIL", error)
        exit(2)
    }
}
app.run()
