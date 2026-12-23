// Pi-Cockpit for macOS: opens the Pi's web app (cockpit.py) in its own window.
//
// On launch it switches Tailscale on (with the Tailscale CLI), waits until the
// Pi's web app answers and shows it in a WKWebView. Closing the window quits
// the app. On quit Tailscale is switched off again, but only if this app
// switched it on: if Tailscale was on already, it stays on (SSH to the Pi and
// other things may use it).
//
// Where the Pi is: asked once at the first launch (and via "Change Pi
// Address …"), stored in the app's defaults (local.apewisdom.pi-cockpit):
//   PiHostName    Tailscale machine name of the Pi; the web app is then
//                 https://<its MagicDNS name>/, looked up in `tailscale status --json`.
//   CockpitURL    or a fixed URL of the web app instead (wins over PiHostName).
//
// The Tailscale CLI is the one inside /Applications/Tailscale.app, else
// `tailscale` from Homebrew.
//
// Build with build.sh (Command Line Tools are enough, no Xcode).

import Cocoa
import WebKit

let tailscaleAppPath = "/Applications/Tailscale.app"
let cliCandidates = [
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
]

func log(_ message: String) {
    FileHandle.standardError.write(("Pi-Cockpit: " + message + "\n").data(using: .utf8)!)
}

// MARK: - Tailscale CLI

struct CommandResult {
    let status: Int32
    let output: String
    var ok: Bool { status == 0 }
}

final class Tailscale {
    let cli: String

    init?() {
        guard let found = cliCandidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) })
        else { return nil }
        cli = found
    }

    /// Runs the CLI with a time limit; output goes through a temporary file so
    /// a large `status --json` cannot block on a full pipe.
    func run(_ args: [String], timeout: TimeInterval) -> CommandResult {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: cli)
        process.arguments = args
        // The Mac App Store build of Tailscale.app's binary acts as the CLI only
        // when it sees a terminal (TERM) or TAILSCALE_BE_CLI=1; started from the
        // Dock there is no terminal, and it would try to start its GUI instead.
        var environment = ProcessInfo.processInfo.environment
        environment["TAILSCALE_BE_CLI"] = "1"
        process.environment = environment
        let tmp = FileManager.default.temporaryDirectory
            .appendingPathComponent("pi-cockpit-\(UUID().uuidString).out")
        FileManager.default.createFile(atPath: tmp.path, contents: nil)
        defer { try? FileManager.default.removeItem(at: tmp) }
        guard let handle = try? FileHandle(forWritingTo: tmp) else {
            return CommandResult(status: -1, output: "temporary file not writable")
        }
        process.standardOutput = handle
        process.standardError = handle
        let done = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in done.signal() }
        do {
            try process.run()
        } catch {
            try? handle.close()
            return CommandResult(status: -1, output: error.localizedDescription)
        }
        if done.wait(timeout: .now() + timeout) == .timedOut {
            process.terminate()
            _ = done.wait(timeout: .now() + 2)
            try? handle.close()
            return CommandResult(status: -2, output: "timeout after \(Int(timeout)) s")
        }
        try? handle.close()
        let output = (try? String(contentsOf: tmp, encoding: .utf8)) ?? ""
        return CommandResult(status: process.terminationStatus, output: output)
    }

    /// `tailscale status --json`, or nil when the CLI cannot reach Tailscale.
    func status() -> [String: Any]? {
        let result = run(["status", "--json"], timeout: 15)
        guard let data = result.output.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              json["BackendState"] != nil
        else { return nil }
        return json
    }

    func backendState() -> String? { status()?["BackendState"] as? String }
    func up() -> CommandResult { run(["up"], timeout: 60) }
    func down() -> CommandResult { run(["down"], timeout: 20) }
}

