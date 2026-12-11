import Foundation

/// Exponential restart delay: base, base*factor, ... capped.
public struct BackoffPolicy: Equatable, Sendable {
    public var base: TimeInterval
    public var factor: Double
    public var cap: TimeInterval

    public init(base: TimeInterval = 1, factor: Double = 2, cap: TimeInterval = 60) {
        self.base = base
        self.factor = factor
        self.cap = cap
    }

    /// Delay before restart number `attempt` (1-based).
    public func delay(forAttempt attempt: Int) -> TimeInterval {
        let exponent = Double(max(0, attempt - 1))
        return min(cap, base * pow(factor, exponent))
    }
}

public struct SupervisorPolicy: Equatable, Sendable {
    /// From launch until `/health` must name this process.
    public var startupTimeout: TimeInterval = 30
    /// Liveness probe period while running.
    public var healthInterval: TimeInterval = 5
    /// Probe period while starting.
    public var startupProbeInterval: TimeInterval = 0.25
    /// Consecutive failed probes of a live process before it is restarted.
    public var unhealthyThreshold = 3
    /// SIGTERM, then SIGKILL after this long.
    public var stopGrace: TimeInterval = 5
    public var backoff = BackoffPolicy()
    /// This many exits within `crashWindow` stop the restarts until the user retries.
    public var maxExitsInWindow = 5
    public var crashWindow: TimeInterval = 300
    /// A process healthy for this long resets the backoff.
    public var stableUptime: TimeInterval = 60
    /// Consecutive startup failures of a freshly upgraded runtime before automatic rollback.
    public var upgradeFailureThreshold = 2

    public init() {}
}

public enum SupervisorFailure: Equatable, Sendable {
    case crashLoop(exits: Int)
    case portOccupied(port: Int, detail: String)
    /// The script installation's LaunchAgent exists: it owns the port and the hooks (design 8).
    case legacyInstallActive
    case launchFailed(String)
}

public enum ServicePhase: Equatable, Sendable {
    /// Not started yet.
    case idle
    /// Asking `/health` who owns the port before launching anything.
    case probing
    case starting(pid: Int32)
    /// `adopted`: started by an earlier run of the app that went away.
    case running(pid: Int32, adopted: Bool)
    case backingOff(until: TimeInterval, attempt: Int)
    case stopping(pid: Int32)
    case paused
    /// Stopped for good (the app is quitting).
    case stopped
    case failed(SupervisorFailure)
}

/// Keeps the board service running for one configuration.
///
/// Driven by `tick()`: each call looks at the process and one `/health`
/// probe and moves the phase on. The app calls it on a timer
/// (`recommendedInterval`); tests call it by hand with a fake clock, a fake
/// launcher and a fake HTTP client, so no real process or port is involved.
@MainActor
public final class ServiceSupervisor {
    /// A watchdog can signal the current OS process even if the main actor is blocked.
    public final class EmergencyStop: @unchecked Sendable {
        private struct ProcessIdentity: Equatable {
            let pid: Int32
            let startSeconds: UInt64
            let startMicroseconds: UInt64

            init?(pid: Int32) {
                guard pid > 0 else { return nil }
                var info = proc_bsdinfo()
                let size = Int32(MemoryLayout<proc_bsdinfo>.size)
                guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size else { return nil }
                self.pid = pid
                startSeconds = info.pbi_start_tvsec
                startMicroseconds = info.pbi_start_tvusec
            }
        }

        private let lock = NSLock()
        private var process: ProcessIdentity?

        public init() {}

        fileprivate func track(pid: Int32?) {
            let identity = pid.flatMap(ProcessIdentity.init(pid:))
            lock.lock()
            process = identity
            lock.unlock()
        }

        public func killManagedProcess() {
            lock.lock()
            defer { lock.unlock() }
            // A process may have already exited while its supervisor was blocked.
            guard let process, ProcessIdentity(pid: process.pid) == process else { return }
            Darwin.kill(process.pid, SIGKILL)
        }
    }

