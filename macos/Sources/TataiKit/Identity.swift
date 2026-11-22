import Foundation

/// Every name, identifier, directory and port the menu bar app is known by.
///
/// decisions.md D2: identity lives in one place. This is the Swift side of
/// `tatai/identity.py`; `IdentityTests` fails when the two disagree, so the
/// M4-7 switch changes both files and nothing else. During v1.0 development
/// the values that already exist in the Python module keep their old
/// SessionBoard values; the bundle identifier is new and provisional.
///
/// Code reads `AppIdentity.current` at the point of use. The build script
/// (`macos/scripts/build-app.sh`) reads the same values through
/// `TataiMenuBar --print-identity`, so Info.plist never spells them out.
public struct AppIdentity: Codable, Equatable, Sendable {
    /// Bundle name and executable name inside `Contents/MacOS` (identity.PRODUCT_NAME).
    public var appName: String
    /// Name people see in the menu and in Finder (identity.PRODUCT_NAME).
    public var displayName: String
    /// Provisional reverse-DNS identifier (D2: `net.jofun.tatai`).
    public var bundleIdentifier: String
    /// `service` field of the board's `/health` answer (identity.SERVICE).
    public var serviceName: String
    /// Production data directory, relative to the home directory
    /// (identity.DATA_DIR_PARENT / identity.DATA_DIR_NAME).
    public var dataDirectoryRelativePath: String
    /// Production listening port (identity.DEFAULT_PORT).
    public var defaultPort: Int
    /// Ports the production installation owns: the board, the remote gateway
    /// and the tunnel (identity.DEFAULT_PORT, GATEWAY_PORT, TUNNEL_PORT).
    /// A development run never uses any of them.
    public var protectedPorts: [Int]
    /// LaunchAgent label of the script installation (identity.LAUNCHD_LABEL).
    /// The app only checks whether its plist exists; it never loads, writes or removes it.
    public var legacyLaunchdLabel: String
    /// Environment variables the service reads (identity.ENV_DATA_DIR, ENV_PORT).
    public var dataDirectoryEnvironmentVariable: String
    public var portEnvironmentVariable: String
    /// Set alongside the data directory, as the LaunchAgent did (service_control).
    public var pluginDataEnvironmentVariable: String
    /// Prefix of the variables that configure a development run (D2: `TATAI_`).
    public var developmentEnvironmentPrefix: String
    /// Default port and data directory name of a development run: never the production values.
    public var developmentPort: Int
    public var developmentDataDirectoryName: String
    /// Minimum macOS version, written to Info.plist (LSMinimumSystemVersion).
    public var minimumSystemVersion: String

    public static let current = AppIdentity(
        appName: "SessionBoard",
        displayName: "SessionBoard",
        bundleIdentifier: "net.jofun.tatai",
        serviceName: "session-board",
        dataDirectoryRelativePath: ".codex/session-board-ui",
        defaultPort: 50544,
        protectedPorts: [50542, 50543, 50544],
        legacyLaunchdLabel: "com.codex.session-board-ui",
        dataDirectoryEnvironmentVariable: "BOARD_DATA_DIR",
        portEnvironmentVariable: "BOARD_PORT",
        pluginDataEnvironmentVariable: "PLUGIN_DATA",
        developmentEnvironmentPrefix: "TATAI_DEV_",
        developmentPort: 50650,
        developmentDataDirectoryName: "tatai-menubar-dev",
        minimumSystemVersion: "13.0"
    )

    public func productionDataDirectory(home: URL) -> URL {
        home.appendingPathComponent(dataDirectoryRelativePath, isDirectory: true)
    }

    /// `~/Library/LaunchAgents/<label>.plist` of the script installation.
    public func legacyLaunchAgentPlist(home: URL) -> URL {
        home.appendingPathComponent("Library/LaunchAgents", isDirectory: true)
            .appendingPathComponent(legacyLaunchdLabel + ".plist")
    }

    public func developmentVariable(_ name: String) -> String {
        developmentEnvironmentPrefix + name
    }

    /// JSON for the build script (sorted keys, so the output is stable).
    public func jsonData() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        return try encoder.encode(self)
    }
}
