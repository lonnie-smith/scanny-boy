import Foundation
import Testing

@testable import NegativeSpace

/// Drives `EditModel` against a fake `roll info` response, in the same style
/// `ConfigurationModelTests` and `RollLibraryTests` already use for a
/// synthetic helper.
@Suite("Edit model (Chunk P3-12)")
@MainActor
struct EditModelTests {
    private static func isolatedRunner(rollInfoLines: [String]) throws -> CLIRunner {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        func echoLines(_ lines: [String]) -> String {
            lines.map { "echo '\($0)'" }.joined(separator: "\n")
        }
        let executable = try TestSupport.writeTestExecutable(echoLines(rollInfoLines), in: directory)
        return CLIRunner(executable: executable)
    }

    /// One `negative` object for the `roll_info` manifest, with every field
    /// `EditModel` reads.
    private static func negativeJSON(
        negativeID: String,
        sequence: Int?,
        status: String = "completed",
        intended: String?,
        applied: String?,
        rotation: Int = 0,
        flipped: Bool = false,
        previewPath: String? = nil,
        metadata: String? = nil,
        toneSnapGamma: Double? = nil,
        toneDensity: Double? = nil
    ) -> String {
        let sequenceJSON = sequence.map { "\($0)" } ?? "null"
        let intendedJSON = intended.map { "\"\($0)\"" } ?? "null"
        let appliedJSON = applied.map { "\"\($0)\"" } ?? "null"
        let previewJSON = previewPath.map { "\"\($0)\"" } ?? "null"
        let metadataJSON = metadata ?? "null"
        let toneSnapJSON = toneSnapGamma.map { "\($0)" } ?? "null"
        let toneDensityJSON = toneDensity.map { "\($0)" } ?? "null"
        return """
            {"negative_id":"\(negativeID)","run_id":"r","sequence":\(sequenceJSON),\
            "members":["a.NEF"],\
            "expected_output":"\(negativeID).tif","status":"\(status)",\
            "output":{"name":"\(negativeID).tif","size":1,"sha256":"\(String(repeating: "a", count: 64))","width":1,"height":1},\
            "frames":[],"pairs":[],"global_rms_px":null,"canvas":null,"valid_rect":null,\
            "fill_color":[0,0,0],"rebate_deviation_px":null,"error_code":null,"error_message":null,\
            "capture_time":{"source_datetime_original":null,\
            "intended_datetime_original":\(intendedJSON),\
            "applied_datetime_original":\(appliedJSON),"date_override":null},\
            "metadata":\(metadataJSON),\
            "preview_path":\(previewJSON),\
            "rotation_quarter_turns":\(rotation),"flipped_horizontally":\(flipped),\
            "tone_snap_gamma":\(toneSnapJSON),\
            "tone_density":\(toneDensityJSON),"tone_shadow_density":null,\
            "tone_highlight_density":null}
            """
    }

    private static func toneParamsJSON(from adjustment: ToneAdjustment?) -> String {
        guard let adjustment else {
            return """
            "snap_gamma":null,"density":null,"shadow_density":null,\
            "highlight_density":null
            """
        }
        return """
            "snap_gamma":\(adjustment.snapGamma),\
            "density":\(adjustment.density),"shadow_density":\(adjustment.shadowDensity),\
            "highlight_density":\(adjustment.highlightDensity)
            """
    }

    private static func rollInfoEvent(
        negatives: [String], metadata: String? = nil
    ) -> String {
        TestEvents.line(
            #"{"event":"roll_info","manifest":\#(manifestJSON(negatives: negatives, metadata: metadata))}"#
        )
    }

    /// The manifest object shared by the `roll_info` and `metadata_updated`
    /// events.
    private static func manifestJSON(
        negatives: [String], metadata: String? = nil
    ) -> String {
        let metadataJSON = metadata ?? #"{"roll_capture_date":null,"last_applied_at":null,"film":null,"iso":null,"city":null,"state":null,"camera":null,"lens":null,"caption":null}"#
        return """
            {"manifest_format_version":5,"manifest_kind":"roll","negative_space_version":"0.3.0",\
            "roll_id":"roll-1","roll_name":"Test Roll",\
            "created_at":"2026-08-02T00:00:00Z","updated_at":"2026-08-02T00:00:00Z",\
            "processing_params":{},\
            "icc_profile":{"name":"x.icc","sha256":"\(String(repeating: "b", count: 64))"},\
            "stitch_params":{},"runs":[],"sources":[],\
            "negatives":[\(negatives.joined(separator: ","))],\
            "metadata":\(metadataJSON)}
            """
    }

    @Test("Camera is roll-only; lens and caption fall back to the roll per image")
    func testCameraIsRollOnlyAndLensCaptionFallBack() async throws {
        #expect(RollManifest.rollOnlyMetadataFields == ["film", "iso", "camera"])
        #expect(RollManifest.metadataFields == ["city", "state", "lens", "caption"])

        let rollMetadata = #"{"roll_capture_date":null,"last_applied_at":null,"film":null,"iso":null,"city":null,"state":null,"camera":"Pentax 67","lens":"90mm","caption":"Roll caption"}"#
        // A negative from the current CLI carries no `camera` key at all.
        let inherited = Self.negativeJSON(
            negativeID: "n1", sequence: 1, intended: nil, applied: nil,
            metadata: #"{"city":null,"state":null,"lens":null,"caption":null}"#
        )
        let overridden = Self.negativeJSON(
            negativeID: "n2", sequence: 2, intended: nil, applied: nil,
            metadata: #"{"city":null,"state":null,"lens":"55mm","caption":"Own caption"}"#
        )
        // A manifest from before the change may still carry a per-negative
        // `camera`; it is ignored rather than shadowing the roll's camera.
        let legacy = Self.negativeJSON(
            negativeID: "n3", sequence: 3, intended: nil, applied: nil,
            metadata: #"{"city":null,"state":null,"camera":"Stale","lens":null,"caption":null}"#
        )
        let runner = try Self.isolatedRunner(
            rollInfoLines: [
                Self.rollInfoEvent(negatives: [inherited, overridden, legacy], metadata: rollMetadata)
            ]
        )
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        let negatives = model.visibleNegatives
        #expect(negatives.count == 3)
        #expect(model.roll?.metadata.camera == "Pentax 67")
        for negative in negatives {
            #expect(model.effectiveValue(of: negative, field: "camera") == "Pentax 67")
        }
        #expect(model.effectiveValue(of: negatives[0], field: "lens") == "90mm")
        #expect(model.effectiveValue(of: negatives[0], field: "caption") == "Roll caption")
        #expect(model.effectiveValue(of: negatives[1], field: "lens") == "55mm")
        #expect(model.effectiveValue(of: negatives[1], field: "caption") == "Own caption")
        #expect(negatives[0].metadata.lens == nil)
        #expect(negatives[1].metadata.lens == "55mm")
        #expect(negatives[2].metadata["camera"] == nil)
    }

    @Test("ImageMetadata.effective prefers the negative's own value, else the roll's")
    func testImageMetadataEffectiveFallback() {
        let roll = RollManifest.Metadata(
            rollCaptureDate: nil, lastAppliedAt: nil, film: nil, iso: nil,
            city: nil, state: nil, camera: "Nikon F3", lens: "50mm", caption: "Roll"
        )
        let own = RollManifest.ImageMetadata(city: nil, state: nil, lens: "35mm", caption: nil)

        #expect(RollManifest.ImageMetadata.effective(own, roll: roll, field: "lens") == "35mm")
        #expect(RollManifest.ImageMetadata.effective(own, roll: roll, field: "caption") == "Roll")
        #expect(RollManifest.ImageMetadata.effective(.empty, roll: roll, field: "lens") == "50mm")
        // Camera is not an image field: it always resolves to the roll's.
        #expect(own["camera"] == nil)
        #expect(RollManifest.ImageMetadata.effective(own, roll: roll, field: "camera") == "Nikon F3")
    }

    @Test("Effective metadata resolves the live fallback")
    func testEffectiveMetadataResolvesLiveFallback() async throws {
        // The roll carries the fallback city; the second negative has its
        // own explicit value that must win.
        let rollMetadata = #"{"roll_capture_date":null,"last_applied_at":null,"film":null,"iso":null,"city":"Porto","state":null,"camera":null,"lens":null,"caption":null}"#
        let inherited = Self.negativeJSON(
            negativeID: "n1", sequence: 1, intended: nil, applied: nil
        )
        let explicit = Self.negativeJSON(
            negativeID: "n2", sequence: 2, intended: nil, applied: nil,
            metadata: #"{"city":"Lisbon","state":null,"lens":null,"caption":null}"#
        )
        let runner = try Self.isolatedRunner(
            rollInfoLines: [Self.rollInfoEvent(negatives: [inherited, explicit], metadata: rollMetadata)]
        )
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        #expect(model.effectiveValue(of: model.visibleNegatives[0], field: "city") == "Porto")
        #expect(model.effectiveValue(of: model.visibleNegatives[1], field: "city") == "Lisbon")
        #expect(model.effectiveValues(of: model.visibleNegatives, field: "city").count == 2)
        #expect(model.effectiveValues(of: [model.visibleNegatives[0]], field: "state").count == 1)
    }

