import Foundation

/// The menu bar icon's state, most urgent first when several apply.
public enum StatusIndicator: Equatable, Sendable {
    case error
    case paused
    case starting
    /// Sessions waiting for an answer or an approval.
    case attention(Int)
    /// Sessions with a reply the user has not seen.
    case unread(Int)
    case running

    /// SF Symbol drawn as a template image in the status bar.
    public var symbolName: String {
        switch self {
        case .error: return "exclamationmark.triangle"
        case .paused: return "pause.circle"
        case .starting: return "antenna.radiowaves.left.and.right.slash"
        case .attention: return "exclamationmark.bubble"
        case .unread: return "bubble.left"
        case .running: return "antenna.radiowaves.left.and.right"
        }
    }

    /// Short text shown next to the icon; nil for none.
    public var badge: String? {
        switch self {
        case .attention(let count), .unread(let count):
            return count > 99 ? "99+" : String(count)
        default:
            return nil
        }
    }
}

public enum HostKind: String, CaseIterable, Sendable {
    case codex, claude, antigravity, trae

    public var title: String {
        switch self {
        case .codex: return L10n.hostCodex
        case .claude: return L10n.hostClaude
        case .antigravity: return L10n.hostAntigravity
        case .trae: return L10n.hostTrae
        }
    }
}

public struct HostConnection: Equatable, Sendable {
    public enum Level: Equatable, Sendable { case connected, partial, notConnected, unknown }
    public var host: HostKind
    public var level: Level
    public var detail: String

    public var menuTitle: String { L10n.hostRow(host.title, detail) }
}

public enum MenuAction: String, Equatable, Sendable {
    case openBoard, pause, resume, retry, toggleLaunchAtLogin, settings, checkForUpdates, quit
}

public enum MenuEntry: Equatable, Sendable {
    /// Disabled line of text.
    case info(String)
    case action(MenuAction, String, enabled: Bool)
    case toggle(MenuAction, String, isOn: Bool, enabled: Bool)
    case separator
}

public struct MenuContent: Equatable, Sendable {
    public var indicator: StatusIndicator
    public var statusLine: String
    public var hosts: [HostConnection]
    public var entries: [MenuEntry]
}

/// Inputs to the menu besides the service's own answers.
public struct MenuEnvironment: Equatable, Sendable {
    public var appName: String
    public var mode: RunMode
    public var launchAtLoginSupported: Bool
    public var launchAtLoginEnabled: Bool
    public var updatesAvailable: Bool
    public var now: TimeInterval

    public init(appName: String, mode: RunMode, launchAtLoginSupported: Bool = false,
                launchAtLoginEnabled: Bool = false, updatesAvailable: Bool = false, now: TimeInterval = 0) {
        self.appName = appName
        self.mode = mode
        self.launchAtLoginSupported = launchAtLoginSupported
        self.launchAtLoginEnabled = launchAtLoginEnabled
        self.updatesAvailable = updatesAvailable
        self.now = now
    }
}

/// Folds the supervisor phase and the latest `/api/sessions` answer into what the menu shows.
public enum StatusReducer {
    public struct Counts: Equatable, Sendable {
        public var attention = 0
        public var unread = 0
        public var running = 0
    }

    public static func counts(_ snapshot: SessionsSnapshot) -> Counts {
        var counts = Counts()
        for session in snapshot.sessions where !session.archived {
            if session.needsInput || session.needsApproval { counts.attention += 1 }
            if session.unread { counts.unread += 1 }
            if session.status == "running" || session.status == "starting" { counts.running += 1 }
        }
        return counts
    }

    public static func hosts(_ snapshot: SessionsSnapshot?) -> [HostConnection] {
        guard let snapshot else {
            return HostKind.allCases.map { HostConnection(host: $0, level: .unknown, detail: L10n.hostStateUnknown) }
        }
        var rows: [HostConnection] = []
        switch snapshot.codexAppConnected {
        case .some(true): rows.append(HostConnection(host: .codex, level: .connected, detail: L10n.hostCodexAppConnected))
        case .some(false): rows.append(HostConnection(host: .codex, level: .notConnected, detail: L10n.hostCodexAppDisconnected))
        case .none: rows.append(HostConnection(host: .codex, level: .unknown, detail: L10n.hostStateUnknown))
        }
        rows.append(observedHost(.claude, snapshot.claude))
        var antigravity = observedHost(.antigravity, snapshot.antigravity)
        if let block = snapshot.antigravity, block.transportMode == "app", antigravity.level == .connected,
           let sidecar = block.sidecarConnected {
            antigravity.detail += "，" + (sidecar ? L10n.hostAppBridgeConnected : L10n.hostAppBridgeDisconnected)
            if !sidecar { antigravity.level = .partial }
        }
        rows.append(antigravity)
        rows.append(observedHost(.trae, snapshot.trae))
        return rows
    }

