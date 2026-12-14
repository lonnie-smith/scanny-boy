import XCTest

/// A launch smoke test for the built app.
///
/// Chunk 8 built this target but left it out of the scheme's test targets: its
/// runner would not start on the development machine, and a required check
/// that fails at random is worse than no check. Chunk 10 owns it, and the
/// runner now starts, so it is part of the test action again.
///
/// It deliberately stays a smoke test. Everything the run UI actually decides
/// — progress from counts, what counts as published, cancellation, the
/// manifest — is decided in `RunModel` and `ConfigurationModel` and is tested
/// directly there, against real events and the real helper. Driving
/// `NSOpenPanel` through XCUITest would buy assertions about AppKit rather
/// than about Negative Space.
final class NegativeSpaceUITests: XCTestCase {
    /// Section 4: "Never test the library against the real `~/Pictures`."
    /// The app honours `NEGATIVE_SPACE_LIBRARY_BASE` (a Debug-only override,
    /// mirroring `CLILocator`'s `NEGATIVE_SPACE_CLI`) so this suite can point it
    /// at a fresh temporary directory instead of the real library. The
    /// helper honours `NEGATIVE_SPACE_LIBRARY_DB` for the same reason: without
    /// it, the launched app's every `roll init` and `run` registers its
    /// rolls in the *real* library database, whose `folder_path` rows then
    /// outlive the deleted temporary folders.
    @MainActor
    private func launchedApp() -> XCUIApplication {
        let app = XCUIApplication()
        let tempLibrary = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-ui-tests-\(UUID().uuidString)", directoryHint: .isDirectory)
        app.launchEnvironment["NEGATIVE_SPACE_LIBRARY_BASE"] = tempLibrary.path
        app.launchEnvironment["NEGATIVE_SPACE_LIBRARY_DB"] = tempLibrary
            .appending(path: "library.db").path
        app.launch()
        return app
    }

    /// `XCUIApplication` is main-actor isolated under Swift 6, so the test
    /// method has to be too.
    @MainActor
    func testAppLaunchesIntoTheLibrarySidebar() {
        let app = launchedApp()

        // Chunk P3-10: the app now launches into the library sidebar, not
        // directly into a configuration form — no roll is selected yet, so
        // there is nothing to configure. The "New Roll" toolbar button
        // existing (and being enabled) is what proves the CLI helper
        // resolved: otherwise the app shows `HelperUnavailableView` instead
        // of any of this.
        let newRoll = app.buttons["newRollButton"]
        XCTAssertTrue(newRoll.waitForExistence(timeout: 30))
        XCTAssertTrue(newRoll.isEnabled)
        XCTAssertFalse(app.staticTexts["Negative Space's CLI helper is unavailable"].exists)
    }

}
