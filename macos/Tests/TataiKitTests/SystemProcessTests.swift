import XCTest
@testable import TataiKit

/// The real launcher, with harmless `/bin/sh` and `/bin/sleep` children (never the board service).
@MainActor
final class SystemProcessTests: XCTestCase {
    func temporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("tatai-process-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }
        return directory
    }

    func command(_ executable: String, _ arguments: [String], in directory: URL) -> ServiceCommand {
        ServiceCommand(executable: URL(fileURLWithPath: executable), arguments: arguments,
                       environment: ["PATH": "/usr/bin:/bin", "MARK": "from-test"], workingDirectory: directory,
                       logFile: directory.appendingPathComponent("child.log"))
    }

    func waitForExit(_ process: ManagedProcess, timeout: TimeInterval = 10) async -> Int32? {
        let deadline = Date().addingTimeInterval(timeout)
        while process.exitStatus == nil && Date() < deadline {
            try? await Task.sleep(nanoseconds: 20_000_000)
        }
        return process.exitStatus
    }

    func testExitStatusEnvironmentAndLogAreSeen() async throws {
        let directory = try temporaryDirectory()
        let launcher = SystemProcessLauncher()
        let process = try launcher.launch(command("/bin/sh", ["-c", "echo \"$MARK $(pwd -P)\"; exit 3"], in: directory))
        XCTAssertGreaterThan(process.pid, 0)
        let status = await waitForExit(process)
        XCTAssertEqual(status, 3)
        let log = try String(contentsOf: directory.appendingPathComponent("child.log"), encoding: .utf8)
        XCTAssertTrue(log.hasPrefix("from-test /") && log.hasSuffix("\n"), log)
        let workingDirectory = String(log.dropFirst("from-test ".count).dropLast())
        XCTAssertTrue(RuntimeConfiguration.samePath(workingDirectory, directory), workingDirectory)
        let attributes = try FileManager.default.attributesOfItem(atPath: directory.appendingPathComponent("child.log").path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        XCTAssertNil(launcher.attach(pid: process.pid), "a reaped child cannot be attached")
    }

    func testTerminateSignalStopsTheChild() async throws {
        let directory = try temporaryDirectory()
        let launcher = SystemProcessLauncher()
        let process = try launcher.launch(command("/bin/sleep", ["30"], in: directory))
        XCTAssertNil(process.exitStatus)
        let attached = try XCTUnwrap(launcher.attach(pid: process.pid))
        XCTAssertNil(attached.exitStatus)
        process.send(signal: SIGTERM)
        let status = await waitForExit(process)
        XCTAssertEqual(status, SIGTERM)
        XCTAssertNotNil(attached.exitStatus)
    }

    func testMissingInterpreterThrows() throws {
        let directory = try temporaryDirectory()
        XCTAssertThrowsError(try SystemProcessLauncher().launch(command(directory.appendingPathComponent("nope").path, [], in: directory)))
    }
}