    /// What follows a stop: stay paused, stay stopped (quit), restart after
    /// a failure (counts as an exit, with backoff), or start again at once (resume).
    private enum AfterStop { case pause, quit, restart, relaunch }

    public private(set) var phase: ServicePhase = .idle {
        didSet { if phase != oldValue { onPhaseChange?(phase) } }
    }
    public var onPhaseChange: ((ServicePhase) -> Void)?
    public var onUpgradeRollback: ((RollbackResult) -> Void)?
    public var onRuntimeSwitch: ((RuntimeConfiguration) -> Void)?

    public private(set) var configuration: RuntimeConfiguration
    public private(set) var rolledBackFromUpgrade = false
    public private(set) var pendingUpgradeVerification = false
    public let policy: SupervisorPolicy
    private let emergencyStop: EmergencyStop
    private let launcher: ProcessLauncher
    private let http: BoardHTTPClient
    private let clock: SupervisorClock
    private let legacyInstallPresent: () -> Bool
    private let makeCommand: (RuntimeConfiguration) -> ServiceCommand
    private let upgradeRollbackHandler: ((URL?) -> RollbackResult?)?
    private let log: (String) -> Void

    private var process: ManagedProcess? {
        didSet {
            if let process, process is ChildProcess || process is AttachedProcess {
                emergencyStop.track(pid: process.pid)
            } else {
                emergencyStop.track(pid: nil)
            }
        }
    }
    private var launchedAt: TimeInterval = 0
    private var healthySince: TimeInterval?
    private var failedProbes = 0
    private var attempt = 0
    private var exitTimes: [TimeInterval] = []
    private var afterStop: AfterStop = .quit
    private var stopDeadline: TimeInterval = 0
    private var killSent = false
    private var ticking = false
    private var upgradeReportDirectory: URL?
    private var upgradeFailures = 0

    public init(
        configuration: RuntimeConfiguration,
        launcher: ProcessLauncher,
        http: BoardHTTPClient,
        clock: SupervisorClock,
        policy: SupervisorPolicy = SupervisorPolicy(),
        legacyInstallPresent: @escaping () -> Bool = { false },
        makeCommand: @escaping (RuntimeConfiguration) -> ServiceCommand,
        upgradeRollbackHandler: ((URL?) -> RollbackResult?)? = nil,
        emergencyStop: EmergencyStop = EmergencyStop(),
        log: @escaping (String) -> Void = { _ in }
    ) {
        self.configuration = configuration
        self.launcher = launcher
        self.http = http
        self.clock = clock
        self.policy = policy
        self.legacyInstallPresent = legacyInstallPresent
        self.makeCommand = makeCommand
        self.upgradeRollbackHandler = upgradeRollbackHandler
        self.emergencyStop = emergencyStop
        self.log = log
    }

    public convenience init(
        configuration: RuntimeConfiguration,
        launcher: ProcessLauncher,
        http: BoardHTTPClient,
        clock: SupervisorClock,
        policy: SupervisorPolicy = SupervisorPolicy(),
        legacyInstallPresent: @escaping () -> Bool = { false },
        makeCommand: @escaping () -> ServiceCommand,
        log: @escaping (String) -> Void = { _ in }
    ) {
        self.init(
            configuration: configuration,
            launcher: launcher,
            http: http,
            clock: clock,
            policy: policy,
            legacyInstallPresent: legacyInstallPresent,
            makeCommand: { _ in makeCommand() },
            upgradeRollbackHandler: nil,
            log: log
        )
    }

    // MARK: Commands

    public func start() {
        switch phase {
        case .idle, .stopped: phase = .probing
        default: break
        }
    }

    /// Enter paused state directly on startup (when `service-owner.json` persisted `paused: true`).
    public func startPaused() {
        switch phase {
        case .idle, .stopped: phase = .paused
        default: break
        }
    }

