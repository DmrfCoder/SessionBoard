import XCTest
@testable import TataiKit

@MainActor
final class AppIntegrationTests: XCTestCase {
    func temporaryDirectory(_ prefix: String = "tatai-app-int") throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("\(prefix)-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }
        return directory
    }

    // MARK: Menu bar process shutdown and handoff

    func testMenuBarSIGTERMStopsBackendAndReleasesLock() async throws {
        let directory = try makeMenuBarFixture()
        let port = try unusedLoopbackPort()
        let (app, log) = try startMenuBar(in: directory, port: port, name: "first")
        let backend = try await waitForHealthyBackend(in: directory, log: log)
        let lock = FileInstanceLock(url: directory.appendingPathComponent("data/menubar.lock"))
        XCTAssertFalse(lock.tryAcquire())

        let start = ContinuousClock.now
        XCTAssertEqual(kill(app.processIdentifier, SIGTERM), 0)
        let exited = await waitUntil { !app.isRunning }
        XCTAssertTrue(exited, readLog(log))
        if exited { XCTAssertEqual(app.terminationStatus, 0, readLog(log)) }
        XCTAssertLessThan(start.duration(to: .now), .seconds(4))
        XCTAssertEqual(kill(backend, 0), -1, "supervised backend must be gone")
        XCTAssertTrue(lock.tryAcquire())
        XCTAssertTrue(readLog(log).contains("signal \(SIGTERM); quitting"))
    }

    func testMenuBarWaitsForOldInstanceThenTakesOver() async throws {
        let directory = try makeMenuBarFixture()
        let port = try unusedLoopbackPort()
        let (oldApp, oldLog) = try startMenuBar(in: directory, port: port, name: "old", stopDelay: 0.5)
        let oldBackend = try await waitForHealthyBackend(in: directory, log: oldLog)
        let (newApp, newLog) = try startMenuBar(in: directory, port: port, name: "new", lockWait: 6)
        let waiting = await waitUntil { self.readLog(newLog).contains("instance lock held; waiting") }
        XCTAssertTrue(waiting, readLog(newLog))
        XCTAssertTrue(newApp.isRunning)

        XCTAssertEqual(kill(oldApp.processIdentifier, SIGTERM), 0)
        let newBackend = try await waitForHealthyBackend(in: directory, log: newLog)
        let oldExited = await waitUntil { !oldApp.isRunning }
        XCTAssertTrue(oldExited, readLog(oldLog))
        if oldExited { XCTAssertEqual(oldApp.terminationStatus, 0) }
        XCTAssertNotEqual(newBackend, oldBackend)
        XCTAssertEqual(kill(oldBackend, 0), -1)
        XCTAssertTrue(readLog(newLog).contains("instance lock acquired after waiting"))
        let lockURL = directory.appendingPathComponent("data/menubar.lock")
        XCTAssertEqual(try String(contentsOf: lockURL, encoding: .utf8), "\(newApp.processIdentifier)\n")
        XCTAssertFalse(FileInstanceLock(url: lockURL).tryAcquire())

        XCTAssertEqual(kill(newApp.processIdentifier, SIGTERM), 0)
        let newExited = await waitUntil { !newApp.isRunning }
        XCTAssertTrue(newExited, readLog(newLog))
        if newExited { XCTAssertEqual(newApp.terminationStatus, 0) }
        XCTAssertEqual(kill(newBackend, 0), -1)
        XCTAssertTrue(FileInstanceLock(url: lockURL).tryAcquire())
    }

    private func makeMenuBarFixture() throws -> URL {
        let directory = try temporaryDirectory("tatai-menubar")
        let scripts = directory.appendingPathComponent("scripts", isDirectory: true)
        try FileManager.default.createDirectory(at: scripts, withIntermediateDirectories: true)
        let server = """
        import http.server
        import json
        import os
        import signal
        import sys
        import time

        def stop(*_):
            time.sleep(float(os.environ["TEST_STOP_DELAY"]))
            sys.exit(0)

        if float(os.environ["TEST_STOP_DELAY"]) > 0:
            signal.signal(signal.SIGTERM, stop)
        signal.alarm(30)

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                response = json.dumps({
                    "service": "\(AppIdentity.current.serviceName)",
                    "pid": os.getpid(),
                    "runtime": {
                        "root": os.getcwd(),
                        "data_dir": os.environ["\(AppIdentity.current.dataDirectoryEnvironmentVariable)"],
                    },
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        port = int(os.environ["\(AppIdentity.current.portEnvironmentVariable)"])
        with http.server.HTTPServer(("127.0.0.1", port), Handler) as server:
            server.serve_forever()
        """
        try server.write(to: scripts.appendingPathComponent("server.py"), atomically: true, encoding: .utf8)
        return directory
    }

