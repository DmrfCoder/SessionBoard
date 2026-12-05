import Foundation

/// An exclusive, non-blocking lock that the operating system drops when the
/// holder exits, even after a crash.
public protocol InstanceLock: AnyObject {
    /// true when this process now holds the lock.
    func tryAcquire() -> Bool
    func release()
}

public enum InstanceRole: Equatable, Sendable {
    /// This process supervises the service.
    case primary
    /// Another copy of the app already does, for the same data directory.
    case secondary
}

/// Single instance per data directory: production and a development run can
/// coexist, two copies for the same data directory cannot.
public enum SingleInstance {
    public static func decide(_ lock: InstanceLock) -> InstanceRole {
        lock.tryAcquire() ? .primary : .secondary
    }

    public static func decide(
        _ lock: InstanceLock,
        waitTimeout: TimeInterval,
        pollInterval: TimeInterval = 0.15,
        sleep: (TimeInterval) -> Void = Thread.sleep(forTimeInterval:),
        now: () -> Date = Date.init
    ) -> InstanceRole {
        if lock.tryAcquire() { return .primary }
        guard waitTimeout.isFinite, waitTimeout > 0 else { return .secondary }

        let deadline = now().addingTimeInterval(waitTimeout)
        let interval = pollInterval.isFinite && pollInterval > 0 ? pollInterval : 0.15
        var remaining = deadline.timeIntervalSince(now())
        while remaining > 0 {
            sleep(min(interval, remaining))
            if lock.tryAcquire() { return .primary }
            remaining = deadline.timeIntervalSince(now())
        }
        return .secondary
    }
}

/// `flock(2)` on a file in the data directory. Locks belong to the open file
/// description, so a second `open` of the same file is refused even within
/// one process, and the lock disappears with the process.
public final class FileInstanceLock: InstanceLock, @unchecked Sendable {
    public let url: URL
    private let stateLock = NSLock()
    private var descriptor: Int32 = -1

    public init(url: URL) {
        self.url = url
    }

    deinit { release() }

    public func tryAcquire() -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        if descriptor >= 0 { return true }
        let fd = open(url.path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { return false }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
            close(fd)
            return false
        }
        // Record the holder for diagnostics only; the lock itself is the flock.
        _ = ftruncate(fd, 0)
        let text = "\(getpid())\n"
        _ = text.withCString { write(fd, $0, strlen($0)) }
        descriptor = fd
        return true
    }

    public func release() {
        stateLock.lock()
        defer { stateLock.unlock() }
        guard descriptor >= 0 else { return }
        flock(descriptor, LOCK_UN)
        close(descriptor)
        descriptor = -1
    }
}
