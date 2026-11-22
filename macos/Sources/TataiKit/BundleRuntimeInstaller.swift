import Foundation

/// Result of syncing `.app/Contents/Resources/{payload,python}` into `<dataDir>/runtime/`.
public struct InstalledRuntime: Equatable, Sendable {
    public var pythonExecutable: URL
    public var runtimeRoot: URL
    public var version: String
    public var contentHash: String
    public var pythonHash: String
    public var upgraded: Bool
    public var reportDirectory: URL?
    public var paused: Bool
    public var previousReleaseRoot: URL?

    public init(pythonExecutable: URL, runtimeRoot: URL, version: String, contentHash: String,
                pythonHash: String, upgraded: Bool = false, reportDirectory: URL? = nil,
                paused: Bool = false, previousReleaseRoot: URL? = nil) {
        self.pythonExecutable = pythonExecutable
        self.runtimeRoot = runtimeRoot
        self.version = version
        self.contentHash = contentHash
        self.pythonHash = pythonHash
        self.upgraded = upgraded
        self.reportDirectory = reportDirectory
        self.paused = paused
        self.previousReleaseRoot = previousReleaseRoot
    }
}

/// Result of rolling back `<dataDir>/runtime/` after a failed upgrade launch.
public struct RollbackResult: Equatable, Sendable {
    public var pythonExecutable: URL
    public var runtimeRoot: URL
    public var version: String
    public var contentHash: String
    public var pythonHash: String
    public var reportDirectory: URL?

    public init(pythonExecutable: URL, runtimeRoot: URL, version: String, contentHash: String,
                pythonHash: String, reportDirectory: URL? = nil) {
        self.pythonExecutable = pythonExecutable
        self.runtimeRoot = runtimeRoot
        self.version = version
        self.contentHash = contentHash
        self.pythonHash = pythonHash
        self.reportDirectory = reportDirectory
    }
}

public enum BundleInstallError: Error, Equatable, CustomStringConvertible {
    case missingBundleResources
    case missingPayloadManifest(String)
    case missingBundlePython(String)
    case installerFailed(Int32, String)
    case invalidInstallerOutput(String)
    case missingInterpreterFile(String)

    public var description: String {
        switch self {
        case .missingBundleResources: return "bundle Resources directory is unavailable"
        case .missingPayloadManifest(let path): return "missing payload/manifest.json at " + path
        case .missingBundlePython(let path): return "missing bundled python interpreter at " + path
        case .installerFailed(let code, let detail): return "runtime installer exited \(code): \(detail)"
        case .invalidInstallerOutput(let detail): return "invalid runtime installer output: \(detail)"
        case .missingInterpreterFile(let path): return "runtime/interpreter missing or empty at " + path
        }
    }
}

/// Syncs bundled resources to `<dataDir>/runtime/` and rolls back failed upgrades.
@MainActor
public protocol BundleRuntimeInstalling: AnyObject {
    func syncFromBundle(configuration: RuntimeConfiguration, appVersion: String) throws -> InstalledRuntime
    func rollback(dataDirectory: URL, reportDirectory: URL?, bundleResourcesDirectory: URL, bundlePython: URL) throws -> RollbackResult
}

/// Reads the single-line interpreter path persisted at `<dataDir>/runtime/interpreter`.
public enum InstalledRuntimeLocator {
    public static func readInterpreter(dataDirectory: URL) -> URL? {
        let interpFile = dataDirectory.appendingPathComponent("runtime/interpreter")
        let fd = open(interpFile.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else { return nil }
        guard let data = try? FileHandle(fileDescriptor: fd, closeOnDealloc: false).readToEnd(),
              let raw = String(data: data, encoding: .utf8) else { return nil }
        let lines = raw.split(whereSeparator: \.isNewline)
        guard lines.count == 1 else { return nil }
        let line = String(lines[0]).trimmingCharacters(in: .whitespacesAndNewlines)
        guard line.hasPrefix("/") else { return nil }
        return URL(fileURLWithPath: line)
    }
}

/// Invokes `<bundlePython> -B -m tatai.install.cli` as a clean subprocess with `PYTHONPATH=<bundleResources>/payload`.
@MainActor
public final class SubprocessBundleRuntimeInstaller: BundleRuntimeInstalling {
    private let inheritedEnvironment: [String: String]
    private let home: URL

    public init(inheritedEnvironment: [String: String] = ProcessInfo.processInfo.environment,
                home: URL = FileManager.default.homeDirectoryForCurrentUser) {
        self.inheritedEnvironment = inheritedEnvironment
        self.home = home
    }