/// The web app's URL: https://<DNS name of the peer whose machine name is piHost>/.
func cockpitURL(status: [String: Any]?, piHost: String) -> URL? {
    let host = piHost.lowercased()
    var nodes: [[String: Any]] = []
    if let peers = status?["Peer"] as? [String: Any] {
        nodes += peers.values.compactMap { $0 as? [String: Any] }
    }
    if let me = status?["Self"] as? [String: Any] { nodes.append(me) }
    for node in nodes {
        let dns = ((node["DNSName"] as? String) ?? "").trimmingCharacters(in: CharacterSet(charactersIn: "."))
        if !dns.isEmpty, dns.split(separator: ".").first.map(String.init)?.lowercased() == host {
            return URL(string: "https://\(dns)/")
        }
    }
    let tailnet = status?["CurrentTailnet"] as? [String: Any]
    if let suffix = (tailnet?["MagicDNSSuffix"] as? String) ?? (status?["MagicDNSSuffix"] as? String),
       !suffix.isEmpty {
        return URL(string: "https://\(host).\(suffix.trimmingCharacters(in: CharacterSet(charactersIn: ".")))/")
    }
    return nil
}

func isIPAddress(_ text: String) -> Bool {
    let bare = text.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
    var v4 = in_addr(), v6 = in6_addr()
    return inet_pton(AF_INET, bare, &v4) == 1 || inet_pton(AF_INET6, bare, &v6) == 1
}

struct AddressError: Error {
    let hint: String
}

func htmlEscape(_ text: String) -> String {
    text.replacingOccurrences(of: "&", with: "&amp;")
        .replacingOccurrences(of: "<", with: "&lt;")
        .replacingOccurrences(of: ">", with: "&gt;")
        .replacingOccurrences(of: "\"", with: "&quot;")
}

