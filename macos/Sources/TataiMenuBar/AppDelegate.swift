import AppKit
import CoreFoundation
import os
import TataiKit

// A caught disposition resets across exec, so the service still receives SIGTERM.
private func ignoreDefaultSignalAction(_ signalNumber: Int32) {}

/// Presents the alert window on the normal run loop while awaiting the response.
@MainActor
private final class AlertActivityConfirmationPolicy: NSObject, ActivityConfirmationPolicy, NSWindowDelegate {
    private let pending = PendingActivityConfirmation()
    private var alert: NSAlert?

    func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision {
        await pending.wait(present: {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = L10n.activityInterruptTitle(action: action, count: max(1, activity.busyCount))
            alert.informativeText = L10n.activityInterruptDetail
            let wait = alert.addButton(withTitle: L10n.activityWaitButton)
            let interrupt = alert.addButton(withTitle: action == .quit
                ? L10n.activityStillQuitButton : L10n.activityStillPauseButton)
            alert.layout()
            wait.target = self
            wait.action = #selector(chooseWait(_:))
            interrupt.target = self
            interrupt.action = #selector(chooseInterrupt(_:))
            interrupt.keyEquivalent = ""
            let window = alert.window
            window.delegate = self
            window.styleMask.insert(.closable)
            window.level = .floating
            window.hidesOnDeactivate = false
            window.center()
            self.alert = alert
            NSApp.activate(ignoringOtherApps: true)
            window.makeKeyAndOrderFront(nil)
        }, dismiss: { [weak self] in
            self?.alert?.window.orderOut(nil)
            self?.alert = nil
        })
    }

    func cancelPending() {
        pending.cancelPending()
        if NSApp.modalWindow != nil { NSApp.abortModal() }
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        guard sender === alert?.window else { return true }
        pending.cancelPending()
        return false
    }

    @objc private func chooseWait(_ sender: NSButton) {
        guard sender === alert?.buttons.first else { return }
        pending.cancelPending()
    }

