import XCTest
@testable import TataiKit

/// D2: the Swift identity mirrors tatai/identity.py; this fails when one changes without the other.
final class IdentityTests: XCTestCase {
    /// `NAME = 'value'` and `NAME = 123` assignments of tatai/identity.py (read only).
    static func pythonIdentity() throws -> [String: String] {
        let repository = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
        let source = try String(contentsOf: repository.appendingPathComponent("tatai/identity.py"), encoding: .utf8)
        var values: [String: String] = [:]
        let pattern = try NSRegularExpression(pattern: #"^([A-Z_]+)\s*=\s*(?:'([^']*)'|(\d+))"#, options: [.anchorsMatchLines])
        let range = NSRange(source.startIndex..., in: source)
        for match in pattern.matches(in: source, range: range) {
            let name = String(source[Range(match.range(at: 1), in: source)!])
            let value = Range(match.range(at: 2), in: source) ?? Range(match.range(at: 3), in: source)!
            values[name] = String(source[value])
        }
        return values
    }

    func testMatchesThePythonIdentityModule() throws {
        let python = try Self.pythonIdentity()
        let swift = AppIdentity.current
        XCTAssertEqual(swift.appName, python["BUNDLE_NAME"] ?? python["PRODUCT_NAME"])
        XCTAssertEqual(swift.displayName, python["PRODUCT_NAME"])
        XCTAssertEqual(swift.serviceName, python["SERVICE"])
        XCTAssertEqual(swift.dataDirectoryRelativePath, "\(python["DATA_DIR_PARENT"]!)/\(python["DATA_DIR_NAME"]!)")
        XCTAssertEqual(String(swift.defaultPort), python["DEFAULT_PORT"])
        XCTAssertEqual(Set(swift.protectedPorts.map(String.init)),
                       Set([python["DEFAULT_PORT"]!, python["GATEWAY_PORT"]!, python["TUNNEL_PORT"]!]))
        XCTAssertEqual(swift.legacyLaunchdLabel, python["LAUNCHD_LABEL"])
        XCTAssertEqual(swift.dataDirectoryEnvironmentVariable, python["ENV_DATA_DIR"])
        XCTAssertEqual(swift.portEnvironmentVariable, python["ENV_PORT"])
    }

    func testProvisionalBundleIdentifierAndDevelopmentDefaults() {
        let identity = AppIdentity.current
        XCTAssertEqual(identity.bundleIdentifier, "net.jofun.tatai")
        XCTAssertFalse(identity.protectedPorts.contains(identity.developmentPort))
        XCTAssertTrue(identity.developmentEnvironmentPrefix.hasPrefix("TATAI_"))
        XCTAssertEqual(identity.minimumSystemVersion, "13.0")
    }

    func testDerivedPaths() {
        let home = URL(fileURLWithPath: "/Users/someone", isDirectory: true)
        let identity = AppIdentity.current
        XCTAssertEqual(identity.productionDataDirectory(home: home).path,
                       "/Users/someone/\(identity.dataDirectoryRelativePath)")
        XCTAssertEqual(identity.legacyLaunchAgentPlist(home: home).path,
                       "/Users/someone/Library/LaunchAgents/\(identity.legacyLaunchdLabel).plist")
    }

    func testJSONForTheBuildScriptHasEveryField() throws {
        let object = try JSONSerialization.jsonObject(with: AppIdentity.current.jsonData()) as? [String: Any]
        for key in ["appName", "displayName", "bundleIdentifier", "minimumSystemVersion"] {
            XCTAssertNotNil(object?[key] as? String, key)
        }
        XCTAssertEqual(try JSONDecoder().decode(AppIdentity.self, from: AppIdentity.current.jsonData()), .current)
    }
}
