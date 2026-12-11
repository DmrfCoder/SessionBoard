import Foundation

public enum RunMode: String, Codable, Sendable {
    /// Inside a built `.app`: bundled interpreter and payload, production data directory.
    case bundled
    /// From a repository checkout: system Python, a preview data directory and port (D11).
    case development
}

public enum ConfigurationError: Error, Equatable, CustomStringConvertible {
    case missingValue(String)
    case invalidArgument(String)
    case invalidPort(Int)
    case protectedPort(Int)
    case productionDataDirectory(String)
    case missingServerScript(String)

    public var description: String {
        switch self {
        case .missingValue(let name): return "missing value for " + name
        case .invalidArgument(let value): return "unknown or malformed argument: " + value
        case .invalidPort(let port): return "port \(port) is outside 1024-65535"
        case .protectedPort(let port): return "port \(port) belongs to the production board"
        case .productionDataDirectory(let path): return "data directory overlaps the production data directory: " + path
        case .missingServerScript(let path): return "no scripts/server.py under " + path
        }
    }
}

/// Where the service comes from and where it keeps its state, for one run of the app.
public struct RuntimeConfiguration: Codable, Equatable, Sendable {
    public var mode: RunMode
    public var identity: AppIdentity
    /// Interpreter that runs `scripts/server.py`.
    public var pythonExecutable: URL
    /// Directory holding `scripts/`, `tatai/` and `assets/`: a repository
    /// checkout in development, the runtime release in a bundled app.
    public var runtimeRoot: URL
    public var dataDirectory: URL
    public var port: Int
    /// App bundle URL when running in `.bundled` mode (nil in `.development`).
    public var bundleURL: URL?
    /// Native macOS shell version (`CFBundleShortVersionString`), used for OTA shell compatibility checks.
    public var shellVersion: String?

    public init(mode: RunMode, identity: AppIdentity, pythonExecutable: URL, runtimeRoot: URL,
                dataDirectory: URL, port: Int, bundleURL: URL? = nil, shellVersion: String? = nil) {
        self.mode = mode
        self.identity = identity
        self.pythonExecutable = pythonExecutable
        self.runtimeRoot = runtimeRoot
        self.dataDirectory = dataDirectory
        self.port = port
        self.bundleURL = bundleURL
        self.shellVersion = shellVersion
    }

    public var serverScript: URL { runtimeRoot.appendingPathComponent("scripts/server.py") }
    public var logFile: URL { dataDirectory.appendingPathComponent("server.log") }
    public var instanceLockFile: URL { dataDirectory.appendingPathComponent("menubar.lock") }
    public var tokenFile: URL { dataDirectory.appendingPathComponent("token") }
    public var serviceOwnerFile: URL { dataDirectory.appendingPathComponent("service-owner.json") }
    public var interpreterFile: URL { dataDirectory.appendingPathComponent("runtime/interpreter") }
    public var runtimeLocationFile: URL { dataDirectory.appendingPathComponent("runtime-location.json") }
    public var bundleResourcesDirectory: URL? {
        guard mode == .bundled, let bundleURL else { return nil }
        return bundleURL.appendingPathComponent("Contents/Resources", isDirectory: true)
    }
    public var boardURL: URL { URL(string: "http://127.0.0.1:\(port)/")! }

    public func withInstalledRuntime(_ installed: InstalledRuntime) -> RuntimeConfiguration {
        var copy = self
        copy.pythonExecutable = installed.pythonExecutable
        copy.runtimeRoot = installed.runtimeRoot
        return copy
    }

    public func withRolledBackRuntime(_ rollback: RollbackResult) -> RuntimeConfiguration {
        var copy = self
        copy.pythonExecutable = rollback.pythonExecutable
        copy.runtimeRoot = rollback.runtimeRoot
        return copy
    }

