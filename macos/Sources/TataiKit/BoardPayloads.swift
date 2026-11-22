import Foundation

/// `GET /health?scope=runtime`: who answers on the port.
///
/// scripts/server.py answers `{"service", "pid", "runtime": {"version", "root",
/// "pid", "python", "data_dir"}, "booted_at", "observed_since"}`.
public struct RuntimeHealth: Equatable, Sendable {
    public var service: String
    public var pid: Int32?
    public var root: String?
    public var dataDirectory: String?
    public var version: String?

    public init(service: String, pid: Int32?, root: String?, dataDirectory: String?, version: String?) {
        self.service = service
        self.pid = pid
        self.root = root
        self.dataDirectory = dataDirectory
        self.version = version
    }

    /// nil when the body is not a board health answer at all.
    public static func decode(_ body: Data) -> RuntimeHealth? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let service = object["service"] as? String else { return nil }
        let runtime = object["runtime"] as? [String: Any] ?? [:]
        let pid = (object["pid"] as? Int) ?? (runtime["pid"] as? Int)
        return RuntimeHealth(
            service: service,
            pid: pid.flatMap { Int32(exactly: $0) },
            root: runtime["root"] as? String,
            dataDirectory: runtime["data_dir"] as? String,
            version: runtime["version"] as? String)
    }
}

/// What the supervisor concludes from one health probe.
public enum HealthVerdict: Equatable, Sendable {
    /// Our service, for this runtime root and data directory, with this PID.
    case ours(pid: Int32)
    /// Something answers on the port, but it is not this configuration's service.
    case foreign(String)
    /// Nothing answers.
    case unreachable
}

public enum HealthClassifier {
    public static func classify(status: Int, body: Data, configuration: RuntimeConfiguration) -> HealthVerdict {
        guard status == 200, let health = RuntimeHealth.decode(body) else {
            return .foreign("HTTP \(status)")
        }
        guard health.service == configuration.identity.serviceName else {
            return .foreign("service " + health.service)
        }
        guard let pid = health.pid, pid > 0 else { return .foreign("no pid") }
        guard let root = health.root, RuntimeConfiguration.samePath(root, configuration.runtimeRoot) else {
            return .foreign("runtime root " + (health.root ?? "missing"))
        }
        guard let data = health.dataDirectory, RuntimeConfiguration.samePath(data, configuration.dataDirectory) else {
            return .foreign("data directory " + (health.dataDirectory ?? "missing"))
        }
        return .ours(pid: pid)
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
        public var pluginEnabled: Bool?
        public var transportMode: String?
        public var sidecarConnected: Bool?

        public init(status: String? = nil, sessions: Int? = nil, pluginEnabled: Bool? = nil,
                    transportMode: String? = nil, sidecarConnected: Bool? = nil) {
            self.status = status
            self.sessions = sessions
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

    public init(activeCliTurns: Int = 0, pendingFollowups: Int = 0, activeCount: Int = 0, idle: Bool = true) {
        self.activeCliTurns = activeCliTurns
        self.pendingFollowups = pendingFollowups
        self.activeCount = activeCount
        self.idle = idle
    }

    public static func decode(_ body: Data) -> ServiceActivity? {
        guard let object = try? JSONSerialization.jsonObject(with: body) as? [String: Any],
              let activeCount = object["active_count"] as? Int,
              let idle = object["idle"] as? Bool else { return nil }
        return ServiceActivity(
            activeCliTurns: object["active_cli_turns"] as? Int ?? 0,
            pendingFollowups: object["pending_followups"] as? Int ?? 0,
            activeCount: activeCount,
            idle: idle)
    }
}

/// `GET /api/summary`: lightweight in-memory session counts and host statuses for the menu bar.
public struct ServiceSummary: Equatable, Sendable {
    public var runningCount: Int
    public var needsActionCount: Int
    public var unreadCount: Int
    public var totalCount: Int
    public var codexAppConnected: Bool?
    public var codexSessions: Int?
    public var claude: SessionsSnapshot.HostBlock?
    public var antigravity: SessionsSnapshot.HostBlock?
    public var trae: SessionsSnapshot.HostBlock?
    public var bootedAt: Double?
    public var eventSeq: Int?

    public init(runningCount: Int = 0, needsActionCount: Int = 0, unreadCount: Int = 0, totalCount: Int = 0,
                codexAppConnected: Bool? = nil, codexSessions: Int? = nil,
                claude: SessionsSnapshot.HostBlock? = nil, antigravity: SessionsSnapshot.HostBlock? = nil,
                trae: SessionsSnapshot.HostBlock? = nil, bootedAt: Double? = nil, eventSeq: Int? = nil) {
        self.runningCount = runningCount
        self.needsActionCount = needsActionCount
        self.unreadCount = unreadCount
        self.totalCount = totalCount
        self.codexAppConnected = codexAppConnected
        self.codexSessions = codexSessions
        self.claude = claude
        self.antigravity = antigravity
        self.trae = trae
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
                pluginEnabled: block["plugin_enabled"] as? Bool,
                transportMode: block["transport_mode"] as? String,
                sidecarConnected: block["sidecar_connected"] as? Bool)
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
            claude: hostBlock("claude"),
            antigravity: hostBlock("antigravity"),
            trae: hostBlock("trae"),
            bootedAt: bootedAt,
            eventSeq: object["event_seq"] as? Int)
    }
}
