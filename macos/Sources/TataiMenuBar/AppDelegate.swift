import AppKit
import TataiKit

/// Modal NSAlert confirmation when pausing or quitting while board turns are active.
@MainActor
private final class AlertActivityConfirmationPolicy: ActivityConfirmationPolicy {
    func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = L10n.activityInterruptTitle(action: action, count: max(1, activity.busyCount))
        alert.informativeText = L10n.activityInterruptDetail
        // First button is the safe default ("等待结束").
        alert.addButton(withTitle: L10n.activityWaitButton)
        alert.addButton(withTitle: action == .quit ? L10n.activityStillQuitButton : L10n.activityStillPauseButton)
        NSApp.activate(ignoringOtherApps: true)
        let response = alert.runModal()
        return response == .alertSecondButtonReturn ? .proceed : .cancel
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    /// How often the menu asks `/api/summary` while the service runs (also on menu open).
    static let summaryPollInterval: TimeInterval = 10
    /// How long quitting waits for the service to stop before giving up on it.
    static let quitTimeout: TimeInterval = 8

    let configuration: RuntimeConfiguration
    let options: RuntimeConfiguration.Options
    let environment: [String: String]
    let home: URL

    private var activeConfiguration: RuntimeConfiguration
    private var locationAssessment: AppLocationAssessment?
    private var ownerStore: FileServiceOwnerStore?
    private var confirmationPolicy: ActivityConfirmationPolicy = ImmediateProceedConfirmationPolicy()
    private var instanceLock: FileInstanceLock?
    private var supervisor: ServiceSupervisor?
    private var http: URLSessionBoardClient?
    private var statusItem: StatusItemController?
    private var loginItem: LoginItemControlling = DisabledLoginItem()
    private var summary: ServiceSummary?
    private var startupInstallError: String?
    private var tickGeneration = 0
    private var pollTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []
    private var lastStatusLine = ""
    private var logFile: FileHandle?
    private var confirmingQuit = false
    private var quitConfirmed = false
    private var shuttingDown = false
    private var readyToTerminate = false
    private var shouldAutoOpenOnFirstHealthyStart = false

    init(configuration: RuntimeConfiguration, options: RuntimeConfiguration.Options,
         environment: [String: String], home: URL) {
        self.configuration = configuration
        self.activeConfiguration = configuration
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
            if configuration.mode == .bundled && !options.headless {
                let fallbackURL = configuration.boardURL
                let tempClient = URLSessionBoardClient(port: configuration.port, tokenFile: configuration.tokenFile, timeout: 1.5)
                Task { @MainActor in
                    let url = await BoardURLResolver.resolveOpenURL(http: tempClient, fallbackURL: fallbackURL)
                    NSWorkspace.shared.open(url)
                    exit(0)
                }
                return
            }
            exit(0)
        }
        instanceLock = lock

        let bundleURL = configuration.bundleURL ?? Bundle.main.bundleURL
        let assessment = AppLocation.assess(mode: configuration.mode, bundleURL: bundleURL, home: home)
        locationAssessment = assessment
        if let warning = assessment.warningMessage {
            log("location warning (\(assessment.location)): \(warning)")
        }

        let legacyPlist = configuration.identity.legacyLaunchAgentPlist(home: home).path
        let productionDataDir = configuration.identity.productionDataDirectory(home: home)
        let usesProductionDataDir = RuntimeConfiguration.samePath(configuration.dataDirectory.path, productionDataDir)
        let legacyInstallPresent: () -> Bool = {
            self.configuration.mode == .bundled && usesProductionDataDir && FileManager.default.fileExists(atPath: legacyPlist)
        }

        let installer = SubprocessBundleRuntimeInstaller(inheritedEnvironment: environment, home: home)
        var installedRuntime: InstalledRuntime?
        if configuration.mode == .bundled && !legacyInstallPresent() {
            let hadExistingRuntime = FileManager.default.fileExists(
                atPath: configuration.dataDirectory.appendingPathComponent("runtime-location.json").path
            )
            let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.0.0"
            do {
                let installed = try installer.syncFromBundle(configuration: configuration, appVersion: appVersion)
                installedRuntime = installed
                activeConfiguration = configuration.withInstalledRuntime(installed)
                if !hadExistingRuntime && !options.headless {
                    shouldAutoOpenOnFirstHealthyStart = true
                }
                log("synced bundle runtime -> release \(installed.contentHash.prefix(12)), python \(installed.pythonHash.prefix(12)), upgraded=\(installed.upgraded)")
            } catch {
                startupInstallError = String(describing: error)
                log("bundle runtime sync failed: \(error)")
            }
        }