    public func withPendingRuntimeSwitch(_ pending: PendingRuntimeSwitch) -> RuntimeConfiguration {
        var copy = self
        copy.pythonExecutable = URL(fileURLWithPath: pending.pythonExecutable).standardizedFileURL
        copy.runtimeRoot = URL(fileURLWithPath: pending.runtimeRoot).standardizedFileURL
        return copy
    }

    /// Command line of the executable, already split from the program name.
    public struct Options: Equatable, Sendable {
        public var development = false
        public var repository: String?
        public var python: String?
        public var dataDirectory: String?
        public var port: Int?
        public var headless = false
        public var exitAfter: TimeInterval?
        public var printIdentity = false
        public var printConfiguration = false
        public var renderIconPath: String?

        public init() {}

        public static func parse(_ arguments: [String]) throws -> Options {
            var options = Options()
            var index = 0
            func value(_ name: String) throws -> String {
                index += 1
                guard index < arguments.count, !arguments[index].hasPrefix("--") else {
                    throw ConfigurationError.missingValue(name)
                }
                return arguments[index]
            }
            while index < arguments.count {
                let argument = arguments[index]
                switch argument {
                case "--dev": options.development = true
                case "--repo": options.repository = try value(argument)
                case "--python": options.python = try value(argument)
                case "--data-dir": options.dataDirectory = try value(argument)
                case "--port":
                    let raw = try value(argument)
                    guard let port = Int(raw) else { throw ConfigurationError.invalidArgument(argument + " " + raw) }
                    options.port = port
                case "--headless": options.headless = true
                case "--exit-after":
                    let raw = try value(argument)
                    guard let seconds = TimeInterval(raw), seconds > 0 else {
                        throw ConfigurationError.invalidArgument(argument + " " + raw)
                    }
                    options.exitAfter = seconds
                case "--print-identity": options.printIdentity = true
                case "--print-config": options.printConfiguration = true
                case "--render-icon": options.renderIconPath = try value(argument)
                default:
                    // AppKit and Xcode pass -NSDocumentRevisionsDebugMode YES and the like.
                    if argument.hasPrefix("-NS") || argument.hasPrefix("-Apple") {
                        index += 1
                    } else if argument.hasPrefix("-psn_") {
                        // Finder process serial number on old systems.
                    } else {
                        throw ConfigurationError.invalidArgument(argument)
                    }
                }
                index += 1
            }
            return options
        }
    }

