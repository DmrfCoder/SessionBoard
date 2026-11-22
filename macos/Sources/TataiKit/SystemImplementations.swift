import Foundation

/// Real child processes through Foundation's `Process`.
@MainActor
public final class SystemProcessLauncher: ProcessLauncher {
    public init() {}

    public func launch(_ command: ServiceCommand) throws -> ManagedProcess {
        let process = Process()
        process.executableURL = command.executable
        process.arguments = command.arguments
        process.environment = command.environment
        process.currentDirectoryURL = command.workingDirectory
        process.standardInput = FileHandle.nullDevice
        let log = try Self.appendHandle(command.logFile)
        process.standardOutput = log
        process.standardError = log
        try process.run()
        try? log.close()  // the child holds its own copy
        return ChildProcess(process)
    }

    public func attach(pid: Int32) -> ManagedProcess? {
        let handle = AttachedProcess(pid: pid)
        return handle.exitStatus == nil ? handle : nil
    }

    /// Append-only, owner-only log file handle.
    public static func appendHandle(_ url: URL) throws -> FileHandle {
        let fd = open(url.path, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw CocoaError(.fileWriteUnknown, userInfo: [NSFilePathErrorKey: url.path])
        }
        return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    }
}

@MainActor
final class ChildProcess: ManagedProcess {
    private let process: Process
    init(_ process: Process) { self.process = process }
    var pid: Int32 { process.processIdentifier }
    var exitStatus: Int32? { process.isRunning ? nil : process.terminationStatus }
    func send(signal: Int32) {
        if process.isRunning { kill(process.processIdentifier, signal) }
    }
}

/// A service started by an earlier run of the app; only signals and liveness.
@MainActor
final class AttachedProcess: ManagedProcess {
    let pid: Int32
    init(pid: Int32) { self.pid = pid }
    var exitStatus: Int32? {
        if kill(pid, 0) == 0 || errno == EPERM { return nil }
        return -1
    }
    func send(signal: Int32) { kill(pid, signal) }
}

/// GET requests to 127.0.0.1 with the board token from the data directory.
@MainActor
public final class URLSessionBoardClient: BoardHTTPClient {
    private let base: URL
    private let tokenFile: URL
    private let session: URLSession

    public init(port: Int, tokenFile: URL, timeout: TimeInterval = 2) {
        base = URL(string: "http://127.0.0.1:\(port)")!
        self.tokenFile = tokenFile
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = timeout
        configuration.timeoutIntervalForResource = timeout
        configuration.connectionProxyDictionary = [:]  // never route 127.0.0.1 through a system proxy
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.httpShouldSetCookies = false
        session = URLSession(configuration: configuration)
    }

    public func get(_ pathAndQuery: String) async throws -> HTTPResponse {
        guard let url = URL(string: pathAndQuery, relativeTo: base) else {
            throw BoardHTTPError.unreachable("bad path " + pathAndQuery)
        }
        var request = URLRequest(url: url)
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let token = try? String(contentsOf: tokenFile, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines), !token.isEmpty {
            request.setValue(token, forHTTPHeaderField: "X-Board-Token")
        }
        do {
            let (data, response) = try await session.data(for: request)
            return HTTPResponse(status: (response as? HTTPURLResponse)?.statusCode ?? 0, body: data)
        } catch {
            throw BoardHTTPError.unreachable(error.localizedDescription)
        }
    }
}
