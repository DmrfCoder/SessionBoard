import AppKit
import TataiKit

// Entry point of the menu bar app. Everything that can be decided without
// AppKit lives in TataiKit; this target only wires it to the status bar.
//
//   TataiMenuBar --dev --repo <checkout> [--python P] [--data-dir D] [--port N]
//                [--headless] [--exit-after SECONDS]
//   TataiMenuBar --print-identity | --print-config | --render-icon <png>
//
// macos/scripts/run-dev.sh starts a development run with safe defaults.

func fail(_ message: String, code: Int32) -> Never {
    FileHandle.standardError.write(Data(("TataiMenuBar: " + message + "\n").utf8))
    exit(code)
}

let options: RuntimeConfiguration.Options
do {
    options = try RuntimeConfiguration.Options.parse(Array(CommandLine.arguments.dropFirst()))
} catch {
    fail("\(error)", code: 64)
}

if options.printIdentity {
    do {
        FileHandle.standardOutput.write(try AppIdentity.current.jsonData())
        FileHandle.standardOutput.write(Data("\n".utf8))
        exit(0)
    } catch {
        fail("\(error)", code: 70)
    }
}

if let path = options.renderIconPath {
    do {
        try PlaceholderIcon.writePNG(to: URL(fileURLWithPath: path), side: 1024)
        exit(0)
    } catch {
        fail("cannot render icon: \(error)", code: 73)
    }
}

let processEnvironment = ProcessInfo.processInfo.environment
let home: URL = {
    if let raw = processEnvironment["HOME"], raw.hasPrefix("/") {
        return URL(fileURLWithPath: raw, isDirectory: true)
    }
    return FileManager.default.homeDirectoryForCurrentUser
}()
let configuration: RuntimeConfiguration
do {
    configuration = try RuntimeConfiguration.resolve(
        options: options,
        environment: processEnvironment,
        home: home,
        temporaryDirectory: FileManager.default.temporaryDirectory,
        bundleURL: Bundle.main.bundleURL)
} catch {
    fail("\(error)", code: 78)
}

if options.printConfiguration {
    do {
        FileHandle.standardOutput.write(try configuration.jsonData())
        FileHandle.standardOutput.write(Data("\n".utf8))
        exit(0)
    } catch {
        fail("\(error)", code: 70)
    }
}

let application = NSApplication.shared
let appDelegate = AppDelegate(configuration: configuration, options: options,
                              environment: processEnvironment, home: home)
application.delegate = appDelegate
// No Dock icon, no main menu: a status item is the whole interface (LSUIElement in Info.plist).
application.setActivationPolicy(.accessory)
application.run()
