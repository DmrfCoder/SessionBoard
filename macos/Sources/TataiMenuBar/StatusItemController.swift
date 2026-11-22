import AppKit
import TataiKit

/// The status bar item and its menu, rebuilt from a `MenuContent` value.
@MainActor
final class StatusItemController: NSObject, NSMenuDelegate {
    private let item: NSStatusItem
    private let menu = NSMenu()
    private let onAction: (MenuAction) -> Void
    private let onMenuWillOpen: () -> Void

    init(onAction: @escaping (MenuAction) -> Void, onMenuWillOpen: @escaping () -> Void) {
        self.onAction = onAction
        self.onMenuWillOpen = onMenuWillOpen
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        super.init()
        menu.autoenablesItems = false
        menu.delegate = self
        item.menu = menu
    }

    func render(_ content: MenuContent, appName: String) {
        if let button = item.button {
            let image = NSImage(systemSymbolName: content.indicator.symbolName, accessibilityDescription: content.statusLine)
                ?? NSImage(systemSymbolName: "circle", accessibilityDescription: content.statusLine)
            image?.isTemplate = true
            button.image = image
            button.imagePosition = .imageLeading
            button.title = content.indicator.badge.map { " " + $0 } ?? ""
            button.toolTip = appName + " · " + content.statusLine
            button.appearsDisabled = content.indicator == .paused
        }
        menu.removeAllItems()
        for entry in content.entries {
            menu.addItem(menuItem(entry))
        }
    }

    func remove() {
        NSStatusBar.system.removeStatusItem(item)
    }

    private func menuItem(_ entry: MenuEntry) -> NSMenuItem {
        switch entry {
        case .separator:
            return .separator()
        case .info(let title):
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.isEnabled = false
            return item
        case .action(let action, let title, let enabled):
            let item = NSMenuItem(title: title, action: #selector(menuItemChosen(_:)), keyEquivalent: action == .quit ? "q" : "")
            item.target = self
            item.representedObject = action.rawValue
            item.isEnabled = enabled
            return item
        case .toggle(let action, let title, let isOn, let enabled):
            let item = NSMenuItem(title: title, action: #selector(menuItemChosen(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = action.rawValue
            item.state = isOn ? NSControl.StateValue.on : NSControl.StateValue.off
            item.isEnabled = enabled
            return item
        }
    }

    @objc private func menuItemChosen(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String, let action = MenuAction(rawValue: raw) else { return }
        onAction(action)
    }

    func menuWillOpen(_ menu: NSMenu) {
        onMenuWillOpen()
    }
}