    public func syncFromBundle(configuration: RuntimeConfiguration, appVersion: String) throws -> InstalledRuntime {
        guard let resources = configuration.bundleResourcesDirectory else {
            throw BundleInstallError.missingBundleResources
        }
        let manifest = resources.appendingPathComponent("payload/manifest.json")
        guard FileManager.default.fileExists(atPath: manifest.path) else {
            throw BundleInstallError.missingPayloadManifest(manifest.path)
        }
        let bundlePython = resources.appendingPathComponent("python/bin/python3")
        guard FileManager.default.isExecutableFile(atPath: bundlePython.path) else {
            throw BundleInstallError.missingBundlePython(bundlePython.path)
        }
        let payload = try runCLI(
            bundlePython: bundlePython,
            bundleResources: resources,
            arguments: [
                "install-from-bundle",
                "--bundle-resources", resources.path,
                "--data-dir", configuration.dataDirectory.path,
                "--bundle-id", configuration.identity.bundleIdentifier,
                "--installed-by", appVersion,
            ]
        )
        guard let releaseRootPath = payload["release_root"] as? String,
              let version = payload["version"] as? String,
              let contentHash = payload["content_hash"] as? String,
              let pythonHash = payload["python_hash"] as? String else {
            throw BundleInstallError.invalidInstallerOutput("missing release fields")
        }
        let pythonPath: URL
        if let fromFile = InstalledRuntimeLocator.readInterpreter(dataDirectory: configuration.dataDirectory) {
            pythonPath = fromFile
        } else if let rawPy = payload["python"] as? String, rawPy.hasPrefix("/") {
            pythonPath = URL(fileURLWithPath: rawPy)
        } else {
            throw BundleInstallError.missingInterpreterFile(configuration.interpreterFile.path)
        }
        let reportDir = (payload["report_dir"] as? String).map { URL(fileURLWithPath: $0, isDirectory: true) }
        let prevRoot = (payload["previous_release_root"] as? String).map { URL(fileURLWithPath: $0, isDirectory: true) }
        return InstalledRuntime(
            pythonExecutable: pythonPath,
            runtimeRoot: URL(fileURLWithPath: releaseRootPath, isDirectory: true),
            version: version,
            contentHash: contentHash,
            pythonHash: pythonHash,
            upgraded: payload["upgraded"] as? Bool ?? false,
            reportDirectory: reportDir,
            paused: payload["paused"] as? Bool ?? false,
            previousReleaseRoot: prevRoot
        )
    }

    public func rollback(dataDirectory: URL, reportDirectory: URL?, bundleResourcesDirectory: URL,
                         bundlePython: URL) throws -> RollbackResult {
        guard FileManager.default.isExecutableFile(atPath: bundlePython.path) else {
            throw BundleInstallError.missingBundlePython(bundlePython.path)
        }
        var args = ["rollback", "--data-dir", dataDirectory.path]
        if let reportDirectory {
            args.append(contentsOf: ["--report-dir", reportDirectory.path])
        }
        let payload = try runCLI(bundlePython: bundlePython, bundleResources: bundleResourcesDirectory, arguments: args)
        guard let releaseRootPath = payload["release_root"] as? String,
              let version = payload["version"] as? String,
              let contentHash = payload["content_hash"] as? String,
              let pythonHash = payload["python_hash"] as? String else {
            throw BundleInstallError.invalidInstallerOutput("missing rollback fields")
        }
        let pythonPath: URL
        if let fromFile = InstalledRuntimeLocator.readInterpreter(dataDirectory: dataDirectory) {
            pythonPath = fromFile
        } else if let rawPy = payload["python"] as? String, rawPy.hasPrefix("/") {
            pythonPath = URL(fileURLWithPath: rawPy)
        } else {
            throw BundleInstallError.missingInterpreterFile(dataDirectory.appendingPathComponent("runtime/interpreter").path)
        }
        let reportDir = (payload["report_dir"] as? String).map { URL(fileURLWithPath: $0, isDirectory: true) }
        return RollbackResult(
            pythonExecutable: pythonPath,
            runtimeRoot: URL(fileURLWithPath: releaseRootPath, isDirectory: true),
            version: version,
            contentHash: contentHash,
            pythonHash: pythonHash,
            reportDirectory: reportDir
        )
    }

    private func runCLI(bundlePython: URL, bundleResources: URL, arguments: [String]) throws -> [String: Any] {
        let payloadDir = bundleResources.appendingPathComponent("payload", isDirectory: true)
        var env = inheritedEnvironment.filter { key, _ in
            !ServiceCommand.strippedVariables.contains(key)
                && !key.hasPrefix("PYTHON")
                && !key.hasPrefix(AppIdentity.current.developmentEnvironmentPrefix)
                && !key.hasPrefix("CLAUDE_CODE_")
        }
        env["PYTHONPATH"] = payloadDir.path
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        if env["HOME"] == nil { env["HOME"] = home.path }
        if env["LANG"] == nil { env["LANG"] = "en_US.UTF-8" }

        let process = Process()
        process.executableURL = bundlePython
        process.arguments = ["-B", "-m", "tatai.install.cli"] + arguments
        process.environment = env
        process.currentDirectoryURL = payloadDir
        process.standardInput = FileHandle.nullDevice
        let outPipe = Pipe()
        let errPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = errPipe

        try process.run()
        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()

        let outText = String(data: outData, encoding: .utf8) ?? ""
        let errText = String(data: errData, encoding: .utf8) ?? ""
        guard process.terminationStatus == 0 else {
            let detail = (errText.isEmpty ? outText : errText).trimmingCharacters(in: .whitespacesAndNewlines)
            throw BundleInstallError.installerFailed(process.terminationStatus, String(detail.suffix(600)))
        }
        guard let object = try? JSONSerialization.jsonObject(with: outData) as? [String: Any],
              object["ok"] as? Bool == true else {
            throw BundleInstallError.invalidInstallerOutput(String(outText.prefix(500)))
        }
        return object
    }
}
