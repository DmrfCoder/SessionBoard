import XCTest
@testable import TataiKit

@MainActor
final class SupervisorTests: XCTestCase {
    struct Harness {
        let supervisor: ServiceSupervisor
        let launcher: FakeLauncher
        let http: FakeHTTP
        let clock: FakeClock
    }

    func makeHarness(policy: SupervisorPolicy = SupervisorPolicy(), legacy: Bool = false) -> Harness {
        let launcher = FakeLauncher()
        let http = FakeHTTP()
        let clock = FakeClock()
        let configuration = Fixtures.configuration()
        let supervisor = ServiceSupervisor(
            configuration: configuration, launcher: launcher, http: http, clock: clock, policy: policy,
            legacyInstallPresent: { legacy },
            makeCommand: {
                ServiceCommand.make(configuration: configuration, inheritedEnvironment: ["PATH": "/usr/bin"],
                                    home: Fixtures.home)
            })
        return Harness(supervisor: supervisor, launcher: launcher, http: http, clock: clock)
    }

    /// Make `/health` answer for the most recently launched process.
    func answerForLastLaunch(_ h: Harness) {
        h.http.responder = { [unowned launcher = h.launcher] _ in
            guard let process = launcher.processes.last, process.exitStatus == nil else { return nil }
            return Fixtures.health(pid: process.pid)
        }
    }

    func startToRunning(_ h: Harness) async {
        answerForLastLaunch(h)
        h.supervisor.start()
        await h.supervisor.tick()  // probe: nothing listens -> launch
        await h.supervisor.tick()  // health names the launched pid -> running
    }

    // MARK: Start, adopt, refuse

    func testStartLaunchesWhenNothingListensAndBecomesRunning() async {
        let h = makeHarness()
        h.supervisor.start()
        XCTAssertEqual(h.supervisor.phase, .probing)
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 1)
        let pid = h.launcher.last.pid
        XCTAssertEqual(h.supervisor.phase, .starting(pid: pid))
        XCTAssertEqual(h.http.requests, ["/health?scope=runtime"])

