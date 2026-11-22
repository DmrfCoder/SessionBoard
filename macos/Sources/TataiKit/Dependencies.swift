import Foundation

/// A running (or finished) service process the supervisor can watch and signal.
@MainActor
public protocol ManagedProcess: AnyObject {
    var pid: Int32 { get }
    /// nil while the process runs; its exit status (or -1 when unknown) afterwards.
    var exitStatus: Int32? { get }
    func send(signal: Int32)
}

/// Starts service processes. Tests inject a fake; the app uses `SystemProcessLauncher`.
@MainActor
public protocol ProcessLauncher: AnyObject {
    func launch(_ command: ServiceCommand) throws -> ManagedProcess
    /// A handle on a service that is already running (started by an earlier app
    /// run that crashed), found through `/health`. nil when it is already gone.
    func attach(pid: Int32) -> ManagedProcess?
}

public struct HTTPResponse: Equatable, Sendable {
    public var status: Int
    public var body: Data
    public init(status: Int, body: Data) {
        self.status = status
        self.body = body
    }
}

public enum BoardHTTPError: Error, Equatable {
    /// Nothing answered: connection refused, reset or timed out.
    case unreachable(String)
}

/// HTTP requests to the board on 127.0.0.1. Tests inject a fake; the app uses `URLSessionBoardClient`.
@MainActor
public protocol BoardHTTPClient: AnyObject {
    func get(_ pathAndQuery: String) async throws -> HTTPResponse
    func post(_ pathAndQuery: String, body: Data?) async throws -> HTTPResponse
}

public extension BoardHTTPClient {
    func post(_ pathAndQuery: String, body: Data?) async throws -> HTTPResponse {
        throw BoardHTTPError.unreachable("POST not implemented")
    }
}

/// Monotonic seconds. Tests move a fake clock by hand.
@MainActor
public protocol SupervisorClock: AnyObject {
    var now: TimeInterval { get }
}

@MainActor
public final class SystemClock: SupervisorClock {
    public init() {}
    public var now: TimeInterval { ProcessInfo.processInfo.systemUptime }
}
