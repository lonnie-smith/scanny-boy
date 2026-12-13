import Foundation
import Testing

@testable import NegativeSpace

@Suite("App keyboard state")
@MainActor
struct AppKeyboardStateTests {
    @Test("select-all is available on catalogue and browser tabs when idle")
    func canSelectAll() {
        let keyboard = AppKeyboardState()
        keyboard.isBusy = false

        keyboard.workspaceTab = .edit
        #expect(keyboard.canSelectAll)

        keyboard.workspaceTab = .metadata
        #expect(keyboard.canSelectAll)

        keyboard.workspaceTab = .export
        #expect(!keyboard.canSelectAll)

        keyboard.workspaceTab = .edit
        keyboard.isBusy = true
        #expect(!keyboard.canSelectAll)
    }

    @Test("an intake sheet routes select-all to Add Scans and blocks workspace shortcuts")
    func intakeSheetGatesShortcuts() {
        let keyboard = AppKeyboardState()
        keyboard.workspaceTab = .edit
        keyboard.previewHasOutput = true
        keyboard.previewPaneMounted = true

        keyboard.intake = .addScans
        #expect(keyboard.canSelectAll)
        #expect(!keyboard.canRotate)
        #expect(!keyboard.canCrop)
        #expect(!keyboard.canZoom)
        #expect(!keyboard.canNavigate)

        keyboard.intake = .capture
        #expect(!keyboard.canSelectAll)
        #expect(!keyboard.canNavigate)

        keyboard.intake = nil
        #expect(keyboard.canSelectAll)
        #expect(keyboard.canRotate)
        #expect(keyboard.canNavigate)
    }

    @Test("intake commands need a selected roll, no open sheet, and an idle app")
    func canOpenIntake() {
        let keyboard = AppKeyboardState()
        #expect(!keyboard.canOpenIntake)

        keyboard.hasSelectedRoll = true
        #expect(keyboard.canOpenIntake)

        keyboard.intake = .capture
        #expect(!keyboard.canOpenIntake)

        keyboard.intake = nil
        keyboard.isBusy = true
        #expect(!keyboard.canOpenIntake)
    }

    @Test("zoom requires the Edit tab, output, and a mounted preview pane")
    func canZoom() {
        let keyboard = AppKeyboardState()
        keyboard.workspaceTab = .edit
        keyboard.previewHasOutput = true
        keyboard.previewPaneMounted = true

        #expect(keyboard.canZoom)

        keyboard.workspaceTab = .metadata
        #expect(!keyboard.canZoom)

        keyboard.workspaceTab = .edit
        keyboard.previewPaneMounted = false
        #expect(!keyboard.canZoom)

        keyboard.previewPaneMounted = true
        keyboard.previewOperationsBlocked = true
        #expect(!keyboard.canZoom)
    }

    @Test("performToggleZoom bumps the request counter for PreviewPane")
    func performToggleZoomRequests() {
        let keyboard = AppKeyboardState()
        #expect(keyboard.zoomToggleRequest == 0)
        keyboard.performToggleZoom()
        #expect(keyboard.zoomToggleRequest == 1)
        keyboard.performToggleZoom()
        #expect(keyboard.zoomToggleRequest == 2)
    }

    @Test("navigation is limited to Edit and Metadata while idle")
    func canNavigate() {
        let keyboard = AppKeyboardState()

        keyboard.workspaceTab = .edit
        #expect(keyboard.canNavigate)

        keyboard.workspaceTab = .metadata
        #expect(keyboard.canNavigate)

        keyboard.workspaceTab = .export
        #expect(!keyboard.canNavigate)

        keyboard.workspaceTab = .edit
        keyboard.isBusy = true
        #expect(!keyboard.canNavigate)
    }

    @Test("rotate requires Edit tab output and an idle preview")
    func canRotate() {
        let keyboard = AppKeyboardState()
        keyboard.workspaceTab = .edit
        keyboard.previewHasOutput = true

        #expect(keyboard.canRotate)

        keyboard.previewHasOutput = false
        #expect(!keyboard.canRotate)

        keyboard.previewHasOutput = true
        keyboard.previewOperationsBlocked = true
        #expect(!keyboard.canRotate)
    }

    @Test("crop requires Edit tab output, a mounted preview, and idle or active crop")
    func canCrop() {
        let keyboard = AppKeyboardState()
        keyboard.workspaceTab = .edit
        keyboard.previewHasOutput = true
        keyboard.previewPaneMounted = true

        #expect(keyboard.canCrop)

        keyboard.previewHasOutput = false
        #expect(!keyboard.canCrop)

        keyboard.previewHasOutput = true
        keyboard.previewPaneMounted = false
        #expect(!keyboard.canCrop)

        keyboard.previewPaneMounted = true
        keyboard.previewOperationsBlocked = true
        #expect(!keyboard.canCrop)

        keyboard.cropSessionActive = true
        #expect(keyboard.canCrop)
    }

    @Test("forceNavigate reads the notification flag")
    func forceNavigateFlag() {
        AppKeyboard.post(.negativeSpaceSelectPrevious)
        let plain = Notification(name: .negativeSpaceSelectPrevious)
        #expect(!AppKeyboard.forceNavigate(from: plain))

        AppKeyboard.post(.negativeSpaceSelectPrevious, forceNavigate: true)
        let forced = Notification(
            name: .negativeSpaceSelectPrevious,
            userInfo: [AppKeyboard.forceNavigateKey: true]
        )
        #expect(AppKeyboard.forceNavigate(from: forced))
    }
}