        // Still starting while nothing answers.
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .starting(pid: pid))

        answerForLastLaunch(h)
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: pid, adopted: false))
    }

    func testLaunchUsesTheBuiltCommand() async {
        let h = makeHarness()
        await startToRunning(h)
        let command = h.launcher.launched[0]
        XCTAssertEqual(command.executable.path, "/usr/bin/python3")
        XCTAssertEqual(command.arguments, [Fixtures.repository.appendingPathComponent("scripts/server.py").path])
        XCTAssertEqual(command.environment[AppIdentity.current.portEnvironmentVariable], "50650")
        XCTAssertEqual(command.environment[AppIdentity.current.dataDirectoryEnvironmentVariable], Fixtures.dataDirectory.path)
    }

    func testAdoptsOurServiceAlreadyRunning() async {
        let h = makeHarness()
        let survivor = FakeProcess(pid: 777)
        h.launcher.running[777] = survivor
        h.http.responder = { _ in Fixtures.health(pid: 777) }
        h.supervisor.start()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: 777, adopted: true))
        XCTAssertTrue(h.launcher.launched.isEmpty)

        // Quitting stops the adopted process too.
        h.supervisor.shutdown()
        XCTAssertEqual(survivor.signals, [SIGTERM])
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .stopped)
        XCTAssertTrue(h.supervisor.isQuiescent)
    }

    func testAdoptsOur503AndStartsCountingHealthyUptimeAtTheFirst200() async {
        for (timeSinceRecovery, expectedAttempt) in [(59.0, 2), (60.0, 1)] {
            let h = makeHarness()
            await startToRunning(h)
            h.launcher.last.exitStatus = 1
            await h.supervisor.tick()
            h.clock.advance(1)
            await h.supervisor.tick()
            XCTAssertEqual(h.supervisor.phase, .probing)

            let survivor = FakeProcess(pid: 777)
            h.launcher.running[survivor.pid] = survivor
            h.http.responder = { _ in Fixtures.unhealthy(pid: 777) }
            await h.supervisor.tick()
            XCTAssertEqual(h.supervisor.phase, .running(pid: 777, adopted: true))
            XCTAssertEqual(h.launcher.attached, [777])
            XCTAssertEqual(h.launcher.launched.count, 1)

            h.clock.advance(10)
            h.http.responder = { _ in Fixtures.health(pid: 777) }
            await h.supervisor.tick()
            h.http.responder = { _ in Fixtures.unhealthy(pid: 777) }
            await h.supervisor.tick()
            await h.supervisor.tick()
            XCTAssertEqual(h.supervisor.phase, .running(pid: 777, adopted: true))
            XCTAssertTrue(survivor.signals.isEmpty)

            h.http.responder = { _ in Fixtures.health(pid: 777) }
            await h.supervisor.tick()
            h.clock.advance(timeSinceRecovery)
            survivor.exitStatus = 1
            await h.supervisor.tick()
            let delay = h.supervisor.policy.backoff.delay(forAttempt: expectedAttempt)
            XCTAssertEqual(h.supervisor.phase, .backingOff(until: h.clock.now + delay, attempt: expectedAttempt))
        }
    }

    func testCountsTheInitial503WhenAdoptingDuringProbing() async {
        let h = makeHarness()
        let survivor = FakeProcess(pid: 777)
        h.launcher.running[survivor.pid] = survivor
        h.http.responder = { _ in Fixtures.unhealthy(pid: 777) }
        h.supervisor.start()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: 777, adopted: true))
        XCTAssertTrue(h.launcher.launched.isEmpty)

        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: 777, adopted: true))
        XCTAssertTrue(survivor.signals.isEmpty)

        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .stopping(pid: 777))
        XCTAssertEqual(survivor.signals, [SIGTERM])
    }

    func testLaunchesAfterFailingToAttachToOur503DuringProbing() async {
        let h = makeHarness()
        h.http.responder = { _ in Fixtures.unhealthy(pid: 777) }
        h.supervisor.start()
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.attached, [777])
        XCTAssertEqual(h.launcher.launched.count, 1)
        XCTAssertEqual(h.supervisor.phase, .starting(pid: h.launcher.last.pid))
    }

    func testForeignListenerIsNeverReplaced() async {
        for response in [
            Fixtures.health(pid: 9, service: "someone-else"),
            Fixtures.health(pid: 9, root: "/elsewhere"),
            Fixtures.health(pid: 9, data: "/other/data"),
            HTTPResponse(status: 200, body: Data("<html>".utf8)),
            HTTPResponse(status: 404, body: Data()),
        ] {
            let h = makeHarness()
            h.http.responder = { _ in response }
            h.supervisor.start()
            await h.supervisor.tick()
            guard case .failed(.portOccupied(let port, _)) = h.supervisor.phase else {
                return XCTFail("expected portOccupied, got \(h.supervisor.phase)")
            }
            XCTAssertEqual(port, 50650)
            XCTAssertTrue(h.launcher.launched.isEmpty)
            XCTAssertTrue(h.launcher.attached.isEmpty)
        }
    }

    func testLegacyInstallationBlocksStartWithoutProbing() async {
        let h = makeHarness(legacy: true)
        h.supervisor.start()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .failed(.legacyInstallActive))
        XCTAssertTrue(h.http.requests.isEmpty)
        XCTAssertTrue(h.launcher.launched.isEmpty)
    }

    func testLaunchFailureIsReported() async {
        let h = makeHarness()
        h.launcher.refuse = true
        h.supervisor.start()
        await h.supervisor.tick()
        guard case .failed(.launchFailed) = h.supervisor.phase else {
            return XCTFail("expected launchFailed, got \(h.supervisor.phase)")
        }
    }

    func testAnotherCopyWinningThePortIsAdopted() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let ours = h.launcher.last
        let other = FakeProcess(pid: 555)
        h.launcher.running[555] = other
        h.http.responder = { _ in Fixtures.health(pid: 555) }
        await h.supervisor.tick()
        XCTAssertEqual(ours.signals, [SIGTERM])
        XCTAssertEqual(h.supervisor.phase, .running(pid: 555, adopted: true))
    }

    func testStopsTheDuplicateAndAdoptsTheOtherPIDFromOur503() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let duplicate = h.launcher.last
        let survivor = FakeProcess(pid: 555)
        h.launcher.running[survivor.pid] = survivor
        h.http.responder = { _ in Fixtures.unhealthy(pid: 555) }
        await h.supervisor.tick()
        XCTAssertEqual(duplicate.signals, [SIGTERM])
        XCTAssertEqual(h.launcher.attached, [555])
        XCTAssertEqual(h.supervisor.phase, .running(pid: 555, adopted: true))

        await h.supervisor.tick()
        XCTAssertTrue(survivor.signals.isEmpty)
        await h.supervisor.tick()
        XCTAssertEqual(survivor.signals, [SIGTERM])
        XCTAssertEqual(h.supervisor.phase, .stopping(pid: 555))
    }

    func testReturnsToProbingWhenTheOtherPIDFromOur503IsGone() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let duplicate = h.launcher.last
        h.http.responder = { _ in Fixtures.unhealthy(pid: 555) }
        await h.supervisor.tick()
        XCTAssertEqual(duplicate.signals, [SIGTERM])
        XCTAssertEqual(h.launcher.attached, [555])
        XCTAssertEqual(h.supervisor.phase, .probing)
    }

    func testStartingServiceWaitsThroughItsOwn503AndRecovers() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let process = h.launcher.last
        let pid = process.pid
        h.http.responder = { _ in Fixtures.unhealthy(pid: pid) }
        h.clock.advance(29)
        await h.supervisor.tick()
        XCTAssertTrue(process.signals.isEmpty)
        XCTAssertTrue(h.launcher.attached.isEmpty)
        XCTAssertEqual(h.supervisor.phase, .starting(pid: pid))

        answerForLastLaunch(h)
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: pid, adopted: false))
    }

    func testStartingServiceThatKeepsReturning503IsKilledAtTheStartupDeadline() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let process = h.launcher.last
        let pid = process.pid
        h.http.responder = { _ in Fixtures.unhealthy(pid: pid) }
        h.clock.advance(29)
        await h.supervisor.tick()
        XCTAssertTrue(process.signals.isEmpty)
        XCTAssertEqual(h.supervisor.phase, .starting(pid: pid))

        h.clock.advance(1)
        await h.supervisor.tick()
        XCTAssertEqual(process.signals, [SIGKILL])
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .backingOff(until: h.clock.now + 1, attempt: 1))
    }

    // MARK: Crashes and backoff

    func testCrashRestartsWithExponentialBackoff() async {
        let h = makeHarness()
        await startToRunning(h)
        var delays: [TimeInterval] = []
        for _ in 1...3 {
            h.launcher.last.exitStatus = 1
            await h.supervisor.tick()
            guard case .backingOff(let until, _) = h.supervisor.phase else {
                return XCTFail("expected backoff, got \(h.supervisor.phase)")
            }
            delays.append(until - h.clock.now)
            // Not before the delay has passed.
            await h.supervisor.tick()
            XCTAssertEqual(h.launcher.launched.count, delays.count)
            h.clock.advance(until - h.clock.now)
            await h.supervisor.tick()  // -> probing
            await h.supervisor.tick()  // -> launch
            await h.supervisor.tick()  // -> running
            guard case .running = h.supervisor.phase else { return XCTFail("expected running, got \(h.supervisor.phase)") }
        }
        XCTAssertEqual(delays, [1, 2, 4])
        XCTAssertEqual(h.launcher.launched.count, 4)
    }

    func testCrashLoopStopsRestartingUntilRetry() async {
        var policy = SupervisorPolicy()
        policy.maxExitsInWindow = 3
        let h = makeHarness(policy: policy)
        answerForLastLaunch(h)
        h.supervisor.start()
        await h.supervisor.tick()
        for round in 1...3 {
            h.launcher.last.exitStatus = 1
            await h.supervisor.tick()
            if round < 3 {
                guard case .backingOff(let until, _) = h.supervisor.phase else { return XCTFail("round \(round)") }
                h.clock.advance(until - h.clock.now)
                await h.supervisor.tick()
                await h.supervisor.tick()
            }
        }
        XCTAssertEqual(h.supervisor.phase, .failed(.crashLoop(exits: 3)))
        XCTAssertNil(h.supervisor.recommendedInterval)
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 3)

        h.supervisor.retry()
        XCTAssertEqual(h.supervisor.phase, .probing)
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 4)
    }

    func testExitsOutsideTheWindowDoNotCountTowardsTheLoop() async {
        var policy = SupervisorPolicy()
        policy.maxExitsInWindow = 2
        policy.crashWindow = 100
        let h = makeHarness(policy: policy)
        await startToRunning(h)
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        guard case .backingOff = h.supervisor.phase else { return XCTFail() }
        h.clock.advance(200)
        await h.supervisor.tick()
        await h.supervisor.tick()
        await h.supervisor.tick()
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        guard case .backingOff = h.supervisor.phase else { return XCTFail("got \(h.supervisor.phase)") }
    }

    func testStableUptimeResetsTheBackoff() async {
        let h = makeHarness()
        await startToRunning(h)
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        guard case .backingOff(let first, let attempt) = h.supervisor.phase else { return XCTFail() }
        XCTAssertEqual(attempt, 1)
        h.clock.advance(first - h.clock.now)
        await h.supervisor.tick()
        await h.supervisor.tick()
        await h.supervisor.tick()
        h.clock.advance(61)  // healthy longer than stableUptime
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        guard case .backingOff(let until, let next) = h.supervisor.phase else { return XCTFail() }
        XCTAssertEqual(next, 1)
        XCTAssertEqual(until - h.clock.now, 1)
    }

    func testStartupTimeoutKillsAndRestarts() async {
        let h = makeHarness()
        h.supervisor.start()
        await h.supervisor.tick()
        let process = h.launcher.last
        h.clock.advance(29)
        await h.supervisor.tick()
        XCTAssertTrue(process.signals.isEmpty)
        h.clock.advance(1)
        await h.supervisor.tick()
        XCTAssertEqual(process.signals, [SIGKILL])
        await h.supervisor.tick()
        guard case .backingOff = h.supervisor.phase else { return XCTFail("got \(h.supervisor.phase)") }
    }

    func testUnresponsiveServiceIsRestartedAfterThreeFailedProbes() async {
        let h = makeHarness()
        await startToRunning(h)
        let process = h.launcher.last
        h.http.responder = { _ in nil }
        await h.supervisor.tick()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: process.pid, adopted: false))
        await h.supervisor.tick()
        XCTAssertEqual(process.signals, [SIGTERM])
        XCTAssertEqual(h.supervisor.phase, .stopping(pid: process.pid))
        await h.supervisor.tick()
        guard case .backingOff = h.supervisor.phase else { return XCTFail("got \(h.supervisor.phase)") }
    }

    func testRunningServiceGracefullyRestartsAfterThreeOwn503s() async {
        let h = makeHarness()
        await startToRunning(h)
        let process = h.launcher.last
        let pid = process.pid
        h.http.responder = { _ in Fixtures.unhealthy(pid: pid) }
        await h.supervisor.tick()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: pid, adopted: false))
        XCTAssertTrue(process.signals.isEmpty)

        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .stopping(pid: pid))
        XCTAssertEqual(process.signals, [SIGTERM])
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .backingOff(until: h.clock.now + 1, attempt: 1))

        answerForLastLaunch(h)
        h.clock.advance(1)
        await h.supervisor.tick()  // -> probing
        await h.supervisor.tick()  // -> launch
        await h.supervisor.tick()  // -> running
        XCTAssertEqual(h.launcher.launched.count, 2)
        XCTAssertEqual(h.supervisor.phase, .running(pid: h.launcher.last.pid, adopted: false))
        XCTAssertEqual(process.signals, [SIGTERM])
    }

    func testOneGoodProbeClearsEarlierFailures() async {
        let h = makeHarness()
        await startToRunning(h)
        let pid = h.launcher.last.pid
        for _ in 0..<5 {
            h.http.responder = { _ in nil }
            await h.supervisor.tick()
            await h.supervisor.tick()
            answerForLastLaunch(h)
            await h.supervisor.tick()
        }
        XCTAssertEqual(h.supervisor.phase, .running(pid: pid, adopted: false))
    }

    // MARK: Stop, pause, resume

    func testPauseStopsGracefullyAndStaysPaused() async {
        let h = makeHarness()
        await startToRunning(h)
        let process = h.launcher.last
        process.exitsOn = []  // ignores SIGTERM at first
        h.supervisor.pause()
        XCTAssertEqual(process.signals, [SIGTERM])
        XCTAssertEqual(h.supervisor.phase, .stopping(pid: process.pid))
        h.clock.advance(4)
        await h.supervisor.tick()
        XCTAssertEqual(process.signals, [SIGTERM])
        h.clock.advance(1)
        await h.supervisor.tick()
        XCTAssertEqual(process.signals, [SIGTERM, SIGKILL])
        process.exitStatus = 137
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .paused)
        XCTAssertTrue(h.supervisor.isQuiescent)
        h.clock.advance(1000)
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 1)
    }

    func testResumeStartsAgain() async {
        let h = makeHarness()
        await startToRunning(h)
        h.supervisor.pause()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .paused)
        h.supervisor.resume()
        XCTAssertEqual(h.supervisor.phase, .probing)
        await h.supervisor.tick()
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 2)
        XCTAssertEqual(h.supervisor.phase, .running(pid: h.launcher.last.pid, adopted: false))
    }

    func testResumeWhileStoppingRelaunchesWithoutBackoff() async {
        let h = makeHarness()
        await startToRunning(h)
        h.launcher.last.exitsOn = []
        h.supervisor.pause()
        h.supervisor.resume()
        h.launcher.last.exitStatus = 143
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .probing)
    }

    func testPauseWhileBackingOffCancelsTheRestart() async {
        let h = makeHarness()
        await startToRunning(h)
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        h.supervisor.pause()
        XCTAssertEqual(h.supervisor.phase, .paused)
        h.clock.advance(100)
        await h.supervisor.tick()
        XCTAssertEqual(h.launcher.launched.count, 1)
    }

    func testPauseDuringAnInFlightProbeLaunchesNothing() async {
        let h = makeHarness()
        h.http.duringRequest = { [unowned supervisor = h.supervisor] in supervisor.pause() }
        h.supervisor.start()
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .paused)
        XCTAssertTrue(h.launcher.launched.isEmpty)
    }

    func testShutdownStopsTheService() async {
        let h = makeHarness()
        await startToRunning(h)
        h.supervisor.shutdown()
        XCTAssertFalse(h.supervisor.isQuiescent)
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .stopped)
        XCTAssertTrue(h.supervisor.isQuiescent)
        XCTAssertEqual(h.launcher.last.signals, [SIGTERM])
    }

    func testShutdownBeforeStartIsImmediate() {
        let h = makeHarness()
        h.supervisor.shutdown()
        XCTAssertEqual(h.supervisor.phase, .stopped)
        XCTAssertTrue(h.supervisor.isQuiescent)
    }

    func testRecommendedIntervals() async {
        let h = makeHarness()
        XCTAssertNil(h.supervisor.recommendedInterval)
        h.supervisor.start()
        XCTAssertEqual(h.supervisor.recommendedInterval, 0.05)
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.recommendedInterval, 0.25)
        answerForLastLaunch(h)
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.recommendedInterval, 5)
        h.launcher.last.exitStatus = 1
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.recommendedInterval, 1)
    }

    func testPhaseChangesAreReported() async {
        let h = makeHarness()
        var seen: [ServicePhase] = []
        h.supervisor.onPhaseChange = { seen.append($0) }
        await startToRunning(h)
        XCTAssertEqual(seen.count, 3)
        XCTAssertEqual(seen.first, .probing)
    }

    // MARK: Backoff policy

    func testBackoffIsCapped() {
        let policy = BackoffPolicy(base: 1, factor: 2, cap: 60)
        XCTAssertEqual((1...8).map { policy.delay(forAttempt: $0) }, [1, 2, 4, 8, 16, 32, 60, 60])
        XCTAssertEqual(policy.delay(forAttempt: 0), 1)
    }

    // MARK: Pending OTA runtime switch & automatic rollback

    func testPendingRuntimeSwitchRelaunchesIntoNewReleaseAndRollsBackOnCrash() async {
        let launcher = FakeLauncher()
        let http = FakeHTTP()
        let clock = FakeClock()
        var policy = SupervisorPolicy()
        policy.upgradeFailureThreshold = 2

        let initialConfig = Fixtures.configuration()
        let newRoot = initialConfig.dataDirectory
            .appendingPathComponent("runtime/releases/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", isDirectory: true)
        let newPython = initialConfig.dataDirectory.appendingPathComponent("runtime/python/bin/python3")
        let reportDir = initialConfig.dataDirectory.appendingPathComponent("install-reports/2026-ota")

        var rollbackCalledWith: URL?
        var switchedTo: RuntimeConfiguration?
        let supervisor = ServiceSupervisor(
            configuration: initialConfig,
            launcher: launcher,
            http: http,
            clock: clock,
            policy: policy,
            makeCommand: { config in
                ServiceCommand.make(configuration: config, inheritedEnvironment: ["PATH": "/usr/bin"], home: Fixtures.home)
            },
            upgradeRollbackHandler: { dir in
                rollbackCalledWith = dir
                return RollbackResult(
                    pythonExecutable: initialConfig.pythonExecutable,
                    runtimeRoot: initialConfig.runtimeRoot,
                    version: "1.0.0",
                    contentHash: String(repeating: "0", count: 64),
                    pythonHash: String(repeating: "1", count: 64),
                    reportDirectory: dir)
            })
        supervisor.onRuntimeSwitch = { switchedTo = $0 }

        // Start initial process and reach `.running`
        http.responder = { [unowned launcher] _ in
            guard let p = launcher.processes.last, p.exitStatus == nil else { return nil }
            return Fixtures.health(pid: p.pid)
        }
        supervisor.start()
        await supervisor.tick()
        await supervisor.tick()
        let oldPID = launcher.last.pid
        XCTAssertEqual(supervisor.phase, .running(pid: oldPID, adopted: false))

        // Next health probe advertises a validated pending OTA switch under `<dataDir>/runtime/releases/`
        http.responder = { _ in
            let payload: [String: Any] = [
                "service": AppIdentity.current.serviceName,
                "pid": Int(oldPID),
                "runtime": [
                    "version": "1.0.0",
                    "root": initialConfig.runtimeRoot.path,
                    "pid": Int(oldPID),
                    "data_dir": initialConfig.dataDirectory.path,
                ],
                "pending_runtime_switch": [
                    "runtime_root": newRoot.path,
                    "python": newPython.path,
                    "version": "1.1.0",
                    "content_hash": String(repeating: "a", count: 64),
                    "report_dir": reportDir.path,
                ],
            ]
            let body = try! JSONSerialization.data(withJSONObject: payload)
            return HTTPResponse(status: 200, body: body)
        }
        await supervisor.tick()
        XCTAssertEqual(switchedTo?.runtimeRoot.path, newRoot.path)
        XCTAssertEqual(supervisor.configuration.runtimeRoot.path, newRoot.path)
        XCTAssertTrue(supervisor.pendingUpgradeVerification)
        XCTAssertEqual(supervisor.phase, .stopping(pid: oldPID))

        // Old process exits -> relaunches on the new OTA runtimeRoot
        http.responder = { _ in nil }
        await supervisor.tick()  // finishStop -> probing
        await supervisor.tick()  // probe unreachable -> launch new release
        XCTAssertEqual(launcher.launched.last?.workingDirectory.path, newRoot.path)
        XCTAssertEqual(launcher.launched.last?.executable.path, newPython.path)

        // New OTA release crashes twice before becoming healthy -> automatic rollback restores initialConfig
        launcher.last.exitStatus = 1
        await supervisor.tick()  // failure 1 -> backingOff
        guard case .backingOff(let until, _) = supervisor.phase else {
            return XCTFail("expected backoff after first crash, got \(supervisor.phase)")
        }
        clock.advance(until - clock.now)
        await supervisor.tick()  // -> probing
        await supervisor.tick()  // -> launch attempt 2
        launcher.last.exitStatus = 1
        await supervisor.tick()  // failure 2 -> triggers rollback!

        XCTAssertEqual(rollbackCalledWith?.path, reportDir.path)
        XCTAssertTrue(supervisor.rolledBackFromUpgrade)
        XCTAssertEqual(supervisor.configuration.runtimeRoot.path, initialConfig.runtimeRoot.path)
        XCTAssertEqual(supervisor.phase, .probing)
    }

    func testRejectsPendingRuntimeSwitchOutsideReleasesDirectory() async {
        let h = makeHarness()
        await startToRunning(h)
        let pid = h.launcher.last.pid
        let initialRoot = h.supervisor.configuration.runtimeRoot.path
        h.http.responder = { _ in
            let payload: [String: Any] = [
                "service": AppIdentity.current.serviceName,
                "pid": Int(pid),
                "runtime": [
                    "version": "1.0.0",
                    "root": initialRoot,
                    "pid": Int(pid),
                    "data_dir": h.supervisor.configuration.dataDirectory.path,
                ],
                "pending_runtime_switch": [
                    "runtime_root": "/tmp/evil-outside-releases",
                    "python": "/usr/bin/python3",
                ],
            ]
            return HTTPResponse(status: 200, body: try! JSONSerialization.data(withJSONObject: payload))
        }
        await h.supervisor.tick()
        XCTAssertEqual(h.supervisor.phase, .running(pid: pid, adopted: false))
        XCTAssertEqual(h.supervisor.configuration.runtimeRoot.path, initialRoot)
    }
}