    /// Arm automatic rollback until the newly upgraded runtime reaches `.running` cleanly.
    public func armUpgradeRollback(reportDirectory: URL?) {
        pendingUpgradeVerification = true
        upgradeReportDirectory = reportDirectory
        upgradeFailures = 0
        rolledBackFromUpgrade = false
    }

    /// Stop the service and stay stopped until `resume()`.
    public func pause() {
        switch phase {
        case .starting, .running: beginStop(then: .pause)
        case .stopping: afterStop = .pause
        case .idle, .probing, .backingOff, .failed, .stopped: phase = .paused
        case .paused: break
        }
    }

    public func resume() {
        switch phase {
        case .paused:
            resetFailures()
            phase = .probing
        case .stopping where afterStop == .pause:
            afterStop = .relaunch
            resetFailures()
        default: break
        }
    }

    /// After a failure: forget the exit history and try again.
    public func retry() {
        guard case .failed = phase else { return }
        resetFailures()
        phase = .probing
    }

    /// The app is quitting: stop the service (SIGTERM, then SIGKILL after the grace period).
    public func shutdown() {
        switch phase {
        case .starting, .running: beginStop(then: .quit)
        case .stopping: afterStop = .quit
        default: phase = .stopped
        }
    }

    /// Reap or escalate a stopping process even while an earlier health probe is suspended.
    public func pollShutdown() {
        if case .stopping = phase, afterStop == .quit {
            checkStopping()
        }
    }

    /// True once nothing of ours is running any more (after pause or shutdown).
    public var isQuiescent: Bool {
        switch phase {
        case .stopped, .paused, .failed, .idle: return process == nil
        default: return false
        }
    }

    /// How long the app should wait before the next `tick()`; nil when nothing is pending.
    public var recommendedInterval: TimeInterval? {
        switch phase {
        case .idle, .paused, .stopped, .failed: return nil
        case .probing: return 0.05
        case .starting: return policy.startupProbeInterval
        case .running: return policy.healthInterval
        case .backingOff(let until, _): return max(0.05, until - clock.now)
        case .stopping: return 0.2
        }
    }

    // MARK: Driving

    public func tick() async {
        guard !ticking else { return }
        ticking = true
        defer { ticking = false }
        switch phase {
        case .idle, .paused, .stopped, .failed:
            return
        case .probing:
            await probeBeforeLaunch()
        case .starting(let pid):
            await checkStarting(pid: pid)
        case .running(let pid, let adopted):
            await checkRunning(pid: pid, adopted: adopted)
        case .backingOff(let until, _):
            if clock.now >= until { phase = .probing }
        case .stopping:
            checkStopping()
        }
    }

    private func probeBeforeLaunch() async {
        if legacyInstallPresent() {
            log("script installation LaunchAgent present; not starting a competing service")
            phase = .failed(.legacyInstallActive)
            return
        }
        let verdict = await probe()
        guard phase == .probing else { return }
        switch verdict {
        case .ours(let pid):
            if !adopt(pid: pid) { launch() }
        case .unhealthy(let pid, let detail):
            if !adopt(pid: pid, unhealthyDetail: detail) { launch() }
        case .foreign(let detail):
            log("port \(configuration.port) answered by something else: " + detail)
            phase = .failed(.portOccupied(port: configuration.port, detail: detail))
        case .unreachable:
            launch()
        }
    }

