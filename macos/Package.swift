// swift-tools-version: 6.0
// The menu bar shell of the board (docs/design/macos-app.md).
//
//   TataiKit       every piece of logic that can be tested: identity, runtime
//                  configuration, the service supervisor, the status model,
//                  the single-instance lock and the user-visible strings
//   TataiMenuBar   the thin AppKit executable: status item, menu, timers
//
// No third-party packages (Sparkle arrives in a later task).
import PackageDescription

let package = Package(
    name: "TataiMenuBar",
    platforms: [.macOS(.v13)],
    products: [
        .executable(name: "TataiMenuBar", targets: ["TataiMenuBar"]),
        .library(name: "TataiKit", targets: ["TataiKit"]),
    ],
    targets: [
        .target(name: "TataiKit"),
        .executableTarget(name: "TataiMenuBar", dependencies: ["TataiKit"]),
        .testTarget(name: "TataiKitTests", dependencies: ["TataiKit"]),
    ]
)