        let store = FileServiceOwnerStore(dataDirectory: activeConfiguration.dataDirectory)
        ownerStore = store
        confirmationPolicy = options.headless ? ImmediateProceedConfirmationPolicy() : AlertActivityConfirmationPolicy()

        let client = URLSessionBoardClient(port: activeConfiguration.port, tokenFile: activeConfiguration.tokenFile)
        http = client

        let environment = self.environment
        let home = self.home
        let allowHookRegistration = assessment.allowsHookRegistration
        let bundleResources = configuration.bundleResourcesDirectory
        let bundlePython = configuration.pythonExecutable
        let dataDirectory = activeConfiguration.dataDirectory

        let supervisor = ServiceSupervisor(
            configuration: activeConfiguration,
            launcher: SystemProcessLauncher(),
            http: client,
            clock: SystemClock(),
            // Only a bundled run competes with the script installation; a development
            // run has its own port and data directory and never looks at LaunchAgents.
            legacyInstallPresent: legacyInstallPresent,
            makeCommand: { config in
                ServiceCommand.make(
                    configuration: config,
                    inheritedEnvironment: environment,
                    home: home,
                    allowHookRegistration: allowHookRegistration
                )
            },
            upgradeRollbackHandler: { [weak self] reportDir in
                guard let bundleResources else { return nil }
                do {
                    let result = try installer.rollback(
                        dataDirectory: dataDirectory,
                        reportDirectory: reportDir,
                        bundleResourcesDirectory: bundleResources,
                        bundlePython: bundlePython
                    )
                    self?.activeConfiguration = (self?.activeConfiguration ?? self!.configuration).withRolledBackRuntime(result)
                    self?.log("rolled back to previous release \(result.runtimeRoot.path)")
                    return result
                } catch {
                    self?.log("rollback failed: \(error)")
                    return nil
                }
            },
            log: { [weak self] in self?.log($0) })
        supervisor.onPhaseChange = { [weak self] phase in
            self?.log("phase \(phase)")
            if case .running = phase {
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    await self.pollSummary()
                    if self.shouldAutoOpenOnFirstHealthyStart {
                        self.shouldAutoOpenOnFirstHealthyStart = false
                        let url = await BoardURLResolver.resolveOpenURL(
                            http: self.http,
                            fallbackURL: self.activeConfiguration.boardURL
                        )
                        NSWorkspace.shared.open(url)
                    }
                }
            } else {
                self?.summary = nil
            }
            self?.refreshMenu()
        }
        supervisor.onUpgradeRollback = { [weak self] _ in
            self?.refreshMenu()
        }
        self.supervisor = supervisor

        if let installedRuntime, installedRuntime.upgraded, installedRuntime.previousReleaseRoot != nil {
            supervisor.armUpgradeRollback(reportDirectory: installedRuntime.reportDirectory)
        }

        if LoginItemPolicy.usesSystemLoginItem(mode: configuration.mode, bundleURL: bundleURL,
                                               environment: environment) {
            loginItem = SystemLoginItem()
        }
        if !options.headless {
            statusItem = StatusItemController(
                onAction: { [weak self] in self?.handle($0) },
                onMenuWillOpen: { [weak self] in
                    Task { @MainActor [weak self] in await self?.pollSummary() }
                })
        }
        installSignalHandlers()
        pollTimer = Timer.scheduledTimer(withTimeInterval: Self.summaryPollInterval, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.pollSummary() }
        }
        if let seconds = options.exitAfter {
            Timer.scheduledTimer(withTimeInterval: seconds, repeats: false) { _ in
                Task { @MainActor in
                    self.log("--exit-after \(seconds)s reached; quitting")
                    self.quitConfirmed = true
                    NSApp.terminate(nil)
                }
            }
        }
        if let startupInstallError {
            log("service supervision disabled due to bundle install error: \(startupInstallError)")
            supervisor.pause()
        } else if store.isPaused() {
            log("restoring persisted paused state from service-owner.json")
            supervisor.startPaused()
        } else {
            supervisor.start()
        }
        refreshMenu()
        scheduleTick(after: 0)
    }

    /// Quitting checks for active turns (when interactive) and stops the service first (design 1.3 & 1.5).
    /// AppKit's `.terminateLater` runs the run loop in a modal mode in which our main-actor tasks did not
    /// run, so the first terminate request is cancelled, the check/stop runs in the normal run loop, and
    /// terminate is requested again once it is done.
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard let supervisor, !readyToTerminate else { return .terminateNow }

        if !quitConfirmed && !options.headless {
            guard !confirmingQuit else { return .terminateCancel }
            confirmingQuit = true
            Task { @MainActor in
                let proceed = await ActivityGuard.shouldProceed(
                    action: .quit,
                    phase: supervisor.phase,
                    http: self.http,
                    policy: self.confirmationPolicy
                )
                self.confirmingQuit = false
                if proceed {
                    self.quitConfirmed = true
                    NSApp.terminate(nil)
                } else {
                    self.log("quit cancelled while active turns are running")
                }
            }
            return .terminateCancel
        }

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

    private func pollSummary() async {
        guard let supervisor, let http, case .running = supervisor.phase else { return }
        do {
            let response = try await http.get("/api/summary")
            summary = response.status == 200 ? ServiceSummary.decode(response.body) : nil
        } catch {
            summary = nil
        }
        refreshMenu()
    }

    // MARK: Menu

    private func refreshMenu() {
        guard let supervisor else { return }
        let menuEnvironment = MenuEnvironment(
            appName: activeConfiguration.identity.displayName,
            mode: activeConfiguration.mode,
            launchAtLoginSupported: loginItem.isSupported,
            launchAtLoginEnabled: loginItem.isEnabled,
            updatesAvailable: false,  // Sparkle arrives with M5-1
            now: SystemClock().now,
            rolledBackFromUpgrade: supervisor.rolledBackFromUpgrade,
            locationAssessment: locationAssessment)
        let phase: ServicePhase = startupInstallError.map { .failed(.launchFailed($0)) } ?? supervisor.phase
        let content = StatusReducer.reduce(phase: phase, summary: summary, environment: menuEnvironment)
        statusItem?.render(content, appName: activeConfiguration.identity.displayName)
        if content.statusLine != lastStatusLine {
            lastStatusLine = content.statusLine
            log("status: " + content.statusLine + " [" + content.indicator.symbolName + "]")
        }
    }

    private func handle(_ action: MenuAction) {
        guard let supervisor else { return }
        switch action {
        case .openBoard, .settings:
            // Request a one-time bootstrap URL (POST /internal/auth/bootstrap-ticket)
            // so `auth.enforce=true` authenticates seamlessly; fall back to plain local URL.
            let fallback = activeConfiguration.boardURL
            let client = http
            Task { @MainActor in
                let url = await BoardURLResolver.resolveOpenURL(http: client, fallbackURL: fallback)
                NSWorkspace.shared.open(url)
            }
        case .pause:
            Task { @MainActor [weak self] in
                guard let self, let supervisor = self.supervisor else { return }
                let proceed = await ActivityGuard.shouldProceed(
                    action: .pause,
                    phase: supervisor.phase,
                    http: self.http,
                    policy: self.confirmationPolicy
                )
                guard proceed else {
                    self.log("pause cancelled while active turns are running")
                    return
                }
                self.persistPaused(true)
                supervisor.pause()
                self.scheduleTick(after: 0)
                self.refreshMenu()
            }
            return
        case .resume:
            persistPaused(false)
            supervisor.resume()
            scheduleTick(after: 0)
        case .retry:
            startupInstallError = nil
            persistPaused(false)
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

    private func persistPaused(_ paused: Bool) {
        guard let ownerStore else { return }
        do {
            try ownerStore.writePaused(paused, bundleId: activeConfiguration.identity.bundleIdentifier)
        } catch {
            log("failed to persist service-owner paused=\(paused): \(error)")
        }
    }

    // MARK: Plumbing

    private func installSignalHandlers() {
        for signalNumber in [SIGTERM, SIGINT, SIGHUP] {
            signal(signalNumber, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
            source.setEventHandler {
                MainActor.assumeIsolated {
                    self.log("signal \(signalNumber); quitting")
                    self.quitConfirmed = true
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
