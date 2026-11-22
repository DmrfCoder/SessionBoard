import Foundation

/// Persisted ownership and pause marker at `<dataDir>/service-owner.json`
/// (shared contract with `scripts/service_control.py`).
public struct ServiceOwnerState: Codable, Equatable, Sendable {
    public var schema: Int
    public var owner: String
    public var bundleId: String?
    public var paused: Bool
    public var updatedAt: Double

    enum CodingKeys: String, CodingKey {
        case schema
        case owner
        case bundleId = "bundle_id"
        case paused
        case updatedAt = "updated_at"
    }

    public init(schema: Int = 1, owner: String = "app", bundleId: String? = AppIdentity.current.bundleIdentifier,
                paused: Bool = false, updatedAt: Double = Date().timeIntervalSince1970) {
        self.schema = schema
        self.owner = owner
        self.bundleId = bundleId
        self.paused = paused
        self.updatedAt = updatedAt
    }
}

/// Reads and atomically updates `<dataDir>/service-owner.json`.
@MainActor
public protocol ServiceOwnerStoring: AnyObject {
    func read() -> ServiceOwnerState?
    @discardableResult
    func writePaused(_ paused: Bool, bundleId: String) throws -> ServiceOwnerState
    func isPaused() -> Bool
}

public extension ServiceOwnerStoring {
    func isPaused() -> Bool {
        guard let state = read() else { return false }
        return state.owner == "app" && state.paused
    }
}

/// Atomic 0600 file-backed store for `<dataDir>/service-owner.json`.
@MainActor
public final class FileServiceOwnerStore: ServiceOwnerStoring {
    public let url: URL

    public init(dataDirectory: URL) {
        self.url = dataDirectory.appendingPathComponent("service-owner.json")
    }

    public init(url: URL) {
        self.url = url
    }

    public func read() -> ServiceOwnerState? {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else { return nil }
        guard let data = try? FileHandle(fileDescriptor: fd, closeOnDealloc: false).readToEnd() else { return nil }
        return try? JSONDecoder().decode(ServiceOwnerState.self, from: data)
    }

    @discardableResult
    public func writePaused(_ paused: Bool, bundleId: String) throws -> ServiceOwnerState {
        let parent = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let existing = read()
        let state = ServiceOwnerState(
            schema: 1,
            owner: existing?.owner.isEmpty == false ? existing!.owner : "app",
            bundleId: bundleId,
            paused: paused,
            updatedAt: Date().timeIntervalSince1970
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        var body = try encoder.encode(state)
        body.append(0x0A)  // trailing newline matching Python atomic_json

        let tempURL = parent.appendingPathComponent(".\(url.lastPathComponent).\(UUID().uuidString).tmp")
        let fd = open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw CocoaError(.fileWriteUnknown, userInfo: [NSFilePathErrorKey: tempURL.path])
        }
        do {
            guard fchmod(fd, 0o600) == 0 else {
                throw CocoaError(.fileWriteNoPermission, userInfo: [NSFilePathErrorKey: tempURL.path])
            }
            try body.withUnsafeBytes { rawBuffer in
                guard let base = rawBuffer.baseAddress else { return }
                var written = 0
                while written < rawBuffer.count {
                    let n = write(fd, base.advanced(by: written), rawBuffer.count - written)
                    if n < 0 {
                        throw CocoaError(.fileWriteUnknown, userInfo: [NSFilePathErrorKey: tempURL.path])
                    }
                    written += n
                }
            }
            _ = fsync(fd)
            close(fd)
            guard rename(tempURL.path, url.path) == 0 else {
                throw CocoaError(.fileWriteUnknown, userInfo: [NSFilePathErrorKey: url.path])
            }
        } catch {
            close(fd)
            try? FileManager.default.removeItem(at: tempURL)
            throw error
        }
        return state
    }
}
