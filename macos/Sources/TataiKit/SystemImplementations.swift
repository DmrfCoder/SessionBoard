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
        // The exit is recorded from Foundation's own monitoring queue, so it is
        // seen whatever mode the main run loop is in.
        let exit = ExitRecord()
        process.terminationHandler = { finished in exit.record(finished.terminationStatus) }
        try process.run()
        try? log.close()  // the child holds its own copy
        return ChildProcess(process, exit: exit)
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

/// Exit status written by the termination handler, read on the main actor.
final class ExitRecord: @unchecked Sendable {
    private let lock = NSLock()
    private var status: Int32?

    func record(_ value: Int32) {
        lock.lock()
        status = value
        lock.unlock()
    }

    var value: Int32? {
        lock.lock()
        defer { lock.unlock() }
        return status
    }
}

@MainActor
final class ChildProcess: ManagedProcess {
    let pid: Int32
    private let process: Process
    private let exit: ExitRecord

    init(_ process: Process, exit: ExitRecord) {
        self.process = process
        self.exit = exit
        pid = process.processIdentifier
    }

    var exitStatus: Int32? { exit.value }

    func send(signal: Int32) {
        // Never signal a PID after its exit was seen: it may belong to someone else by now.
        if exit.value == nil { kill(pid, signal) }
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

    // Leave time for the server's 2s lock probe to return HTTP 503 within the 5s health interval.
    public init(port: Int, tokenFile: URL, timeout: TimeInterval = 4) {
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
        try await send(method: "GET", pathAndQuery: pathAndQuery, body: nil)
    }

    public func post(_ pathAndQuery: String, body: Data?) async throws -> HTTPResponse {
        try await send(method: "POST", pathAndQuery: pathAndQuery, body: body)
    }

    private func send(method: String, pathAndQuery: String, body: Data?) async throws -> HTTPResponse {
        guard let url = URL(string: pathAndQuery, relativeTo: base) else {
            throw BoardHTTPError.unreachable("bad path " + pathAndQuery)
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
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
