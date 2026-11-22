import Foundation

/// Open the app at login. The one real implementation (SMAppService) lives in
/// the executable target, in `SystemLoginItem.swift`; everything else, tests
/// included, gets `DisabledLoginItem`.
@MainActor
public protocol LoginItemControlling: AnyObject {
    /// false when toggling would do nothing (development run, not inside an .app).
    var isSupported: Bool { get }
    var isEnabled: Bool { get }
    func setEnabled(_ enabled: Bool) throws
}

/// No-op: never registers anything.
@MainActor
public final class DisabledLoginItem: LoginItemControlling {
    public init() {}
    public var isSupported: Bool { false }
    public var isEnabled: Bool { false }
    public func setEnabled(_ enabled: Bool) throws {}
}

public enum LoginItemPolicy {
    /// The system login item is used only by a bundled run from inside an
    /// `.app`, and never under a test runner.
    public static func usesSystemLoginItem(mode: RunMode, bundleURL: URL, environment: [String: String]) -> Bool {
        guard mode == .bundled, bundleURL.pathExtension == "app" else { return false }
        if environment["XCTestConfigurationFilePath"] != nil || environment["XCTestBundlePath"] != nil {
            return false
        }
        return true
    }
}
