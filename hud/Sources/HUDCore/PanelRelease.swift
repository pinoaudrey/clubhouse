#if canImport(AppKit)
import AppKit

public enum PanelRelease {

    /// Take the card off screen and let go of everything it holds.
    ///
    /// An ordered-out window keeps its content, so a closed card would keep its
    /// graphics memory and redraw on every poll. The caller drops its own
    /// reference too, and builds a new panel for the next open.
    ///
    /// The content goes one main-loop turn later, because a button inside the
    /// card can be what closes it.
    @MainActor
    public static func hideAndRelease(_ panel: NSPanel) {
        panel.orderOut(nil)
        DispatchQueue.main.async { panel.contentViewController = nil }
    }
}
#endif