    /// Resolve the configuration of this run.
    ///
    /// - development: chosen by `--dev` or `TATAI_DEV_REPO`; the repository
    ///   checkout runs on the system Python, with a data directory under
    ///   `$TMPDIR` and a port that is never one of the production ports.
    /// - bundled: otherwise, when running from inside an `.app`.
    public static func resolve(
        options: Options,
        environment: [String: String],
        home: URL,
        temporaryDirectory: URL,
        bundleURL: URL,
        identity: AppIdentity = .current,
        fileExists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }
    ) throws -> RuntimeConfiguration {
        let variable = { (name: String) -> String? in
            let value = environment[identity.developmentVariable(name)]
            return (value?.isEmpty ?? true) ? nil : value
        }
        let development = options.development || variable("REPO") != nil
        let configuration: RuntimeConfiguration
        if development {
            guard let repository = options.repository ?? variable("REPO") else {
                throw ConfigurationError.missingValue("--repo (or " + identity.developmentVariable("REPO") + ")")
            }
            let root = absoluteURL(repository, home: home)
            let python = options.python ?? variable("PYTHON") ?? "/usr/bin/python3"
            let data = options.dataDirectory ?? variable("DATA_DIR")
                ?? temporaryDirectory.appendingPathComponent(identity.developmentDataDirectoryName, isDirectory: true)
                    .appendingPathComponent("data", isDirectory: true).path
            let port: Int
            if let explicit = options.port {
                port = explicit
            } else if let raw = variable("PORT") {
                guard let parsed = Int(raw) else { throw ConfigurationError.invalidArgument(identity.developmentVariable("PORT") + "=" + raw) }
                port = parsed
            } else {
                port = identity.developmentPort
            }
            configuration = RuntimeConfiguration(
                mode: .development, identity: identity,
                pythonExecutable: absoluteURL(python, home: home),
                runtimeRoot: root,
                dataDirectory: absoluteURL(data, home: home),
                port: port)
            try configuration.validateDevelopment(home: home)
        } else {
            // Bundled mode starts from the bundle payload and syncs into
            // `<dataDirectory>/runtime/` before supervising the service
            // (docs/design/macos-app.md 2.2). Optional `--data-dir` / `--port`
            // flags (or the identity's data-dir/port environment variables)
            // allow isolated bundled-mode verification under $TMPDIR.
            let resources = bundleURL.appendingPathComponent("Contents/Resources", isDirectory: true)
            let data: URL
            if let explicit = options.dataDirectory {
                data = absoluteURL(explicit, home: home)
            } else if let raw = environment[identity.dataDirectoryEnvironmentVariable], !raw.isEmpty {
                data = absoluteURL(raw, home: home)
            } else {
                data = identity.productionDataDirectory(home: home)
            }
            let port: Int
            if let explicit = options.port {
                port = explicit
            } else if let raw = environment[identity.portEnvironmentVariable], !raw.isEmpty {
                guard let parsed = Int(raw) else {
                    throw ConfigurationError.invalidArgument(identity.portEnvironmentVariable + "=" + raw)
                }
                port = parsed
            } else {
                port = identity.defaultPort
            }
            guard (1024...65535).contains(port) else { throw ConfigurationError.invalidPort(port) }
            configuration = RuntimeConfiguration(
                mode: .bundled, identity: identity,
                pythonExecutable: resources.appendingPathComponent("python/bin/python3"),
                runtimeRoot: resources.appendingPathComponent("payload", isDirectory: true),
                dataDirectory: data,
                port: port,
                bundleURL: bundleURL)
        }
        guard fileExists(configuration.serverScript.path) else {
            throw ConfigurationError.missingServerScript(configuration.runtimeRoot.path)
        }
        return configuration
    }

    /// D11: a development run never shares a port or a data directory with production.
    public func validateDevelopment(home: URL) throws {
        guard (1024...65535).contains(port) else { throw ConfigurationError.invalidPort(port) }
        if identity.protectedPorts.contains(port) { throw ConfigurationError.protectedPort(port) }
        let production = Self.normalized(identity.productionDataDirectory(home: home))
        let data = Self.normalized(dataDirectory)
        if Self.contains(production, data) || Self.contains(data, production) {
            throw ConfigurationError.productionDataDirectory(dataDirectory.path)
        }
    }

    /// `~` expands to `home` (the injected one, so tests never see the real home directory).
    static func absoluteURL(_ path: String, home: URL, relativeTo base: URL? = nil) -> URL {
        var expanded = path
        if expanded == "~" {
            expanded = home.path
        } else if expanded.hasPrefix("~/") {
            expanded = home.appendingPathComponent(String(expanded.dropFirst(2))).path
        }
        if expanded.hasPrefix("/") { return URL(fileURLWithPath: expanded).standardizedFileURL }
        let directory = base ?? URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        return directory.appendingPathComponent(expanded).standardizedFileURL
    }

    /// Absolute, standardized, symlinks resolved where they exist (`/var` is `/private/var`).
    static func normalized(_ url: URL) -> [String] {
        url.standardizedFileURL.resolvingSymlinksInPath().pathComponents
    }

    static func contains(_ parent: [String], _ child: [String]) -> Bool {
        child.count >= parent.count && Array(child.prefix(parent.count)) == parent
    }

    /// Whether two paths name the same location (used to match `/health` answers).
    public static func samePath(_ lhs: String, _ rhs: URL) -> Bool {
        normalized(URL(fileURLWithPath: lhs)) == normalized(rhs)
    }

    public func jsonData() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(self)
    }
}
