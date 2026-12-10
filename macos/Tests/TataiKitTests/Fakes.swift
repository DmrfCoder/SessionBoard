import Foundation
@testable import TataiKit

// Test doubles: no real process, port or file outside a temporary directory is touched.

@MainActor
final class FakeClock: SupervisorClock {
    var now: TimeInterval = 1000
    func advance(_ seconds: TimeInterval) { now += seconds }
}

@MainActor
final class FakeProcess: ManagedProcess {
    let pid: Int32
    var exitStatus: Int32?
    var signals: [Int32] = []
    /// Exit as soon as this signal arrives (nil: ignore every signal).
    var exitsOn: Set<Int32> = [SIGTERM, SIGKILL]

    init(pid: Int32) { self.pid = pid }

    func send(signal: Int32) {
        signals.append(signal)
        if exitsOn.contains(signal), exitStatus == nil {
            exitStatus = signal == SIGKILL ? 137 : 143
        }
    }
}

struct LaunchRefused: Error {}

@MainActor
final class FakeLauncher: ProcessLauncher {
    var launched: [ServiceCommand] = []
    var processes: [FakeProcess] = []
    var nextPID: Int32 = 4000
    var refuse = false
    /// Processes found by `attach(pid:)`.
    var running: [Int32: FakeProcess] = [:]
    var attached: [Int32] = []

    func launch(_ command: ServiceCommand) throws -> ManagedProcess {
        if refuse { throw LaunchRefused() }
        launched.append(command)
        nextPID += 1
        let process = FakeProcess(pid: nextPID)
        processes.append(process)
        return process
    }

    func attach(pid: Int32) -> ManagedProcess? {
        attached.append(pid)
        return running[pid]
    }

    var last: FakeProcess { processes.last! }
}

@MainActor
final class FakeHTTP: BoardHTTPClient {
    /// Answers by path; nil means connection refused.
    var responder: (String) -> HTTPResponse? = { _ in nil }
    /// Optional POST responder; falls back to `responder` when nil.
    var postResponder: ((String, Data?) -> HTTPResponse?)?
    /// Runs while a request is "in flight", before the answer is returned.
    var duringRequest: (() -> Void)?
    var requests: [String] = []
    var postRequests: [(String, Data?)] = []

    func get(_ pathAndQuery: String) async throws -> HTTPResponse {
        requests.append(pathAndQuery)
        duringRequest?()
        guard let response = responder(pathAndQuery) else { throw BoardHTTPError.unreachable("refused") }
        return response
    }

    func post(_ pathAndQuery: String, body: Data?) async throws -> HTTPResponse {
        postRequests.append((pathAndQuery, body))
        duringRequest?()
        let response = postResponder?(pathAndQuery, body) ?? responder(pathAndQuery)
        guard let response else { throw BoardHTTPError.unreachable("refused") }
        return response
    }
}

enum Fixtures {
    static let repository = URL(fileURLWithPath: "/tmp/tatai-tests/repo", isDirectory: true)
    static let dataDirectory = URL(fileURLWithPath: "/tmp/tatai-tests/data", isDirectory: true)
    static let home = URL(fileURLWithPath: "/tmp/tatai-tests/home", isDirectory: true)

    static func configuration(port: Int = 50650) -> RuntimeConfiguration {
        RuntimeConfiguration(
            mode: .development, identity: .current,
            pythonExecutable: URL(fileURLWithPath: "/usr/bin/python3"),
            runtimeRoot: repository, dataDirectory: dataDirectory, port: port)
    }

    static func health(pid: Int32, service: String = AppIdentity.current.serviceName,
                       root: String = repository.path, data: String = dataDirectory.path) -> HTTPResponse {
        healthResponse(status: 200, pid: pid, service: service, root: root, data: data, error: nil)
    }

    static func unhealthy(pid: Int32, service: String = AppIdentity.current.serviceName,
                          root: String = repository.path, data: String? = dataDirectory.path,
                          error: String? = "board_lock_timeout") -> HTTPResponse {
        healthResponse(status: 503, pid: pid, service: service, root: root, data: data, error: error)
    }

    private static func healthResponse(status: Int, pid: Int32, service: String, root: String, data: String?,
                                       error: String?) -> HTTPResponse {
        var runtime: [String: Any] = [
            "version": String(repeating: "a", count: 64), "root": root, "pid": Int(pid),
            "python": "/usr/bin/python3",
        ]
        runtime["data_dir"] = data
        var body: [String: Any] = ["service": service, "pid": Int(pid), "runtime": runtime]
        body["error"] = error
        if status == 200 {
            body["booted_at"] = 1
            body["observed_since"] = 1
        }
        return HTTPResponse(status: status, body: try! JSONSerialization.data(withJSONObject: body))
    }
}
