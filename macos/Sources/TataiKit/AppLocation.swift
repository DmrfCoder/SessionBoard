import Foundation

/// Where the app bundle is running from (docs/design/macos-app.md 6.1).
public enum AppInstallLocation: Equatable, Sendable {
    /// Development run (`--dev`): location checks do not apply.
    case developmentExempt
    /// Installed inside `/Applications` or `~/Applications`.
    case applicationsFolder
    /// Running from a Gatekeeper App Translocation randomized read-only mount.
    case translocated
    /// Running outside `/Applications` (e.g. Downloads, Desktop, DMG volume).
    case outsideApplications
}

public struct AppLocationAssessment: Equatable, Sendable {
    public var location: AppInstallLocation
    public var bundlePath: String
    /// Hook registration is forbidden while running under `/AppTranslocation/`.
    public var allowsHookRegistration: Bool
    public var shouldPromptMoveToApplications: Bool
    public var warningMessage: String?

    public init(location: AppInstallLocation, bundlePath: String, allowsHookRegistration: Bool,
                shouldPromptMoveToApplications: Bool, warningMessage: String?) {
        self.location = location
        self.bundlePath = bundlePath
        self.allowsHookRegistration = allowsHookRegistration
        self.shouldPromptMoveToApplications = shouldPromptMoveToApplications
        self.warningMessage = warningMessage
    }
}

/// Pure bundle-location and Gatekeeper App Translocation checker.
public enum AppLocation {
    public static func assess(mode: RunMode, bundleURL: URL, home: URL) -> AppLocationAssessment {
        let rawPath = bundleURL.standardizedFileURL.path
        let resolvedPath = bundleURL.standardizedFileURL.resolvingSymlinksInPath().path
        if mode == .development {
            return AppLocationAssessment(
                location: .developmentExempt,
                bundlePath: rawPath,
                allowsHookRegistration: true,
                shouldPromptMoveToApplications: false,
                warningMessage: nil
            )
        }
        if isTranslocatedPath(rawPath) || isTranslocatedPath(resolvedPath) {
            return AppLocationAssessment(
                location: .translocated,
                bundlePath: rawPath,
                allowsHookRegistration: false,
                shouldPromptMoveToApplications: true,
                warningMessage: L10n.locationTranslocatedWarning
            )
        }
        let systemApps = URL(fileURLWithPath: "/Applications", isDirectory: true)
        let userApps = home.appendingPathComponent("Applications", isDirectory: true)
        if isInsideDirectory(bundleURL, directory: systemApps) || isInsideDirectory(bundleURL, directory: userApps) {
            return AppLocationAssessment(
                location: .applicationsFolder,
                bundlePath: rawPath,
                allowsHookRegistration: true,
                shouldPromptMoveToApplications: false,
                warningMessage: nil
            )
        }
        return AppLocationAssessment(
            location: .outsideApplications,
            bundlePath: rawPath,
            allowsHookRegistration: true,
            shouldPromptMoveToApplications: true,
            warningMessage: L10n.locationOutsideApplicationsWarning
        )
    }

    public static func isTranslocatedPath(_ path: String) -> Bool {
        path.contains("/AppTranslocation/")
    }

    private static func isInsideDirectory(_ candidate: URL, directory: URL) -> Bool {
        let parent = RuntimeConfiguration.normalized(directory)
        let child = RuntimeConfiguration.normalized(candidate)
        return child.count > parent.count && Array(child.prefix(parent.count)) == parent
    }
}
