import ServiceManagement
import TataiKit

/// The only place that touches the system login item (SMAppService, macOS 13+).
///
/// AppDelegate creates it only when `LoginItemPolicy.usesSystemLoginItem` says
/// so: a bundled run from inside an `.app`, outside any test runner. Even then
/// nothing is registered until the user ticks the menu item; reading `status`
/// changes nothing.
@MainActor
final class SystemLoginItem: LoginItemControlling {
    var isSupported: Bool { true }

    var isEnabled: Bool { SMAppService.mainApp.status == .enabled }

    func setEnabled(_ enabled: Bool) throws {
        if enabled {
            try SMAppService.mainApp.register()
        } else {
            try SMAppService.mainApp.unregister()
        }
    }
}