    private func unusedLoopbackPort() throws -> Int {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw POSIXError(.EIO) }
        defer { close(fd) }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = in_addr_t(INADDR_LOOPBACK).bigEndian
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        try withUnsafeMutablePointer(to: &address) { pointer in
            try pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                guard Darwin.bind(fd, socketAddress, length) == 0,
                      getsockname(fd, socketAddress, &length) == 0 else { throw POSIXError(.EIO) }
            }
        }
        return Int(UInt16(bigEndian: address.sin_port))
    }

    private func startMenuBar(
        in directory: URL, port: Int, name: String, lockWait: Int = 0, stopDelay: Double = 0
    ) throws -> (Process, URL) {
        let binary = Bundle(for: Self.self).bundleURL.deletingLastPathComponent().appendingPathComponent("TataiMenuBar")
        let process = Process()
        process.executableURL = binary
        process.arguments = [
            "--headless", "--dev", "--repo", directory.path, "--python", "/usr/bin/python3",
            "--data-dir", directory.appendingPathComponent("data").path,
            "--port", String(port), "--exit-after", "25",
        ]
        process.environment = [
            "HOME": directory.path, "PATH": "/usr/bin:/bin",
            "TOWER_LOCK_WAIT_SECONDS": String(lockWait), "TEST_STOP_DELAY": String(stopDelay),
        ]
        let logURL = directory.appendingPathComponent("\(name).log")
        let log = try SystemProcessLauncher.appendHandle(logURL)
        defer { try? log.close() }
        process.standardOutput = log
        process.standardError = log
        try process.run()
        addTeardownBlock {
            if process.isRunning {
                kill(process.processIdentifier, SIGKILL)
                process.waitUntilExit()
            }
        }
        return (process, logURL)
    }

    private func readLog(_ url: URL) -> String {
        (try? String(contentsOf: url, encoding: .utf8)) ?? ""
    }

    private func waitUntil(_ predicate: () -> Bool) async -> Bool {
        let deadline = ContinuousClock.now + .seconds(5)
        while !predicate() {
            if ContinuousClock.now >= deadline { return false }
            try? await Task.sleep(for: .milliseconds(25))
        }
        return true
    }

    private func waitForHealthyBackend(in directory: URL, log: URL) async throws -> Int32 {
        let healthy = await waitUntil { self.readLog(log).contains("is healthy") }
        let output = readLog(log)
        let backendLog = readLog(directory.appendingPathComponent("data/server.log"))
        XCTAssertTrue(healthy, output + backendLog)
        let healthLine = output.split(separator: "\n").first { $0.hasSuffix("is healthy") }
        let pid = healthLine?.split(separator: " ").dropLast(2).last.flatMap { Int32($0) }
        return try XCTUnwrap(pid, output + backendLog)
    }

    // MARK: /api/summary & StatusReducer

    func testSummaryParsingIncludesRemoteAndReducesMenu() throws {
        let body = try JSONSerialization.data(withJSONObject: [
            "running_count": 1,
            "needs_action_count": 2,
            "unread_count": 4,
            "total_count": 7,
            "booted_at": 1700001000.0,
            "event_seq": 99,
            "hosts": [
                "codex": ["status": "connected", "relay_connected": true, "sessions": 3, "running": 1],
                "claude": ["status": "hooks_observed", "sessions": 2, "running": 0],
                "antigravity": ["status": "hooks_observed", "transport_mode": "app",
                                "plugin_enabled": true, "sidecar_connected": true, "sessions": 2, "running": 0],
                "trae": ["status": "not_connected", "sessions": 0, "running": 0],
            ],
            "remote": [
                "enabled": true,
                "state": "online",
                "devices": 2,
                "sessions": 1,
                "pending_pairings": 0,
                "online_since": 1700001005.25,
            ],
        ] as [String: Any])

        let summary = try XCTUnwrap(ServiceSummary.decode(body))
        XCTAssertEqual(summary.runningCount, 1)
        XCTAssertEqual(summary.needsActionCount, 2)
        XCTAssertEqual(summary.unreadCount, 4)
        XCTAssertEqual(summary.codexRunning, 1)
        XCTAssertEqual(summary.remote?.enabled, true)
        XCTAssertEqual(summary.remote?.state, "online")
        XCTAssertEqual(summary.remote?.devices, 2)
        XCTAssertEqual(summary.remote?.onlineSince, 1700001005.25)

        let env = MenuEnvironment(appName: "SessionBoard", mode: .bundled, now: 100)
        let content = StatusReducer.reduce(phase: .running(pid: 10, adopted: false), summary: summary, environment: env)
        XCTAssertEqual(content.indicator, .attention(2))
        XCTAssertEqual(content.statusLine, "2 个会话需要你处理")
        XCTAssertEqual(content.hosts.map(\.menuTitle), [
            "Codex：桌面端已连接",
            "Claude：已接入，2 个会话",
            "Antigravity：已接入，2 个会话，原会话直连已连接",
            "TRAE：未接入",
        ])

        // Quiet summary with rolledBackFromUpgrade surfaces the rollback notice in the status line.
        let quiet = ServiceSummary(runningCount: 0, needsActionCount: 0, unreadCount: 0, totalCount: 1, codexAppConnected: true)
        let rbEnv = MenuEnvironment(appName: "SessionBoard", mode: .bundled, rolledBackFromUpgrade: true)
        let rbContent = StatusReducer.reduce(phase: .running(pid: 10, adopted: false), summary: quiet, environment: rbEnv)
        XCTAssertEqual(rbContent.statusLine, L10n.statusRolledBackFromUpgrade)
    }

    // MARK: /internal/service/activity & ActivityConfirmationPolicy

    func testActivityGuardBlocksOrAllowsBasedOnPolicy() async throws {
        let http = FakeHTTP()
        let busyBody = try JSONSerialization.data(withJSONObject: [
            "active_cli_turns": 1,
            "pending_followups": 2,
            "active_count": 3,
            "idle": false,
        ] as [String: Any])
        let idleBody = try JSONSerialization.data(withJSONObject: [
            "active_cli_turns": 0,
            "pending_followups": 0,
            "active_count": 0,
            "idle": true,
        ] as [String: Any])
        let running = ServicePhase.running(pid: 123, adopted: false)

        // 1. Busy + blocking policy -> cancelled, policy receives exact action & counts
        var captured: [(ServiceInterruptAction, ServiceActivity)] = []
        let askCancel = ClosureActivityConfirmationPolicy { action, activity in
            captured.append((action, activity))
            return .cancel
        }
        http.responder = { _ in HTTPResponse(status: 200, body: busyBody) }
        let quitAllowed = await ActivityGuard.shouldProceed(action: .quit, phase: running, http: http, policy: askCancel)
        XCTAssertFalse(quitAllowed)
        XCTAssertEqual(captured.count, 1)
        XCTAssertEqual(captured[0].0, .quit)
        XCTAssertEqual(captured[0].1.busyCount, 3)
        XCTAssertEqual(L10n.activityInterruptTitle(action: .quit, count: 3), "有 3 个回合正在执行，现在退出会中断它们")
        XCTAssertEqual(L10n.activityInterruptTitle(action: .pause, count: 2), "有 2 个回合正在执行，现在暂停会中断它们")

        // 2. Busy + proceed policy -> allowed
        let pauseAllowed = await ActivityGuard.shouldProceed(
            action: .pause, phase: running, http: http, policy: ImmediateProceedConfirmationPolicy()
        )
        XCTAssertTrue(pauseAllowed)

        // 3. Idle -> proceeds without invoking policy
        http.responder = { _ in HTTPResponse(status: 200, body: idleBody) }
        let idleAllowed = await ActivityGuard.shouldProceed(
            action: .quit, phase: running, http: http, policy: BlockWhenBusyConfirmationPolicy()
        )
        XCTAssertTrue(idleAllowed)

        // 4. Unreachable -> never traps the user from quitting/pausing
        http.responder = { _ in nil }
        let unreachableAllowed = await ActivityGuard.shouldProceed(
            action: .quit, phase: running, http: http, policy: BlockWhenBusyConfirmationPolicy()
        )
        XCTAssertTrue(unreachableAllowed)

        // 5. Paused/stopped phase -> does not even query HTTP
        http.requests = []
        let pausedAllowed = await ActivityGuard.shouldProceed(
            action: .quit, phase: .paused, http: http, policy: BlockWhenBusyConfirmationPolicy()
        )
        XCTAssertTrue(pausedAllowed)
        XCTAssertTrue(http.requests.isEmpty)

        // 6. Alias fields (`busy`, `active_turns`, `in_flight_followups`) also decode cleanly
        let aliasBody = try JSONSerialization.data(withJSONObject: [
            "busy": true, "active_turns": 2, "in_flight_followups": 1,
        ] as [String: Any])
        let alias = try XCTUnwrap(ServiceActivity.decode(aliasBody))
        XCTAssertTrue(alias.isBusy)
        XCTAssertEqual(alias.busyCount, 3)
    }

    // MARK: POST /internal/auth/bootstrap-ticket

    func testBoardURLResolverUsesBootstrapTicketAndFallsBackSafely() async throws {
        let http = FakeHTTP()
        let fallback = URL(string: "http://127.0.0.1:50650/")!
        let ticketURL = "http://127.0.0.1:50650/auth/bootstrap?ticket=abc123"
        http.postResponder = { path, body in
            XCTAssertEqual(path, "/internal/auth/bootstrap-ticket")
            let obj = body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            XCTAssertEqual(obj?["next"] as? String, "/")
            let resp = try! JSONSerialization.data(withJSONObject: ["ok": true, "url": ticketURL, "expires_in": 300])
            return HTTPResponse(status: 200, body: resp)
        }
        let resolved = await BoardURLResolver.resolveOpenURL(http: http, fallbackURL: fallback)
        XCTAssertEqual(resolved.absoluteString, ticketURL)

        // Non-loopback URL is rejected -> smooth fallback
        http.postResponder = { _, _ in
            let resp = try! JSONSerialization.data(withJSONObject: ["ok": true, "url": "https://evil.example/steal"])
            return HTTPResponse(status: 200, body: resp)
        }
        let safeFallback1 = await BoardURLResolver.resolveOpenURL(http: http, fallbackURL: fallback)
        XCTAssertEqual(safeFallback1, fallback)

        // HTTP 403 or unreachable -> smooth fallback
        http.postResponder = { _, _ in HTTPResponse(status: 403, body: Data("{\"error\":\"forbidden\"}".utf8)) }
        let safeFallback2 = await BoardURLResolver.resolveOpenURL(http: http, fallbackURL: fallback)
        XCTAssertEqual(safeFallback2, fallback)

        http.postResponder = { _, _ in nil }
        let safeFallback3 = await BoardURLResolver.resolveOpenURL(http: http, fallbackURL: fallback)
        XCTAssertEqual(safeFallback3, fallback)
    }

    // MARK: service-owner.json Pause Persistence

    func testFileServiceOwnerStorePersistsPausedAtomicallyWith0600() throws {
        let dir = try temporaryDirectory("tatai-owner")
        let store = FileServiceOwnerStore(dataDirectory: dir)
        XCTAssertNil(store.read())
        XCTAssertFalse(store.isPaused())

        try store.writePaused(true, bundleId: "net.jofun.tatai")
        XCTAssertTrue(store.isPaused())
        let state = try XCTUnwrap(store.read())
        XCTAssertEqual(state.owner, "app")
        XCTAssertEqual(state.bundleId, "net.jofun.tatai")
        XCTAssertTrue(state.paused)

        let attrs = try FileManager.default.attributesOfItem(atPath: store.url.path)
        XCTAssertEqual((attrs[.posixPermissions] as? NSNumber)?.intValue, 0o600)

        // Re-instantiate store (simulating app restart) -> paused state persists
        let restarted = FileServiceOwnerStore(dataDirectory: dir)
        XCTAssertTrue(restarted.isPaused())

        // Resume persists paused=false
        try restarted.writePaused(false, bundleId: "net.jofun.tatai")
        XCTAssertFalse(restarted.isPaused())

        // Supervisor honors startPaused() without launching anything
        let launcher = FakeLauncher()
        let http = FakeHTTP()
        let clock = FakeClock()
        let supervisor = ServiceSupervisor(
            configuration: Fixtures.configuration(),
            launcher: launcher,
            http: http,
            clock: clock,
            makeCommand: { ServiceCommand.make(configuration: $0, inheritedEnvironment: [:], home: Fixtures.home) }
        )
        supervisor.startPaused()
        XCTAssertEqual(supervisor.phase, .paused)
        XCTAssertTrue(launcher.launched.isEmpty)
    }

    // MARK: App Location & App Translocation

    func testAppLocationAssessesTranslocationApplicationsAndDevMode() {
        let home = URL(fileURLWithPath: "/Users/tester", isDirectory: true)

        let dev = AppLocation.assess(
            mode: .development,
            bundleURL: URL(fileURLWithPath: "/private/var/folders/xx/AppTranslocation/abc/d/SessionBoard.app"),
            home: home
        )
        XCTAssertEqual(dev.location, .developmentExempt)
        XCTAssertTrue(dev.allowsHookRegistration)
        XCTAssertNil(dev.warningMessage)

        let apps = AppLocation.assess(
            mode: .bundled,
            bundleURL: URL(fileURLWithPath: "/Applications/SessionBoard.app"),
            home: home
        )
        XCTAssertEqual(apps.location, .applicationsFolder)
        XCTAssertTrue(apps.allowsHookRegistration)
        XCTAssertFalse(apps.shouldPromptMoveToApplications)
        XCTAssertNil(apps.warningMessage)

        let userApps = AppLocation.assess(
            mode: .bundled,
            bundleURL: URL(fileURLWithPath: "/Users/tester/Applications/SessionBoard.app"),
            home: home
        )
        XCTAssertEqual(userApps.location, .applicationsFolder)
        XCTAssertTrue(userApps.allowsHookRegistration)

        let translocated = AppLocation.assess(
            mode: .bundled,
            bundleURL: URL(fileURLWithPath: "/private/var/folders/xx/T/AppTranslocation/1234/d/SessionBoard.app"),
            home: home
        )
        XCTAssertEqual(translocated.location, .translocated)
        XCTAssertFalse(translocated.allowsHookRegistration)
        XCTAssertTrue(translocated.shouldPromptMoveToApplications)
        XCTAssertEqual(translocated.warningMessage, L10n.locationTranslocatedWarning)

        let downloads = AppLocation.assess(
            mode: .bundled,
            bundleURL: URL(fileURLWithPath: "/Users/tester/Downloads/SessionBoard.app"),
            home: home
        )
        XCTAssertEqual(downloads.location, .outsideApplications)
        XCTAssertTrue(downloads.shouldPromptMoveToApplications)
        XCTAssertEqual(downloads.warningMessage, L10n.locationOutsideApplicationsWarning)

        // Menu includes the location warning banner
        let menu = StatusReducer.reduce(
            phase: .running(pid: 1, adopted: false),
            summary: ServiceSummary(totalCount: 0, codexAppConnected: true),
            environment: MenuEnvironment(appName: "SessionBoard", mode: .bundled, locationAssessment: translocated)
        )
        XCTAssertTrue(menu.entries.contains(.info(L10n.locationTranslocatedWarning)))
    }

    // MARK: Automatic Upgrade Rollback State Machine

    func testSupervisorAutoRollsBackFailedUpgradeAndRecoversPreviousVersion() async {
        let v1Root = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/releases/v1", isDirectory: true)
        let v2Root = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/releases/v2", isDirectory: true)
        let v1Py = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/python/py1/bin/python3")
        let v2Py = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/python/py2/bin/python3")
        let v2Config = RuntimeConfiguration(
            mode: .bundled,
            identity: .current,
            pythonExecutable: v2Py,
            runtimeRoot: v2Root,
            dataDirectory: Fixtures.dataDirectory,
            port: 50650,
            bundleURL: URL(fileURLWithPath: "/Applications/SessionBoard.app")
        )

        let launcher = FakeLauncher()
        let http = FakeHTTP()
        let clock = FakeClock()
        var rollbackCalls: [URL?] = []
        let reportURL = URL(fileURLWithPath: "/tmp/tatai-tests/data/install-reports/2026-app-install", isDirectory: true)

        var policy = SupervisorPolicy()
        policy.upgradeFailureThreshold = 2

        let supervisor = ServiceSupervisor(
            configuration: v2Config,
            launcher: launcher,
            http: http,
            clock: clock,
            policy: policy,
            makeCommand: { cfg in
                ServiceCommand.make(configuration: cfg, inheritedEnvironment: [:], home: Fixtures.home)
            },
            upgradeRollbackHandler: { reportDir in
                rollbackCalls.append(reportDir)
                return RollbackResult(
                    pythonExecutable: v1Py,
                    runtimeRoot: v1Root,
                    version: String(repeating: "1", count: 64),
                    contentHash: "v1",
                    pythonHash: "py1",
                    reportDirectory: reportDir
                )
            }
        )

        supervisor.armUpgradeRollback(reportDirectory: reportURL)
        supervisor.start()

        // Attempt 1 (v2) launches and crashes immediately
        await supervisor.tick()  // probing -> launch v2
        XCTAssertEqual(launcher.launched.last?.executable, v2Py)
        XCTAssertEqual(launcher.launched.last?.workingDirectory, v2Root)
        launcher.last.exitStatus = 1
        await supervisor.tick()  // 1st failure -> backingOff
        guard case .backingOff(let until, _) = supervisor.phase else {
            return XCTFail("expected backingOff after 1st failure, got \(supervisor.phase)")
        }
        XCTAssertTrue(rollbackCalls.isEmpty)

        // Attempt 2 (v2) launches and crashes again -> hits upgradeFailureThreshold -> auto rollback!
        clock.advance(until - clock.now)
        await supervisor.tick()  // -> probing
        await supervisor.tick()  // -> launch v2 again
        launcher.last.exitStatus = 1
        await supervisor.tick()  // -> triggers rollback, switches config to v1, phase = .probing

        XCTAssertEqual(rollbackCalls, [reportURL])
        XCTAssertTrue(supervisor.rolledBackFromUpgrade)
        XCTAssertFalse(supervisor.pendingUpgradeVerification)
        XCTAssertEqual(supervisor.configuration.runtimeRoot, v1Root)
        XCTAssertEqual(supervisor.configuration.pythonExecutable, v1Py)
        XCTAssertEqual(supervisor.phase, .probing)

        // Now v1 launches and answers /health cleanly -> running!
        await supervisor.tick()  // -> launch v1
        XCTAssertEqual(launcher.launched.last?.executable, v1Py)
        XCTAssertEqual(launcher.launched.last?.workingDirectory, v1Root)
        let v1Pid = launcher.last.pid
        http.responder = { _ in Fixtures.health(pid: v1Pid, root: v1Root.path, data: Fixtures.dataDirectory.path) }
        await supervisor.tick()  // -> running
        XCTAssertEqual(supervisor.phase, .running(pid: v1Pid, adopted: false))
    }

    func testSupervisorRollsBackImmediatelyWhenUpgradedLaunchThrowsAndDisarmsWhenHealthy() async {
        let v1Root = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/releases/v1", isDirectory: true)
        let v2Root = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/releases/v2", isDirectory: true)
        let v1Py = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/python/py1/bin/python3")
        let v2Py = URL(fileURLWithPath: "/tmp/tatai-tests/data/runtime/python/py2/bin/python3")
        let v2Config = RuntimeConfiguration(
            mode: .bundled, identity: .current,
            pythonExecutable: v2Py, runtimeRoot: v2Root,
            dataDirectory: Fixtures.dataDirectory, port: 50650
        )

        // 1. Launch throws -> immediate rollback
        let launcher1 = FakeLauncher()
        launcher1.refuse = true
        let http1 = FakeHTTP()
        let clock1 = FakeClock()
        var rollbackCount = 0
        let sup1 = ServiceSupervisor(
            configuration: v2Config, launcher: launcher1, http: http1, clock: clock1,
            makeCommand: { ServiceCommand.make(configuration: $0, inheritedEnvironment: [:], home: Fixtures.home) },
            upgradeRollbackHandler: { _ in
                rollbackCount += 1
                launcher1.refuse = false
                return RollbackResult(pythonExecutable: v1Py, runtimeRoot: v1Root,
                                      version: "v1", contentHash: "v1", pythonHash: "py1")
            }
        )
        sup1.armUpgradeRollback(reportDirectory: nil)
        sup1.start()
        await sup1.tick()  // launch throws -> rolls back -> .probing
        XCTAssertEqual(rollbackCount, 1)
        XCTAssertTrue(sup1.rolledBackFromUpgrade)
        XCTAssertEqual(sup1.configuration.runtimeRoot, v1Root)
        XCTAssertEqual(sup1.phase, .probing)

        // 2. Upgraded version reaches .running cleanly -> rollback disarmed even if it crashes later
        let launcher2 = FakeLauncher()
        let http2 = FakeHTTP()
        let clock2 = FakeClock()
        var rollbackCount2 = 0
        let sup2 = ServiceSupervisor(
            configuration: v2Config, launcher: launcher2, http: http2, clock: clock2,
            makeCommand: { ServiceCommand.make(configuration: $0, inheritedEnvironment: [:], home: Fixtures.home) },
            upgradeRollbackHandler: { _ in
                rollbackCount2 += 1
                return RollbackResult(pythonExecutable: v1Py, runtimeRoot: v1Root,
                                      version: "v1", contentHash: "v1", pythonHash: "py1")
            }
        )
        sup2.armUpgradeRollback(reportDirectory: nil)
        sup2.start()
        await sup2.tick()  // launch v2
        let pid2 = launcher2.last.pid
        http2.responder = { _ in Fixtures.health(pid: pid2, root: v2Root.path, data: Fixtures.dataDirectory.path) }
        await sup2.tick()  // healthy -> .running & disarms rollback
        XCTAssertEqual(sup2.phase, .running(pid: pid2, adopted: false))
        XCTAssertFalse(sup2.pendingUpgradeVerification)
        XCTAssertFalse(sup2.rolledBackFromUpgrade)
        launcher2.last.exitStatus = 1
        await sup2.tick()  // normal backoff, no rollback
        XCTAssertEqual(rollbackCount2, 0)
    }

    func testBundledModeSupportsIsolatedDataDirAndPortOverrides() throws {
        let options = try RuntimeConfiguration.Options.parse(["--data-dir", "/tmp/iso-data", "--port", "50789"])
        let cfg = try RuntimeConfiguration.resolve(
            options: options,
            environment: [:],
            home: URL(fileURLWithPath: "/Users/someone", isDirectory: true),
            temporaryDirectory: URL(fileURLWithPath: "/tmp", isDirectory: true),
            bundleURL: URL(fileURLWithPath: "/Applications/SessionBoard.app", isDirectory: true),
            fileExists: { _ in true }
        )
        XCTAssertEqual(cfg.mode, .bundled)
        XCTAssertEqual(cfg.dataDirectory.path, "/tmp/iso-data")
        XCTAssertEqual(cfg.port, 50789)
        XCTAssertEqual(cfg.bundleURL?.path, "/Applications/SessionBoard.app")
        XCTAssertEqual(cfg.bundleResourcesDirectory?.path, "/Applications/SessionBoard.app/Contents/Resources")
    }

    func testSubprocessBundleInstallerSyncUpgradeAndRollbackRoundtrip() throws {
        // End-to-end Swift -> Python (`tatai.install.cli`) roundtrip inside $TMPDIR.
        let repo = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let temp = try temporaryDirectory("tatai-cli-e2e")
        let dataDir = temp.appendingPathComponent("data", isDirectory: true)
        let bundle1 = temp.appendingPathComponent("App1.app", isDirectory: true)
        let bundle2 = temp.appendingPathComponent("App2.app", isDirectory: true)
        let res1 = bundle1.appendingPathComponent("Contents/Resources", isDirectory: true)
        let res2 = bundle2.appendingPathComponent("Contents/Resources", isDirectory: true)

        func runAssemble(project: URL, resources: URL, version: String) throws {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
            p.arguments = [
                "-B", "-m", "tatai.install.cli", "assemble-bundle",
                "--project-root", project.path,
                "--resources-dir", resources.path,
                "--app-version", version,
                "--use-local-python-shim",
                "--shim-python", "/usr/bin/python3",
            ]
            p.environment = [
                "PATH": "/usr/bin:/bin",
                "HOME": temp.path,
                "PYTHONPATH": repo.path,
                "PYTHONDONTWRITEBYTECODE": "1",
            ]
            try p.run()
            p.waitUntilExit()
            XCTAssertEqual(p.terminationStatus, 0)
        }

        // Build bundle v1 from real repo
        try runAssemble(project: repo, resources: res1, version: "1.0.0")
        // Build bundle v2 with a modified README in a copied mini-project so content_hash differs
        let fakeProj2 = temp.appendingPathComponent("proj2", isDirectory: true)
        try FileManager.default.createDirectory(at: fakeProj2.appendingPathComponent("scripts"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: fakeProj2.appendingPathComponent("assets"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: fakeProj2.appendingPathComponent("tatai/install"), withIntermediateDirectories: true)
        for name in ["server.py", "service_control.py", "service_runtime.py", "project_install.py"] {
            try FileManager.default.copyItem(
                at: repo.appendingPathComponent("scripts/\(name)"),
                to: fakeProj2.appendingPathComponent("scripts/\(name)")
            )
        }
        try FileManager.default.copyItem(
            at: repo.appendingPathComponent("tatai/__init__.py"),
            to: fakeProj2.appendingPathComponent("tatai/__init__.py")
        )
        try FileManager.default.copyItem(
            at: repo.appendingPathComponent("tatai/identity.py"),
            to: fakeProj2.appendingPathComponent("tatai/identity.py")
        )
        for name in ["__init__.py", "app_installer.py", "guards.py", "migration.py", "cli.py"] {
            try FileManager.default.copyItem(
                at: repo.appendingPathComponent("tatai/install/\(name)"),
                to: fakeProj2.appendingPathComponent("tatai/install/\(name)")
            )
        }
        try "<html>v2</html>\n".write(to: fakeProj2.appendingPathComponent("assets/dashboard.html"), atomically: true, encoding: .utf8)
        try "SessionBoard v2\n".write(to: fakeProj2.appendingPathComponent("README.md"), atomically: true, encoding: .utf8)
        try runAssemble(project: fakeProj2, resources: res2, version: "2.0.0")

        let installer = SubprocessBundleRuntimeInstaller(inheritedEnvironment: ["PATH": "/usr/bin:/bin"], home: temp)
        let cfg1 = RuntimeConfiguration(
            mode: .bundled, identity: .current,
            pythonExecutable: res1.appendingPathComponent("python/bin/python3"),
            runtimeRoot: res1.appendingPathComponent("payload", isDirectory: true),
            dataDirectory: dataDir, port: 50777, bundleURL: bundle1
        )
        let inst1 = try installer.syncFromBundle(configuration: cfg1, appVersion: "1.0.0")
        XCTAssertFalse(inst1.upgraded)
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: inst1.pythonExecutable.path))
        XCTAssertEqual(InstalledRuntimeLocator.readInterpreter(dataDirectory: dataDir), inst1.pythonExecutable)

        let cfg2 = RuntimeConfiguration(
            mode: .bundled, identity: .current,
            pythonExecutable: res2.appendingPathComponent("python/bin/python3"),
            runtimeRoot: res2.appendingPathComponent("payload", isDirectory: true),
            dataDirectory: dataDir, port: 50777, bundleURL: bundle2
        )
        let inst2 = try installer.syncFromBundle(configuration: cfg2, appVersion: "2.0.0")
        XCTAssertTrue(inst2.upgraded)
        XCTAssertNotEqual(inst2.runtimeRoot, inst1.runtimeRoot)

        // Rollback via CLI restores v1
        let rb = try installer.rollback(
            dataDirectory: dataDir,
            reportDirectory: inst2.reportDirectory,
            bundleResourcesDirectory: res2,
            bundlePython: res2.appendingPathComponent("python/bin/python3")
        )
        XCTAssertEqual(rb.runtimeRoot.standardizedFileURL.resolvingSymlinksInPath(),
                       inst1.runtimeRoot.standardizedFileURL.resolvingSymlinksInPath())
        XCTAssertEqual(InstalledRuntimeLocator.readInterpreter(dataDirectory: dataDir), inst1.pythonExecutable)
    }
}
