import Foundation
import SwiftUI
import Testing

@testable import NegativeSpace

/// `ContentView.closestExistingAncestor(of:)`: the fallback that lets the
/// folder-choosing panel open somewhere sensible when the last-used folder
/// (persisted in `UserDefaults`) has since been renamed,
/// deleted, or lives on an unmounted volume.
struct ContentViewTests {
    @Test
    func returnsNilForNilInput() {
        #expect(ContentView.closestExistingAncestor(of: nil) == nil)
    }

    @Test
    func returnsTheURLItselfWhenItStillExists() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            #expect(ContentView.closestExistingAncestor(of: directory) == directory)
        }
    }

    @Test
    func walksUpToTheNearestExistingAncestor() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let missing = directory
                .appending(path: "renamed-roll", directoryHint: .isDirectory)
                .appending(path: "2026-01-01", directoryHint: .isDirectory)
            #expect(ContentView.closestExistingAncestor(of: missing) == directory)
        }
    }

    @Test
    func treatsAFileAtThePathAsNotADirectory() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let file = directory.appending(path: "not-a-folder", directoryHint: .notDirectory)
            try Data().write(to: file)
            #expect(ContentView.closestExistingAncestor(of: file) == directory)
        }
    }

    // MARK: - guardedRollSelection

    @Test
    @MainActor
    func guardedRollSelectionAllowsChangeWhenNotBusy() {
        var selection: Roll.ID? = "roll-a"
        let binding = Binding(
            get: { selection },
            set: { selection = $0 }
        )
        let guarded = ContentView.guardedRollSelection(binding, isBusy: false)
        guarded.wrappedValue = "roll-b"
        #expect(selection == "roll-b")
    }

    @Test
    @MainActor
    func guardedRollSelectionIgnoresChangeWhenBusy() {
        var selection: Roll.ID? = "roll-a"
        let binding = Binding(
            get: { selection },
            set: { selection = $0 }
        )
        let guarded = ContentView.guardedRollSelection(binding, isBusy: true)
        guarded.wrappedValue = "roll-b"
        #expect(selection == "roll-a")
    }

    // MARK: - shouldConfirmConvert

    @Test
    func shouldConfirmConvertReturnsFalseForNilRoll() {
        #expect(AddScansStageView.shouldConfirmConvert(into: nil) == false)
    }

    @Test
    func shouldConfirmConvertReturnsFalseForEmptyRoll() {
        let roll = Roll(
            path: URL(filePath: "/tmp/empty"),
            status: .ok,
            reason: nil,
            rollID: "id-1",
            rollName: "Empty",
            negativeCount: 0
        )
        #expect(AddScansStageView.shouldConfirmConvert(into: roll) == false)
    }

    @Test
    func shouldConfirmConvertReturnsFalseForUnreadableRoll() {
        let roll = Roll(
            path: URL(filePath: "/tmp/broken"),
            status: .unreadable,
            reason: Roll.Reason(code: .unknown(""), message: "unreadable"),
            rollID: nil,
            rollName: nil,
            negativeCount: 3
        )
        #expect(AddScansStageView.shouldConfirmConvert(into: roll) == false)
    }

    @Test
    func shouldConfirmConvertReturnsTrueWhenRollHasNegatives() {
        let roll = Roll(
            path: URL(filePath: "/tmp/populated"),
            status: .ok,
            reason: nil,
            rollID: "id-2",
            rollName: "Tri-X",
            negativeCount: 2
        )
        #expect(AddScansStageView.shouldConfirmConvert(into: roll) == true)
    }

    // MARK: - CatalogueDragSupport.filenamesForDrag

    @Test
    func filenamesForDragReturnsSelectionWhenRowIsSelected() {
        let selected: Set = ["a.NEF", "b.NEF", "c.NEF"]
        let names = CatalogueDragSupport.filenamesForDrag(name: "b.NEF", selectedFiles: selected)
        #expect(Set(names) == selected)
    }

    @Test
    func filenamesForDragReturnsOnlyRowWhenNotSelected() {
        let selected: Set = ["a.NEF", "b.NEF"]
        let names = CatalogueDragSupport.filenamesForDrag(name: "c.NEF", selectedFiles: selected)
        #expect(names == ["c.NEF"])
    }

    // MARK: - CatalogueDragSupport encode/decode

    @Test
    func dragPayloadRoundTripsFilenames() {
        let names = ["a.NEF", "b.NEF", "c.NEF"]
        let encoded = CatalogueDragSupport.encodeDragPayload(names)
        #expect(encoded != nil)
        #expect(CatalogueDragSupport.decodeDragPayload(encoded!) == names)
    }

    @Test
    func decodeDragPayloadReturnsNilForInvalidJSON() {
        #expect(CatalogueDragSupport.decodeDragPayload("not json") == nil)
    }

    // MARK: - convertReadyLabel

    @Test
    func convertReadyLabelUsesSingularForOneScan() {
        #expect(AddScansStageView.convertReadyLabel(scanCount: 1) == "1 scan ready to convert")
    }

    @Test
    func convertReadyLabelUsesPluralForMultipleScans() {
        #expect(AddScansStageView.convertReadyLabel(scanCount: 8) == "8 scans ready to convert")
    }

    // MARK: - resolveFileName

    @Test
    func resolveFileNameReturnsNameWhenFileIsInsideInputFolder() {
        let input = URL(filePath: "/photos/scans")
        let file = URL(filePath: "/photos/scans/_DSC4638.NEF")
        #expect(AddScansStageView.resolveFileName(file, relativeTo: input) == "_DSC4638.NEF")
    }

    @Test
    func resolveFileNameReturnsNilWhenFileIsOutsideInputFolder() {
        let input = URL(filePath: "/photos/scans")
        let file = URL(filePath: "/other-folder/_DSC4638.NEF")
        #expect(AddScansStageView.resolveFileName(file, relativeTo: input) == nil)
    }

    @Test
    func resolveFileNameHandlesTrailingSlash() {
        let input = URL(filePath: "/photos/scans/")
        let file = URL(filePath: "/photos/scans/_DSC4638.NEF")
        #expect(AddScansStageView.resolveFileName(file, relativeTo: input) == "_DSC4638.NEF")
    }

    // MARK: - NewRollSheet.defaultName

    @Test
    func defaultRollNameIncludesDateAndTimeInUSLocale() {
        var components = DateComponents()
        components.year = 2026
        components.month = 8
        components.day = 12
        components.hour = 15
        components.minute = 34
        let calendar = Calendar(identifier: .gregorian)
        let date = calendar.date(from: components)!

        let name = NewRollSheet.defaultName(at: date, locale: Locale(identifier: "en_US"))

        #expect(name.contains("Aug"))
        #expect(name.contains("12"))
        #expect(name.contains("2026"))
        #expect(name.contains("3:34") || name.contains("15:34"))
    }

    @Test
    func defaultRollNameUsesLocaleFormatting() {
        var components = DateComponents()
        components.year = 2026
        components.month = 8
        components.day = 12
        components.hour = 15
        components.minute = 34
        let calendar = Calendar(identifier: .gregorian)
        let date = calendar.date(from: components)!

        let usName = NewRollSheet.defaultName(at: date, locale: Locale(identifier: "en_US"))
        let deName = NewRollSheet.defaultName(at: date, locale: Locale(identifier: "de_DE"))

        #expect(!usName.isEmpty)
        #expect(!deName.isEmpty)
        #expect(usName != deName)
    }
}