    @objc private func chooseInterrupt(_ sender: NSButton) {
        guard sender === alert?.buttons.last else { return }
        pending.resolve(.proceed)
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    /// How often the menu asks `/api/summary` while the service runs (also on menu open).
    static let summaryPollInterval: TimeInterval = 10
    /// How long quitting waits for the service to stop before giving up on it.
    static let quitTimeout: TimeInterval = 8
    private static let shutdownRunLoopModes: [RunLoop.Mode] = [.common, .modalPanel, .eventTracking]

    let configuration: RuntimeConfiguration
    let options: RuntimeConfiguration.Options
    let environment: [String: String]
    let home: URL

    private var activeConfiguration: RuntimeConfiguration
    private var locationAssessment: AppLocationAssessment?
    private var ownerStore: FileServiceOwnerStore?
    private var confirmationPolicy: ActivityConfirmationPolicy = ImmediateProceedConfirmationPolicy()
    private let emergencyStop = ServiceSupervisor.EmergencyStop()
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
    private var quitConfirmationTask: Task<Void, Never>?
    private var pauseConfirmationTask: Task<Void, Never>?
    private var quitConfirmed = false
    private var shuttingDown = false
    private var exitingForSignal = false
    private var shutdownTimer: Timer?
    private var shutdownDeadline: TimeInterval = 0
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
        let configuredWait = environment["TOWER_LOCK_WAIT_SECONDS"].flatMap { TimeInterval($0) }
        let lockWait = configuredWait.flatMap { $0.isFinite ? min(30, max(0, $0)) : nil } ?? 6
        var waitedForLock = false
        let role = SingleInstance.decide(lock, waitTimeout: lockWait, sleep: { interval in
            if !waitedForLock {
                waitedForLock = true
                log("instance lock held; waiting up to \(lockWait)s for it to be released")
            }
            Thread.sleep(forTimeInterval: interval)
        }, now: { Date(timeIntervalSinceReferenceDate: ProcessInfo.processInfo.systemUptime) })
        if role == .secondary {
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
        installSignalHandlers(instanceLock: lock)
        if waitedForLock { log("instance lock acquired after waiting; taking over supervision") }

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
        let appVersion = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.0.0"
        if configuration.mode == .bundled {
            activeConfiguration.shellVersion = appVersion
        }
        if configuration.mode == .bundled && !legacyInstallPresent() {
            let hadExistingRuntime = FileManager.default.fileExists(
                atPath: configuration.dataDirectory.appendingPathComponent("runtime-location.json").path
            )
            do {
                let installed = try installer.syncFromBundle(configuration: configuration, appVersion: appVersion)
                installedRuntime = installed
                activeConfiguration = configuration.withInstalledRuntime(installed)
                activeConfiguration.shellVersion = appVersion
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
            emergencyStop: emergencyStop,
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
            if self?.exitingForSignal == false { self?.refreshMenu() }
        }
        supervisor.onUpgradeRollback = { [weak self] _ in
            self?.refreshMenu()
        }
        supervisor.onRuntimeSwitch = { [weak self] updated in
            self?.activeConfiguration = updated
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
            guard quitConfirmationTask == nil else { return .terminateCancel }
            if let pauseConfirmationTask {
                pauseConfirmationTask.cancel()
                self.pauseConfirmationTask = nil
                confirmationPolicy.cancelPending()
            }
            quitConfirmationTask = Task { @MainActor in
                let proceed = await ActivityGuard.shouldProceed(
                    action: .quit,
                    phase: supervisor.phase,
                    http: self.http,
                    policy: self.confirmationPolicy
                )
                guard !Task.isCancelled else { return }
                self.quitConfirmationTask = nil
                if proceed {
                    self.quitConfirmed = true
                    NSApp.terminate(nil)
                } else {
                    self.log("quit cancelled while active turns are running")
                }
            }
            return .terminateCancel
        }

        beginShutdown()
        return supervisor.isQuiescent ? .terminateNow : .terminateCancel
    }

    private func beginShutdown() {
        guard !shuttingDown else { return }
        shuttingDown = true
        tickGeneration += 1
        pollTimer?.invalidate()
        quitConfirmationTask?.cancel()
        quitConfirmationTask = nil
        pauseConfirmationTask?.cancel()
        pauseConfirmationTask = nil
        confirmationPolicy.cancelPending()
        shutdownDeadline = ProcessInfo.processInfo.systemUptime + Self.quitTimeout
        supervisor?.shutdown()
        guard supervisor?.isQuiescent == false else { return }
        let timer = Timer(timeInterval: 0.1, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.advanceShutdown()
            }
        }
        shutdownTimer = timer
        for mode in Self.shutdownRunLoopModes { RunLoop.main.add(timer, forMode: mode) }
    }

    private func advanceShutdown() {
        supervisor?.pollShutdown()
        if supervisor?.isQuiescent == false {
            guard ProcessInfo.processInfo.systemUptime >= shutdownDeadline else { return }
            emergencyStop.killManagedProcess()
            log("service did not stop within \(Int(Self.quitTimeout))s; forced stop")
        }
        shutdownTimer?.invalidate()
        shutdownTimer = nil
        readyToTerminate = true
        if exitingForSignal {
            log("quit")
            instanceLock?.release()
            exit(0)
        } else {
            NSApp.terminate(nil)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        shutdownTimer?.invalidate()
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
        let phase: ServicePhase = startupInstallError.map { .failed(.launchFailed($0)) } ?? supervisor.phase
        let isServiceRunning: Bool
        if case .running = phase { isServiceRunning = true } else { isServiceRunning = false }
        let menuEnvironment = MenuEnvironment(
            appName: activeConfiguration.identity.displayName,
            mode: activeConfiguration.mode,
            launchAtLoginSupported: loginItem.isSupported,
            launchAtLoginEnabled: loginItem.isEnabled,
            updatesAvailable: activeConfiguration.mode == .bundled && isServiceRunning,
            now: SystemClock().now,
            rolledBackFromUpgrade: supervisor.rolledBackFromUpgrade,
            locationAssessment: locationAssessment)
        let content = StatusReducer.reduce(phase: phase, summary: summary, environment: menuEnvironment)
        statusItem?.render(content, appName: activeConfiguration.identity.displayName)
        if content.statusLine != lastStatusLine {
            lastStatusLine = content.statusLine
            log("status: " + content.statusLine + " [" + content.indicator.symbolName + "]")
        }
    }

    private func handle(_ action: MenuAction) {
        guard !shuttingDown, let supervisor else { return }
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
            guard pauseConfirmationTask == nil, quitConfirmationTask == nil else { return }
            pauseConfirmationTask = Task { @MainActor [weak self] in
                guard let self, let supervisor = self.supervisor else { return }
                let proceed = await ActivityGuard.shouldProceed(
                    action: .pause,
                    phase: supervisor.phase,
                    http: self.http,
                    policy: self.confirmationPolicy
                )
                guard !Task.isCancelled else { return }
                self.pauseConfirmationTask = nil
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
            if summary?.update?.shellUpgradeRequired == true,
               let rawURL = summary?.update?.dmgURL,
               let dmgURL = URL(string: rawURL),
               dmgURL.scheme == "https" {
                NSWorkspace.shared.open(dmgURL)
                return
            }
            let client = http
            Task { @MainActor [weak self] in
                guard let self, let client else { return }
                self.log("manual runtime update check triggered from menu")
                do {
                    _ = try await client.post("/internal/update/check", body: Data("{}".utf8))
                } catch {
                    self.log("manual runtime update check failed: \(error)")
                }
                await self.pollSummary()
                self.scheduleTick(after: 0.2)
            }
            return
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

    private func installSignalHandlers(instanceLock: FileInstanceLock) {
        let queue = DispatchQueue(label: "net.jofun.tower.signals", qos: .userInitiated)
        let signalReceived = OSAllocatedUnfairLock(initialState: false)
        let emergencyStop = self.emergencyStop
        let watchdogLog = logFile?.fileDescriptor
        let watchdogTimeout = Self.quitTimeout + 2
        let modes = Self.shutdownRunLoopModes
        for signalNumber in [SIGTERM, SIGINT, SIGHUP] {
            let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: queue)
            source.setEventHandler { @Sendable [weak self] in
                let first = signalReceived.withLock { received in
                    guard !received else { return false }
                    received = true
                    return true
                }
                guard first else { return }
                DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + watchdogTimeout) {
                    emergencyStop.killManagedProcess()
                    instanceLock.release()
                    // A full redirected stderr must not prevent the watchdog from exiting.
                    var stderrPoll = pollfd(fd: STDERR_FILENO, events: Int16(POLLOUT), revents: 0)
                    let message = "Tower shutdown watchdog expired; forced exit\n"
                    message.withCString { line in
                        let length = strlen(line)
                        if let watchdogLog { _ = write(watchdogLog, line, length) }
                        if poll(&stderrPoll, 1, 0) > 0, stderrPoll.revents & Int16(POLLOUT) != 0 {
                            _ = write(STDERR_FILENO, line, length)
                        }
                    }
                    _exit(0)
                }
                RunLoop.main.perform(inModes: modes) { [weak self] in
                    MainActor.assumeIsolated {
                        self?.quitForSignal(signalNumber)
                    }
                }
                CFRunLoopWakeUp(CFRunLoopGetMain())
            }
            signal(signalNumber, ignoreDefaultSignalAction)
            source.resume()
            signalSources.append(source)
        }
    }

    private func quitForSignal(_ signalNumber: Int32) {
        exitingForSignal = true
        quitConfirmed = true
        beginShutdown()
        if NSApp.modalWindow != nil { NSApp.abortModal() }
        log("signal \(signalNumber); quitting")
        advanceShutdown()
    }

    private func log(_ message: String) {
        let formatter = ISO8601DateFormatter()
        let line = formatter.string(from: Date()) + " " + message + "\n"
        FileHandle.standardError.write(Data(line.utf8))
        logFile?.write(Data(line.utf8))
    }
}