    private func checkStarting(pid: Int32) async {
        guard let current = process else { phase = .probing; return }
        if let status = current.exitStatus { handleExit(status: status); return }
        let verdict = await probe()
        guard phase == .starting(pid: pid), process === current else { return }
        if let status = current.exitStatus { handleExit(status: status); return }
        switch verdict {
        case .ours(let healthPID) where healthPID == pid:
            log("service pid \(pid) is healthy")
            healthySince = clock.now
            failedProbes = 0
            if pendingUpgradeVerification {
                pendingUpgradeVerification = false
                upgradeFailures = 0
                upgradeReportDirectory = nil
                log("upgraded service verified healthy")
            }
            phase = .running(pid: pid, adopted: false)
        case .unreachable, .unhealthy(pid, _):
            if clock.now - launchedAt >= policy.startupTimeout && !killSent {
                log("service pid \(pid) not healthy after \(Int(policy.startupTimeout))s; killing it")
                current.send(signal: SIGKILL)
                killSent = true
            }
        case .ours(let other), .unhealthy(let other, _):
            // Another copy (started outside the app) won the port; ours cannot bind.
            log("service pid \(other) answered instead of launched pid \(pid); stopping duplicate")
            current.send(signal: SIGTERM)
            var unhealthyDetail: String?
            if case .unhealthy(_, let detail) = verdict { unhealthyDetail = detail }
            if !adopt(pid: other, unhealthyDetail: unhealthyDetail) {
                process = nil
                phase = .probing
            }
        case .foreign(let detail):
            log("port \(configuration.port) taken while starting: " + detail)
            current.send(signal: SIGTERM)
            process = nil
            phase = .failed(.portOccupied(port: configuration.port, detail: detail))
        }
    }

    private func checkRunning(pid: Int32, adopted: Bool) async {
        guard let current = process else { phase = .probing; return }
        if let status = current.exitStatus { handleExit(status: status); return }
        let (verdict, health) = await probeWithHealth()
        guard phase == .running(pid: pid, adopted: adopted), process === current else { return }
        if let status = current.exitStatus { handleExit(status: status); return }
        if case .ours(let healthPID) = verdict, healthPID == pid {
            failedProbes = 0
            if healthySince == nil { healthySince = clock.now }
            if let pending = health?.pendingRuntimeSwitch, isValidPendingRuntimeSwitch(pending) {
                applyRuntimeSwitch(pending)
            }
            return
        }
        failedProbes += 1
        let failure: String
        if case .unhealthy(let healthPID, let detail) = verdict {
            failure = "service pid \(healthPID) returned HTTP 503 (\(detail))"
        } else {
            failure = String(describing: verdict)
        }
        log("health probe \(failedProbes)/\(policy.unhealthyThreshold) failed for pid \(pid): \(failure)")
        if failedProbes >= policy.unhealthyThreshold {
            beginStop(then: .restart)
        }
    }

    private func isValidPendingRuntimeSwitch(_ pending: PendingRuntimeSwitch) -> Bool {
        let targetURL = URL(fileURLWithPath: pending.runtimeRoot).standardizedFileURL
        guard !RuntimeConfiguration.samePath(pending.runtimeRoot, configuration.runtimeRoot) else {
            return false
        }
        let releasesDir = configuration.dataDirectory.appendingPathComponent("runtime/releases", isDirectory: true)
        let releasesNorm = RuntimeConfiguration.normalized(releasesDir)
        let targetNorm = RuntimeConfiguration.normalized(targetURL)
        return targetNorm.count > releasesNorm.count && RuntimeConfiguration.contains(releasesNorm, targetNorm)
    }

    private func applyRuntimeSwitch(_ pending: PendingRuntimeSwitch) {
        configuration = configuration.withPendingRuntimeSwitch(pending)
        let reportURL = pending.reportDirectory.flatMap { $0.isEmpty ? nil : URL(fileURLWithPath: $0) }
        armUpgradeRollback(reportDirectory: reportURL)
        onRuntimeSwitch?(configuration)
        log("applying pending OTA runtime switch to \(configuration.runtimeRoot.path)")
        beginStop(then: .relaunch)
    }

    private func checkStopping() {
        guard let current = process, current.exitStatus == nil else {
            finishStop()
            return
        }
        if clock.now >= stopDeadline && !killSent {
            log("pid \(current.pid) ignored SIGTERM for \(Int(policy.stopGrace))s; sending SIGKILL")
            current.send(signal: SIGKILL)
            killSent = true
        }
    }

    // MARK: Transitions

