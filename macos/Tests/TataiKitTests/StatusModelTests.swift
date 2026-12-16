import XCTest
@testable import TataiKit

final class PayloadTests: XCTestCase {
    func testDecodesTheServerHealthAnswer() {
        let health = RuntimeHealth.decode(Fixtures.health(pid: 42).body)
        XCTAssertEqual(health?.service, AppIdentity.current.serviceName)
        XCTAssertEqual(health?.pid, 42)
        XCTAssertEqual(health?.root, Fixtures.repository.path)
        XCTAssertEqual(health?.dataDirectory, Fixtures.dataDirectory.path)
        XCTAssertNil(health?.error)
        XCTAssertNil(RuntimeHealth.decode(Data("[]".utf8)))
        XCTAssertNil(RuntimeHealth.decode(Data("not json".utf8)))
    }

    func testClassifiesOnlyThisConfigurationAsOurs() {
        let configuration = Fixtures.configuration()
        func verdict(_ response: HTTPResponse) -> HealthVerdict {
            HealthClassifier.classify(status: response.status, body: response.body, configuration: configuration)
        }
        XCTAssertEqual(verdict(Fixtures.health(pid: 42)), .ours(pid: 42))
        XCTAssertEqual(verdict(Fixtures.health(pid: 42, root: Fixtures.repository.path + "/")), .ours(pid: 42))
        if case .ours = verdict(Fixtures.health(pid: 42, service: "other")) { XCTFail("other service") }
        if case .ours = verdict(Fixtures.health(pid: 42, root: "/other")) { XCTFail("other root") }
        if case .ours = verdict(Fixtures.health(pid: 42, data: "/Users/someone/.codex/session-board-ui")) { XCTFail("other data") }
        if case .ours = verdict(Fixtures.health(pid: 0)) { XCTFail("no pid") }
        if case .ours = verdict(HTTPResponse(status: 500, body: Fixtures.health(pid: 42).body)) { XCTFail("HTTP 500") }
        // An old service whose health has no data_dir is not ours either.
        let legacy = try! JSONSerialization.data(withJSONObject: [
            "service": AppIdentity.current.serviceName, "pid": 42, "runtime": ["root": Fixtures.repository.path, "pid": 42]])
        if case .ours = verdict(HTTPResponse(status: 200, body: legacy)) { XCTFail("missing data_dir") }
    }

    func testClassifiesOur503WithTheReportedErrorOrFallback() {
        let configuration = Fixtures.configuration()
        let locked = Fixtures.unhealthy(pid: 42)
        XCTAssertEqual(RuntimeHealth.decode(locked.body)?.error, "board_lock_timeout")
        XCTAssertEqual(HealthClassifier.classify(status: locked.status, body: locked.body, configuration: configuration),
                       .unhealthy(pid: 42, detail: "board_lock_timeout"))

        let noError = Fixtures.unhealthy(pid: 42, error: nil)
        XCTAssertEqual(HealthClassifier.classify(status: noError.status, body: noError.body, configuration: configuration),
                       .unhealthy(pid: 42, detail: "HTTP 503"))
    }

    func testRejects503WithInvalidIdentityAndOtherHTTPFailures() {
        let configuration = Fixtures.configuration()
        let responses: [(HTTPResponse, String)] = [
            (Fixtures.unhealthy(pid: 42, service: "other"), "service other"),
            (Fixtures.unhealthy(pid: 0), "no pid"),
            (Fixtures.unhealthy(pid: 42, root: "/other"), "runtime root /other"),
            (Fixtures.unhealthy(pid: 42, data: "/other/data"), "data directory /other/data"),
            (Fixtures.unhealthy(pid: 42, data: nil), "data directory missing"),
            (HTTPResponse(status: 503, body: Data("<html>".utf8)), "HTTP 503"),
            (HTTPResponse(status: 500, body: Fixtures.unhealthy(pid: 42).body), "HTTP 500"),
            (HTTPResponse(status: 404, body: Fixtures.unhealthy(pid: 42).body), "HTTP 404"),
        ]
        for (response, detail) in responses {
            XCTAssertEqual(HealthClassifier.classify(status: response.status, body: response.body, configuration: configuration),
                           .foreign(detail))
        }
    }

