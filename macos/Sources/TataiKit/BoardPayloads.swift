import Foundation

/// Pending signed OTA runtime release staged by the board service awaiting supervisor relaunch.
public struct PendingRuntimeSwitch: Equatable, Sendable {
    public var runtimeRoot: String
    public var pythonExecutable: String
    public var version: String?
    public var contentHash: String?
    public var reportDirectory: String?

    public init(runtimeRoot: String, pythonExecutable: String, version: String? = nil,
                contentHash: String? = nil, reportDirectory: String? = nil) {
        self.runtimeRoot = runtimeRoot
        self.pythonExecutable = pythonExecutable
        self.version = version
        self.contentHash = contentHash
        self.reportDirectory = reportDirectory
    }
}

/// `GET /health?scope=runtime`: who answers on the port.
///
/// scripts/server.py answers `{"service", "pid", "runtime": {"version", "root",
/// "pid", "python", "data_dir"}, "booted_at", "observed_since"}`.
/// HTTP 503 includes the same service identity and an optional `error` detail.
public struct RuntimeHealth: Equatable, Sendable {
    public var service: String
    public var pid: Int32?
    public var root: String?
    public var dataDirectory: String?
    public var version: String?
    public var error: String?
    public var pendingRuntimeSwitch: PendingRuntimeSwitch?

    public init(service: String, pid: Int32?, root: String?, dataDirectory: String?, version: String?,
                error: String? = nil, pendingRuntimeSwitch: PendingRuntimeSwitch? = nil) {
        self.service = service
        self.pid = pid
        self.root = root
        self.dataDirectory = dataDirectory
        self.version = version
        self.error = error
        self.pendingRuntimeSwitch = pendingRuntimeSwitch
    }

    /// nil when the body is not a board health answer at all.
    public static func decode(_ body: Data) -> RuntimeHealth? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let service = object["service"] as? String else { return nil }
        let runtime = object["runtime"] as? [String: Any] ?? [:]
        let pid = (object["pid"] as? Int) ?? (runtime["pid"] as? Int)
        let pendingSwitch: PendingRuntimeSwitch?
        if let rawSwitch = object["pending_runtime_switch"] as? [String: Any],
           let targetRoot = rawSwitch["runtime_root"] as? String, !targetRoot.isEmpty,
           let targetPython = rawSwitch["python"] as? String, !targetPython.isEmpty {
            pendingSwitch = PendingRuntimeSwitch(
                runtimeRoot: targetRoot,
                pythonExecutable: targetPython,
                version: rawSwitch["version"] as? String,
                contentHash: rawSwitch["content_hash"] as? String,
                reportDirectory: rawSwitch["report_dir"] as? String)
        } else {
            pendingSwitch = nil
        }
        return RuntimeHealth(
            service: service,
            pid: pid.flatMap { Int32(exactly: $0) },
            root: runtime["root"] as? String,
            dataDirectory: runtime["data_dir"] as? String,
            version: runtime["version"] as? String,
            error: object["error"] as? String,
            pendingRuntimeSwitch: pendingSwitch)
    }
}

/// What the supervisor concludes from one health probe.
public enum HealthVerdict: Equatable, Sendable {
    /// Our service, for this runtime root and data directory, with this PID.
    case ours(pid: Int32)
    /// Our service answered with HTTP 503.
    case unhealthy(pid: Int32, detail: String)
    /// Something answers on the port, but it is not this configuration's service.
    case foreign(String)
    /// Nothing answers.
    case unreachable
}

public enum HealthClassifier {
    public static func classify(status: Int, body: Data, configuration: RuntimeConfiguration) -> HealthVerdict {
        classifyWithHealth(status: status, body: body, configuration: configuration).0
    }

    public static func classifyWithHealth(status: Int, body: Data,
                                          configuration: RuntimeConfiguration) -> (HealthVerdict, RuntimeHealth?) {
        guard status == 200 || status == 503, let health = RuntimeHealth.decode(body) else {
            return (.foreign("HTTP \(status)"), nil)
        }
        guard health.service == configuration.identity.serviceName else {
            return (.foreign("service " + health.service), health)
        }
        guard let pid = health.pid, pid > 0 else { return (.foreign("no pid"), health) }
        guard let root = health.root, RuntimeConfiguration.samePath(root, configuration.runtimeRoot) else {
            return (.foreign("runtime root " + (health.root ?? "missing")), health)
        }
        guard let data = health.dataDirectory, RuntimeConfiguration.samePath(data, configuration.dataDirectory) else {
            return (.foreign("data directory " + (health.dataDirectory ?? "missing")), health)
        }
        if status == 503 { return (.unhealthy(pid: pid, detail: health.error ?? "HTTP 503"), health) }
        return (.ours(pid: pid), health)
    }
}

