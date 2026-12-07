import AppKit
import SwiftUI

/// Keeps the roll sidebar's table out of the keyboard's way until the user
/// deliberately clicks into it.
///
/// A `List` in a sidebar is the window's initial first responder and keeps
/// answering ↑/↓ (roll selection) whenever focus has nowhere better to go —
/// which, on the Edit tab, is most of the time. The gate sets the underlying
/// `NSTableView`'s `refusesFirstResponder`, so it cannot take focus on its own
/// (at launch, after a sheet closes, when another view resigns), and lifts that
/// only for a mouse-down inside the sidebar. A click anywhere else puts the
/// refusal back and, if the table held focus, takes it away, so the arrows
/// belong to the filmstrip and preview again.
struct SidebarFocusGate: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView {
        let view = GateView()
        view.isHidden = true
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {}

    /// Finds the sidebar's table and watches mouse-downs for the window.
    final class GateView: NSView {
        private var monitor: Any?
        private weak var table: NSTableView?

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            removeMonitor()
            guard window != nil else { return }
            // The table is built alongside this view: look once layout has run.
            DispatchQueue.main.async { [weak self] in self?.attach() }
        }

        deinit { if let monitor { NSEvent.removeMonitor(monitor) } }

        private func removeMonitor() {
            if let monitor { NSEvent.removeMonitor(monitor) }
            monitor = nil
        }

        private func attach() {
            guard let window, let table = findTable() else { return }
            self.table = table
            table.refusesFirstResponder = true
            if window.firstResponder === table {
                _ = window.makeFirstResponder(nil)
            }
            monitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) {
                [weak self] event in
                self?.handleMouseDown(event)
                return event
            }
        }

        private func handleMouseDown(_ event: NSEvent) {
            guard let table, let window, event.window === window else { return }
            let region = table.enclosingScrollView ?? table
            let point = region.convert(event.locationInWindow, from: nil)
            if region.bounds.contains(point) {
                table.refusesFirstResponder = false
            } else {
                table.refusesFirstResponder = true
                if window.firstResponder === table {
                    _ = window.makeFirstResponder(nil)
                }
            }
        }

        /// The nearest table at or above this view's position in the tree.
        private func findTable() -> NSTableView? {
            var ancestor = superview
            while let current = ancestor {
                if let found = Self.firstTable(in: current) { return found }
                ancestor = current.superview
            }
            return nil
        }

        private static func firstTable(in view: NSView) -> NSTableView? {
            if let table = view as? NSTableView { return table }
            for child in view.subviews {
                if let found = firstTable(in: child) { return found }
            }
            return nil
        }
    }
}