    func testDecodesSessionsLeniently() throws {
        let body = try JSONSerialization.data(withJSONObject: [
            "booted_at": 1,
            "relay_connected": false,
            "sessions": [
                ["session_id": "a", "provider": "claude", "status": "running", "unread": false],
                ["session_id": "b", "status": "completed", "unread": true, "board_archived": false],
                ["session_id": "c", "needs_input": true, "unread": "yes"],
                ["no_id": true],
                "garbage",
            ],
            "claude": ["provider": "claude", "status": "hooks_observed", "sessions": 3],
            "antigravity": ["status": "plugin_enabled", "plugin_enabled": true, "transport_mode": "app",
                            "sidecar_connected": false, "sessions": 0],
            "trae": ["status": "not_connected"],
        ] as [String: Any])
        let snapshot = try XCTUnwrap(SessionsSnapshot.decode(body))
        XCTAssertEqual(snapshot.sessions.map(\.id), ["a", "b", "c"])
        XCTAssertEqual(snapshot.sessions[0].provider, "claude")
        XCTAssertEqual(snapshot.sessions[1].provider, "codex")
        XCTAssertFalse(snapshot.sessions[2].unread, "a string is not a boolean")
        XCTAssertTrue(snapshot.sessions[2].needsInput)
        XCTAssertEqual(snapshot.codexAppConnected, false)
        XCTAssertEqual(snapshot.claude?.sessions, 3)
        XCTAssertEqual(snapshot.antigravity?.sidecarConnected, false)
        XCTAssertEqual(snapshot.trae?.status, "not_connected")
        XCTAssertNil(SessionsSnapshot.decode(Data("{}".utf8)))
    }

    func testDecodesServiceSummaryAndActivity() throws {
        let summaryBody = try JSONSerialization.data(withJSONObject: [
            "running_count": 2,
            "needs_action_count": 1,
            "unread_count": 3,
            "total_count": 5,
            "booted_at": 1700000000.5,
            "event_seq": 42,
            "hosts": [
                "codex": ["relay_connected": true, "sessions": 2],
                "claude": ["status": "hooks_observed", "sessions": 1],
                "antigravity": ["status": "hooks_observed", "transport_mode": "app",
                                "plugin_enabled": true, "sidecar_connected": false, "sessions": 1],
                "trae": ["status": "not_connected", "sessions": 0],
            ],
        ] as [String: Any])
        let summary = try XCTUnwrap(ServiceSummary.decode(summaryBody))
        XCTAssertEqual(summary.runningCount, 2)
        XCTAssertEqual(summary.needsActionCount, 1)
        XCTAssertEqual(summary.unreadCount, 3)
        XCTAssertEqual(summary.totalCount, 5)
        XCTAssertEqual(summary.codexAppConnected, true)
        XCTAssertEqual(summary.codexSessions, 2)
        XCTAssertEqual(summary.claude?.status, "hooks_observed")
        XCTAssertEqual(summary.claude?.sessions, 1)
        XCTAssertEqual(summary.antigravity?.sidecarConnected, false)
        XCTAssertEqual(summary.trae?.status, "not_connected")
        XCTAssertEqual(summary.bootedAt, 1700000000.5)
        XCTAssertEqual(summary.eventSeq, 42)
        XCTAssertNil(ServiceSummary.decode(Data("{}".utf8)))

        let activityBody = try JSONSerialization.data(withJSONObject: [
            "active_cli_turns": 1,
            "pending_followups": 2,
            "active_count": 3,
            "idle": false,
        ] as [String: Any])
        let activity = try XCTUnwrap(ServiceActivity.decode(activityBody))
        XCTAssertEqual(activity, ServiceActivity(activeCliTurns: 1, pendingFollowups: 2, activeCount: 3, idle: false))
        XCTAssertNil(ServiceActivity.decode(Data("{}".utf8)))
    }
}

final class StatusReducerTests: XCTestCase {
    let environment = MenuEnvironment(appName: "SessionBoard", mode: .bundled, now: 100)
    let running = ServicePhase.running(pid: 1, adopted: false)

