import Combine
import XCTest
@testable import HUDCore

/// A publish costs a rasterized glance and a redraw of an open card, so a poll
/// that brings nothing new must not publish.
@MainActor
final class HUDStoreTests: XCTestCase {
    private let start = Date(timeIntervalSince1970: 1_790_000_040)  // on a minute
    private var publishes = 0
    private var subscription: AnyCancellable?

    private func snapshot(generatedAt: Date, agents: [Agent] = []) -> HUDSnapshot {
        HUDSnapshot(version: 6, generatedAt: generatedAt, subscriptions: [], agents: agents,
                    value: nil, soonestReset: nil)
    }

    private func agent(_ state: String) -> Agent {
        Agent(pid: 1, tool: "claude", project: "app", cwd: "/app", state: state, action: nil,
              sinceSeconds: 60, subscriptionID: nil)
    }

    private func storeShowing(_ snap: HUDSnapshot?) -> HUDStore {
        let store = HUDStore()
        store.apply(snap, at: start)
        subscription = store.objectWillChange.sink { [unowned self] in publishes += 1 }
        return store
    }

    func testAnUnchangedPollPublishesNothing() {
        let store = storeShowing(snapshot(generatedAt: start))
        for second in stride(from: 2.0, to: 60, by: 2) {
            let date = start.addingTimeInterval(second)
            store.apply(snapshot(generatedAt: date), at: date)
        }
        XCTAssertEqual(publishes, 0)
    }

    func testAChangedAgentPublishesAtOnce() {
        let store = storeShowing(snapshot(generatedAt: start, agents: [agent("working")]))
        let date = start.addingTimeInterval(2)
        store.apply(snapshot(generatedAt: date, agents: [agent("waiting")]), at: date)
        XCTAssertEqual(store.snapshot?.agents.first?.state, "waiting")
        XCTAssertEqual(store.now, date)
    }

    func testANewMinutePublishesSoAgesAndClocksMove() {
        let store = storeShowing(snapshot(generatedAt: start))
        let date = start.addingTimeInterval(60)
        store.apply(snapshot(generatedAt: date), at: date)
        XCTAssertEqual(store.now, date)
        XCTAssertEqual(store.snapshot?.generatedAt, date)
    }

    /// The menu bar redraws on `$snapshot` alone, and it hides a number that is
    /// over ten minutes old, so it must get every minute.
    func testAMinuteTheTickerReachedFirstStillPublishesTheSnapshot() {
        let store = storeShowing(snapshot(generatedAt: start))
        var snapshots = 0
        subscription = store.$snapshot.dropFirst().sink { _ in snapshots += 1 }
        store.tick(at: start.addingTimeInterval(60))
        XCTAssertEqual(snapshots, 0)
        let date = start.addingTimeInterval(61)
        store.apply(snapshot(generatedAt: date), at: date)
        XCTAssertEqual(snapshots, 1)
    }

    func testLosingAndRegainingTheSnapshotPublishes() {
        let store = storeShowing(snapshot(generatedAt: start))
        store.apply(nil, at: start.addingTimeInterval(2))
        XCTAssertNil(store.snapshot)
        XCTAssertTrue(store.isOffline)
        store.apply(snapshot(generatedAt: start), at: start.addingTimeInterval(4))
        XCTAssertNotNil(store.snapshot)
        XCTAssertFalse(store.isOffline)
    }
}
