import XCTest
@testable import TataiKit

final class SingleInstanceTests: XCTestCase {
    func temporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("tatai-lock-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }
        return directory
    }

    func testSecondCopyForTheSameDataDirectoryIsRefused() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let first = FileInstanceLock(url: url)
        let second = FileInstanceLock(url: url)
        XCTAssertEqual(SingleInstance.decide(first), .primary)
        XCTAssertEqual(SingleInstance.decide(first), .primary, "re-acquiring is idempotent")
        XCTAssertEqual(SingleInstance.decide(second), .secondary)
        first.release()
        XCTAssertEqual(SingleInstance.decide(second), .primary)
        second.release()
    }

    func testDifferentDataDirectoriesCoexist() throws {
        let one = FileInstanceLock(url: try temporaryDirectory().appendingPathComponent("menubar.lock"))
        let two = FileInstanceLock(url: try temporaryDirectory().appendingPathComponent("menubar.lock"))
        XCTAssertEqual(SingleInstance.decide(one), .primary)
        XCTAssertEqual(SingleInstance.decide(two), .primary)
    }

    func testLockFileIsOwnerOnlyAndNamesTheHolder() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let lock = FileInstanceLock(url: url)
        XCTAssertTrue(lock.tryAcquire())
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        XCTAssertEqual(try String(contentsOf: url, encoding: .utf8), "\(getpid())\n")
        lock.release()
    }

    func testLockIsReleasedWhenTheHolderGoesAway() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        do {
            let holder = FileInstanceLock(url: url)
            XCTAssertTrue(holder.tryAcquire())
        }
        XCTAssertTrue(FileInstanceLock(url: url).tryAcquire())
    }

    func testUnwritableLocationIsNotPrimary() {
        let lock = FileInstanceLock(url: URL(fileURLWithPath: "/nonexistent-\(UUID().uuidString)/menubar.lock"))
        XCTAssertEqual(SingleInstance.decide(lock), .secondary)
    }

    func testAcquiresWhenOldInstanceReleasesAtThirdPoll() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let first = FileInstanceLock(url: url)
        let second = FileInstanceLock(url: url)
        XCTAssertTrue(first.tryAcquire())
        var elapsed: TimeInterval = 0
        let role = SingleInstance.decide(second, waitTimeout: 6, pollInterval: 1, sleep: { interval in
            elapsed += interval
            if elapsed == 3 { first.release() }
        }, now: { Date(timeIntervalSinceReferenceDate: elapsed) })
        XCTAssertEqual(role, .primary)
        XCTAssertEqual(elapsed, 3)
        XCTAssertFalse(first.tryAcquire())
    }

    func testContendedLockTimesOutWithoutSleepingPastDeadline() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let first = FileInstanceLock(url: url)
        let second = FileInstanceLock(url: url)
        XCTAssertTrue(first.tryAcquire())
        var elapsed: TimeInterval = 0
        var intervals: [TimeInterval] = []
        let role = SingleInstance.decide(second, waitTimeout: 2.5, pollInterval: 1, sleep: { interval in
            intervals.append(interval)
            elapsed += interval
        }, now: { Date(timeIntervalSinceReferenceDate: elapsed) })
        XCTAssertEqual(role, .secondary)
        XCTAssertEqual(intervals, [1, 1, 0.5])
        withExtendedLifetime(first) {}
    }

    func testNonpositiveWaitReturnsImmediately() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let first = FileInstanceLock(url: url)
        let second = FileInstanceLock(url: url)
        XCTAssertTrue(first.tryAcquire())
        for timeout: TimeInterval in [0, -1] {
            XCTAssertEqual(SingleInstance.decide(second, waitTimeout: timeout, sleep: { _ in
                XCTFail("immediate decision must not sleep")
            }), .secondary)
        }
        withExtendedLifetime(first) {}
    }

    func testConcurrentReleaseIsIdempotentEvenAfterTakeover() throws {
        let url = try temporaryDirectory().appendingPathComponent("menubar.lock")
        let first = FileInstanceLock(url: url)
        let second = FileInstanceLock(url: url)
        XCTAssertTrue(first.tryAcquire())
        DispatchQueue.concurrentPerform(iterations: 128) { _ in first.release() }
        XCTAssertTrue(second.tryAcquire())
        DispatchQueue.concurrentPerform(iterations: 128) { _ in first.release() }
        XCTAssertFalse(first.tryAcquire())
        withExtendedLifetime(second) {}
    }
}

final class LoginItemPolicyTests: XCTestCase {
    let app = URL(fileURLWithPath: "/Applications/SessionBoard.app")

    func testOnlyABundledRunInsideAnAppUsesTheSystemLoginItem() {
        XCTAssertTrue(LoginItemPolicy.usesSystemLoginItem(mode: .bundled, bundleURL: app, environment: [:]))
        XCTAssertFalse(LoginItemPolicy.usesSystemLoginItem(mode: .development, bundleURL: app, environment: [:]))
        XCTAssertFalse(LoginItemPolicy.usesSystemLoginItem(mode: .bundled, bundleURL: URL(fileURLWithPath: "/repo/macos/.build/debug"),
                                                           environment: [:]))
        XCTAssertFalse(LoginItemPolicy.usesSystemLoginItem(mode: .bundled, bundleURL: app,
                                                           environment: ["XCTestConfigurationFilePath": "/x"]))
    }

    @MainActor
    func testDisabledLoginItemDoesNothing() throws {
        let item = DisabledLoginItem()
        XCTAssertFalse(item.isSupported)
        try item.setEnabled(true)
        XCTAssertFalse(item.isEnabled)
    }
}