    @Test("Unranked negatives sort after ranked ones, and every negative is visible")
    func testUnrankedNegativesSortAfterRankedOnes() async throws {
        let unranked = Self.negativeJSON(
            negativeID: "n1", sequence: nil, intended: nil, applied: nil
        )
        let ranked = Self.negativeJSON(
            negativeID: "n2", sequence: 1, intended: nil, applied: nil
        )
        let runner = try Self.isolatedRunner(
            rollInfoLines: [Self.rollInfoEvent(negatives: [unranked, ranked])]
        )
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.negativeID) == ["n2", "n1"])
    }

    @Test("The rectification block decodes tolerantly: present, absent, and malformed")
    func testRectificationDecodesTolerantly() async throws {
        let withRect = Self.negativeJSON(
            negativeID: "n1", sequence: 1, intended: nil, applied: nil
        ).replacingOccurrences(
            of: "\"rebate_deviation_px\":null",
            with: """
            "rebate_deviation_px":null,\
            "rectification":{"l":[3.1e-07,-3.8e-07],"centre":[3032.0,2020.0],\
            "frame_size":[4040,6064],"rms_before_px":1.41,"rms_after_px":0.83,\
            "relative_improvement":0.41,"pair_count":3}
            """
        )
        let withMalformed = Self.negativeJSON(
            negativeID: "n2", sequence: 2, intended: nil, applied: nil
        ).replacingOccurrences(
            of: "\"rebate_deviation_px\":null",
            with: "\"rebate_deviation_px\":null,\"rectification\":{\"l\":[1.0]}"
        )
        let runner = try Self.isolatedRunner(
            rollInfoLines: [
                Self.rollInfoEvent(negatives: [withRect, withMalformed])
            ]
        )
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        let rectified = model.visibleNegatives.first { $0.negativeID == "n1" }
        #expect(rectified?.rectification?.lX == 3.1e-07)
        #expect(rectified?.rectification?.relativeImprovement == 0.41)
        // A malformed block is no block: nil, never a crash.
        let rejected = model.visibleNegatives.first { $0.negativeID == "n2" }
        #expect(rejected?.rectification == nil)
    }

    @Test("Refresh re-reads the manifest a run just rewrote")
    func testRefreshPicksUpNegativesAddedAfterTheFirstFetch() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let empty = Self.rollInfoEvent(negatives: [])
        let fresh = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(
                negativeID: "n1", sequence: 1,
                intended: "2026-08-02T12:00:00", applied: nil
            ),
            Self.negativeJSON(
                negativeID: "n2", sequence: 2,
                intended: "2026-08-02T12:00:01", applied: nil
            ),
        ])
        // The fake helper's first `roll info` sees the empty roll the
        // user just created; every later one sees the two negatives a
        // run has since stitched into it. The marker lives next to the
        // script itself: the helper's working directory is not writable
        // (or shared), so a bare relative path would never flip.
        let marker = directory.appending(path: "second-call").path
        let script = """
            if [ -f '\(marker)' ]; then
              echo '\(fresh)'
            else
              : > '\(marker)'
              echo '\(empty)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = EditModel(runner: CLIRunner(executable: executable))

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        #expect(model.visibleNegatives.isEmpty)

        // `ContentView`'s run-completion tail calls exactly this; the
        // roll URL itself never changes, so nothing else would refetch.
        model.refresh()
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.negativeID) == ["n1", "n2"])
    }

    // MARK: - Delete

    /// A helper whose `edit delete` invocations emit the delete stream and
    /// whose `roll info` invocations flip from the full manifest to the
    /// post-delete one, via a marker beside the script (the helper's own
    /// working directory is not writable).
    private static func deleteRunner(
        _ directory: URL, deleting deletedID: String, negatives: [String]
    ) throws -> CLIRunner {
        func negative(_ id: String, sequence: Int) -> String {
            Self.negativeJSON(negativeID: id, sequence: sequence, intended: nil, applied: nil)
        }
        let initial = Self.rollInfoEvent(
            negatives: negatives.enumerated().map { index, id in
                negative(id, sequence: index + 1)
            }
        )
        let fresh = Self.rollInfoEvent(
            negatives: negatives.filter { $0 != deletedID }.enumerated().map { index, id in
                negative(id, sequence: index + 1)
            }
        )
        let marker = directory.appending(path: "deleted").path
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "delete" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit delete"}'
              echo '{"protocol_version":32,"event":"negative_deleted","negative_id":"\(deletedID)","output":"\(deletedID).tif"}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(fresh)'
              else
                : > '\(marker)'
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    @Test("Delete removes the negative and selects its neighbour")
    func testDeleteRemovesTheNegativeAndSelectsItsNeighbour() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.deleteRunner(directory, deleting: "n1", negatives: ["n1", "n2", "n3"])
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let first = model.selectedNegative

        await model.delete([first!])
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.negativeID) == ["n2", "n3"])
        #expect(model.selectedNegative?.negativeID == "n2")
    }

    @Test("Deleting the last negative selects the previous one")
    func testDeletingTheLastNegativeSelectsThePreviousOne() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.deleteRunner(directory, deleting: "n2", negatives: ["n1", "n2"])
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        // Select the last negative explicitly before deleting it.
        model.selectedNegativeID = "n2"

        await model.delete([model.selectedNegative!])
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.negativeID) == ["n1"])
        #expect(model.selectedNegative?.negativeID == "n1")
    }

    @Test("A failed delete leaves the roll and the selection alone")
    func testFailedDeleteLeavesTheRollAlone() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        // The helper never emits `negative_deleted`: the CLI refused.
        let alone = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit delete"}'
              echo '{"protocol_version":32,"event":"error","code":"ROLL_NOT_FOUND","message":"gone"}'
              echo '{"protocol_version":32,"event":"finished","status":"failed","exit_status":1}'
            else
              echo '\(alone)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = EditModel(runner: CLIRunner(executable: executable))

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let selected = model.selectedNegative

        await model.delete([selected!])
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.negativeID) == ["n1"])
        #expect(model.selectedNegative?.negativeID == "n1")
        #expect(!model.isDeleting)
    }

    // MARK: - Multi-select

    /// Three ranked negatives n1..n3 in every test below.
    private static func multiSelectModel(
        _ runner: CLIRunner
    ) async throws -> EditModel {
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        return model
    }

    private static func threeNegativeRunner() throws -> CLIRunner {
        try isolatedRunner(rollInfoLines: [
            rollInfoEvent(negatives: [
                negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
                negativeJSON(negativeID: "n2", sequence: 2, intended: nil, applied: nil),
                negativeJSON(negativeID: "n3", sequence: 3, intended: nil, applied: nil),
            ])
        ])
    }

    @Test("A plain click selects one frame; shift-click extends a range from the anchor")
    func testPlainAndShiftClickSelection() async throws {
        let model = try await Self.multiSelectModel(try Self.threeNegativeRunner())

        model.select("n2")
        #expect(model.isSelected("n2"))
        #expect(!model.isSelected("n1") && !model.isSelected("n3"))

        // Shift extends from the anchor (n2, last clicked) backwards.
        model.select("n1", extendingRange: true)
        #expect(model.isSelected("n1") && model.isSelected("n2") && !model.isSelected("n3"))

        // The anchor never moved, so another shift re-extends from n2.
        model.select("n3", extendingRange: true)
        #expect(!model.isSelected("n1") && model.isSelected("n2") && model.isSelected("n3"))

        // A fresh anchor lets one shift span everything.
        model.select("n1")
        model.select("n3", extendingRange: true)
        #expect(model.isSelected("n1") && model.isSelected("n2") && model.isSelected("n3"))
    }

    @Test("Command-click toggles frames in and out of the selection")
    func testCommandClickToggles() async throws {
        let model = try await Self.multiSelectModel(try Self.threeNegativeRunner())

        model.select("n1")
        model.select("n3", additive: true)
        #expect(model.isSelected("n1") && model.isSelected("n3") && !model.isSelected("n2"))

        // Toggling n3 again removes it.
        model.select("n3", additive: true)
        #expect(model.isSelected("n1") && !model.isSelected("n2") && !model.isSelected("n3"))
    }

    @Test("Cmd-A selects all, Cmd-D deselects all but keeps the anchor")
    func testSelectAllAndDeselectAll() async throws {
        let model = try await Self.multiSelectModel(try Self.threeNegativeRunner())
        model.select("n2")

        model.selectAll()
        #expect(model.selectionTargets.map(\.negativeID) == ["n1", "n2", "n3"])
        #expect(model.selectedNegative?.negativeID == "n2")

        model.deselectAll()
        #expect(model.selectionTargets.map(\.negativeID) == ["n2"])
    }

    @Test("Arrow navigation collapses a multi-selection to one frame")
    func testKeyboardNavigationCollapsesSelection() async throws {
        let model = try await Self.multiSelectModel(try Self.threeNegativeRunner())
        model.select("n1")
        model.selectAll()

        model.selectNext()

        #expect(model.selectionTargets.map(\.negativeID) == ["n2"])
    }

    @Test("An empty selection acts on the previewed frame alone")
    func testEmptySelectionFallsBackToAnchor() async throws {
        let model = try await Self.multiSelectModel(try Self.threeNegativeRunner())

        #expect(model.selectionTargets.map(\.negativeID) == ["n1"])
    }

    // MARK: - Batch rotate

    /// A helper whose `edit rotate` emits one `edit_recorded` per `--negative`
    /// argument it received (echoing them back so the test can assert the
    /// batch reached the CLI), and whose `roll info` flips to a rotated
    /// manifest after the first edit.
    private static func batchRotateRunner(
        _ directory: URL, negativeIDs: [String], delay: Double = 0
    ) throws -> CLIRunner {
        let events = negativeIDs.map { id in
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"\(id)",\
            "edit":{"id":1,"negative_id":"\(id)","position":1,"op":"rotate",\
            "params":{"direction":"cw"},"created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":1,"flipped_horizontally":false,"preview_path":null}
            """
        }
        let initial = rollInfoEvent(negatives: negativeIDs.enumerated().map { index, id in
            negativeJSON(negativeID: id, sequence: index + 1, intended: nil, applied: nil)
        })
        // After the edit the CLI's own manifest would carry the net turns.
        let rotated = rollInfoEvent(negatives: negativeIDs.enumerated().map { index, id in
            negativeJSON(
                negativeID: id, sequence: index + 1, intended: nil, applied: nil,
                rotation: 1, flipped: false
            )
        })
        let marker = directory.appending(path: "rotated").path
        let script = """
            if [ "$1" = "edit" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit rotate"}'
              for event in \(events.map { "'\($0)'" }.joined(separator: " ")); do
                sleep \(delay)
                echo "$event"
              done
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(rotated)'
              else
                : > '\(marker)'
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    @Test("Batch rotate acts on the whole selection and applies each event")
    func testBatchRotateActsOnTheWholeSelection() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.batchRotateRunner(directory, negativeIDs: ["n1", "n2", "n3"])
        let model = try await Self.multiSelectModel(runner)
        model.select("n1")
        model.select("n3", additive: true)

        await model.rotate(model.selectionTargets, direction: .clockwise)
        await model.waitForPendingFetch()

        // The refresh reconciled both negatives to one cw turn.
        #expect(model.visibleNegatives.map(\.rotationQuarterTurns) == [1, 1, 1])
        #expect(model.selectionTargets.map(\.negativeID) == ["n1", "n3"])
    }

    // MARK: - Edit tone

    /// A helper whose `edit tone` emits one `edit_recorded` per
    /// `--negative` argument carrying the tone op's params, and whose
    /// `roll info` flips to a manifest with the tone state after the edit.
    private static func editToneRunner(
        _ directory: URL, negativeIDs: [String], adjustment: ToneAdjustment?
    ) throws -> CLIRunner {
        let paramsJSON = toneParamsJSON(from: adjustment)
        let events = negativeIDs.map { id in
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"\(id)",\
            "edit":{"id":1,"negative_id":"\(id)","position":1,"op":"tone",\
            "params":{\(paramsJSON)},"created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":0,"flipped_horizontally":false,"preview_path":null}
            """
        }
        let initial = rollInfoEvent(negatives: negativeIDs.enumerated().map { index, id in
            negativeJSON(negativeID: id, sequence: index + 1, intended: nil, applied: nil)
        })
        let toned = rollInfoEvent(negatives: negativeIDs.enumerated().map { index, id in
            negativeJSON(
                negativeID: id, sequence: index + 1, intended: nil, applied: nil,
                toneSnapGamma: adjustment?.snapGamma,
                toneDensity: adjustment?.density
            )
        })
        let marker = directory.appending(path: "toned").path
        let script = """
            if [ "$1" = "edit" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit tone"}'
              for event in \(events.map { "'\($0)'" }.joined(separator: " ")); do
                echo "$event"
              done
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(toned)'
              else
                : > '\(marker)'
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    @Test("setTone records the adjustment on the whole selection")
    func testSetToneAppliesToTheWholeSelection() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.editToneRunner(
            directory, negativeIDs: ["n1", "n2"],
            adjustment: ToneAdjustment(
                snapGamma: 0.2, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        let model = try await Self.multiSelectModel(runner)

        await model.setTone(
            model.selectionTargets,
            adjustment: ToneAdjustment(
                snapGamma: 0.2, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives.map(\.toneSnapGamma) == [0.2, 0.2])
    }

    @Test("setTone with nils resets to the default print curve")
    func testSetToneReset() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.editToneRunner(directory, negativeIDs: ["n1"], adjustment: nil)
        let model = try await Self.multiSelectModel(runner)

        await model.setTone(model.selectionTargets, adjustment: nil)
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives[0].toneSnapGamma == nil)
        let defaultTone = ToneAdjustment.neutral.cacheTerm
        #expect(
            EditModel.renderGeneration(of: model.visibleNegatives[0])
                .contains("#\(defaultTone)#neutral#")
        )
    }

    @Test("A rotate event leaves the tone state alone")
    func testRotateLeavesToneAlone() async throws {
        // A manifest with tone recorded; the rotate event carries no tone
        // keys, so the in-place update must keep them.
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(
                negativeID: "n1", sequence: 1, intended: nil, applied: nil,
                toneSnapGamma: 0.2
            ),
        ])
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let event =
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":2,"negative_id":"n1","position":2,"op":"rotate",\
            "params":{"direction":"cw"},"created_at":"2026-09-01T00:00:01Z"},\
            "rotation_quarter_turns":1,"flipped_horizontally":false,"preview_path":null}
            """
        let rotated = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(
                negativeID: "n1", sequence: 1, intended: nil, applied: nil,
                rotation: 1, toneSnapGamma: 0.2
            ),
        ])
        let marker = directory.appending(path: "rotated").path
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "rotate" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit rotate"}'
              echo '\(event)'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(rotated)'
              else
                : > '\(marker)'
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = try await Self.multiSelectModel(CLIRunner(executable: executable))

        await model.rotate(model.selectionTargets, direction: .clockwise)
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives[0].rotationQuarterTurns == 1)
        #expect(model.visibleNegatives[0].toneSnapGamma == 0.2)
    }

    /// Polls (up to five seconds) until `condition` holds, so timing-sensitive
    /// tests do not depend on how loaded the machine is.
    private static func waitUntil(_ condition: @MainActor () -> Bool) async throws {
        for _ in 0..<250 {
            if condition() { return }
            try await Task.sleep(for: .milliseconds(20))
        }
    }

    @Test("A multi-negative rotate reports progress and pending negatives, then clears them")
    func testRotateReportsProgress() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.batchRotateRunner(
            directory, negativeIDs: ["n1", "n2", "n3"], delay: 1.0
        )
        let model = try await Self.multiSelectModel(runner)
        model.selectAll()

        let task = Task { await model.rotate(model.selectionTargets, direction: .halfTurn) }
        try await Self.waitUntil { model.isWriting }
        #expect(model.progress?.title == "Rotating 3 negatives…")
        #expect(model.progress?.total == 3)
        #expect(model.progress?.completed == 0)
        #expect(model.pendingNegativeIDs == ["n1", "n2", "n3"])

        // After the first confirmation one negative is done and no longer pending.
        try await Self.waitUntil { model.progress?.completed == 1 }
        #expect(model.progress?.completed == 1)
        #expect(model.pendingNegativeIDs == ["n2", "n3"])

        await task.value
        #expect(model.progress == nil)
        #expect(model.pendingNegativeIDs.isEmpty)
        #expect(!model.isWriting)
    }

    @Test("A tone commit scheduled during a rotate waits for it instead of being dropped")
    func testToneDuringRotateIsAppliedAfterwards() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let log = directory.appending(path: "order.log").path
        let toneEvent =
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":2,"negative_id":"n1","position":2,"op":"tone",\
            "params":{"snap_gamma":0.2,"density":1,"shadow_density":0,"highlight_density":0},\
            "created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":2,"flipped_horizontally":false,"preview_path":null}
            """
        let rotateEvent =
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":1,"negative_id":"n1","position":1,"op":"rotate",\
            "params":{"direction":"180"},"created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":2,"flipped_horizontally":false,"preview_path":null}
            """
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
        ])
        let final = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(
                negativeID: "n1", sequence: 1, intended: nil, applied: nil,
                rotation: 2, toneSnapGamma: 0.2, toneDensity: 1
            ),
        ])
        let marker = directory.appending(path: "done").path
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "rotate" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit rotate"}'
              sleep 1
              echo rotate >> '\(log)'
              echo '\(rotateEvent)'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ "$1" = "edit" ] && [ "$2" = "tone" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit tone"}'
              echo tone >> '\(log)'
              : > '\(marker)'
              echo '\(toneEvent)'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ "$1" = "edit" ]; then
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ -f '\(marker)' ]; then
              echo '\(final)'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = try await Self.multiSelectModel(CLIRunner(executable: executable))
        let targets = model.selectionTargets

        let rotate = Task { await model.rotate(targets, direction: .halfTurn) }
        try await Self.waitUntil { model.isRotating }
        await model.setTone(
            targets,
            adjustment: ToneAdjustment(
                snapGamma: 0.2, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        await rotate.value
        await model.waitForPendingFetch()

        let order = try String(contentsOfFile: log, encoding: .utf8)
            .split(separator: "\n").map(String.init)
        #expect(order == ["rotate", "tone"])
        #expect(model.visibleNegatives[0].toneSnapGamma == 0.2)
        #expect(model.visibleNegatives[0].rotationQuarterTurns == 2)
    }

    @Test("A roll fetch that started before a local edit does not overwrite it")
    func testStaleRollFetchDoesNotOverwriteNewerEdit() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let toneEvent =
            """
            {"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":1,"negative_id":"n1","position":1,"op":"tone",\
            "params":{"snap_gamma":0.2,"density":1,"shadow_density":0,"highlight_density":0},\
            "created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":0,"flipped_horizontally":false,"preview_path":null}
            """
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
        ])
        let toned = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(
                negativeID: "n1", sequence: 1, intended: nil, applied: nil,
                toneSnapGamma: 0.2, toneDensity: 1
            ),
        ])
        let marker = directory.appending(path: "toned").path
        let seen = directory.appending(path: "seen").path
        // The first `roll info` answers at once. A later one that starts
        // before the tone edit is recorded is slow and answers with the old
        // state — the stale read the model must not apply.
        let script = """
            if [ "$1" = "edit" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit tone"}'
              : > '\(marker)'
              echo '\(toneEvent)'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ -f '\(marker)' ]; then
              echo '\(toned)'
            elif [ -f '\(seen)' ]; then
              sleep 0.6
              echo '\(initial)'
            else
              : > '\(seen)'
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = try await Self.multiSelectModel(CLIRunner(executable: executable))
        let targets = model.selectionTargets

        model.refresh()
        try await Task.sleep(for: .milliseconds(200))
        await model.setTone(
            targets,
            adjustment: ToneAdjustment(
                snapGamma: 0.2, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives[0].toneSnapGamma == 0.2)
    }

    @Test("AppActivity reports an edit in flight as busy, with status text and progress")
    func testAppActivityReflectsEditWriting() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.batchRotateRunner(
            directory, negativeIDs: ["n1", "n2"], delay: 0.6
        )
        let model = try await Self.multiSelectModel(runner)
        model.selectAll()
        let activity = AppActivity(
            run: RunModel(runner: runner),
            edit: model,
            export: ExportModel(runner: runner),
            rig: RigModel(runner: runner),
            configuration: ConfigurationModel(
                runner: runner,
                defaults: UserDefaults(suiteName: "negative-space-tests-\(UUID().uuidString)")!
            ),
            capture: CaptureSessionModel(runner: runner, camera: FakeTetherCamera()),
            stitchQueue: StitchQueueModel(runner: runner)
        )
        #expect(!activity.isBusy)
        #expect(activity.statusText == nil)

        let task = Task { await model.rotate(model.selectionTargets, direction: .clockwise) }
        try await Self.waitUntil { model.isWriting }
        #expect(activity.isBusy)
        #expect(activity.isBusyIgnoringSliderCommits)
        #expect(activity.statusText == "Rotating 2 negatives…")
        #expect(activity.statusProgress?.total == 2)
        await task.value
        #expect(!activity.isBusy)
        #expect(activity.statusText == nil)
    }

    @Test("The render generation differs when only the crop origin differs")
    func testRenderGenerationCarriesCropOrigin() {
        var left = Self.multiNegative(id: "n1", toneSnapGamma: nil)
        var right = left
        left.crop = CropState(
            width: 50, height: 24, tiltDegrees: 0, preset: nil,
            x: 0, y: 0, canvasWidth: 100, canvasHeight: 80
        )
        right.crop = CropState(
            width: 50, height: 24, tiltDegrees: 0, preset: nil,
            x: 10, y: 0, canvasWidth: 100, canvasHeight: 80
        )

        #expect(EditModel.renderGeneration(of: left) != EditModel.renderGeneration(of: right))
        #expect(
            EditModel.negativeViewGeneration(of: left)
                != EditModel.negativeViewGeneration(of: right)
        )
    }

    @Test("The render generation is deterministic, not built from per-process hashes")
    func testRenderGenerationIsDeterministic() {
        #expect(ToneAdjustment.neutral.cacheTerm == "0.15,1,0,0")
        #expect(ColorAdjustment.neutral.cacheTerm == ColorAdjustment.neutral.cacheTerm)
        let toned = Self.multiNegative(id: "n1", toneSnapGamma: 0.2)
        #expect(
            EditModel.renderGeneration(of: toned).contains("#0.2,1,0,0#neutral#")
        )
    }

    @Test("The render generation token carries the tone state")
    func testRenderGenerationCarriesTone() {
        let flat = Self.multiNegative(id: "n1", toneSnapGamma: nil)
        let toned = Self.multiNegative(id: "n1", toneSnapGamma: 0.2)
        let other = Self.multiNegative(id: "n1", toneSnapGamma: 0.5)

        #expect(EditModel.renderGeneration(of: flat) != EditModel.renderGeneration(of: toned))
        #expect(EditModel.renderGeneration(of: toned) != EditModel.renderGeneration(of: other))
        let defaultTone = ToneAdjustment.neutral.cacheTerm
        #expect(
            EditModel.renderGeneration(of: flat).contains("#\(defaultTone)#neutral#")
        )
    }

    @Test("The render generation token carries the colour state")
    func testRenderGenerationCarriesColor() {
        let neutral = Self.multiNegative(id: "n1", toneSnapGamma: nil)
        let separated = Self.multiNegative(
            id: "n1", toneSnapGamma: nil, colorDyeSeparation: 1.2
        )

        #expect(
            EditModel.renderGeneration(of: neutral)
                != EditModel.renderGeneration(of: separated)
        )
    }

    @Test("The render generation token carries the highlight cast removal strength")
    func testRenderGenerationCarriesCastRemovalHighlights() {
        let shadowOnly = Self.multiNegative(
            id: "n1",
            toneSnapGamma: nil,
            colorDyeSeparation: 1.0,
            colorCastRemovalHighlights: 0
        )
        let withHighlights = Self.multiNegative(
            id: "n1",
            toneSnapGamma: nil,
            colorDyeSeparation: 1.0,
            colorCastRemovalHighlights: 0.5
        )

        #expect(
            EditModel.renderGeneration(of: shadowOnly)
                != EditModel.renderGeneration(of: withHighlights)
        )
    }

    /// A failed stitch is stored with `output: null`. The roll must still
    /// decode — one failed negative may not hide every other negative.
    func testRollWithAFailedNegativeStillDecodes() throws {
        let manifestJSON = """
        {"roll_id":"roll-1","roll_name":"Roll","created_at":"2026-01-01T00:00:00Z",\
        "updated_at":"2026-01-01T00:00:00Z","runs":[],"metadata":{},\
        "negatives":[\
        {"negative_id":"ok","run_id":"r","members":["a.NEF"],"sequence":1,\
        "expected_output":"ok.tif","status":"completed","capture_time":{},\
        "output":{"name":"ok.tif","size":1,"sha256":"x","width":10,"height":10}},\
        {"negative_id":"bad","run_id":"r","members":["b.NEF"],"sequence":null,\
        "expected_output":"bad.tif","status":"failed","capture_time":{},\
        "output":null,"crop":null,"frames":[],"error_code":"STITCH_FAILED",\
        "error_message":"boom"}]}
        """
        let fields = try #require(
            try JSONDecoder().decode(JSONValue.self, from: Data(manifestJSON.utf8)).objectValue
        )
        let manifest = try #require(RollManifest(fields: fields))
        #expect(manifest.negatives.map(\.negativeID) == ["ok", "bad"])
        #expect(manifest.negatives[1].output == nil)
        #expect(manifest.negatives[1].errorCode == "STITCH_FAILED")
    }

    @Test("A roll info payload without highlight cast removal defaults to zero")
    func testColorAdjustmentDefaultsMissingHighlightCastRemoval() throws {
        let manifestJSON = """
        {"roll_id":"roll-1","roll_name":"Roll","created_at":"2026-01-01T00:00:00Z",\
        "updated_at":"2026-01-01T00:00:00Z","runs":[],"metadata":{},\
        "negatives":[{"negative_id":"n1","run_id":"r","members":["a.NEF"],\
        "expected_output":"n1.tif","status":"completed","capture_time":{},\
        "color_warmth":0.1,"color_tint":0.2,\
        "color_cast_removal":0.3}]}
        """
        let fields = try #require(
            try JSONDecoder().decode(JSONValue.self, from: Data(manifestJSON.utf8)).objectValue
        )
        let manifest = try #require(RollManifest(fields: fields))
        let negative = try #require(manifest.negatives.first)
        let adjustment = try #require(negative.colorAdjustment)
        #expect(adjustment.castRemovalHighlights == 0)
        #expect(adjustment.castRemoval == 0.3)
    }

    @Test("Frame log fields decode when present and default to nil when absent")
    func testFrameLogFieldsDecodeAndDefault() throws {
        let manifestJSON = """
        {"roll_id":"roll-1","roll_name":"Roll","created_at":"2026-01-01T00:00:00Z",\
        "updated_at":"2026-01-01T00:00:00Z","runs":[],\
        "metadata":{"framelog_roll_uid":"abcde12345","framelog_roll_number":42},\
        "negatives":[\
        {"negative_id":"linked","run_id":"r","members":["a.NEF"],\
        "expected_output":"linked.tif","status":"completed",\
        "capture_time":{"logged_datetime_original":"2026-08-02T10:30:00","logged_offset":"-05:00"},\
        "framelog_frame_uid":"fghij67890",\
        "place":{"latitude":41.5,"longitude":-87,"gps_accuracy_m":12.5,\
        "location_name":"Park","address":"1 Main St"}},\
        {"negative_id":"old","run_id":"r","members":["b.NEF"],\
        "expected_output":"old.tif","status":"completed","capture_time":{}}]}
        """
        let fields = try #require(
            try JSONDecoder().decode(JSONValue.self, from: Data(manifestJSON.utf8)).objectValue
        )
        let manifest = try #require(RollManifest(fields: fields))
        #expect(manifest.metadata.framelogRollUID == "abcde12345")
        #expect(manifest.metadata.framelogRollNumber == 42)
        let linked = manifest.negatives[0]
        #expect(linked.framelogFrameUID == "fghij67890")
        #expect(linked.captureTime.loggedDatetimeOriginal == "2026-08-02T10:30:00")
        #expect(linked.captureTime.loggedOffset == "-05:00")
        #expect(linked.place.latitude == 41.5)
        #expect(linked.place.longitude == -87)
        #expect(linked.place.gpsAccuracyM == 12.5)
        #expect(linked.place.locationName == "Park")
        #expect(linked.place.address == "1 Main St")
        let old = manifest.negatives[1]
        #expect(old.framelogFrameUID == nil)
        #expect(old.captureTime.loggedDatetimeOriginal == nil)
        #expect(old.place == .empty)
    }

    @Test("The negative view's cache generation carries the transform but not the tone")
    func testNegativeViewGenerationIgnoresTone() {
        let flat = Self.multiNegative(id: "n1", toneSnapGamma: nil)
        let toned = Self.multiNegative(id: "n1", toneSnapGamma: 0.2)

        #expect(EditModel.negativeViewGeneration(of: flat) == "0#false#none#none#none#none")
        #expect(EditModel.negativeViewGeneration(of: flat) == EditModel.negativeViewGeneration(of: toned))
    }

    @Test("renderPreview renders through the CLI and passes --mode negative")
    func testRenderPreviewNegativeMode() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let argsFile = directory.appending(path: "args")
        let rollInfo = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "render-preview" ]; then
              printf '%s\\n' "$@" >> '\(argsFile.path)'
              out=""
              prev=""
              for a in "$@"; do
                if [ "$prev" = "--output" ]; then out="$a"; fi
                prev="$a"
              done
              echo '{"protocol_version":32,"event":"started","command":"edit render-preview"}'
              echo '{"protocol_version":32,"event":"preview_rendered","negative_id":"n1","path":"x","width":2,"height":2}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
              mkdir -p "$(dirname "$out")"
              printf 'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8AARAwQCgAf7gP9i18U1AAAAABJRU5ErkJggg==' | base64 -D > "$out"
            else
              echo '\(rollInfo)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = try await Self.multiSelectModel(CLIRunner(executable: executable))
        guard let negative = model.visibleNegatives.first else {
            Issue.record("no negatives in the fake roll")
            return
        }

        let thumbnail = await model.renderPreview(negative, mode: .negative)

        #expect(thumbnail != nil)
        let args = try String(contentsOf: argsFile, encoding: .utf8)
        #expect(args.contains("render-preview"))
        #expect(args.contains("--mode"))
        #expect(args.contains("negative"))
    }

    @Test("renderRegion reads a cached PNG without calling the CLI")
    func testRenderRegionReadsCache() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let argsFile = directory.appending(path: "args")
        let rollInfo = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "render-region" ]; then
              printf '%s\\n' "$@" >> '\(argsFile.path)'
            fi
            echo '\(rollInfo)'
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let cache = PreviewCache(cachesDirectory: directory)
        let model = EditModel(runner: CLIRunner(executable: executable), previewCache: cache)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        guard let negative = model.visibleNegatives.first else {
            Issue.record("no negatives in the fake roll")
            return
        }

        let rect = CGRect(x: 0, y: 0, width: 4, height: 4)
        let cachedURL = cache.regionURL(
            rollID: "roll-1",
            negativeID: negative.negativeID,
            generation: EditModel.renderGeneration(
                of: negative, cameraColor: model.roll?.cameraColor
            ),
            mode: .positive,
            rect: rect
        )
        try FileManager.default.createDirectory(
            at: cachedURL.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        let png = Data(
            base64Encoded:
                "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8AARAwQCgAf7gP9i18U1AAAAABJRU5ErkJggg=="
        )!
        try png.write(to: PreviewCache.legacyRegionPNGURL(from: cachedURL))

        let thumbnail = await model.renderRegion(negative, rect: rect, mode: .positive)

        #expect(thumbnail != nil)
        #expect(!FileManager.default.fileExists(atPath: argsFile.path))
    }

    @Test("renderRegion hits the in-memory cache on a second request")
    func testRenderRegionMemoryCache() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let argsFile = directory.appending(path: "args")
        let rollInfo = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "render-region" ]; then
              printf '%s\\n' "$@" >> '\(argsFile.path)'
            fi
            echo '\(rollInfo)'
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let cache = PreviewCache(cachesDirectory: directory)
        let memory = RegionMemoryCache(maxEntries: 4)
        let model = EditModel(
            runner: CLIRunner(executable: executable),
            previewCache: cache,
            regionMemoryCache: memory
        )
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        guard let negative = model.visibleNegatives.first else {
            Issue.record("no negatives in the fake roll")
            return
        }

        let rect = CGRect(x: 0, y: 0, width: 4, height: 4)
        let cachedURL = cache.regionURL(
            rollID: "roll-1",
            negativeID: negative.negativeID,
            generation: EditModel.renderGeneration(
                of: negative, cameraColor: model.roll?.cameraColor
            ),
            mode: .positive,
            rect: rect
        )
        try FileManager.default.createDirectory(
            at: cachedURL.deletingLastPathComponent(), withIntermediateDirectories: true
        )
        let png = Data(
            base64Encoded:
                "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8AARAwQCgAf7gP9i18U1AAAAABJRU5ErkJggg=="
        )!
        try png.write(to: PreviewCache.legacyRegionPNGURL(from: cachedURL))

        let first = await model.renderRegion(negative, rect: rect, mode: .positive)
        let second = await model.renderRegion(negative, rect: rect, mode: .positive)

        #expect(first != nil)
        #expect(second != nil)
        #expect(!FileManager.default.fileExists(atPath: argsFile.path))
    }

    @Test("renderRegion passes the display mode through to the CLI")
    func testRenderRegionCarriesMode() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let argsFile = directory.appending(path: "args")
        let rollInfo = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "render-region" ]; then
              printf '%s\\n' "$@" >> '\(argsFile.path)'
              out=""
              prev=""
              for a in "$@"; do
                if [ "$prev" = "--output" ]; then out="$a"; fi
                prev="$a"
              done
              echo '{"protocol_version":32,"event":"started","command":"edit render-region"}'
              echo '{"protocol_version":32,"event":"region_rendered","negative_id":"n1","path":"x","x":0,"y":0,"width":4,"height":4}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
              mkdir -p "$(dirname "$out")"
              legacy="${out%.rgba}.png"
              printf 'iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP4z8AARAwQCgAf7gP9i18U1AAAAABJRU5ErkJggg==' | base64 -D > "$legacy"
            else
              echo '\(rollInfo)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let cache = PreviewCache(cachesDirectory: directory)
        let model = EditModel(
            runner: CLIRunner(executable: executable),
            previewCache: cache
        )
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        guard let negative = model.visibleNegatives.first else {
            Issue.record("no negatives in the fake roll")
            return
        }

        let thumbnail = await model.renderRegion(
            negative, rect: CGRect(x: 0, y: 0, width: 4, height: 4), mode: .negative
        )

        #expect(thumbnail != nil)
        let args = try String(contentsOf: argsFile, encoding: .utf8)
        #expect(args.contains("render-region"))
        #expect(args.contains("--mode"))
        #expect(args.contains("negative"))
    }

    @Test("scheduleTone debounces rapid slider commits into one CLI round trip")
    func testScheduleToneDebounces() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let counter = directory.appending(path: "tone-count")
        let runner = try Self.countingEditToneRunner(directory, counter: counter)
        let model = try await Self.multiSelectModel(runner)

        model.scheduleTone(
            model.selectionTargets,
            adjustment: ToneAdjustment(
                snapGamma: 0, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        model.scheduleTone(
            model.selectionTargets,
            adjustment: ToneAdjustment(
                snapGamma: 0.5, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        try await Task.sleep(for: .milliseconds(250))
        await model.waitForPendingTone()

        let count = Int(try String(contentsOf: counter, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        #expect(count == 1)
        #expect(model.visibleNegatives[0].toneSnapGamma == 0.5)
    }

    @Test("commitTone supersedes an in-flight tone session")
    func testCommitToneSupersedesInFlightSession() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let counter = directory.appending(path: "tone-count")
        let runner = try Self.slowCountingEditToneRunner(directory, counter: counter)
        let model = try await Self.multiSelectModel(runner)

        let first = Task {
            await model.commitTone(
                model.selectionTargets,
                adjustment: ToneAdjustment(
                    snapGamma: 0, density: 1, shadowDensity: 0, highlightDensity: 0
                )
            )
        }
        try await Task.sleep(for: .milliseconds(20))
        await model.commitTone(
            model.selectionTargets,
            adjustment: ToneAdjustment(
                snapGamma: 0.5, density: 1, shadowDensity: 0, highlightDensity: 0
            )
        )
        await first.value
        await model.waitForPendingTone()

        #expect(model.visibleNegatives[0].toneSnapGamma == 0.5)
    }

    /// Parses `--snap` from the fake CLI, increments `counter` on each
    /// `edit tone`, and emits matching `edit_recorded` events.
    private static func countingEditToneRunner(
        _ directory: URL, counter: URL
    ) throws -> CLIRunner {
        let initial = rollInfoEvent(negatives: [
            negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "tone" ]; then
              snap=""
              while [ $# -gt 0 ]; do
                case "$1" in
                  --snap) snap="$2"; shift 2 ;;
                  *) shift ;;
                esac
              done
              count=$(cat '\(counter.path)' 2>/dev/null || echo 0)
              echo $((count + 1)) > '\(counter.path)'
              echo '{"protocol_version":32,"event":"started","command":"edit tone"}'
              echo '{"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":1,"negative_id":"n1","position":1,"op":"tone",\
            "params":{"snap_gamma":'"$snap"',"density":1,"shadow_density":0,\
            "highlight_density":0},\
            "created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":0,"flipped_horizontally":false,"preview_path":null}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    /// Like `countingEditToneRunner`, but sleeps before finishing so a
    /// superseding commit can cancel the first session.
    private static func slowCountingEditToneRunner(
        _ directory: URL, counter: URL
    ) throws -> CLIRunner {
        let initial = rollInfoEvent(negatives: [
            negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "tone" ]; then
              snap=""
              while [ $# -gt 0 ]; do
                case "$1" in
                  --snap) snap="$2"; shift 2 ;;
                  *) shift ;;
                esac
              done
              count=$(cat '\(counter.path)' 2>/dev/null || echo 0)
              echo $((count + 1)) > '\(counter.path)'
              echo '{"protocol_version":32,"event":"started","command":"edit tone"}'
              sleep 0.2
              echo '{"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":1,"negative_id":"n1","position":1,"op":"tone",\
            "params":{"snap_gamma":'"$snap"',"density":1,"shadow_density":0,\
            "highlight_density":0},\
            "created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":0,"flipped_horizontally":false,"preview_path":null}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    private static func multiNegative(
        id: String,
        toneSnapGamma: Double?,
        colorDyeSeparation: Double? = nil,
        colorCastRemovalHighlights: Double? = nil
    ) -> RollManifest.Negative {
        RollManifest.Negative(
            negativeID: id,
            runID: "r",
            sequence: 1,
            members: ["a.NEF"],
            expectedOutput: "\(id).tif",
            status: "completed",
            output: RollManifest.Output(
                name: "\(id).tif", size: 1, sha256: String(repeating: "a", count: 64),
                width: 1, height: 1
            ),
            captureTime: RollManifest.CaptureTime(
                sourceDatetimeOriginal: nil, intendedDatetimeOriginal: nil,
                appliedDatetimeOriginal: nil, dateOverride: nil
            ),
            metadata: .empty,
            globalRMSPixels: nil,
            rebateDeviationPixels: nil,
            previewPath: nil,
            rotationQuarterTurns: 0,
            flippedHorizontally: false,
            rectification: nil,
            toneSnapGamma: toneSnapGamma,
            toneDensity: toneSnapGamma == nil ? nil : 1,
            toneShadowDensity: toneSnapGamma == nil ? nil : 0,
            toneHighlightDensity: toneSnapGamma == nil ? nil : 0,
            colorWarmth: colorDyeSeparation == nil ? nil : 0,
            colorTint: colorDyeSeparation == nil ? nil : 0,
            colorCurveRed25: nil,
            colorCurveRed50: nil,
            colorCurveRed75: nil,
            colorCurveGreen25: nil,
            colorCurveGreen50: nil,
            colorCurveGreen75: nil,
            colorCurveBlue25: nil,
            colorCurveBlue50: nil,
            colorCurveBlue75: nil,
            colorCastRemoval: colorDyeSeparation == nil ? nil : 0,
            colorCastRemovalHighlights: colorCastRemovalHighlights
                ?? (colorDyeSeparation == nil ? nil : 0),
            colorDyeSeparation: colorDyeSeparation,
            colorSeparationDamping: colorDyeSeparation == nil ? nil : 0,
            errorCode: nil,
            errorMessage: nil,
            maxOverlapMAD: nil,
            normalization: nil,
            usedClaheFallback: false,
            gridPitchRatio: nil,
            gridAlignmentRatio: nil
        )
    }
    // MARK: - Spots (protocol 13)

    /// A helper that emits one `spots_reported` event per `edit spots`
    /// invocation (echoing the flags back), and flips the roll's manifest
    /// to carry the matching summary after the first edit.
    private static func spotsRunner(
        _ directory: URL, initialSpots: String
    ) throws -> CLIRunner {
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let reviewed = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
                .replacingOccurrences(of: "\"tone_highlight_density\":null}", with: """
                    "tone_highlight_density":null,"spots":\(initialSpots)}
                    """)
        ])
        let marker = directory.appending(path: "reviewed").path
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "list-spots" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit list-spots"}'
              echo '\(Self.spotsEvent(spots: initialSpots, repair: false, preview: nil))'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ "$1" = "edit" ] && [ "$2" = "spots" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit spots"}'
              : > '\(marker)'
              echo '\(Self.spotsEvent(spots: initialSpots, repair: false, preview: "/tmp/preview.png"))'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(reviewed)'
              else
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    private static func spotsEvent(spots: String, repair: Bool, preview: String?) -> String {
        let previewJSON = preview.map { "\"\($0)\"" } ?? "null"
        return """
            {"protocol_version":32,"event":"spots_reported","negative_id":"n1",\
            "detector_version":1,"sensitivity":0.5,"repair":\(repair),\
            "spots":\(spots),"found":2,"preview_path":\(previewJSON)}
            """
    }

    private static let twoSpotsJSON = """
        [{"id":1,"kind":"blob","polarity":"dense","rect":[10,12,5,4],"score":9.4,"rejected":false},\
        {"id":2,"kind":"streak","polarity":"thin","rect":[40,30,20,3],"score":7.1,"rejected":false}]
        """

    @Test("A spots_reported event lands in spots and the summary")
    func testSpotsReportedLandsInSpots() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.spotsRunner(directory, initialSpots: Self.twoSpotsJSON)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        // The roll fetch itself loaded the displayed negative's set.
        let loaded = try #require(model.spots)
        #expect(loaded.spots.count == 2)
        #expect(loaded.accepted.count == 2)
        #expect(loaded.found == 2)
        #expect(model.visibleNegatives[0].spotsSummary?.count == 2)
    }

    @Test("Rejecting updates the local state without a refetch, then reconciles")
    func testRejectingUpdatesLocalState() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        // The review event echoes back one rejected spot.
        let rejectedJSON = """
            [{"id":1,"kind":"blob","polarity":"dense","rect":[10,12,5,4],"score":9.4,"rejected":true},\
            {"id":2,"kind":"streak","polarity":"thin","rect":[40,30,20,3],"score":7.1,"rejected":false}]
            """
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "spots" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit spots"}'
              echo '\(Self.spotsEvent(spots: rejectedJSON, repair: false, preview: nil))'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = EditModel(runner: CLIRunner(executable: executable))
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        await model.rejectSpot(model.visibleNegatives[0], id: 1)

        // The in-memory state moved without waiting for the refetch.
        let spots = try #require(model.spots)
        #expect(spots.spots[0].rejected == true)
        #expect(spots.accepted.map(\.id) == [2])
        #expect(model.visibleNegatives[0].spotsSummary?.rejected == 1)
    }

    @Test("The render generation changes when repair flips or the rejected count does")
    func testRenderGenerationCarriesSpots() {
        func negative(_ summary: NegativeSpots.Summary?) -> RollManifest.Negative {
            Self.multiNegative(id: "n1", toneSnapGamma: nil)
                .with(spotsSummary: summary)
        }
        let none = negative(nil)
        let markersOnly = negative(
            NegativeSpots.Summary(
                detectorVersion: 1, sensitivity: 0.5, repair: false,
                stale: false, count: 2, rejected: 0
            )
        )
        let repaired = negative(
            NegativeSpots.Summary(
                detectorVersion: 1, sensitivity: 0.5, repair: true,
                stale: false, count: 2, rejected: 0
            )
        )
        let partlyRejected = negative(
            NegativeSpots.Summary(
                detectorVersion: 1, sensitivity: 0.5, repair: true,
                stale: false, count: 2, rejected: 1
            )
        )

        #expect(EditModel.renderGeneration(of: none) != EditModel.renderGeneration(of: markersOnly))
        #expect(EditModel.renderGeneration(of: markersOnly) != EditModel.renderGeneration(of: repaired))
        #expect(EditModel.renderGeneration(of: repaired) != EditModel.renderGeneration(of: partlyRejected))
        // The repair applies in both display modes: the negative view's
        // generation moves with it too.
        #expect(EditModel.negativeViewGeneration(of: markersOnly) != EditModel.negativeViewGeneration(of: repaired))
    }

    @Test("setRepair flips the repair switch and refreshes the roll")
    func testSetRepair() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "spots" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit spots"}'
              echo '\(Self.spotsEvent(spots: Self.twoSpotsJSON, repair: true, preview: nil))'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = EditModel(runner: CLIRunner(executable: executable))
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        await model.setRepair(model.visibleNegatives[0], on: true)

        #expect(model.spots?.repair == true)
        #expect(model.visibleNegatives[0].spotsSummary?.repair == true)
    }

    @Test("A stale summary keeps the negative-view generation moving")
    func testStaleSummaryAffectsGeneration() {
        let fresh = Self.multiNegative(id: "n1", toneSnapGamma: nil)
        let stale = Self.multiNegative(id: "n1", toneSnapGamma: nil)
            .with(
                spotsSummary: NegativeSpots.Summary(
                    detectorVersion: 1, sensitivity: 0.5, repair: true,
                    stale: true, count: 0, rejected: 0
                )
            )
        #expect(EditModel.negativeViewGeneration(of: fresh) != EditModel.negativeViewGeneration(of: stale))
    }

    // MARK: - Crop (protocol 19)

    /// A helper whose `edit crop` invocations emit one `edit_recorded`
    /// carrying the net crop report (echoing the flags back), and whose
    /// `roll info` carries the matching report after the first edit.
    private static func cropRunner(
        _ directory: URL, cropReport: String
    ) throws -> CLIRunner {
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let cropped = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
                .replacingOccurrences(
                    of: "\"tone_highlight_density\":null}",
                    with: "\"tone_highlight_density\":null,\"crop\":\(cropReport)}"
                )
        ])
        let marker = directory.appending(path: "cropped").path
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "crop" ]; then
              echo '{"protocol_version":32,"event":"started","command":"edit crop"}'
              : > '\(marker)'
              echo '{"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
            "edit":{"id":1,"negative_id":"n1","position":1,"op":"crop","params":{"x":10},\
            "created_at":"2026-09-01T00:00:00Z"},\
            "rotation_quarter_turns":0,"flipped_horizontally":false,\
            "crop":\(cropReport),"preview_path":"/tmp/preview.png"}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              if [ -f '\(marker)' ]; then
                echo '\(cropped)'
              else
                echo '\(initial)'
              fi
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    private static let cropReportJSON = """
        {"width":50,"height":24,"tilt_deg":2.5,"preset":"35mm"}
        """

    @Test("Apply records the crop and updates the local state")
    func testApplyCropUpdatesTheLocalState() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.cropRunner(directory, cropReport: Self.cropReportJSON)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)
        #expect(anchor.crop == nil)

        await model.applyCrop(
            anchor, rect: CGRect(x: 10, y: 8, width: 50, height: 24),
            tiltDegrees: 2.5, preset: "35mm"
        )
        await model.waitForPendingFetch()

        let crop = try #require(model.visibleNegatives[0].crop)
        #expect(crop.width == 50)
        #expect(crop.height == 24)
        #expect(crop.tiltDegrees == 2.5)
        #expect(crop.preset == "35mm")
        #expect(model.isCropping == false)
    }

    /// A helper that logs the argv of every `edit crop` / `edit suggest-crop`
    /// call to `args.log` (one line each) and answers `suggest-crop` with
    /// `suggestion`; `roll info` carries one negative.
    private static func autoCropRunner(
        _ directory: URL, suggestion: String
    ) throws -> (runner: CLIRunner, log: URL) {
        let initial = Self.rollInfoEvent(negatives: [
            Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
        ])
        let log = directory.appending(path: "args.log")
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "suggest-crop" ]; then
              echo "$@" >> '\(log.path)'
              echo '{"protocol_version":32,"event":"started","command":"edit suggest-crop"}'
              echo '\(suggestion)'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            elif [ "$1" = "edit" ] && [ "$2" = "crop" ]; then
              echo "$@" >> '\(log.path)'
              echo '{"protocol_version":32,"event":"started","command":"edit crop"}'
              echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return (CLIRunner(executable: executable), log)
    }

    private static func tempDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    private static let rectSuggestion = """
        {"protocol_version":32,"event":"crop_suggested","negative_id":"n1",\
        "rect":{"x":10,"y":8,"width":300,"height":200},\
        "canvas_width":400,"canvas_height":300,"preset":"645","refused":null}
        """

    @Test("suggestCrop returns the rect and preset, passes --preset, and records nothing")
    func testSuggestCropReturnsTheAnswer() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (runner, log) = try Self.autoCropRunner(directory, suggestion: Self.rectSuggestion)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)

        let answer = try #require(await model.suggestCrop(anchor, preset: "645"))

        #expect(answer.rect == CGRect(x: 10, y: 8, width: 300, height: 200))
        #expect(answer.preset == "645")
        #expect(answer.refused == nil)
        #expect(model.isSuggestingCrop == false)
        let lines = try String(contentsOf: log, encoding: .utf8)
            .split(separator: "\n").map(String.init)
        #expect(lines.count == 1)
        #expect(lines[0].contains("suggest-crop"))
        #expect(lines[0].contains("--preset 645"))
        #expect(!lines[0].contains("--source"))
        // A query: the negative's crop is untouched.
        #expect(model.visibleNegatives[0].crop == nil)
    }

    @Test("suggestCrop omits --preset for Free and reports a refusal as an answer")
    func testSuggestCropRefusal() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let refusal = """
            {"protocol_version":32,"event":"crop_suggested","negative_id":"n1","rect":null,\
            "canvas_width":400,"canvas_height":300,"preset":null,"refused":"ragged"}
            """
        let (runner, log) = try Self.autoCropRunner(directory, suggestion: refusal)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)

        let answer = try #require(await model.suggestCrop(anchor, preset: nil))

        #expect(answer.rect == nil)
        #expect(answer.refused == "ragged")
        let logged = try String(contentsOf: log, encoding: .utf8)
        #expect(!logged.contains("--preset"))
    }

    @Test("Apply after an untouched suggestion sends --source auto; after a drag it does not")
    func testApplyCropSourceFollowsTheSession() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (runner, log) = try Self.autoCropRunner(directory, suggestion: Self.rectSuggestion)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)

        let session = CropSession()
        session.begin(displaySize: CGSize(width: 400, height: 300))
        session.applySuggestion(
            rect: CGRect(x: 10, y: 8, width: 300, height: 200), preset: .film645
        )
        await model.applyCrop(
            anchor, rect: session.rect, tiltDegrees: session.tiltDegrees,
            preset: session.preset.rawValue, fullFrame: true,
            source: session.suggestedRect == nil ? nil : "auto"
        )

        session.rect = session.rect.offsetBy(dx: 5, dy: 0)
        await model.applyCrop(
            anchor, rect: session.rect, tiltDegrees: session.tiltDegrees,
            preset: session.preset.rawValue, fullFrame: true,
            source: session.suggestedRect == nil ? nil : "auto"
        )

        let lines = try String(contentsOf: log, encoding: .utf8)
            .split(separator: "\n").map(String.init)
        #expect(lines.count == 2)
        #expect(lines[0].hasSuffix("--source auto"))
        #expect(!lines[1].contains("--source"))
    }

    @Test("Reset clears the crop")
    func testResetCropClearsTheState() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.cropRunner(directory, cropReport: "null")
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)

        await model.resetCrop(anchor)
        await model.waitForPendingFetch()

        #expect(model.visibleNegatives[0].crop == nil)
    }

    @Test("The render generation changes when the crop does")
    func testRenderGenerationCarriesCrop() {
        func negative(_ crop: CropState?) -> RollManifest.Negative {
            var base = Self.multiNegative(id: "n1", toneSnapGamma: nil)
            base.crop = crop
            return base
        }
        let none = negative(nil)
        let cropped = negative(CropState(width: 50, height: 24, tiltDegrees: 0, preset: nil))
        let tilted = negative(CropState(width: 50, height: 24, tiltDegrees: 3.5, preset: nil))

        #expect(EditModel.renderGeneration(of: none) != EditModel.renderGeneration(of: cropped))
        #expect(EditModel.renderGeneration(of: cropped) != EditModel.renderGeneration(of: tilted))
        // The crop changes which pixels the display shows, so the
        // negative view's generation moves with it too.
        #expect(EditModel.negativeViewGeneration(of: cropped) != EditModel.negativeViewGeneration(of: none))
    }

    @Test("the scratches summary changes the cache-generation token")
    func scratchesSummaryChangesCacheToken() {
        func negative(_ summary: NegativeScratches.Summary?) -> RollManifest.Negative {
            Self.multiNegative(id: "n1", toneSnapGamma: nil)
                .with(scratchesSummary: summary)
        }
        let base = negative(nil)
        let withScratches = negative(
            NegativeScratches.Summary(
                detectorVersion: 1, enabled: true, stale: false, count: 2
            )
        )
        let toggled = negative(
            NegativeScratches.Summary(
                detectorVersion: 1, enabled: false, stale: false, count: 2
            )
        )
        #expect(
            EditModel.renderGeneration(of: base) != EditModel.renderGeneration(of: withScratches)
        )
        #expect(
            EditModel.renderGeneration(of: withScratches) != EditModel.renderGeneration(of: toggled)
        )
        #expect(
            EditModel.negativeViewGeneration(of: withScratches)
                != EditModel.negativeViewGeneration(of: toggled)
        )
    }

    // MARK: - Band removal (protocol 25)

    private static let debandReportJSON = """
        {"fit_version":1,"enabled":true,"strength":1.0,"axis":"vertical",\
        "regions":[{"id":1,"display_rect":[150,5000,7970,1092]}],"stale":false}
        """

    /// A negative with the given `deband` block (and a scratches summary,
    /// which an `edit_recorded` must not drop) in its roll-info JSON.
    private static func debandNegativeJSON(block: String?) -> String {
        let extra = #""scratches":{"detector_version":1,"enabled":true,"stale":false,"count":2}"#
            + (block.map { #","deband":\#($0)"# } ?? "")
        return Self.negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil)
            .replacingOccurrences(
                of: "\"tone_highlight_density\":null}",
                with: "\"tone_highlight_density\":null,\(extra)}"
            )
    }

    /// A helper whose `edit deband` calls log their argv to `args.log` and
    /// answer with an `edit_recorded` carrying the contents of
    /// `report.json` as the `deband` field — or, when `failure` is set,
    /// with an `error` event. `roll info` answers with no deband block, so
    /// whatever the model shows straight after an edit came from the event.
    private static func debandRunner(
        _ directory: URL, report: String? = nil, failure: String? = nil, delay: Double = 0
    ) throws -> (runner: CLIRunner, log: URL, report: URL) {
        let initial = Self.rollInfoEvent(negatives: [
            Self.debandNegativeJSON(block: nil)
        ])
        let log = directory.appending(path: "args.log")
        let reportFile = directory.appending(path: "report.json")
        try (report ?? Self.debandReportJSON).write(to: reportFile, atomically: true, encoding: .utf8)
        let outcome: String
        if let failure {
            outcome = """
                echo '{"protocol_version":32,"event":"error","code":"INVALID_EDIT","message":"\(failure)"}'
                echo '{"protocol_version":32,"event":"finished","status":"failure","exit_status":1}'
                """
        } else {
            outcome = """
                echo '{"protocol_version":32,"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"deband","params":{},\
                "created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":1,"flipped_horizontally":false,\
                "crop":null,"deband":'"$(cat '\(reportFile.path)')"',\
                "preview_path":"/tmp/preview.png"}'
                echo '{"protocol_version":32,"event":"finished","status":"success","exit_status":0}'
                """
        }
        let script = """
            if [ "$1" = "edit" ] && [ "$2" = "deband" ]; then
              echo "$@" >> '\(log.path)'
              sleep \(delay)
              echo '{"protocol_version":32,"event":"started","command":"edit deband"}'
              \(outcome)
            else
              echo '\(initial)'
            fi
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return (CLIRunner(executable: executable), log, reportFile)
    }

    private static func loggedLines(_ log: URL) -> [String] {
        ((try? String(contentsOf: log, encoding: .utf8)) ?? "")
            .split(separator: "\n").map(String.init)
    }

    @Test("roll info's deband block decodes into the negative's summary; null and absent are none")
    func rollInfoDecodesDeband() async throws {
        let withBlock = Self.debandNegativeJSON(block: Self.debandReportJSON)
        let withNull = Self.debandNegativeJSON(block: "null")
            .replacingOccurrences(of: "\"negative_id\":\"n1\"", with: "\"negative_id\":\"n2\"")
            .replacingOccurrences(of: "\"sequence\":1", with: "\"sequence\":2")
        let absent = Self.negativeJSON(negativeID: "n3", sequence: 3, intended: nil, applied: nil)
        let runner = try Self.isolatedRunner(
            rollInfoLines: [Self.rollInfoEvent(negatives: [withBlock, withNull, absent])]
        )
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        let summary = try #require(model.visibleNegatives[0].debandSummary)
        #expect(summary.fitVersion == 1)
        #expect(summary.enabled)
        #expect(summary.strength == 1.0)
        #expect(summary.axis == .vertical)
        #expect(!summary.stale)
        #expect(summary.regions.count == 1)
        #expect(summary.regions[0].id == 1)
        #expect(summary.regions[0].displayRect == CGRect(x: 150, y: 5000, width: 7970, height: 1092))
        #expect(summary.regions[0].title == "Region 1 · 7970 × 1092")
        #expect(model.visibleNegatives[1].debandSummary == nil)
        #expect(model.visibleNegatives[2].debandSummary == nil)
    }

    @Test("a stale block with several regions, and a malformed block")
    func debandSummaryEdges() throws {
        let stale = try #require(
            NegativeDeband.Summary(fields: [
                "fit_version": .int(1), "enabled": .bool(false), "strength": .double(0.5),
                "axis": .string("horizontal"), "stale": .bool(true),
                "regions": .array([
                    .object(["id": .int(1), "display_rect": .array([.int(0), .int(0), .int(10), .int(20)])]),
                    .object(["id": .int(3), "display_rect": .array([.int(5), .int(6), .int(7), .int(8)])]),
                ]),
            ])
        )
        #expect(stale.stale)
        #expect(stale.axis == .horizontal)
        #expect(stale.regions.map(\.id) == [1, 3])
        #expect(
            NegativeDeband.Summary(fields: [
                "fit_version": .int(1), "enabled": .bool(true), "strength": .double(1),
                "axis": .string("diagonal"), "stale": .bool(false), "regions": .array([]),
            ]) == nil
        )
        // A region the app cannot read makes the whole report untrusted.
        #expect(
            NegativeDeband.Summary(fields: [
                "fit_version": .int(1), "enabled": .bool(true), "strength": .double(1),
                "axis": .string("vertical"), "stale": .bool(false),
                "regions": .array([.object(["id": .int(1)])]),
            ]) == nil
        )
    }

    @Test("each deband command sends its CLI flags and applies the confirmation's report")
    func debandCommandsRoundTrip() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (runner, log, report) = try Self.debandRunner(directory)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)
        #expect(anchor.debandSummary == nil)

        // The confirmation's report lands in the summary at once — read
        // synchronously after the call, before the follow-up refresh (which
        // answers with no block) can replace it.
        await model.addDebandRegion(anchor, displayRect: CGRect(x: 10, y: 20, width: 3000, height: 600))
        var summary = try #require(model.visibleNegatives[0].debandSummary)
        #expect(summary.regions.map(\.id) == [1])
        #expect(model.visibleNegatives[0].rotationQuarterTurns == 1)
        // The recorded report must not cost the negative its scratches summary.
        #expect(model.visibleNegatives[0].scratchesSummary?.count == 2)

        try """
            {"fit_version":1,"enabled":true,"strength":1.0,"axis":"horizontal",\
            "regions":[{"id":1,"display_rect":[1,2,3,4]},{"id":2,"display_rect":[5,6,7,8]}],"stale":false}
            """.write(to: report, atomically: true, encoding: .utf8)
        await model.addDebandRegion(
            anchor, displayRect: CGRect(x: 1, y: 2, width: 30, height: 40), tilt: 2.5
        )
        summary = try #require(model.visibleNegatives[0].debandSummary)
        #expect(summary.axis == .horizontal)
        #expect(summary.regions.count == 2)
        #expect(summary.regions[1].displayRect == CGRect(x: 5, y: 6, width: 7, height: 8))

        await model.removeDebandRegion(anchor, id: 2)
        await model.setDeband(anchor, enabled: false)
        await model.setDeband(anchor, enabled: true)
        await model.setDebandStrength(anchor, 0.75)
        await model.setDebandStrength(anchor, 9)
        await model.setDebandStrength(anchor, -1)
        await model.setDebandAxis(anchor, .horizontal)
        await model.clearDeband(anchor)

        let prefix = "edit deband --roll /tmp/roll --negative n1"
        #expect(Self.loggedLines(log) == [
            "\(prefix) --add-region 10,20,3000,600",
            "\(prefix) --add-region 1,2,30,40 --tilt 2.5",
            "\(prefix) --remove-region 2",
            "\(prefix) --off",
            "\(prefix) --on",
            "\(prefix) --strength 0.75",
            "\(prefix) --strength 1.5",
            "\(prefix) --strength 0.0",
            "\(prefix) --axis horizontal",
            "\(prefix) --clear",
        ])
        #expect(model.isDebanding == false)
        #expect(model.debandFailure == nil)
    }

    @Test("a failed edit surfaces the CLI's message and leaves the report alone")
    func debandFailureBecomesTheCaption() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let message = "too little background — pick a flatter area"
        let (runner, log, _) = try Self.debandRunner(directory, failure: message)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)

        await model.addDebandRegion(anchor, displayRect: CGRect(x: 0, y: 0, width: 600, height: 600))

        #expect(model.debandFailure == message)
        #expect(model.visibleNegatives[0].debandSummary == nil)
        #expect(model.isDebanding == false)
        #expect(Self.loggedLines(log).count == 1)

        // A new selection forgets the old frame's failure.
        model.selectedNegativeID = "other"
        #expect(model.debandFailure == nil)
    }

    @Test("isDebanding covers the round trip and refuses a second command")
    func debandBusyFlag() async throws {
        let directory = try Self.tempDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let (runner, log, _) = try Self.debandRunner(directory, delay: 0.6)
        let model = EditModel(runner: runner)
        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let anchor = try #require(model.selectedNegative)
        #expect(model.isDebanding == false)

        let first = Task { await model.setDeband(anchor, enabled: false) }
        for _ in 0..<200 where !model.isDebanding {
            try await Task.sleep(for: .milliseconds(10))
        }
        #expect(model.isDebanding)

        // Refused while one is in flight — and so are the other ops-log
        // writers that would race it.
        await model.setDebandStrength(anchor, 0.5)
        await model.rotate([anchor], direction: .clockwise)
        await first.value

        #expect(model.isDebanding == false)
        #expect(Self.loggedLines(log) == ["edit deband --roll /tmp/roll --negative n1 --off"])
    }

    @Test("every deband edit changes both cache-generation tokens")
    func debandChangesCacheTokens() {
        func negative(_ summary: NegativeDeband.Summary?) -> RollManifest.Negative {
            var copy = Self.multiNegative(id: "n1", toneSnapGamma: nil)
            copy.debandSummary = summary
            return copy
        }
        let region = NegativeDeband.Region(id: 1, displayRect: CGRect(x: 0, y: 0, width: 800, height: 600))
        let other = NegativeDeband.Region(id: 1, displayRect: CGRect(x: 50, y: 0, width: 800, height: 600))
        let second = NegativeDeband.Region(id: 2, displayRect: CGRect(x: 0, y: 700, width: 800, height: 600))
        func summary(
            enabled: Bool = true, strength: Double = 1.0, axis: NegativeDeband.Axis = .vertical,
            regions: [NegativeDeband.Region]? = nil, stale: Bool = false
        ) -> NegativeDeband.Summary {
            NegativeDeband.Summary(
                enabled: enabled, strength: strength, axis: axis,
                regions: regions ?? [region], stale: stale
            )
        }
        let states: [(String, NegativeDeband.Summary?)] = [
            ("none", nil),
            ("base", summary()),
            ("off", summary(enabled: false)),
            ("strength", summary(strength: 0.5)),
            ("axis", summary(axis: .horizontal)),
            ("added", summary(regions: [region, second])),
            ("removed to none", summary(regions: [])),
            ("stale", summary(stale: true)),
            // Remove one region and add another: the same count, other pixels.
            ("replaced", summary(regions: [other])),
        ]
        for (index, lhs) in states.enumerated() {
            for rhs in states[(index + 1)...] {
                #expect(
                    EditModel.renderGeneration(of: negative(lhs.1))
                        != EditModel.renderGeneration(of: negative(rhs.1)),
                    "\(lhs.0) vs \(rhs.0)"
                )
                #expect(
                    EditModel.negativeViewGeneration(of: negative(lhs.1))
                        != EditModel.negativeViewGeneration(of: negative(rhs.1)),
                    "\(lhs.0) vs \(rhs.0) (negative view)"
                )
            }
        }
        #expect(
            EditModel.renderGeneration(of: negative(summary()))
                == EditModel.renderGeneration(of: negative(summary()))
        )
    }

    // MARK: - Metadata writes

    private static func rollMetadataJSON(city: String) -> String {
        """
        {"roll_capture_date":null,"last_applied_at":null,"film":null,"iso":null,\
        "city":"\(city)","state":null,"camera":null,"lens":null,"caption":null}
        """
    }

    /// A helper whose `roll info` answers the two-negative roll (roll-level
    /// city "Coimbra") and whose `metadata set` appends its whole argv to
    /// `.metadata-set-log`, sleeps long enough that overlapping writes would
    /// really overlap, then answers `setLines`. Any other call (the
    /// `edit list-spots` a roll fetch triggers) exits quietly.
    private static func metadataRunner(
        _ directory: URL, setLines: [String]
    ) throws -> CLIRunner {
        func echoLines(_ lines: [String]) -> String {
            lines.map { "echo '\($0)'" }.joined(separator: "\n")
        }
        let initial = rollInfoEvent(
            negatives: [
                negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
                negativeJSON(negativeID: "n2", sequence: 2, intended: nil, applied: nil),
            ],
            metadata: rollMetadataJSON(city: "Coimbra")
        )
        let log = directory.appending(path: ".metadata-set-log").path
        let script = """
            if [ "$1" = "roll" ] && [ "$2" = "info" ]; then
            echo '\(initial)'
                exit 0
            fi
            if [ "$1" = "metadata" ] && [ "$2" = "set" ]; then
            echo "$*" >> '\(log)'
            sleep 0.2
            \(echoLines(setLines))
                exit 0
            fi
            exit 0
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        return CLIRunner(executable: executable)
    }

    /// The `metadata set` confirmation: the roll with its city changed to
    /// "Faro", so a test can tell the update landed.
    private static func metadataUpdatedLines() -> [String] {
        let updated = manifestJSON(
            negatives: [
                negativeJSON(negativeID: "n1", sequence: 1, intended: nil, applied: nil),
                negativeJSON(negativeID: "n2", sequence: 2, intended: nil, applied: nil),
            ],
            metadata: rollMetadataJSON(city: "Faro")
        )
        return [
            TestEvents.line(#"{"event":"started","command":"metadata set"}"#),
            TestEvents.line(#"{"event":"metadata_updated","manifest":\#(updated)}"#),
            TestEvents.line(#"{"event":"finished","status":"success","exit_status":0}"#),
        ]
    }

    private static func metadataFailureLines() -> [String] {
        [
            TestEvents.line(#"{"event":"started","command":"metadata set"}"#),
            TestEvents.line(
                #"{"event":"error","code":"INVALID_METADATA","message":"city is not valid"}"#
            ),
            TestEvents.line(#"{"event":"finished","status":"failed","exit_status":1}"#),
        ]
    }

    /// One entry per `metadata set` invocation, in call order.
    private static func metadataSetLog(in directory: URL) -> [String] {
        let text =
            (try? String(
                contentsOf: directory.appending(path: ".metadata-set-log"), encoding: .utf8))
            ?? ""
        return text.split(separator: "\n").map(String.init)
    }

    @Test("Metadata writes queue rather than drop")
    func testMetadataWritesQueueRatherThanDrop() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.metadataRunner(directory, setLines: Self.metadataUpdatedLines())
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        let negatives = model.visibleNegatives
        #expect(negatives.map(\.negativeID) == ["n1", "n2"])
        #expect(model.roll?.metadata.city == "Coimbra")

        // The second commit arrives while the first is still in flight (the
        // fake sleeps); it must wait its turn, not be dropped.
        let firstWrite = model.setNegativeField([negatives[0]], field: "city", to: "Lisbon")
        let secondWrite = model.setNegativeField([negatives[1]], field: "city", to: "Porto")
        #expect(firstWrite != nil)
        #expect(secondWrite != nil)
        #expect(model.pendingMetadataWrites == 2)
        #expect(model.isSettingMetadata)

        await firstWrite?.value
        await secondWrite?.value

        let lines = Self.metadataSetLog(in: directory)
        #expect(lines.count == 2)
        if lines.count == 2 {
            #expect(lines[0].hasPrefix("metadata set --roll /tmp/roll --payload "))
            #expect(lines[0].contains("Lisbon"))
            #expect(lines[0].contains("n1"))
            #expect(lines[1].contains("Porto"))
            #expect(lines[1].contains("n2"))
        }
        #expect(model.pendingMetadataWrites == 0)
        #expect(!model.isSettingMetadata)
        #expect(model.metadataError == nil)
        #expect(model.roll?.metadata.city == "Faro")
        // The typeahead catalog saw both commits, newest first.
        #expect(model.catalog["city"] == ["Porto", "Lisbon"])
    }

    @Test("A failed metadata write surfaces and leaves the roll as it was")
    func testFailedMetadataWriteSurfacesAndLeavesTheRollAlone() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.metadataRunner(directory, setLines: Self.metadataFailureLines())
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()

        let write = model.setRollField("city", to: "Faro")
        await write?.value

        #expect(Self.metadataSetLog(in: directory).count == 1)
        #expect(model.metadataError?.code == .invalidMetadata)
        #expect(model.metadataError?.message == "city is not valid")
        #expect(model.roll?.metadata.city == "Coimbra")
        #expect(model.pendingMetadataWrites == 0)
        #expect(!model.isSettingMetadata)
    }

    @Test("A metadata write without a loaded roll or targets queues nothing")
    func testNoMetadataWriteWithoutALoadedRoll() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.metadataRunner(directory, setLines: Self.metadataUpdatedLines())
        let model = EditModel(runner: runner)

        // No roll selected at all.
        #expect(model.rollURL == nil)
        #expect(model.setRollField("city", to: "X") == nil)
        #expect(model.setRollCaptureDate("2026-08-02") == nil)
        #expect(model.setNegativeCaptureDate([], to: nil) == nil)
        #expect(model.setNegativeField([], field: "city", to: "X") == nil)

        // A roll selected but not yet loaded takes no write either: the
        // fetch has not had a chance to run.
        model.rollURL = URL(filePath: "/tmp/roll")
        #expect(model.setRollField("city", to: "X") == nil)

        // Once loaded, a write with no targets is still nothing to queue.
        await model.waitForPendingFetch()
        #expect(model.setNegativeField([], field: "city", to: "X") == nil)

        #expect(model.pendingMetadataWrites == 0)
        #expect(!model.isSettingMetadata)
        #expect(Self.metadataSetLog(in: directory).isEmpty)
    }

    @Test("A roll switch clears the metadata error")
    func testRollSwitchClearsTheMetadataError() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let runner = try Self.metadataRunner(directory, setLines: Self.metadataFailureLines())
        let model = EditModel(runner: runner)

        model.rollURL = URL(filePath: "/tmp/roll")
        await model.waitForPendingFetch()
        await model.setRollField("city", to: "Faro")?.value
        #expect(model.metadataError?.code == .invalidMetadata)

        model.rollURL = URL(filePath: "/tmp/other-roll")
        #expect(model.metadataError == nil)
        await model.waitForPendingFetch()
        #expect(model.metadataError == nil)
    }
}

extension RollManifest.Negative {
    /// A copy with the given spots summary — `spotsSummary` is the one
    /// `var` field, so a value copy mutates it in place.
    func with(spotsSummary: NegativeSpots.Summary?) -> RollManifest.Negative {
        var copy = self
        copy.spotsSummary = spotsSummary
        return copy
    }

    func with(scratchesSummary: NegativeScratches.Summary?) -> RollManifest.Negative {
        var copy = self
        copy.scratchesSummary = scratchesSummary
        return copy
    }
}
