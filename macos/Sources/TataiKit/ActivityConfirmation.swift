import Foundation

public enum ServiceInterruptAction: Equatable, Sendable {
    case quit
    case pause
}

public enum ActivityConfirmationDecision: Equatable, Sendable {
    case proceed
    case cancel
}

/// Decides whether pausing or quitting should proceed when active board turns are in flight.
@MainActor
public protocol ActivityConfirmationPolicy: AnyObject {
    func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision
}

/// Always proceeds without prompting (used for `--headless`, signals, and automated runs).
@MainActor
public final class ImmediateProceedConfirmationPolicy: ActivityConfirmationPolicy {
    public init() {}
    public func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision {
        .proceed
    }
}

/// Always cancels when busy (useful for unattended safety checks and tests).
@MainActor
public final class BlockWhenBusyConfirmationPolicy: ActivityConfirmationPolicy {
    public init() {}
    public func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision {
        .cancel
    }
}

/// Closure-backed policy for tests and UI adapters.
@MainActor
public final class ClosureActivityConfirmationPolicy: ActivityConfirmationPolicy {
    private let handler: @MainActor (ServiceInterruptAction, ServiceActivity) async -> ActivityConfirmationDecision

    public init(_ handler: @escaping @MainActor (ServiceInterruptAction, ServiceActivity) async -> ActivityConfirmationDecision) {
        self.handler = handler
    }

    public func confirm(action: ServiceInterruptAction, activity: ServiceActivity) async -> ActivityConfirmationDecision {
        await handler(action, activity)
    }
}

/// Queries `GET /internal/service/activity` before pausing or quitting a running service.
@MainActor
public enum ActivityGuard {
    public static func shouldProceed(
        action: ServiceInterruptAction,
        phase: ServicePhase,
        http: BoardHTTPClient?,
        policy: ActivityConfirmationPolicy
    ) async -> Bool {
        switch phase {
        case .running, .starting:
            break
        default:
            return true
        }
        guard let http else { return true }
        do {
            let response = try await http.get("/internal/service/activity")
            guard response.status == 200, let activity = ServiceActivity.decode(response.body) else {
                return true
            }
            guard activity.isBusy else { return true }
            return await policy.confirm(action: action, activity: activity) == .proceed
        } catch {
            // Unreachable service should never block the user from pausing or quitting.
            return true
        }
    }
}

/// Resolves the browser URL for opening the dashboard using a single-use bootstrap ticket
/// (`POST /internal/auth/bootstrap-ticket`) so `auth.enforce=true` logs in seamlessly,
/// falling back to the plain local dashboard URL on error.
@MainActor
public enum BoardURLResolver {
    public static func resolveOpenURL(
        http: BoardHTTPClient?,
        fallbackURL: URL,
        nextPath: String = "/"
    ) async -> URL {
        guard let http else { return fallbackURL }
        let payload = try? JSONSerialization.data(withJSONObject: ["next": nextPath])
        do {
            let response = try await http.post("/internal/auth/bootstrap-ticket", body: payload)
            guard response.status == 200,
                  let ticket = BootstrapTicketResponse.decode(response.body) else {
                return fallbackURL
            }
            return ticket.url
        } catch {
            return fallbackURL
        }
    }
}
