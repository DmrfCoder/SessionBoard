import Foundation

/// One launch of the board service: what the supervisor hands to the process launcher.
public struct ServiceCommand: Equatable, Sendable {
    public var executable: URL
    public var arguments: [String]
    public var environment: [String: String]
    public var workingDirectory: URL
    public var logFile: URL

    /// Variables inherited from a host or from the production board that would
    /// make the service connect to, or pose as, something it is not
    /// (agent-rules.md section 3, `CLEAN`).
    public static let strippedVariables: Set<String> = [
        "SESSION_BOARD_CLI_RUNNER", "SESSION_BOARD_ROOT_SESSION", "SESSION_BOARD_AGY_LAUNCH_ID",
        "SESSION_BOARD_DATA_DIR", "BOARD_DATA_DIR", "BOARD_PORT", "PLUGIN_DATA",
        "TATAI_CLI_RUNNER", "TATAI_ROOT_SESSION", "TATAI_AGY_LAUNCH_ID",
        "TATAI_STATUSLINE_DATA_DIR", "TATAI_DATA_DIR", "TATAI_PORT",
        "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_EFFORT",
    ]

    /// Directories a GUI app's minimal PATH lacks, where the host CLIs
    /// (`codex`, `claude`, `agy`, `node`) usually live. Appended after the
    /// inherited PATH without invoking the user's login shell (design 1.2).
    public static func fallbackPath(home: URL) -> [String] {
        ["/opt/homebrew/bin",
         "/usr/local/bin",
         home.appendingPathComponent(".local/bin").path,
         home.appendingPathComponent(".volta/bin").path,
         home.appendingPathComponent(".cargo/bin").path,
         "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    }

    /// Build the launch of `scripts/server.py` for this configuration.
    ///
    /// The arguments are exactly `[server.py]`, so the process command line is
    /// `python… <root>/scripts/server.py`: the shape service_control's
    /// `_python_server_command` accepts when a hook verifies the listener.
    public static func make(
        configuration: RuntimeConfiguration,
        inheritedEnvironment: [String: String],
        home: URL,
        allowHookRegistration: Bool = true
    ) -> ServiceCommand {
        let identity = configuration.identity
        var environment = inheritedEnvironment.filter { key, _ in
            !strippedVariables.contains(key) && !key.hasPrefix("PYTHON")
                && !key.hasPrefix(identity.developmentEnvironmentPrefix)
                && !key.hasPrefix("CLAUDE_CODE_")
        }
        let data = configuration.dataDirectory.path
        environment[identity.dataDirectoryEnvironmentVariable] = data
        environment[identity.pluginDataEnvironmentVariable] = data
        environment[identity.portEnvironmentVariable] = String(configuration.port)
        // A signed bundle is read-only: never write .pyc files next to the sources.
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PYTHONUNBUFFERED"] = "1"
        environment["TOWER_APP_MODE"] = configuration.mode.rawValue
        if let shellVersion = configuration.shellVersion, !shellVersion.isEmpty {
            environment["TOWER_APP_SHELL_VERSION"] = shellVersion
        }
        if !allowHookRegistration {
            environment["TATAI_ALLOW_HOOK_REGISTRATION"] = "0"
        }
        if environment["LANG"] == nil { environment["LANG"] = "en_US.UTF-8" }
        if environment["HOME"] == nil { environment["HOME"] = home.path }
        var path: [String] = []
        for entry in (inheritedEnvironment["PATH"] ?? "").split(separator: ":").map(String.init)
            + fallbackPath(home: home) where !entry.isEmpty && !path.contains(entry) {
            path.append(entry)
        }
        environment["PATH"] = path.joined(separator: ":")
        return ServiceCommand(
            executable: configuration.pythonExecutable,
            arguments: [configuration.serverScript.path],
            environment: environment,
            workingDirectory: configuration.runtimeRoot,
            logFile: configuration.logFile)
    }
}
