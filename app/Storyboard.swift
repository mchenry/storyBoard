// Storyboard's own window: a small Mac app that shows the Storyboard page (WebKit, the engine
// Safari uses), with its own Dock icon. It starts maximized and quits when its window closes.
// Build with app/build.sh (run.sh does it when needed).
//
// Double-clicked (no arguments): starts the server itself with the project's run.sh (keys and
// venv as usual; output in storyboard.log), opens the page once it answers, and stops the server
// when the app quits. If a server is already running on the port, it just opens that one.
// With a URL argument (how ./run.sh --app uses it): only shows that page.

import Cocoa
import UniformTypeIdentifiers
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate,
                         WKUIDelegate, WKNavigationDelegate, WKDownloadDelegate {
    let url: URL
    let root: URL?            // project folder, when the app starts the server itself
    var window: NSWindow!
    var web: WKWebView!
    var server: Process?      // the server this app started (nil: someone else's, or none)
    var waited = 0.0

    init(url: URL, root: URL?) { self.url = url; self.root = root }

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        let config = WKWebViewConfiguration()
        config.mediaTypesRequiringUserActionForPlayback = []   // tiles play their clip on hover
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")  // right-click > Inspect Element
        config.preferences.isElementFullscreenEnabled = true
        web = WKWebView(frame: .zero, configuration: config)
        web.uiDelegate = self
        web.navigationDelegate = self
        web.allowsMagnification = true

        let frame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        window = NSWindow(contentRect: frame, styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Storyboard"
        window.contentView = web
        window.delegate = self
        window.setFrame(frame, display: true)                   // maximized: fills the screen, keeps the menu bar and Dock
        window.collectionBehavior = [.fullScreenPrimary]
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        if let root = root { startServer(root) } else { web.load(URLRequest(url: url)) }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ note: Notification) {
        guard let p = server, p.isRunning else { return }
        p.terminate()                                       // SIGTERM: uvicorn shuts down cleanly
        let deadline = Date().addingTimeInterval(8)
        while p.isRunning && Date() < deadline { usleep(100_000) }
        if p.isRunning { kill(p.processIdentifier, SIGKILL) }
    }

    // ------------------------------------------------------------------ starting the server
    var log: URL? { root?.appendingPathComponent("storyboard.log") }

    func answering(_ done: @escaping (Bool) -> Void) {
        var req = URLRequest(url: url.appendingPathComponent("api/projects"))
        req.timeoutInterval = 1
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { done(ok) }
        }.resume()
    }

    func page(_ title: String, _ body: String, spinner: Bool = false) {
        let spin = spinner ? "<div class=s></div>" : ""
        let css = "body{font:15px -apple-system;background:#16181d;color:#e8eaf0;display:flex;align-items:center;" +
            "justify-content:center;height:90vh;margin:0}main{max-width:760px}code{color:#f2b544}" +
            "pre{background:#1f2229;padding:12px;border-radius:8px;white-space:pre-wrap;font-size:12px;color:#8b93a5;" +
            "max-height:50vh;overflow:auto}.s{width:28px;height:28px;border:3px solid #343945;border-top-color:#f2b544;" +
            "border-radius:50%;animation:r 1s linear infinite;margin-bottom:16px}@keyframes r{to{transform:rotate(360deg)}}"
        web.loadHTMLString("<style>\(css)</style><main>\(spin)<h3>\(title)</h3>\(body)</main>", baseURL: nil)
    }

    func esc(_ s: String) -> String {
        s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
    }

    func logTail() -> String {
        guard let log = log, let text = try? String(contentsOf: log, encoding: .utf8) else { return "" }
        return text.split(separator: "\n", omittingEmptySubsequences: false).suffix(25).joined(separator: "\n")
    }

    func startServer(_ root: URL) {
        page("Starting Storyboard…", "<p style='color:#8b93a5'>The first start can take a minute or two (it sets up Python).</p>",
             spinner: true)
        answering { up in
            if up { self.web.load(URLRequest(url: self.url)); return }   // already running: just use it
            let runSh = root.appendingPathComponent("run.sh")
            guard FileManager.default.isExecutableFile(atPath: runSh.path) else {
                self.page("Can't find Storyboard's folder", "<p>Looked for run.sh in \(self.esc(root.path)).</p>" +
                          "<p>Rebuild the app from the project folder with <code>app/build.sh</code>.</p>")
                return
            }
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            // A login shell, so PATH etc. are as in Terminal (Finder starts apps with a bare PATH).
            p.arguments = ["-lc", "exec \"$0\" --port \"$1\"", runSh.path, String(self.url.port ?? 8100)]
            p.currentDirectoryURL = root
            if let log = self.log {
                FileManager.default.createFile(atPath: log.path, contents: nil)
                if let h = try? FileHandle(forWritingTo: log) { p.standardOutput = h; p.standardError = h }
            }
            do { try p.run() } catch {
                self.page("Couldn't start the server", "<p>\(self.esc(error.localizedDescription))</p>")
                return
            }
            self.server = p
            self.waitForServer()
        }
    }

    func waitForServer() {
        answering { up in
            if up { self.web.load(URLRequest(url: self.url)); return }
            guard let p = self.server, p.isRunning else {
                self.page("The server stopped while starting",
                          "<p>From storyboard.log:</p><pre>\(self.esc(self.logTail()))</pre>")
                return
            }
            self.waited += 0.5
            if self.waited > 600 {
                self.page("The server didn't answer in 10 minutes", "<pre>\(self.esc(self.logTail()))</pre>")
                return
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.waitForServer() }
        }
    }

    // ------------------------------------------------------------------ menus (Cmd-C/V etc. need them)
    func buildMenu() {
        let main = NSMenu()
        func sub(_ title: String, _ items: [NSMenuItem]) {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let menu = NSMenu(title: title)
            items.forEach { menu.addItem($0) }
            item.submenu = menu
            main.addItem(item)
        }
        func mi(_ title: String, _ action: Selector?, _ key: String, _ mods: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.keyEquivalentModifierMask = mods
            return item
        }
        sub("Storyboard", [
            mi("About Storyboard", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""),
            .separator(),
            mi("Hide Storyboard", #selector(NSApplication.hide(_:)), "h"),
            mi("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
            mi("Show All", #selector(NSApplication.unhideAllApplications(_:)), ""),
            .separator(),
            mi("Quit Storyboard", #selector(NSApplication.terminate(_:)), "q"),
        ])
        sub("Edit", [
            mi("Undo", Selector(("undo:")), "z"),
            mi("Redo", Selector(("redo:")), "z", [.command, .shift]),
            .separator(),
            mi("Cut", #selector(NSText.cut(_:)), "x"),
            mi("Copy", #selector(NSText.copy(_:)), "c"),
            mi("Paste", #selector(NSText.paste(_:)), "v"),
            mi("Select All", #selector(NSText.selectAll(_:)), "a"),
        ])
        sub("View", [
            mi("Reload", #selector(reload), "r"),
            .separator(),
            mi("Actual Size", #selector(zoomReset), "0"),
            mi("Zoom In", #selector(zoomIn), "+"),
            mi("Zoom Out", #selector(zoomOut), "-"),
            .separator(),
            mi("Enter Full Screen", #selector(NSWindow.toggleFullScreen(_:)), "f", [.command, .control]),
        ])
        sub("Window", [
            mi("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"),
            mi("Zoom", #selector(NSWindow.performZoom(_:)), ""),
            mi("Close", #selector(NSWindow.performClose(_:)), "w"),
        ])
        NSApp.mainMenu = main
    }
    @objc func reload() {
        if web.url?.host == url.host && web.url?.port == url.port { web.reload() } else { web.load(URLRequest(url: url)) }
    }
    @objc func zoomReset() { web.pageZoom = 1 }
    @objc func zoomIn() { web.pageZoom = min(web.pageZoom + 0.1, 3) }
    @objc func zoomOut() { web.pageZoom = max(web.pageZoom - 0.1, 0.5) }

    // ------------------------------------------------------------------ the page's alert / confirm / prompt
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert(); a.messageText = message; a.addButton(withTitle: "OK")
        a.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert(); a.messageText = message
        a.addButton(withTitle: "OK"); a.addButton(withTitle: "Cancel")
        a.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let a = NSAlert(); a.messageText = prompt
        a.addButton(withTitle: "OK"); a.addButton(withTitle: "Cancel")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.stringValue = defaultText ?? ""
        a.accessoryView = field
        a.window.initialFirstResponder = field
        a.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn ? field.stringValue : nil) }
    }

    // <input type="file">
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = parameters.allowsMultipleSelection
        p.canChooseDirectories = false
        p.beginSheetModal(for: window) { completionHandler($0 == .OK ? p.urls : nil) }
    }

    // Links meant for a new window open in the normal browser.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let u = action.request.url { NSWorkspace.shared.open(u) }
        return nil
    }

    // ------------------------------------------------------------------ downloads (stitched videos)
    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition") ?? ""
        decisionHandler(disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType ? .download : .allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let u = action.request.url, u.host != url.host || u.port != url.port, ["http", "https"].contains(u.scheme ?? "") {
            NSWorkspace.shared.open(u)   // other sites open in the normal browser
            decisionHandler(.cancel)
            return
        }
        decisionHandler(action.shouldPerformDownload ? .download : .allow)
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let p = NSSavePanel()
        p.nameFieldStringValue = suggestedFilename
        p.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
        p.beginSheetModal(for: window) { completionHandler($0 == .OK ? p.url : nil) }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        let a = NSAlert(); a.messageText = "Download failed"; a.informativeText = error.localizedDescription
        a.beginSheetModal(for: window, completionHandler: nil)
    }

    // The server isn't answering (e.g. it stopped): say so instead of a blank window.
    // Not a failure: a link that became a download (WebKit 102, "Frame load interrupted") or a
    // load that was cancelled because another one replaced it (-999). The page stays as it is.
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let e = error as NSError
        if (e.domain == "WebKitErrorDomain" && e.code == 102) ||
            (e.domain == NSURLErrorDomain && e.code == NSURLErrorCancelled) { return }
        webView.loadHTMLString("""
            <body style="font:15px -apple-system;background:#16181d;color:#ddd;padding:40px">
            <h3>Storyboard isn't answering at \(url.absoluteString)</h3>
            <p>\(error.localizedDescription)</p><p>Start it with <code>./run.sh --app</code>, then View &gt; Reload.</p></body>
            """, baseURL: nil)
    }
}

// The project folder: the one the app sits in (if it has run.sh), else the one it was built from.
func projectRoot() -> URL {
    let beside = Bundle.main.bundleURL.deletingLastPathComponent()
    if FileManager.default.fileExists(atPath: beside.appendingPathComponent("run.sh").path) { return beside }
    let built = Bundle.main.object(forInfoDictionaryKey: "SBProjectRoot") as? String ?? "/nonexistent"
    return URL(fileURLWithPath: built)
}

// Finder may add arguments like -psn_...; only a URL means "just show this page".
let given = CommandLine.arguments.dropFirst().first(where: { $0.hasPrefix("http") })
let port = Bundle.main.object(forInfoDictionaryKey: "SBPort") as? String ?? "8100"
guard let target = URL(string: given ?? "http://localhost:\(port)") else { fatalError("bad URL") }
let root: URL? = given == nil ? projectRoot() : nil
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let delegate = AppDelegate(url: target, root: root)
// A TERM signal (e.g. `kill`) quits like Cmd-Q, so the server it started is stopped too.
signal(SIGTERM, SIG_IGN)
let onTerm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
onTerm.setEventHandler { NSApp.terminate(nil) }
onTerm.resume()
app.delegate = delegate
app.run()