    func snapshot(_ sessions: [SessionsSnapshot.Session]) -> SessionsSnapshot {
        SessionsSnapshot(sessions: sessions, codexAppConnected: true,
                         claude: .init(status: "hooks_observed", sessions: 2),
                         antigravity: .init(status: "hooks_observed", sessions: 1, transportMode: "app", sidecarConnected: false),
                         trae: .init(status: "not_connected"))
    }

    func testIndicatorPriority() {
        let quiet = snapshot([.init(id: "a")])
        XCTAssertEqual(StatusReducer.reduce(phase: running, snapshot: quiet, environment: environment).indicator, .running)

        let unread = snapshot([.init(id: "a", unread: true), .init(id: "b", unread: true)])
        XCTAssertEqual(StatusReducer.reduce(phase: running, snapshot: unread, environment: environment).indicator, .unread(2))

        let attention = snapshot([.init(id: "a", unread: true), .init(id: "b", needsApproval: true), .init(id: "c", needsInput: true)])
        let content = StatusReducer.reduce(phase: running, snapshot: attention, environment: environment)
        XCTAssertEqual(content.indicator, .attention(2))
        XCTAssertEqual(content.statusLine, "2 个会话需要你处理")

        XCTAssertEqual(StatusReducer.reduce(phase: .paused, snapshot: attention, environment: environment).indicator, .paused)
        XCTAssertEqual(StatusReducer.reduce(phase: .failed(.crashLoop(exits: 5)), snapshot: attention,
                                            environment: environment).indicator, .error)
        XCTAssertEqual(StatusReducer.reduce(phase: .starting(pid: 3), snapshot: nil, environment: environment).indicator, .starting)
        XCTAssertEqual(StatusReducer.reduce(phase: .backingOff(until: 102.5, attempt: 2), snapshot: nil,
                                            environment: environment).statusLine, "后台服务意外退出，3 秒后重启")
    }

    func testArchivedSessionsDoNotCount() {
        let counts = StatusReducer.counts(snapshot([
            .init(id: "a", unread: true, archived: true), .init(id: "b", needsInput: true, archived: true),
            .init(id: "c", status: "running"), .init(id: "d", status: "starting"),
        ]))
        XCTAssertEqual(counts, .init(attention: 0, unread: 0, running: 2))
        let content = StatusReducer.reduce(phase: running, snapshot: snapshot([.init(id: "c", status: "running")]),
                                           environment: environment)
        XCTAssertEqual(content.statusLine, "1 个会话正在执行")
    }

    func testBadgeText() {
        XCTAssertEqual(StatusIndicator.unread(3).badge, "3")
        XCTAssertEqual(StatusIndicator.attention(150).badge, "99+")
        XCTAssertNil(StatusIndicator.running.badge)
        XCTAssertNil(StatusIndicator.error.badge)
    }

    func testHostRows() {
        let hosts = StatusReducer.hosts(snapshot([]))
        XCTAssertEqual(hosts.map(\.host), [.codex, .claude, .antigravity, .trae])
        XCTAssertEqual(hosts.map(\.menuTitle), [
            "Codex：桌面端已连接",
            "Claude：已接入，2 个会话",
            "Antigravity：已接入，1 个会话，原会话直连未连接",
            "TRAE：未接入",
        ])
        XCTAssertEqual(hosts[2].level, .partial)
        XCTAssertEqual(StatusReducer.hosts(nil).map(\.level), [.unknown, .unknown, .unknown, .unknown])
        let enabled = StatusReducer.hosts(SessionsSnapshot(sessions: [], antigravity: .init(status: "plugin_enabled")))
        XCTAssertEqual(enabled[2].menuTitle, "Antigravity：插件已启用，暂无会话")
        XCTAssertEqual(enabled[0].level, .unknown)
    }

