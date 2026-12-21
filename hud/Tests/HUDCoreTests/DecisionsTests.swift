import XCTest
import SwiftUI
@testable import HUDCore

/// The decisions block: decoding (and a bad block costing only itself), when
/// NEEDS YOU shows the row, what the row says, and the menu bar count. A click
/// is never run here: nothing on the machine moves in a test.
final class DecisionsTests: XCTestCase {

    private func snapshot(decisionsJSON: String?) throws -> HUDSnapshot {
        let block = decisionsJSON.map { #", "decisions": \#($0)"# } ?? ""
        let json = #"{"version": 6, "generated_at": null, "subscriptions": [], "agents": []\#(block)}"#
        return try HUDSnapshot.decode(from: Data(json.utf8))
    }

    private func waitingAgent(_ pid: Int) -> Agent {
        Agent(pid: pid, tool: "claude", project: "p", cwd: "/p", state: "waiting", action: nil,
              sinceSeconds: nil, subscriptionID: nil)
    }

    // MARK: - Decoding

    func testDecodesWaitingDecisions() throws {
        let snap = try snapshot(decisionsJSON: """
            {"count": 4, "state": "ok", "oldest": [
              {"title": "Which name fits the new widget?", "type": "Pick a name", "session": "naming"},
              {"title": "Keep the old format?", "type": null, "session": null}]}
            """)
        let block = try XCTUnwrap(snap.decisions)
        XCTAssertEqual(block.state, .ok)
        XCTAssertEqual(block.count, 4)
        XCTAssertEqual(block.oldest.first, DecisionSummary(title: "Which name fits the new widget?",
                                                           type: "Pick a name"))
        XCTAssertNil(block.oldest.last?.type)
        XCTAssertEqual(block.waitingCount, 4)
        XCTAssertTrue(block.showsRow)
    }

    func testDecodesAPageThatIsDown() throws {
        let snap = try snapshot(decisionsJSON: """
            {"count": 0, "oldest": [], "state": "page_down", "problem_code": "not_running",
             "fix": "In a terminal, in the page's folder, run:", "fix_command": "corepack pnpm start"}
            """)
        let block = try XCTUnwrap(snap.decisions)
        XCTAssertEqual(block.state, .pageDown)
        XCTAssertEqual(block.problemCode, "not_running")
        XCTAssertEqual(block.fixCommand, "corepack pnpm start")
        XCTAssertEqual(block.waitingCount, 0)
        XCTAssertTrue(block.showsRow)
    }

    func testAPreV6SnapshotHasNoBlock() throws {
        XCTAssertNil(try snapshot(decisionsJSON: nil).decisions)
        XCTAssertNil(try snapshot(decisionsJSON: "null").decisions)
    }

    func testABadBlockCostsOnlyItsOwnFields() throws {
        let snap = try snapshot(decisionsJSON: """
            {"count": "three", "oldest": "none", "state": "sideways", "fix": 7}
            """)
        let block = try XCTUnwrap(snap.decisions)
        XCTAssertEqual(block.count, 0)
        XCTAssertEqual(block.oldest, [])
        XCTAssertNil(block.state)
        XCTAssertNil(block.fix)
        XCTAssertFalse(block.showsRow)
    }

    func testAtMostThreeTitlesAndNoNegativeCount() throws {
        let titles = (1...5).map { #"{"title": "Decision \#($0)"}"# }.joined(separator: ",")
        let snap = try snapshot(decisionsJSON: #"{"count": -2, "state": "ok", "oldest": [\#(titles)]}"#)
        let block = try XCTUnwrap(snap.decisions)
        XCTAssertEqual(block.oldest.map(\.title), ["Decision 1", "Decision 2", "Decision 3"])
        XCTAssertEqual(block.count, 0)
    }

    func testACardWithNoTitleStillHasRowText() throws {
        let snap = try snapshot(decisionsJSON: #"{"count": 1, "state": "ok", "oldest": [{"title": ""}]}"#)
        XCTAssertEqual(snap.decisions?.oldest.first?.title, "untitled decision")
    }

    // MARK: - When the row shows

    func testNothingWaitingOnAnAnsweredPageShowsNoRow() {
        XCTAssertFalse(DecisionsBlock(count: 0, state: .ok).showsRow)
        XCTAssertTrue(DecisionsBlock(count: 1, state: .ok).showsRow)
        XCTAssertTrue(DecisionsBlock(count: 0, state: .inboxProblem, problemCode: "stopped").showsRow)
    }

    // MARK: - What the row says

    func testTheProblemTextNamesWhatIsWrong() {
        XCTAssertEqual(DecisionsGroup.problemText(.samplePageDown), "The decision page is not running.")
        XCTAssertEqual(DecisionsGroup.problemText(
            DecisionsBlock(count: 0, state: .pageDown, problemCode: "not_answering")),
            "The decision page does not answer.")
        XCTAssertEqual(DecisionsGroup.problemText(
            DecisionsBlock(count: 0, state: .inboxProblem, problemCode: "stopped")),
            "The Inbox cannot give the decisions (stopped).")
        XCTAssertEqual(DecisionsGroup.problemText(
            DecisionsBlock(count: 0, state: .inboxProblem, problemCode: "bad_answer")),
            "The decision page gave an answer the card cannot read.")
    }

    func testEveryProblemRowCarriesAFix() {
        let pageDown = DecisionsBlock.samplePageDown
        XCTAssertEqual(DecisionsGroup.actionText(pageDown, didCopy: false), "copy command")
        XCTAssertEqual(DecisionsGroup.actionText(pageDown, didCopy: true), "copied")
        let inbox = DecisionsBlock(count: 0, state: .inboxProblem, problemCode: "stopped",
                                   fix: "Open the decision page. It shows the fix.")
        XCTAssertEqual(DecisionsGroup.actionText(inbox, didCopy: false), "open page ↗")
        XCTAssertEqual(DecisionsGroup.help(inbox), "Open the decision page")
    }

    func testTheRowCountsTheRestAfterTheFirstTitle() {
        XCTAssertEqual(DecisionsGroup.moreText(.sampleWaiting), "+2 more")
        XCTAssertNil(DecisionsGroup.moreText(DecisionsBlock(count: 1, state: .ok)))
    }

    func testTheRowOpensOnlyTheLoopbackPage() {
        XCTAssertEqual(DecisionsBlock.pageURL.absoluteString, "http://127.0.0.1:4820")
        let hostile = DecisionsBlock(count: 1, oldest: [DecisionSummary(title: "https://evil.example/x", type: "open me")],
                                     state: .ok)
        XCTAssertEqual(DecisionsGroup.click(hostile), .open(DecisionsBlock.pageURL))
        let inbox = DecisionsBlock(count: 0, state: .inboxProblem, problemCode: "stopped", fixCommand: "rm -rf ~")
        XCTAssertEqual(DecisionsGroup.click(inbox), .open(DecisionsBlock.pageURL))
        XCTAssertEqual(DecisionsGroup.click(.samplePageDown), .copy(DecisionsBlock.samplePageDown.fixCommand!))
        let noCommand = DecisionsBlock(count: 0, state: .pageDown, problemCode: "not_running", fix: "Start it.")
        XCTAssertEqual(DecisionsGroup.click(noCommand), .open(DecisionsBlock.pageURL))
    }

    // MARK: - Menu bar count

    func testTheBarCountsWaitingDecisionsWithBlockedSessions() {
        func snap(_ decisions: DecisionsBlock?) -> HUDSnapshot {
            HUDSnapshot(version: 6, generatedAt: nil, subscriptions: [],
                        agents: [waitingAgent(1), waitingAgent(2)], value: nil, soonestReset: nil,
                        decisions: decisions)
        }
        XCTAssertEqual(MenuBarContentView(snapshot: snap(.sampleWaiting)).needsYouCount, 5)
        XCTAssertEqual(MenuBarContentView(snapshot: snap(.samplePageDown)).needsYouCount, 2)
        XCTAssertEqual(MenuBarContentView(snapshot: snap(nil)).needsYouCount, 2)
    }

    // MARK: - The card

    @MainActor
    private func height(_ snapshot: HUDSnapshot) -> CGFloat {
        let renderer = ImageRenderer(content: PopoverCard(snapshot: snapshot, now: HUDSnapshot.previewNow))
        return renderer.cgImage.map { CGFloat($0.height) / renderer.scale } ?? 0
    }

    @MainActor
    func testTheCardGrowsByTheRowOnlyWhenItHasSomethingToSay() {
        let none = height(.sampleAllClear)
        let waiting = height(HUDSnapshot.sampleAllClear.with(decisions: .sampleWaiting))
        let down = height(HUDSnapshot.sampleAllClear.with(decisions: .samplePageDown))
        XCTAssertGreaterThan(none, 0)
        XCTAssertGreaterThan(waiting, none + 20)
        XCTAssertGreaterThan(down, waiting)
    }

    @MainActor
    func testDecisionsAloneOpenNeedsYou() {
        let quiet = HUDSnapshot(version: 6, generatedAt: nil, subscriptions: [], agents: [],
                                value: nil, soonestReset: nil)
        let noRow = HUDSnapshot(version: 6, generatedAt: nil, subscriptions: [], agents: [],
                                value: nil, soonestReset: nil, decisions: DecisionsBlock(count: 0, state: .ok))
        let waiting = HUDSnapshot(version: 6, generatedAt: nil, subscriptions: [], agents: [],
                                  value: nil, soonestReset: nil, decisions: .sampleWaiting)
        XCTAssertEqual(height(noRow), height(quiet))
        XCTAssertGreaterThan(height(waiting), height(quiet) + 40)
    }
}

private extension HUDSnapshot {
    func with(decisions: DecisionsBlock?) -> HUDSnapshot {
        HUDSnapshot(version: version, generatedAt: generatedAt, subscriptions: subscriptions,
                    agents: agents, value: value, soonestReset: soonestReset, setup: setup,
                    swap: swap, staticFindings: staticFindings, decisions: decisions)
    }
}
