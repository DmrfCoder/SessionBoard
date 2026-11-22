import AppKit
import TataiKit

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    /// How often the menu asks `/api/sessions` while the service runs (also on menu open).
    static let sessionsPollInterval: TimeInterval = 10
    /// How long quitting waits for the service to stop before giving up on it.
    static let quitTimeout: TimeInterval = 8

    let configuration: RuntimeConfiguration
    let options: RuntimeConfiguration.Options
    let environment: [String: String]
    let home: URL

    private var instanceLock: FileInstanceLock?
    private var supervisor: ServiceSupervisor?
    private var http: URLSessionBoardClient?
    private var statusItem: StatusItemController?
    private var loginItem: LoginItemControlling = DisabledLoginItem()
    private var snapshot: SessionsSnapshot?
    private var tickGeneration = 0
    private var pollTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []
    private var lastStatusLine = ""
    private var logFile: FileHandle?
    private var shuttingDown = false
    private var readyToTerminate = false

    init(configuration: RuntimeConfiguration, options: RuntimeConfiguration.Options,
         environment: [String: String], home: URL) {
        self.configuration = configuration
        self.options = options
        self.environment = environment
        self.home = home
    }

    // MARK: Lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            try FileManager.default.createDirectory(at: configuration.dataDirectory, withIntermediateDirectories: true,
                                                    attributes: [.posixPermissions: 0o700])
        } catch {
            log("cannot create data directory: \(error)")
            exit(73)
        }
        if configuration.mode == .bundled {
            logFile = try? SystemProcessLauncher.appendHandle(configuration.dataDirectory.appendingPathComponent("menubar.log"))
        }
        log("mode \(configuration.mode.rawValue), data \(configuration.dataDirectory.path), port \(configuration.port)")

        let lock = FileInstanceLock(url: configuration.instanceLockFile)
        if SingleInstance.decide(lock) == .secondary {
            log("another copy already supervises \(configuration.dataDirectory.path); exiting")
            if configuration.mode == .bundled { NSWorkspace.shared.open(configuration.boardURL) }
            exit(0)
        }
        instanceLock = lock

        let client = URLSessionBoardClient(port: configuration.port, tokenFile: configuration.tokenFile)
        http = client
        let configuration = self.configuration
        let environment = self.environment
        let home = self.home
        let legacyPlist = configuration.identity.legacyLaunchAgentPlist(home: home).path
        let supervisor = ServiceSupervisor(
            configuration: configuration,
            launcher: SystemProcessLauncher(),
            http: client,
            clock: SystemClock(),
            // Only a bundled run competes with the script installation; a development
            // run has its own port and data directory and never looks at LaunchAgents.
            legacyInstallPresent: { configuration.mode == .bundled && FileManager.default.fileExists(atPath: legacyPlist) },
            makeCommand: { ServiceCommand.make(configuration: configuration, inheritedEnvironment: environment, home: home) },
            log: { [weak self] in self?.log($0) })
        supervisor.onPhaseChange = { [weak self] phase in
            self?.log("phase \(phase)")
            if case .running = phase {
                Task { @MainActor [weak self] in await self?.pollSessions() }
            } else {
                self?.snapshot = nil
            }
            self?.refreshMenu()
        }
        self.supervisor = supervisor

        if LoginItemPolicy.usesSystemLoginItem(mode: configuration.mode, bundleURL: Bundle.main.bundleURL,
                                               environment: environment) {
            loginItem = SystemLoginItem()
        }
        if !options.headless {
            statusItem = StatusItemController(
                onAction: { [weak self] in self?.handle($0) },
                onMenuWillOpen: { [weak self] in
                    Task { @MainActor [weak self] in await self?.pollSessions() }
                })
        }
        installSignalHandlers()
        pollTimer = Timer.scheduledTimer(withTimeInterval: Self.sessionsPollInterval, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.pollSessions() }
        }
        if let seconds = options.exitAfter {
            Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { _ in
                Task { @MainActor in
                    self.log("--exit-after \(seconds)s reached; quitting")
                    NSApp.terminate(nil)
                }
            }
        }
        supervisor.start()
        refreshMenu()
        scheduleTick(after: 0)
    }

    /// Quitting stops the service first (design 1.3). AppKit's `.terminateLater`
    /// runs the run loop in a modal mode in which our main-actor tasks did not
    /// run, so the first terminate request is cancelled, the service is stopped
    /// in the normal run loop, and terminate is requested again once it is done.
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let supervisor, !readyToTerminate else { return .terminateNow }
        supervisor.shutdown()
        if supervisor.isQuiescent { return .terminateNow }
        guard !shuttingDown else { return .terminateCancel }
        shuttingDown = true
        tickGeneration += 1  // retire the regular tick loop; this one drives the stop
        let deadline = Date().addingTimeInterval(Self.quitTimeout)
        Task { @MainActor in
            while !supervisor.isQuiescent && Date() < deadline {
                await supervisor.tick()
                self.refreshMenu()
                if !supervisor.isQuiescent { try? await Task.sleep(nanoseconds: 100_000_000) }
            }
            if !supervisor.isQuiescent { self.log("service did not stop within \(Int(Self.quitTimeout))s") }
            self.readyToTerminate = true
            NSApp.terminate(nil)
        }
        return .terminateCancel
    }

    func applicationWillTerminate(_ notification: Notification) {
        statusItem?.remove()
        instanceLock?.release()
        log("quit")
    }

    // MARK: Supervisor driving

    /// One pending tick at a time: a newer schedule makes older sleeps no-ops.
    private func scheduleTick(after delay: TimeInterval) {
        tickGeneration += 1
        let generation = tickGeneration
        Task { @MainActor [weak self] in
            if delay > 0 { try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000)) }
            guard let self, generation == self.tickGeneration, let supervisor = self.supervisor else { return }
            await supervisor.tick()
            self.refreshMenu()
            guard generation == self.tickGeneration else { return }
            if let next = supervisor.recommendedInterval { self.scheduleTick(after: next) }
        }
    }

    private func pollSessions() async {
        guard let supervisor, let http, case .running = supervisor.phase else { return }
        do {
            let response = try await http.get("/api/sessions")
            snapshot = response.status == 200 ? SessionsSnapshot.decode(response.body) : nil
        } catch {
            snapshot = nil
        }
        refreshMenu()
    }

    // MARK: Menu

    private func refreshMenu() {
        guard let supervisor else { return }
        let environment = MenuEnvironment(
            appName: configuration.identity.displayName,
            mode: configuration.mode,
            launchAtLoginSupported: loginItem.isSupported,
            launchAtLoginEnabled: loginItem.isEnabled,
            updatesAvailable: false,  // Sparkle arrives with M5-1
            now: SystemClock().now)
        let content = StatusReducer.reduce(phase: supervisor.phase, snapshot: snapshot, environment: environment)
        statusItem?.render(content, appName: configuration.identity.displayName)
        if content.statusLine != lastStatusLine {
            lastStatusLine = content.statusLine
            log("status: " + content.statusLine + " [" + content.indicator.symbolName + "]")
        }
    }

    private func handle(_ action: MenuAction) {
        guard let supervisor else { return }
        switch action {
        case .openBoard, .settings:
            // The settings page is part of the board (M4-1).
            NSWorkspace.shared.open(configuration.boardURL)
        case .pause:
            supervisor.pause()
            scheduleTick(after: 0)
        case .resume:
            supervisor.resume()
            scheduleTick(after: 0)
        case .retry:
            supervisor.retry()
            scheduleTick(after: 0)
        case .toggleLaunchAtLogin:
            do {
                try loginItem.setEnabled(!loginItem.isEnabled)
            } catch {
                log("login item change failed: \(error)")
            }
        case .checkForUpdates:
            break  // M5-1
        case .quit:
            NSApp.terminate(nil)
        }
        refreshMenu()
    }

    // MARK: Plumbing

    private func installSignalHandlers() {
        for signalNumber in [SIGTERM, SIGINT, SIGHUP] {
            signal(signalNumber, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
            source.setEventHandler {
                MainActor.assumeIsolated {
                    self.log("signal \(signalNumber); quitting")
                    NSApp.terminate(nil)
                }
            }
            source.resume()
            signalSources.append(source)
        }
    }

    private func log(_ message: String) {
        let formatter = ISO8601DateFormatter()
        let line = formatter.string(from: Date()) + " " + message + "\n"
        FileHandle.standardError.write(Data(line.utf8))
        logFile?.write(Data(line.utf8))
    }
}