/// The parts of `GET /api/sessions` the menu needs. Decoding is lenient: a
/// field of an unexpected type is treated as missing, never as a failure.
public struct SessionsSnapshot: Equatable, Sendable {
    public struct Session: Equatable, Sendable {
        public var id: String
        public var provider: String
        public var status: String
        public var unread: Bool
        public var needsInput: Bool
        public var needsApproval: Bool
        public var archived: Bool

        public init(id: String, provider: String = "codex", status: String = "completed", unread: Bool = false,
                    needsInput: Bool = false, needsApproval: Bool = false, archived: Bool = false) {
            self.id = id
            self.provider = provider
            self.status = status
            self.unread = unread
            self.needsInput = needsInput
            self.needsApproval = needsApproval
            self.archived = archived
        }
    }

    /// One host block (`claude`, `antigravity`, `trae`) as the service reports it.
    public struct HostBlock: Equatable, Sendable {
        public var status: String?
        public var sessions: Int?
        public var running: Int?
        public var pluginEnabled: Bool?
        public var transportMode: String?
        public var sidecarConnected: Bool?

        public init(status: String? = nil, sessions: Int? = nil, running: Int? = nil, pluginEnabled: Bool? = nil,
                    transportMode: String? = nil, sidecarConnected: Bool? = nil) {
            self.status = status
            self.sessions = sessions
            self.running = running
            self.pluginEnabled = pluginEnabled
            self.transportMode = transportMode
            self.sidecarConnected = sidecarConnected
        }
    }

    public var sessions: [Session]
    /// Codex desktop App relay (`relay_connected`).
    public var codexAppConnected: Bool?
    public var claude: HostBlock?
    public var antigravity: HostBlock?
    public var trae: HostBlock?

    public init(sessions: [Session], codexAppConnected: Bool? = nil, claude: HostBlock? = nil,
                antigravity: HostBlock? = nil, trae: HostBlock? = nil) {
        self.sessions = sessions
        self.codexAppConnected = codexAppConnected
        self.claude = claude
        self.antigravity = antigravity
        self.trae = trae
    }

    public static func decode(_ body: Data) -> SessionsSnapshot? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let rows = object["sessions"] as? [Any] else { return nil }
        let sessions: [Session] = rows.compactMap { row in
            guard let row = row as? [String: Any], let id = row["session_id"] as? String else { return nil }
            return Session(
                id: id,
                provider: row["provider"] as? String ?? "codex",
                status: row["status"] as? String ?? "",
                unread: row["unread"] as? Bool ?? false,
                needsInput: row["needs_input"] as? Bool ?? false,
                needsApproval: row["needs_approval"] as? Bool ?? false,
                archived: row["board_archived"] as? Bool ?? false)
        }
        func host(_ key: String) -> HostBlock? {
            guard let block = object[key] as? [String: Any] else { return nil }
            return HostBlock(
                status: block["status"] as? String,
                sessions: block["sessions"] as? Int,
                pluginEnabled: block["plugin_enabled"] as? Bool,
                transportMode: block["transport_mode"] as? String,
                sidecarConnected: block["sidecar_connected"] as? Bool)
        }
        return SessionsSnapshot(
            sessions: sessions,
            codexAppConnected: object["relay_connected"] as? Bool,
            claude: host("claude"), antigravity: host("antigravity"), trae: host("trae"))
    }
}

/// `GET /internal/service/activity`: whether stopping or updating the service would interrupt work.
public struct ServiceActivity: Equatable, Sendable {
    public var activeCliTurns: Int
    public var pendingFollowups: Int
    public var activeCount: Int
    public var idle: Bool

    public var isBusy: Bool {
        !idle || activeCount > 0 || activeCliTurns > 0 || pendingFollowups > 0
    }

    public var busyCount: Int {
        max(activeCount, activeCliTurns + pendingFollowups)
    }