// MARK: - App

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate,
                         WKDownloadDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var webView: WKWebView!
    let settings = UserDefaults.standard
    let work = DispatchQueue(label: "pi-cockpit.connect")
    let lock = NSLock()
    var tailscale: Tailscale?
    var cockpit: URL?
    var connecting = false
    private var _addressChanged = false
    /// Set when the address is changed while connecting: the running attempt
    /// stops and a new one starts with the new address.
    var addressChanged: Bool {
        get { lock.lock(); defer { lock.unlock() }; return _addressChanged }
        set { lock.lock(); _addressChanged = newValue; lock.unlock() }
    }
    private var _switchedOn = false
    /// True once this app has started the Tailscale app or asked Tailscale to
    /// come up: only then is it switched off again on quit.
    var switchedOn: Bool {
        get { lock.lock(); defer { lock.unlock() }; return _switchedOn }
        set { lock.lock(); _switchedOn = newValue; lock.unlock() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "cockpit")
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Pi-Cockpit"
        window.contentView = webView
        window.minSize = NSSize(width: 480, height: 400)
        window.center()
        window.setFrameAutosaveName("PiCockpitMain")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        connect()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        guard switchedOn, let tailscale = tailscale else {
            log("Tailscale left as it was")
            return
        }
        let result = tailscale.down()
        log("tailscale down: \(result.ok ? "ok" : result.output)")
    }

    // MARK: Connecting

    func connect() {
        if connecting { return }
        if !hasAddress() && !askForAddress(firstLaunch: true) {
            NSApp.terminate(nil)
            return
        }
        connecting = true
        work.async { [self] in
            defer {
                DispatchQueue.main.async {
                    self.connecting = false
                    if self.addressChanged {
                        self.addressChanged = false
                        self.connect()
                    }
                }
            }
            guard let ts = tailscale ?? Tailscale() else {
                showMessage("Tailscale not found",
                            "The Tailscale program is missing. Expected at \(cliCandidates[0]).")
                return
            }
            tailscale = ts
            showMessage("Switching Tailscale on …", nil, spinner: true)
            if ts.backendState() == nil {
                // The CLI needs the Tailscale app (its network extension) running.
                log("Tailscale does not answer; opening \(tailscaleAppPath)")
                switchedOn = true
                DispatchQueue.main.sync {
                    let conf = NSWorkspace.OpenConfiguration()
                    conf.activates = false
                    NSWorkspace.shared.openApplication(at: URL(fileURLWithPath: tailscaleAppPath),
                                                       configuration: conf)
                }
            }
            let state = waitFor(seconds: 30) { () -> String? in
                guard let s = ts.backendState(), s != "NoState", s != "Starting" else { return nil }
                return s
            }
            guard let current = state else {
                showMessage("Tailscale does not answer",
                            "The Tailscale app could not be reached or did not finish connecting. "
                            + "Is it installed and running?")
                return
            }
            log("Tailscale state at start: \(current)")
            if current == "NeedsLogin" || current == "NeedsMachineAuth" {
                showMessage("Tailscale is not logged in",
                            "Please log in once in the Tailscale app and then try again.")
                return
            }
            if current == "Stopped" {
                switchedOn = true
                let result = ts.up()
                log("tailscale up: \(result.ok ? "ok" : result.output)")
                if waitFor(seconds: 30, { ts.backendState() == "Running" ? true : nil }) == nil {
                    showMessage("Tailscale could not be switched on", result.output)
                    return
                }
            }
            let piHost = settings.string(forKey: "PiHostName") ?? ""
            let configured = settings.string(forKey: "CockpitURL").flatMap { URL(string: $0) }
            guard let url = configured ?? cockpitURL(status: ts.status(), piHost: piHost) else {
                showMessage("Address of the Pi unknown",
                            "No device “\(piHost)” found in the tailnet. Is the Pi's name in Tailscale right?",
                            changeAddress: true)
                return
            }
            cockpit = url
            showMessage("Connecting to the Pi …", url.absoluteString, spinner: true)
            let reached = waitFor(seconds: 45) { self.addressChanged ? false : (ping(url) ? true : nil) }
            if addressChanged { return }
            if reached == nil {
                showMessage("The Pi cannot be reached",
                            "The Pi-Cockpit does not answer at \(url.absoluteString). Is the Pi running? "
                            + "Check on the Pi: systemctl status 'cockpit@*' and tailscale serve status.",
                            changeAddress: true)
                return
            }
            DispatchQueue.main.async { self.webView.load(URLRequest(url: url)) }
        }
    }

    // MARK: Address of the Pi

    func hasAddress() -> Bool {
        !(settings.string(forKey: "CockpitURL") ?? "").isEmpty
            || !(settings.string(forKey: "PiHostName") ?? "").isEmpty
    }

    /// Asks for the Pi's Tailscale machine name (or a full address) and stores
    /// it in the app's defaults. Returns false when cancelled.
    func askForAddress(firstLaunch: Bool) -> Bool {
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 300, height: 24))
        field.placeholderString = "Name of the Pi in Tailscale"
        field.stringValue = settings.string(forKey: "CockpitURL") ?? settings.string(forKey: "PiHostName") ?? ""
        var hint = ""
        while true {
            let panel = NSAlert()
            panel.messageText = firstLaunch ? "Which Pi?" : "Change Pi Address"
            panel.informativeText = "The name of the Pi in Tailscale (as the Tailscale app shows it) or "
                + "the full address of the Pi-Cockpit (https://…). Asked only once." + hint
            panel.accessoryView = field
            panel.addButton(withTitle: "Save")
            panel.addButton(withTitle: firstLaunch ? "Quit" : "Cancel")
            panel.window.initialFirstResponder = field
            guard panel.runModal() == .alertFirstButtonReturn else { return false }
            let text = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            do {
                log("Pi address set: \(try storeAddress(text))")
                return true
            } catch {
                hint = "\n\n" + ((error as? AddressError)?.hint ?? "")
            }
        }
    }

    /// Stores a machine name as PiHostName, or a URL / full DNS name as CockpitURL.
    /// IP addresses are refused: the certificate of `tailscale serve` only
    /// covers the Pi's MagicDNS name.
    func storeAddress(_ text: String) throws -> String {
        let ipHint = AddressError(hint: "“\(text)” is an IP address. Please enter the name of the Pi in "
            + "Tailscale: the Pi-Cockpit can only be reached under that name, not under the IP.")
        let invalid = AddressError(hint: "“\(text)” is neither a valid name nor an address.")
        let lowered = text.lowercased()
        var url: URL?
        if isIPAddress(text) {
            throw ipHint
        } else if lowered.hasPrefix("https://") || lowered.hasPrefix("http://") {
            url = URL(string: text.hasSuffix("/") ? text : text + "/")
        } else if text.contains(".") {
            url = URL(string: "https://\(text)/")
        } else if !text.isEmpty, text.range(of: "^[A-Za-z0-9-]+$", options: .regularExpression) != nil {
            settings.set(text, forKey: "PiHostName")
            settings.removeObject(forKey: "CockpitURL")
            return text
        }
        guard let found = url, let host = found.host, !host.isEmpty else { throw invalid }
        if isIPAddress(host) { throw ipHint }
        settings.set(found.absoluteString, forKey: "CockpitURL")
        settings.removeObject(forKey: "PiHostName")
        return found.absoluteString
    }

    @objc func changeAddress(_ sender: Any?) {
        if askForAddress(firstLaunch: false) {
            cockpit = nil
            if connecting { addressChanged = true } else { connect() }
        }
    }

    /// Calls check every second until it returns a value or time runs out.
    func waitFor<T>(seconds: Int, _ check: () -> T?) -> T? {
        for attempt in 0..<seconds {
            if let value = check() { return value }
            if attempt < seconds - 1 { Thread.sleep(forTimeInterval: 1) }
        }
        return nil
    }

    func ping(_ base: URL) -> Bool {
        guard let url = URL(string: "api/ping", relativeTo: base) else { return false }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 5)
        request.httpMethod = "GET"
        let done = DispatchSemaphore(value: 0)
        var ok = false
        URLSession.shared.dataTask(with: request) { data, response, _ in
            if let http = response as? HTTPURLResponse, http.statusCode == 200,
               let body = data.flatMap({ String(data: $0, encoding: .utf8) }), body.contains("pi-cockpit") {
                ok = true
            }
            done.signal()
        }.resume()
        _ = done.wait(timeout: .now() + 7)
        return ok
    }

    // MARK: Messages in the window

    func showMessage(_ title: String, _ detail: String?, spinner: Bool = false, changeAddress: Bool = false) {
        log(title + (detail.map { ": " + $0 } ?? ""))
        let detailHTML = detail.map { "<p>\(htmlEscape($0))</p>" } ?? ""
        let change = changeAddress
            ? "<button onclick=\"webkit.messageHandlers.cockpit.postMessage('address')\">Change Pi Address …</button>"
            : ""
        let actions = spinner ? "<div class=spin></div>" : """
            <p><button onclick="webkit.messageHandlers.cockpit.postMessage('retry')">Try Again</button>
            \(change)
            <button onclick="webkit.messageHandlers.cockpit.postMessage('quit')">Quit</button></p>
            """
        let html = """
            <!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=color-scheme content="light dark">
            <style>
            body{font:15px -apple-system,sans-serif;display:flex;align-items:center;justify-content:center;
                 height:90vh;margin:0;text-align:center}
            div.box{max-width:34rem;padding:1rem} h1{font-size:1.3rem}
            p{color:#6a7280;line-height:1.45;word-break:break-word}
            button{font:inherit;padding:.45rem 1rem;border-radius:8px;border:1px solid #c9ced6;margin:.2rem}
            .spin{margin:1rem auto;width:28px;height:28px;border:3px solid #c9ced6;border-top-color:#2563eb;
                  border-radius:50%;animation:s 1s linear infinite}@keyframes s{to{transform:rotate(360deg)}}
            </style><div class=box><h1>\(htmlEscape(title))</h1>\(detailHTML)\(actions)</div></html>
            """
        let show: () -> Void = { _ = self.webView.loadHTMLString(html, baseURL: nil) }
        if Thread.isMainThread { show() } else { DispatchQueue.main.async(execute: show) }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        // Only the message pages above (no base URL) may use the buttons.
        let scheme = message.frameInfo.request.url?.scheme
        guard message.frameInfo.isMainFrame, scheme == nil || scheme == "about" else { return }
        switch message.body as? String {
        case "retry": connect()
        case "address": changeAddress(nil)
        case "quit": NSApp.terminate(nil)
        default: break
        }
    }

    // MARK: Navigation

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        lostConnection(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        lostConnection(error)
    }

    func lostConnection(_ error: Error) {
        let nsError = error as NSError
        // Cancelled loads and downloads that replaced a navigation are no failures.
        if nsError.code == NSURLErrorCancelled || nsError.domain == "WebKitErrorDomain" { return }
        showMessage("Connection to the Pi lost", error.localizedDescription)
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if action.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        // Stay on the cockpit: other links open in the default browser.
        if let url = action.request.url, let base = cockpit, action.targetFrame?.isMainFrame ?? true,
           ["http", "https"].contains(url.scheme ?? ""), url.host != base.host {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let disposition = (response.response as? HTTPURLResponse)?
            .value(forHTTPHeaderField: "Content-Disposition") ?? ""
        decisionHandler(disposition.lowercased().hasPrefix("attachment") || !response.canShowMIMEType
                        ? .download : .allow)
    }

    // MARK: Downloads (CSV export)

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let folder = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0]
        let name = (suggestedFilename as NSString).lastPathComponent
        let base = (name as NSString).deletingPathExtension, ext = (name as NSString).pathExtension
        var target = folder.appendingPathComponent(name)
        var n = 2
        while FileManager.default.fileExists(atPath: target.path) {
            target = folder.appendingPathComponent("\(base) \(n)" + (ext.isEmpty ? "" : ".\(ext)"))
            n += 1
        }
        completionHandler(target)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let url = download.progress.fileURL {
            NSWorkspace.shared.activateFileViewerSelecting([url])
        } else {
            NSWorkspace.shared.open(FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask)[0])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        alert("Download failed", error.localizedDescription)
    }

    // MARK: JavaScript dialogs

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        alert("Pi-Cockpit", message)
        completionHandler()
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let panel = NSAlert()
        panel.messageText = "Pi-Cockpit"
        panel.informativeText = message
        panel.addButton(withTitle: "OK")
        panel.addButton(withTitle: "Cancel")
        completionHandler(panel.runModal() == .alertFirstButtonReturn)
    }

    func alert(_ title: String, _ text: String) {
        let panel = NSAlert()
        panel.messageText = title
        panel.informativeText = text
        panel.runModal()
    }

    // MARK: Menu

    @objc func reload(_ sender: Any?) {
        if webView.url?.scheme == "https" || webView.url?.scheme == "http" {
            webView.reload()
        } else {
            connect()
        }
    }

    func buildMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        let address = NSMenuItem(title: "Change Pi Address …", action: #selector(changeAddress(_:)),
                                 keyEquivalent: "")
        address.target = self
        appMenu.addItem(address)
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Pi-Cockpit", action: #selector(NSApplication.terminate(_:)),
                        keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)

        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)

        let viewItem = NSMenuItem()
        let view = NSMenu(title: "View")
        let reload = NSMenuItem(title: "Reload", action: #selector(reload(_:)), keyEquivalent: "r")
        reload.target = self
        view.addItem(reload)
        viewItem.submenu = view
        main.addItem(viewItem)

        let windowItem = NSMenuItem()
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)),
                           keyEquivalent: "m")
        windowItem.submenu = windowMenu
        main.addItem(windowItem)
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