    private static func observedHost(_ host: HostKind, _ block: SessionsSnapshot.HostBlock?) -> HostConnection {
        guard let block, let status = block.status else {
            return HostConnection(host: host, level: .unknown, detail: L10n.hostStateUnknown)
        }
        switch status {
        case "hooks_observed":
            return HostConnection(host: host, level: .connected, detail: L10n.hostObserving(block.sessions ?? 0))
        case "plugin_enabled":
            return HostConnection(host: host, level: .partial, detail: L10n.hostPluginEnabledNoSessions)
        case "not_connected":
            return HostConnection(host: host, level: .notConnected, detail: L10n.hostNotConnected)
        default:
            return HostConnection(host: host, level: .unknown, detail: L10n.hostStateUnknown)
        }
    }

    public static func failureText(_ failure: SupervisorFailure) -> String {
        switch failure {
        case .crashLoop(let exits): return L10n.failureCrashLoop(exits)
        case .portOccupied(let port, _): return L10n.failurePortOccupied(port)
        case .legacyInstallActive: return L10n.failureLegacyInstall
        case .launchFailed(let detail): return L10n.failureLaunch(detail)
        }
    }

    public static func reduce(phase: ServicePhase, snapshot: SessionsSnapshot?, environment: MenuEnvironment) -> MenuContent {
        let indicator: StatusIndicator
        let statusLine: String
        var serviceUp = false
        switch phase {
        case .failed(let failure):
            indicator = .error
            statusLine = failureText(failure)
        case .paused:
            indicator = .paused
            statusLine = L10n.statusPaused
        case .idle, .stopped:
            indicator = .paused
            statusLine = L10n.statusNotStarted
        case .probing, .starting:
            indicator = .starting
            statusLine = L10n.statusStarting
        case .stopping:
            indicator = .starting
            statusLine = L10n.statusStopping
        case .backingOff(let until, _):
            indicator = .error
            statusLine = L10n.statusRestarting(inSeconds: max(1, Int((until - environment.now).rounded(.up))))
        case .running:
            serviceUp = true
            if let snapshot {
                let counts = counts(snapshot)
                if counts.attention > 0 {
                    indicator = .attention(counts.attention)
                    statusLine = L10n.statusAttention(counts.attention)
                } else if counts.unread > 0 {
                    indicator = .unread(counts.unread)
                    statusLine = L10n.statusUnread(counts.unread)
                } else {
                    indicator = .running
                    statusLine = counts.running > 0 ? L10n.statusRunningSessions(counts.running) : L10n.statusRunning
                }
            } else {
                indicator = .running
                statusLine = L10n.statusSnapshotUnavailable
            }
        }

        let hosts = serviceUp ? hosts(snapshot) : []
        var entries: [MenuEntry] = []
        if environment.mode == .development {
            entries.append(.info(L10n.menuDevelopmentBadge))
        }
        entries.append(.info(statusLine))
        entries.append(.separator)
        entries.append(.action(.openBoard, L10n.menuOpenBoard, enabled: serviceUp))
        if !hosts.isEmpty {
            entries.append(.separator)
            entries.append(.info(L10n.menuHostsHeader))
            entries.append(contentsOf: hosts.map { .info($0.menuTitle) })
        }
        entries.append(.separator)
        switch phase {
        case .failed:
            entries.append(.action(.retry, L10n.menuRetry, enabled: true))
        case .paused, .idle, .stopped:
            entries.append(.action(.resume, L10n.menuResume, enabled: phase == .paused))
        case .stopping:
            entries.append(.action(.pause, L10n.menuPause, enabled: false))
        default:
            entries.append(.action(.pause, L10n.menuPause, enabled: true))
        }
        entries.append(.toggle(.toggleLaunchAtLogin, L10n.menuLaunchAtLogin,
                               isOn: environment.launchAtLoginEnabled, enabled: environment.launchAtLoginSupported))
        entries.append(.action(.settings, L10n.menuSettings, enabled: serviceUp))
        entries.append(.action(.checkForUpdates, L10n.menuCheckForUpdates, enabled: environment.updatesAvailable))
        entries.append(.separator)
        entries.append(.action(.quit, L10n.menuQuit(environment.appName), enabled: true))
        return MenuContent(indicator: indicator, statusLine: statusLine, hosts: hosts, entries: entries)
    }
}