    func testRunningMenu() {
        let content = StatusReducer.reduce(phase: running, snapshot: snapshot([]), environment: environment)
        XCTAssertEqual(content.entries, [
            .info("运行中"),
            .separator,
            .action(.openBoard, "打开看板", enabled: true),
            .separator,
            .info("宿主连接"),
            .info("Codex：桌面端已连接"),
            .info("Claude：已接入，2 个会话"),
            .info("Antigravity：已接入，1 个会话，原会话直连未连接"),
            .info("TRAE：未接入"),
            .separator,
            .action(.pause, "暂停", enabled: true),
            .toggle(.toggleLaunchAtLogin, "登录时自动打开", isOn: false, enabled: false),
            .action(.settings, "设置…", enabled: true),
            .action(.checkForUpdates, "检查更新…", enabled: false),
            .separator,
            .action(.quit, "退出 SessionBoard", enabled: true),
        ])
    }

    func testPausedAndFailedMenus() {
        let paused = StatusReducer.reduce(phase: .paused, snapshot: nil, environment: environment)
        XCTAssertTrue(paused.entries.contains(.action(.resume, "恢复", enabled: true)))
        XCTAssertTrue(paused.entries.contains(.action(.openBoard, "打开看板", enabled: false)))
        XCTAssertFalse(paused.entries.contains(.info("宿主连接")))

        let failed = StatusReducer.reduce(phase: .failed(.portOccupied(port: 50650, detail: "x")), snapshot: nil,
                                          environment: environment)
        XCTAssertEqual(failed.statusLine, "端口 50650 已被其他程序占用")
        XCTAssertTrue(failed.entries.contains(.action(.retry, "重试", enabled: true)))

        let legacy = StatusReducer.reduce(phase: .failed(.legacyInstallActive), snapshot: nil, environment: environment)
        XCTAssertEqual(legacy.statusLine, "本机已有脚本安装的看板在运行，需要先迁移")

        let stopping = StatusReducer.reduce(phase: .stopping(pid: 1), snapshot: nil, environment: environment)
        XCTAssertTrue(stopping.entries.contains(.action(.pause, "暂停", enabled: false)))
    }

    func testRunningWithoutSnapshotSaysSo() {
        let content = StatusReducer.reduce(phase: running, snapshot: nil, environment: environment)
        XCTAssertEqual(content.indicator, .running)
        XCTAssertEqual(content.statusLine, "暂时读不到会话状态")
        XCTAssertTrue(content.entries.contains(.info("Codex：状态未知")))
    }

    func testDevelopmentBadgeAndLoginToggle() {
        var development = MenuEnvironment(appName: "SessionBoard", mode: .development)
        XCTAssertEqual(StatusReducer.reduce(phase: running, snapshot: nil, environment: development).entries.first,
                       .info("开发模式"))
        development.launchAtLoginSupported = true
        development.launchAtLoginEnabled = true
        XCTAssertTrue(StatusReducer.reduce(phase: running, snapshot: nil, environment: development).entries
            .contains(.toggle(.toggleLaunchAtLogin, "登录时自动打开", isOn: true, enabled: true)))
    }

    func testUpdateStatusBannerAndDownloadInstallerAction() {
        let env = MenuEnvironment(appName: "Tower", mode: .bundled, updatesAvailable: true)
        let shellReqSummary = ServiceSummary(
            totalCount: 0,
            update: .init(
                state: "shell_upgrade_required",
                latestVersion: "2.0.0",
                shellUpgradeRequired: true,
                readyToApply: false,
                dmgURL: "https://jofun.net/tower/releases/Tower-2.0.0.dmg"))
        let shellMenu = StatusReducer.reduce(phase: running, summary: shellReqSummary, environment: env)
        XCTAssertTrue(shellMenu.entries.contains(.info("发现新版本 v2.0.0，需下载最新安装包")))
        XCTAssertTrue(shellMenu.entries.contains(.action(.checkForUpdates, "下载最新安装包…", enabled: true)))

        let readySummary = ServiceSummary(
            totalCount: 0,
            update: .init(state: "waiting_idle", latestVersion: "1.2.0", readyToApply: true))
        let readyMenu = StatusReducer.reduce(phase: running, summary: readySummary, environment: env)
        XCTAssertTrue(readyMenu.entries.contains(.info("新版本 v1.2.0 已就绪，空闲时自动重启升级")))
        XCTAssertTrue(readyMenu.entries.contains(.action(.checkForUpdates, "检查更新…", enabled: true)))
    }
}