    public init(activeCliTurns: Int = 0, pendingFollowups: Int = 0, activeCount: Int = 0, idle: Bool = true) {
        self.activeCliTurns = activeCliTurns
        self.pendingFollowups = pendingFollowups
        self.activeCount = activeCount
        self.idle = idle
    }

    public static func decode(_ body: Data) -> ServiceActivity? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any] else { return nil }
        let cliTurns = (object["active_cli_turns"] as? Int) ?? (object["active_turns"] as? Int)
        let followups = (object["pending_followups"] as? Int) ?? (object["in_flight_followups"] as? Int)
        let explicitActive = object["active_count"] as? Int
        let explicitIdle = object["idle"] as? Bool
        let explicitBusy = object["busy"] as? Bool

        guard explicitIdle != nil || explicitBusy != nil || explicitActive != nil else { return nil }

        let resolvedTurns = cliTurns ?? 0
        let resolvedFollowups = followups ?? 0
        let resolvedActive = explicitActive ?? (resolvedTurns + resolvedFollowups)
        let resolvedIdle: Bool
        if let explicitIdle {
            resolvedIdle = explicitIdle
        } else if let explicitBusy {
            resolvedIdle = !explicitBusy
        } else {
            resolvedIdle = resolvedActive == 0
        }
        return ServiceActivity(
            activeCliTurns: resolvedTurns,
            pendingFollowups: resolvedFollowups,
            activeCount: resolvedActive,
            idle: resolvedIdle)
    }
}

/// `POST /internal/auth/bootstrap-ticket`: single-use local browser login link.
public struct BootstrapTicketResponse: Equatable, Sendable {
    public var url: URL
    public var expiresIn: Double?

    public init(url: URL, expiresIn: Double? = nil) {
        self.url = url
        self.expiresIn = expiresIn
    }

    public static func decode(_ body: Data) -> BootstrapTicketResponse? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let rawURL = object["url"] as? String,
              let url = URL(string: rawURL),
              url.scheme == "http",
              url.host == "127.0.0.1" else { return nil }
        if let ok = object["ok"] as? Bool, !ok { return nil }
        let expiresIn = (object["expires_in"] as? Double) ?? (object["expires_in"] as? Int).map(Double.init)
        return BootstrapTicketResponse(url: url, expiresIn: expiresIn)
    }
}

/// `GET /api/summary`: lightweight in-memory session counts, host statuses, and remote relay state.
public struct ServiceSummary: Equatable, Sendable {
    public struct RemoteSummary: Equatable, Sendable {
        public var enabled: Bool
        public var state: String
        public var reason: String?
        public var message: String?
        public var devices: Int
        public var sessions: Int
        public var pendingPairings: Int
        public var onlineSince: Double?

        public init(enabled: Bool = false, state: String = "disabled", reason: String? = nil,
                    message: String? = nil, devices: Int = 0, sessions: Int = 0,
                    pendingPairings: Int = 0, onlineSince: Double? = nil) {
            self.enabled = enabled
            self.state = state
            self.reason = reason
            self.message = message
            self.devices = devices
            self.sessions = sessions
            self.pendingPairings = pendingPairings
            self.onlineSince = onlineSince
        }
    }

    public struct UpdateSummary: Equatable, Sendable {
        public var state: String
        public var autoUpdateEnabled: Bool
        public var currentVersion: String?
        public var latestVersion: String?
        public var shellUpgradeRequired: Bool
        public var readyToApply: Bool
        public var dmgURL: String?
        public var busyReason: String?

        public init(state: String = "idle", autoUpdateEnabled: Bool = true,
                    currentVersion: String? = nil, latestVersion: String? = nil,
                    shellUpgradeRequired: Bool = false, readyToApply: Bool = false,
                    dmgURL: String? = nil, busyReason: String? = nil) {
            self.state = state
            self.autoUpdateEnabled = autoUpdateEnabled
            self.currentVersion = currentVersion
            self.latestVersion = latestVersion
            self.shellUpgradeRequired = shellUpgradeRequired
            self.readyToApply = readyToApply
            self.dmgURL = dmgURL
            self.busyReason = busyReason
        }
    }

    public var runningCount: Int
    public var needsActionCount: Int
    public var unreadCount: Int
    public var totalCount: Int
    public var codexAppConnected: Bool?
    public var codexSessions: Int?
    public var codexRunning: Int?
    public var claude: SessionsSnapshot.HostBlock?
    public var antigravity: SessionsSnapshot.HostBlock?
    public var trae: SessionsSnapshot.HostBlock?
    public var remote: RemoteSummary?
    public var update: UpdateSummary?
    public var bootedAt: Double?
    public var eventSeq: Int?

