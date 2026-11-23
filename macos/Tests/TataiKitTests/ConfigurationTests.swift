import XCTest
@testable import TataiKit

final class ConfigurationTests: XCTestCase {
    let home = URL(fileURLWithPath: "/Users/someone", isDirectory: true)
    let temporary = URL(fileURLWithPath: "/tmp/tatai-tests/tmp", isDirectory: true)
    let bundle = URL(fileURLWithPath: "/Applications/SessionBoard.app", isDirectory: true)

    func resolve(_ arguments: [String], environment: [String: String] = [:],
                 exists: @escaping (String) -> Bool = { _ in true }) throws -> RuntimeConfiguration {
        try RuntimeConfiguration.resolve(
            options: try .parse(arguments), environment: environment, home: home,
            temporaryDirectory: temporary, bundleURL: bundle, fileExists: exists)
    }

    // MARK: Arguments

    func testParsesEveryOption() throws {
        let options = try RuntimeConfiguration.Options.parse([
            "--dev", "--repo", "/r", "--python", "/p", "--data-dir", "/d", "--port", "50999",
            "--headless", "--exit-after", "2.5", "--print-config"])
        XCTAssertTrue(options.development)
        XCTAssertEqual(options.repository, "/r")
        XCTAssertEqual(options.python, "/p")
        XCTAssertEqual(options.dataDirectory, "/d")
        XCTAssertEqual(options.port, 50999)
        XCTAssertTrue(options.headless)
        XCTAssertEqual(options.exitAfter, 2.5)
        XCTAssertTrue(options.printConfiguration)
    }

    func testRejectsUnknownAndMalformedArguments() {
        XCTAssertThrowsError(try RuntimeConfiguration.Options.parse(["--bogus"]))
        XCTAssertThrowsError(try RuntimeConfiguration.Options.parse(["--port", "abc"]))
        XCTAssertThrowsError(try RuntimeConfiguration.Options.parse(["--port"]))
        XCTAssertThrowsError(try RuntimeConfiguration.Options.parse(["--repo", "--dev"]))
        XCTAssertThrowsError(try RuntimeConfiguration.Options.parse(["--exit-after", "0"]))
    }

    func testIgnoresArgumentsAppKitAdds() throws {
        let options = try RuntimeConfiguration.Options.parse(["-NSDocumentRevisionsDebugMode", "YES", "-psn_0_12345"])
        XCTAssertFalse(options.development)
    }

    // MARK: Development

    func testDevelopmentDefaultsAreIsolatedFromProduction() throws {
        let configuration = try resolve(["--dev", "--repo", "/src/checkout"])
        XCTAssertEqual(configuration.mode, .development)
        XCTAssertEqual(configuration.runtimeRoot.path, "/src/checkout")
        XCTAssertEqual(configuration.pythonExecutable.path, "/usr/bin/python3")
        XCTAssertEqual(configuration.dataDirectory.path, "/tmp/tatai-tests/tmp/tatai-menubar-dev/data")
        XCTAssertEqual(configuration.port, 50650)
        XCTAssertEqual(configuration.serverScript.path, "/src/checkout/scripts/server.py")
        XCTAssertEqual(configuration.boardURL.absoluteString, "http://127.0.0.1:50650/")
        XCTAssertEqual(configuration.instanceLockFile.path, "/tmp/tatai-tests/tmp/tatai-menubar-dev/data/menubar.lock")
    }

    func testDevelopmentFromEnvironment() throws {
        let configuration = try resolve([], environment: [
            "TATAI_DEV_REPO": "/src/checkout", "TATAI_DEV_PYTHON": "/opt/py/bin/python3",
            "TATAI_DEV_DATA_DIR": "/tmp/x/data", "TATAI_DEV_PORT": "50777"])
        XCTAssertEqual(configuration.mode, .development)
        XCTAssertEqual(configuration.pythonExecutable.path, "/opt/py/bin/python3")
        XCTAssertEqual(configuration.dataDirectory.path, "/tmp/x/data")
        XCTAssertEqual(configuration.port, 50777)
    }

    func testCommandLineWinsOverEnvironment() throws {
        let configuration = try resolve(["--dev", "--repo", "/a", "--port", "50888"],
                                        environment: ["TATAI_DEV_REPO": "/b", "TATAI_DEV_PORT": "50777"])
        XCTAssertEqual(configuration.runtimeRoot.path, "/a")
        XCTAssertEqual(configuration.port, 50888)
    }