    private func adopt(pid: Int32, unhealthyDetail: String? = nil) -> Bool {
        guard let existing = launcher.attach(pid: pid) else { return false }
        process = existing
        if let unhealthyDetail {
            log("adopting service pid \(pid) after HTTP 503 (\(unhealthyDetail))")
            healthySince = nil
            failedProbes = 1
        } else {
            log("adopting running service pid \(pid)")
            healthySince = clock.now
            failedProbes = 0
        }
        phase = .running(pid: pid, adopted: true)
        return true
    }

    private func launch() {
        let command = makeCommand(configuration)
        do {
            let launched = try launcher.launch(command)
            process = launched
            log("launched service pid \(launched.pid): " + ([command.executable.path] + command.arguments).joined(separator: " "))
            launchedAt = clock.now
            killSent = false
            healthySince = nil
            phase = .starting(pid: launched.pid)
        } catch {
            log("launch failed: \(error)")
            process = nil
            if pendingUpgradeVerification && attemptUpgradeRollback() {
                return
            }
            phase = .failed(.launchFailed(String(describing: error)))
        }
    }

    private func beginStop(then next: AfterStop) {
        afterStop = next
        guard let current = process, current.exitStatus == nil else {
            finishStop()
            return
        }
        stopDeadline = clock.now + policy.stopGrace
        killSent = false
        current.send(signal: SIGTERM)
        log("stopping service pid \(current.pid)")
        phase = .stopping(pid: current.pid)
    }

    private func finishStop() {
        process = nil
        healthySince = nil
        switch afterStop {
        case .pause: phase = .paused
        case .quit: phase = .stopped
        case .restart: recordExitAndBackOff()
        case .relaunch: phase = .probing
        }
    }

    private func handleExit(status: Int32) {
        log("service exited with status \(status)")
        process = nil
        recordExitAndBackOff()
    }

    private func recordExitAndBackOff() {
        let now = clock.now
        let wasNeverHealthy = healthySince == nil
        if let since = healthySince, now - since >= policy.stableUptime { attempt = 0 }
        healthySince = nil
        failedProbes = 0
        if pendingUpgradeVerification && wasNeverHealthy {
            upgradeFailures += 1
            let threshold = max(1, min(policy.upgradeFailureThreshold, policy.maxExitsInWindow))
            if upgradeFailures >= threshold && attemptUpgradeRollback() {
                return
            }
        }
        exitTimes.append(now)
        exitTimes.removeAll { now - $0 > policy.crashWindow }
        if exitTimes.count >= policy.maxExitsInWindow {
            if pendingUpgradeVerification && attemptUpgradeRollback() {
                return
            }
            log("\(exitTimes.count) exits within \(Int(policy.crashWindow))s; giving up until retry")
            phase = .failed(.crashLoop(exits: exitTimes.count))
            return
        }
        attempt += 1
        let delay = policy.backoff.delay(forAttempt: attempt)
        log("restarting in \(delay)s (attempt \(attempt))")
        phase = .backingOff(until: now + delay, attempt: attempt)
    }

    private func attemptUpgradeRollback() -> Bool {
        pendingUpgradeVerification = false
        let reportDir = upgradeReportDirectory
        upgradeReportDirectory = nil
        upgradeFailures = 0
        guard let handler = upgradeRollbackHandler, let restored = handler(reportDir) else {
            log("automatic upgrade rollback unavailable or failed")
            return false
        }
        configuration = configuration.withRolledBackRuntime(restored)
        rolledBackFromUpgrade = true
        resetFailures()
        log("rolled back upgraded runtime to \(restored.runtimeRoot.path)")
        onUpgradeRollback?(restored)
        phase = .probing
        return true
    }

    private func resetFailures() {
        attempt = 0
        exitTimes = []
        failedProbes = 0
    }

    private func probe() async -> HealthVerdict {
        await probeWithHealth().0
    }

    private func probeWithHealth() async -> (HealthVerdict, RuntimeHealth?) {
        do {
            let response = try await http.get("/health?scope=runtime")
            return HealthClassifier.classifyWithHealth(
                status: response.status,
                body: response.body,
                configuration: configuration)
        } catch {
            return (.unreachable, nil)
        }
    }
}
