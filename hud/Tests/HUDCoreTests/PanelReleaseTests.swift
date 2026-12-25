#if canImport(AppKit)
import AppKit
import SwiftUI
import XCTest
@testable import HUDCore

@MainActor
final class PanelReleaseTests: XCTestCase {

    /// The panel is never ordered in, so the test shows no window.
    func testAReleasedPanelLetsGoOfTheCard() {
        weak var releasedPanel: NSPanel?
        weak var releasedContent: NSViewController?

        autoreleasepool {
            let panel = NSPanel(
                contentRect: NSRect(x: 0, y: 0, width: 100, height: 100),
                styleMask: [.nonactivatingPanel, .borderless],
                backing: .buffered,
                defer: true
            )
            let content = NSHostingController(rootView: AnyView(Text("card")))
            panel.contentViewController = content
            releasedPanel = panel
            releasedContent = content

            PanelRelease.hideAndRelease(panel)
            XCTAssertNotNil(panel.contentViewController, "the content must outlive the click that closed the card")
        }

        let released = expectation(description: "the next main-loop turn")
        DispatchQueue.main.async { released.fulfill() }
        wait(for: [released], timeout: 5)

        XCTAssertNil(releasedContent)
        XCTAssertNil(releasedPanel)
    }
}
#endif