    func testInheritedBoardVariablesDoNotSteerADevelopmentRun() throws {
        let configuration = try resolve(["--dev", "--repo", "/src"], environment: [
            "BOARD_DATA_DIR": "/Users/someone/.codex/session-board-ui", "BOARD_PORT": "50544"])
        XCTAssertEqual(configuration.port, 50650)
        XCTAssertEqual(configuration.dataDirectory.path, "/tmp/tatai-tests/tmp/tatai-menubar-dev/data")
    }

    func testDevelopmentRequiresARepository() {
        XCTAssertThrowsError(try resolve(["--dev"])) { error in
            guard case ConfigurationError.missingValue = error else { return XCTFail("\(error)") }
        }
    }

    func testDevelopmentRefusesProductionPorts() {
        for port in [50542, 50543, 50544] {
            XCTAssertThrowsError(try resolve(["--dev", "--repo", "/src", "--port", String(port)])) { error in
                XCTAssertEqual(error as? ConfigurationError, .protectedPort(port))
            }
        }
        XCTAssertThrowsError(try resolve(["--dev", "--repo", "/src"], environment: ["TATAI_DEV_PORT": "50544"]))
        XCTAssertThrowsError(try resolve(["--dev", "--repo", "/src", "--port", "80"])) { error in
            XCTAssertEqual(error as? ConfigurationError, .invalidPort(80))
        }
    }

    func testDevelopmentRefusesTheProductionDataDirectory() {
        let identity = AppIdentity.current
        let prod = identity.productionDataDirectory(home: home)
        let parent = prod.deletingLastPathComponent().path
        let leaf = prod.lastPathComponent
        for path in [prod.path, prod.path + "/",
                     prod.path + "/preview", parent,
                     "\(parent)/x/../\(leaf)", "~/\(identity.dataDirectoryRelativePath)"] {
            XCTAssertThrowsError(try resolve(["--dev", "--repo", "/src", "--data-dir", path]), path) { error in
                guard case ConfigurationError.productionDataDirectory = error else { return XCTFail("\(path): \(error)") }
            }
        }
    }

    func testMissingServerScriptIsReported() {
        XCTAssertThrowsError(try resolve(["--dev", "--repo", "/src"], exists: { _ in false })) { error in
            XCTAssertEqual(error as? ConfigurationError, .missingServerScript("/src"))
        }
    }

    // MARK: Bundled

    func testBundledUsesTheBundleAndTheProductionIdentity() throws {
        let identity = AppIdentity.current
        let configuration = try resolve([])
        XCTAssertEqual(configuration.mode, .bundled)
        XCTAssertEqual(configuration.pythonExecutable.path, "/Applications/SessionBoard.app/Contents/Resources/python/bin/python3")
        XCTAssertEqual(configuration.runtimeRoot.path, "/Applications/SessionBoard.app/Contents/Resources/payload")
        XCTAssertEqual(configuration.dataDirectory.path, identity.productionDataDirectory(home: home).path)
        XCTAssertEqual(configuration.port, identity.defaultPort)
    }

    func testBundledHonorsIdentityPortAndDataDirEnvironmentWithCLIOverride() throws {
        let identity = AppIdentity.current
        let fromEnv = try resolve([], environment: [
            identity.portEnvironmentVariable: "51234",
            identity.dataDirectoryEnvironmentVariable: "/tmp/sim-data",
        ])
        XCTAssertEqual(fromEnv.mode, .bundled)
        XCTAssertEqual(fromEnv.port, 51234)
        XCTAssertEqual(fromEnv.dataDirectory.path, "/tmp/sim-data")

        let cliWins = try resolve(["--port", "51235", "--data-dir", "/tmp/cli-data"], environment: [
            identity.portEnvironmentVariable: "51234",
            identity.dataDirectoryEnvironmentVariable: "/tmp/sim-data",
        ])
        XCTAssertEqual(cliWins.port, 51235)
        XCTAssertEqual(cliWins.dataDirectory.path, "/tmp/cli-data")

        XCTAssertThrowsError(try resolve([], environment: [identity.portEnvironmentVariable: "not-a-port"]))
    }

    // MARK: Paths

    func testSamePathResolvesSymlinks() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("tatai-same-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        // $TMPDIR is under /var, which is a symlink to /private/var; the server reports resolved paths.
        let resolved = directory.resolvingSymlinksInPath().path
        XCTAssertTrue(RuntimeConfiguration.samePath(resolved, directory))
        XCTAssertTrue(RuntimeConfiguration.samePath(directory.path + "/", directory))
        XCTAssertFalse(RuntimeConfiguration.samePath(directory.path + "-other", directory))
    }
}
