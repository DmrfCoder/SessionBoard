import Foundation

/// Every user-visible string of the menu bar app, in one place so a later
/// task can move them into a localization table (product plan section 6).
/// Identifiers and log lines stay English; only what people read is here.
public enum L10n {
    // Status line at the top of the menu.
    public static let statusStarting = "后台服务正在启动…"
    public static let statusRunning = "运行中"
    public static let statusStopping = "后台服务正在停止…"
    public static let statusPaused = "已暂停：后台服务已停止"
    public static let statusNotStarted = "后台服务未启动"
    public static func statusRestarting(inSeconds seconds: Int) -> String {
        "后台服务意外退出，\(seconds) 秒后重启"
    }
    public static func statusUnread(_ count: Int) -> String { "\(count) 个会话有新回复" }
    public static func statusAttention(_ count: Int) -> String { "\(count) 个会话需要你处理" }
    public static func statusRunningSessions(_ count: Int) -> String { "\(count) 个会话正在执行" }
    public static let statusSnapshotUnavailable = "暂时读不到会话状态"
    public static let statusRolledBackFromUpgrade = "更新后的服务未能启动，已回到上一版本"

    // App location / Gatekeeper App Translocation warnings.
    public static let locationTranslocatedWarning = "请将应用移到“应用程序”文件夹（当前位于临时路径，已禁止登记宿主钩子）"
    public static let locationOutsideApplicationsWarning = "建议将应用移到“应用程序”文件夹"

    // Active-turn confirmation prompts (pause / quit).
    public static func activityInterruptTitle(action: ServiceInterruptAction, count: Int) -> String {
        let verb = action == .quit ? "退出" : "暂停"
        return "有 \(count) 个回合正在执行，现在\(verb)会中断它们"
    }
    public static let activityInterruptDetail = "继续操作会中止正在执行的看板回合和待发送追问。"
    public static let activityWaitButton = "等待结束"
    public static let activityStillQuitButton = "仍然退出"
    public static let activityStillPauseButton = "仍然暂停"

    // Failures.
    public static func failureCrashLoop(_ exits: Int) -> String {
        "后台服务连续退出 \(exits) 次，已停止重启"
    }
    public static func failurePortOccupied(_ port: Int) -> String {
        "端口 \(port) 已被其他程序占用"
    }
    public static let failureLegacyInstall = "本机已有脚本安装的看板在运行，需要先迁移"
    public static func failureConfiguration(_ detail: String) -> String { "配置有误：\(detail)" }
    public static func failureLaunch(_ detail: String) -> String { "无法启动后台服务：\(detail)" }

    // Menu items.
    public static let menuOpenBoard = "打开看板"
    public static let menuHostsHeader = "宿主连接"
    public static let menuPause = "暂停"
    public static let menuResume = "恢复"
    public static let menuRetry = "重试"
    public static let menuLaunchAtLogin = "登录时自动打开"
    public static let menuSettings = "设置…"
    public static let menuCheckForUpdates = "检查更新…"
    public static let menuDownloadInstaller = "下载最新安装包…"
    public static func menuUpdateShellRequired(_ version: String) -> String {
        version.isEmpty ? "发现新版本，需下载最新安装包" : "发现新版本 v\(version)，需下载最新安装包"
    }
    public static func menuUpdateReady(_ version: String) -> String {
        version.isEmpty ? "新版本已就绪，空闲时自动重启升级" : "新版本 v\(version) 已就绪，空闲时自动重启升级"
    }
    public static let menuUpdateRestarting = "正在切换至新版本…"
    public static func menuQuit(_ appName: String) -> String { "退出 \(appName)" }
    public static let menuDevelopmentBadge = "开发模式"

    // Host rows.
    public static let hostCodex = "Codex"
    public static let hostClaude = "Claude"
    public static let hostAntigravity = "Antigravity"
    public static let hostTrae = "TRAE"
    public static let hostStateUnknown = "状态未知"
    public static let hostNotConnected = "未接入"
    public static let hostCodexAppConnected = "桌面端已连接"
    public static let hostCodexAppDisconnected = "桌面端未连接"
    public static let hostPluginEnabledNoSessions = "插件已启用，暂无会话"
    public static func hostObserving(_ sessions: Int) -> String { "已接入，\(sessions) 个会话" }
    public static let hostAppBridgeConnected = "原会话直连已连接"
    public static let hostAppBridgeDisconnected = "原会话直连未连接"
    public static func hostRow(_ host: String, _ state: String) -> String { "\(host)：\(state)" }
}
