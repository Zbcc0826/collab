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
}

private func respond(_ text: String) {
    FileHandle.standardOutput.write(Data((text + "\n").utf8))
}

private func main() {
    let input = FileHandle.standardInput.readDataToEndOfFile()
    guard input.count < 16384, let item = try? JSONDecoder().decode(Request.self, from: input),
          item.id.range(of: "^permit_[a-f0-9]{32}$", options: .regularExpression) != nil,
          TimeInterval(item.expires) > Date().timeIntervalSince1970 else { return }
    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    app.finishLaunching()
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
    app.activate(ignoringOtherApps: true)
    DispatchQueue.main.async {
        if alert.window.isVisible { respond("shown") }
    }
    let result = alert.runModal()
    if result == .alertSecondButtonReturn {
        respond("denied " + item.id)
        return
    }
    guard result == .alertThirdButtonReturn else { return }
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
