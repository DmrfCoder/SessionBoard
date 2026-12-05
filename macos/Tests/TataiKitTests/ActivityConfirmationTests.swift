import XCTest
@testable import TataiKit

@MainActor
final class ActivityConfirmationTests: XCTestCase {
    func testExternalCancellationDismissesOnceAndResolvesImmediately() async {
        let pending = PendingActivityConfirmation()
        let presented = expectation(description: "confirmation presented")
        var dismissals = 0
        let confirmation = Task {
            await pending.wait(present: { presented.fulfill() }, dismiss: { dismissals += 1 })
        }
        await fulfillment(of: [presented], timeout: 1)

        let overlapping = await pending.wait(present: { XCTFail("a confirmation is already showing") }, dismiss: {})
        XCTAssertEqual(overlapping, .cancel)

        pending.cancelPending()
        XCTAssertEqual(dismissals, 1)
        pending.cancelPending()
        pending.resolve(.proceed)
        let decision = await confirmation.value
        XCTAssertEqual(decision, .cancel)
        XCTAssertEqual(dismissals, 1)
    }

    func testUnansweredConfirmationTimesOutAndCanBePresentedAgain() async {
        let pending = PendingActivityConfirmation(timeout: 0.03)
        let finished = expectation(description: "confirmation timed out")
        var dismissals = 0
        var decision: ActivityConfirmationDecision?
        let confirmation = Task {
            decision = await pending.wait(present: {}, dismiss: { dismissals += 1 })
            finished.fulfill()
        }
        await fulfillment(of: [finished], timeout: 1)
        XCTAssertEqual(decision, .cancel)
        XCTAssertEqual(dismissals, 1)
        pending.cancelPending()
        await confirmation.value

        let next = await pending.wait(present: {
            pending.resolve(.proceed)
        }, dismiss: { dismissals += 1 })
        XCTAssertEqual(next, .proceed)
        XCTAssertEqual(dismissals, 2)
    }
}
