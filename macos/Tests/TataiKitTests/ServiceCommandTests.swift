import XCTest
@testable import TataiKit

final class ServiceCommandTests: XCTestCase {
    func make(_ inherited: [String: String]) -> ServiceCommand {
        ServiceCommand.make(configuration: Fixtures.configuration(), inheritedEnvironment: inherited, home: Fixtures.home)
    }

    func testCommandLineIsInterpreterPlusServerScriptOnly() {
        let command = make([:])
        XCTAssertEqual(command.executable.path, "/usr/bin/python3")
        // service_control._python_server_command accepts exactly `python… <root>/scripts/server.py`.
        XCTAssertEqual(command.arguments, ["/tmp/tatai-tests/repo/scripts/server.py"])
        XCTAssertEqual(command.workingDirectory.path, "/tmp/tatai-tests/repo")
        XCTAssertEqual(command.logFile.path, "/tmp/tatai-tests/data/server.log")
    }

    func testEnvironmentPointsTheServiceAtThisConfiguration() {
        let identity = AppIdentity.current
        let command = make(["HOME": "/Users/someone", "LANG": "zh_CN.UTF-8"])
        XCTAssertEqual(command.environment[identity.dataDirectoryEnvironmentVariable], "/tmp/tatai-tests/data")
        XCTAssertEqual(command.environment["PLUGIN_DATA"], "/tmp/tatai-tests/data")
        XCTAssertEqual(command.environment[identity.portEnvironmentVariable], "50650")
        XCTAssertEqual(command.environment["PYTHONDONTWRITEBYTECODE"], "1")
        XCTAssertEqual(command.environment["HOME"], "/Users/someone")
        XCTAssertEqual(command.environment["LANG"], "zh_CN.UTF-8")
    }

    func testInheritedBoardAndHostVariablesAreDropped() {
        let identity = AppIdentity.current
        let command = make([
            "SESSION_BOARD_CLI_RUNNER": "1", "SESSION_BOARD_ROOT_SESSION": "abc", "BOARD_DATA_DIR": "/prod",
            "BOARD_PORT": "50544", "TATAI_DATA_DIR": "/prod-tatai", "TATAI_PORT": "50544",
            "PLUGIN_DATA": "/prod", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SSE_PORT": "1", "CLAUDE_EFFORT": "high", "PYTHONPATH": "/evil", "PYTHONHOME": "/evil",
            "TATAI_DEV_REPO": "/src", "KEEP_ME": "yes",
        ])
        for name in ["SESSION_BOARD_CLI_RUNNER", "SESSION_BOARD_ROOT_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                     "CLAUDE_CODE_SSE_PORT", "CLAUDE_EFFORT", "PYTHONPATH", "PYTHONHOME", "TATAI_DEV_REPO"] {
            XCTAssertNil(command.environment[name], name)
        }
        XCTAssertEqual(command.environment[identity.dataDirectoryEnvironmentVariable], "/tmp/tatai-tests/data")
        XCTAssertEqual(command.environment[identity.portEnvironmentVariable], "50650")
        XCTAssertEqual(command.environment["KEEP_ME"], "yes")
    }

    func testPathKeepsInheritedOrderAndAddsHostCLILocations() {
        let command = make(["PATH": "/custom/bin:/usr/bin::/custom/bin"])
        let path = command.environment["PATH"]!.split(separator: ":").map(String.init)
        XCTAssertEqual(path.first, "/custom/bin")
        XCTAssertEqual(path.count, Set(path).count, "no duplicates")
        for directory in [
            "/opt/homebrew/bin", "/usr/local/bin",
            "/tmp/tatai-tests/home/.local/bin",
            "/tmp/tatai-tests/home/.volta/bin",
            "/tmp/tatai-tests/home/.cargo/bin",
            "/usr/bin", "/bin",
        ] {
            XCTAssertTrue(path.contains(directory), directory)
        }
    }

    func testTranslocatedFlagPropagatesToEnvironmentWhenHookRegistrationDisallowed() {
        let disallowed = ServiceCommand.make(
            configuration: Fixtures.configuration(),
            inheritedEnvironment: [:],
            home: Fixtures.home,
            allowHookRegistration: false
        )
        XCTAssertEqual(disallowed.environment["TATAI_ALLOW_HOOK_REGISTRATION"], "0")
        let allowed = ServiceCommand.make(
            configuration: Fixtures.configuration(),
            inheritedEnvironment: [:],
            home: Fixtures.home,
            allowHookRegistration: true
        )
        XCTAssertNil(allowed.environment["TATAI_ALLOW_HOOK_REGISTRATION"])
    }
}