    public init(runningCount: Int = 0, needsActionCount: Int = 0, unreadCount: Int = 0, totalCount: Int = 0,
                codexAppConnected: Bool? = nil, codexSessions: Int? = nil, codexRunning: Int? = nil,
                claude: SessionsSnapshot.HostBlock? = nil, antigravity: SessionsSnapshot.HostBlock? = nil,
                trae: SessionsSnapshot.HostBlock? = nil, remote: RemoteSummary? = nil,
                update: UpdateSummary? = nil, bootedAt: Double? = nil, eventSeq: Int? = nil) {
        self.runningCount = runningCount
        self.needsActionCount = needsActionCount
        self.unreadCount = unreadCount
        self.totalCount = totalCount
        self.codexAppConnected = codexAppConnected
        self.codexSessions = codexSessions
        self.codexRunning = codexRunning
        self.claude = claude
        self.antigravity = antigravity
        self.trae = trae
        self.remote = remote
        self.update = update
        self.bootedAt = bootedAt
        self.eventSeq = eventSeq
    }

    public static func decode(_ body: Data) -> ServiceSummary? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let totalCount = object["total_count"] as? Int,
              let hosts = object["hosts"] as? [String: Any] else { return nil }
        func hostBlock(_ key: String) -> SessionsSnapshot.HostBlock? {
            guard let block = hosts[key] as? [String: Any] else { return nil }
            return SessionsSnapshot.HostBlock(
                status: block["status"] as? String,
                sessions: block["sessions"] as? Int,
                running: block["running"] as? Int,
                pluginEnabled: block["plugin_enabled"] as? Bool,
                transportMode: block["transport_mode"] as? String,
                sidecarConnected: block["sidecar_connected"] as? Bool)
        }
        let remoteBlock: RemoteSummary?
        if let rawRemote = object["remote"] as? [String: Any] {
            let onlineSince = (rawRemote["online_since"] as? Double)
                ?? (rawRemote["online_since"] as? Int).map(Double.init)
            remoteBlock = RemoteSummary(
                enabled: rawRemote["enabled"] as? Bool ?? false,
                state: rawRemote["state"] as? String ?? "disabled",
                reason: rawRemote["reason"] as? String,
                message: rawRemote["message"] as? String,
                devices: rawRemote["devices"] as? Int ?? 0,
                sessions: rawRemote["sessions"] as? Int ?? 0,
                pendingPairings: rawRemote["pending_pairings"] as? Int ?? 0,
                onlineSince: onlineSince)
        } else {
            remoteBlock = nil
        }
        let updateBlock: UpdateSummary?
        if let rawUpdate = object["update"] as? [String: Any] {
            updateBlock = UpdateSummary(
                state: rawUpdate["state"] as? String ?? "idle",
                autoUpdateEnabled: rawUpdate["auto_update_enabled"] as? Bool ?? true,
                currentVersion: rawUpdate["current_version"] as? String,
                latestVersion: rawUpdate["latest_version"] as? String,
                shellUpgradeRequired: rawUpdate["shell_upgrade_required"] as? Bool ?? false,
                readyToApply: rawUpdate["ready_to_apply"] as? Bool ?? false,
                dmgURL: rawUpdate["dmg_url"] as? String,
                busyReason: rawUpdate["busy_reason"] as? String)
        } else {
            updateBlock = nil
        }
        let codex = hosts["codex"] as? [String: Any]
        let bootedAt = (object["booted_at"] as? Double) ?? (object["booted_at"] as? Int).map(Double.init)
        return ServiceSummary(
            runningCount: object["running_count"] as? Int ?? 0,
            needsActionCount: object["needs_action_count"] as? Int ?? 0,
            unreadCount: object["unread_count"] as? Int ?? 0,
            totalCount: totalCount,
            codexAppConnected: codex?["relay_connected"] as? Bool,
            codexSessions: codex?["sessions"] as? Int,
            codexRunning: codex?["running"] as? Int,
            claude: hostBlock("claude"),
            antigravity: hostBlock("antigravity"),
            trae: hostBlock("trae"),
            remote: remoteBlock,
            update: updateBlock,
            bootedAt: bootedAt,
            eventSeq: object["event_seq"] as? Int)
    }
}
