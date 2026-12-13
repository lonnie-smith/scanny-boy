import Foundation
import Testing

@testable import NegativeSpace

/// Every event type in `shared/contract/schema.json` decodes, and anything
/// the schema has grown since this app was built survives intact.
@Suite("CLI event decoding")
struct CLIEventTests {
    @Test("started")
    func startedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line(#"{"event":"started","command":"probe"}"#)
        )
        #expect(event.kind == .started)
        #expect(event.command == "probe")
        #expect(event.runID == nil)
    }

    @Test("probe_result")
    func probeResultDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"probe_result",\
                "catalogue":["_DSC4638.NEF","_DSC4639.NEF"],\
                "warnings":["FILENAME_SORT_USED"],\
                "groups":[["_DSC4638.NEF","_DSC4639.NEF"]]}
                """)
        )
        #expect(event.kind == .probeResult)
        #expect(event.catalogue == ["_DSC4638.NEF", "_DSC4639.NEF"])
        #expect(event.warnings == ["FILENAME_SORT_USED"])
        #expect(event.groups == [["_DSC4638.NEF", "_DSC4639.NEF"]])
    }

    @Test("probe_result with --out carries the disk estimate and conflict preview")
    func probeResultWithOutDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"probe_result",\
                "catalogue":["_DSC4638.NEF"],"warnings":[],"groups":[["_DSC4638.NEF"]],\
                "output_conflicts":["_DSC4638.tif"],\
                "estimated_required_bytes":2223767655,"available_bytes":50000000000}
                """)
        )
        #expect(event.outputConflicts == ["_DSC4638.tif"])
        #expect(event.estimatedRequiredBytes == 2_223_767_655)
        #expect(event.availableBytes == 50_000_000_000)
    }

    @Test("probe_result without --out leaves the disk fields null")
    func probeResultWithoutOutDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"probe_result",\
                "catalogue":["_DSC4638.NEF"],"warnings":[],"groups":[],\
                "output_conflicts":[],"estimated_required_bytes":null,"available_bytes":null}
                """)
        )
        #expect(event.outputConflicts == [])
        #expect(event.estimatedRequiredBytes == nil)
        #expect(event.availableBytes == nil)
    }

    @Test("progress")
    func progressDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"progress","run_id":"r1",\
                "source_index":3,"step":"write_tiff","completed":4,"total":6}
                """)
        )
        #expect(event.kind == .progress)
        #expect(event.runID == "r1")
        #expect(event.sourceIndex == 3)
        #expect(event.step == .writeTIFF)
        #expect(event.completed == 4)
        #expect(event.total == 6)
    }

    @Test("item_done")
    func itemDoneDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"item_done","run_id":"r1",\
                "source_index":0,"output":"_DSC4638.tif"}
                """)
        )
        #expect(event.kind == .itemDone)
        #expect(event.sourceIndex == 0)
        #expect(event.output == "_DSC4638.tif")
    }

    @Test("group_done")
    func groupDoneDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line(#"{"event":"group_done","run_id":"r1","group_id":"g1"}"#)
        )
        #expect(event.kind == .groupDone)
        #expect(event.groupID == "g1")
    }

    @Test("group_failed")
    func groupFailedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"group_failed","run_id":"r1",\
                "group_id":"g2","code":"TIFF_WRITE_FAILED","message":"no space"}
                """)
        )
        #expect(event.kind == .groupFailed)
        #expect(event.groupID == "g2")
        #expect(event.code == .tiffWriteFailed)
        #expect(event.message == "no space")
    }

    @Test("negative_composed and negative_published")
    func negativeComposedDecodes() throws {
        let composed = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"negative_composed","run_id":"r1","group_id":"g0","width":7910,"height":6132,"artifact_bytes":581959680}"#
            )
        )
        #expect(composed.kind == .negativeComposed)
        #expect(composed.groupID == "g0")
        #expect(composed.width == 7910)
        #expect(composed.height == 6132)
        #expect(composed.artifactBytes == 581_959_680)

        let published = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"negative_published","run_id":"r1","negative_id":"negative-0","output":"_DSC4638.tif"}"#
            )
        )
        #expect(published.kind == .negativePublished)
        #expect(published.negativeID == "negative-0")
        #expect(published.output == "_DSC4638.tif")
    }

    @Test("COMPOSE_ARTIFACT_STALE and FILM_BASE_CHANGED decode as known codes")
    func composeCodesDecode() {
        #expect(CLICode(name: "COMPOSE_ARTIFACT_STALE") == .composeArtifactStale)
        #expect(CLICode(name: "FILM_BASE_CHANGED") == .filmBaseChanged)
    }

    @Test("negative_done")
    func negativeDoneDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"negative_done","run_id":"r1",\
                "negative_id":"negative-0","output":"_DSC4638.tif",\
                "width":13972,"height":4553,\
                "global_rms_px":1.12,"max_overlap_mad":0.004}
                """)
        )
        #expect(event.kind == .negativeDone)
        #expect(event.negativeID == "negative-0")
        #expect(event.output == "_DSC4638.tif")
        #expect(event.width == 13972)
        #expect(event.height == 4553)
        #expect(event.globalRMS == 1.12)
        #expect(event.maxOverlapMAD == 0.004)
    }

    @Test("REPLACE_* codes decode as known codes")
    func replaceCodesDecode() {
        #expect(CLICode(name: "REPLACE_TARGET_NOT_FOUND") == .replaceTargetNotFound)
        #expect(CLICode(name: "REPLACE_REQUIRES_SINGLE_NEGATIVE") == .replaceRequiresSingleNegative)
        #expect(CLICode.replaceTargetNotFound.name == "REPLACE_TARGET_NOT_FOUND")
        #expect(CLICode.replaceRequiresSingleNegative.name == "REPLACE_REQUIRES_SINGLE_NEGATIVE")
    }

    @Test("negative_failed")
    func negativeFailedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"negative_failed","run_id":"r1",\
                "negative_id":"negative-0","code":"STITCH_UNDERCONSTRAINED",\
                "message":"frame not reachable"}
                """)
        )
        #expect(event.kind == .negativeFailed)
        #expect(event.negativeID == "negative-0")
        #expect(event.code == .stitchUnderconstrained)
        #expect(event.message == "frame not reachable")
    }

    @Test("negative_deleted")
    func negativeDeletedDecodes() throws {
        let event = try CLIEvent(
            line: """
                {"protocol_version":32,"event":"negative_deleted",\
                "negative_id":"a1b2c3-negative-01","output":"_DSC4638.tif"}
                """
        )
        #expect(event.kind == .negativeDeleted)
        #expect(event.kind.isKnown)
        #expect(event.negativeID == "a1b2c3-negative-01")
        #expect(event.output == "_DSC4638.tif")
    }

    @Test("region_rendered")
    func regionRenderedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"region_rendered","negative_id":"a1b2c3-negative-01",\
                "path":"/tmp/region.png","x":4,"y":2,"width":10,"height":6}
                """)
        )
        #expect(event.kind == .regionRendered)
        #expect(event.kind.isKnown)
        #expect(event.negativeID == "a1b2c3-negative-01")
        #expect(event.regionPath == "/tmp/region.png")
        #expect(event.regionX == 4)
        #expect(event.regionY == 2)
        #expect(event.width == 10)
        #expect(event.height == 6)
        #expect(event.runID == nil)
    }

    @Test("preview_rendered")
    func previewRenderedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"preview_rendered","negative_id":"a1b2c3-negative-01",\
                "path":"/tmp/preview.png","width":1024,"height":683}
                """)
        )
        #expect(event.kind == .previewRendered)
        #expect(event.kind.isKnown)
        #expect(event.negativeID == "a1b2c3-negative-01")
        #expect(event.previewRenderedPath == "/tmp/preview.png")
        #expect(event.width == 1024)
        #expect(event.height == 683)
        #expect(event.runID == nil)
    }

    // MARK: - edit_recorded (protocol 19's net crop report)

    @Test("edit_recorded decodes the net crop report")
    func editRecordedCropDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"crop",\
                "params":{"x":10},"created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":0,"flipped_horizontally":false,\
                "fine_rotation_deg":0.0,\
                "crop":{"width":50,"height":24,"tilt_deg":2.5,"preset":"35mm",\
                "x":10,"y":8,"canvas_width":300,"canvas_height":200},\
                "preview_path":"/tmp/preview.png"}
                """)
        )
        #expect(event.kind == .editRecorded)
        #expect(event.negativeID == "n1")
        let crop = try #require(event.crop.flatMap { $0 })
        #expect(crop.width == 50)
        #expect(crop.height == 24)
        #expect(crop.tiltDegrees == 2.5)
        #expect(crop.preset == "35mm")
        #expect(crop.x == 10)
        #expect(crop.y == 8)
        #expect(crop.canvasWidth == 300)
        #expect(crop.canvasHeight == 200)
    }

    @Test("edit_recorded decodes the crop's source")
    func editRecordedCropSourceDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"crop",\
                "params":{"x":10},"created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":0,"flipped_horizontally":false,\
                "crop":{"width":50,"height":24,"tilt_deg":0.0,"preset":"6x7",\
                "source":"auto"},"preview_path":"/tmp/preview.png"}
                """)
        )
        let crop = try #require(event.crop.flatMap { $0 })
        #expect(crop.source == "auto")
        #expect(crop.preset == "6x7")
    }

    @Test("A user's crop decodes with no source")
    func userCropHasNoSource() throws {
        let crop = try #require(
            CropState(fields: [
                "width": .int(50), "height": .int(24),
                "tilt_deg": .double(0), "preset": .null,
            ])
        )
        #expect(crop.source == nil)
    }

    // MARK: - edit_recorded's net deband report (protocol 25)

    @Test("edit_recorded decodes the display-space deband report")
    func editRecordedDebandDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"deband",\
                "params":{"enabled":true},"created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":1,"flipped_horizontally":false,\
                "fine_rotation_deg":0.0,"crop":null,\
                "deband":{"fit_version":1,"enabled":true,"strength":0.8,"axis":"horizontal",\
                "regions":[{"id":1,"display_rect":[150,5000,7970,1092]},\
                {"id":4,"display_rect":[0,0,512,256]}],"stale":false},\
                "preview_path":"/tmp/preview.png"}
                """)
        )
        let report = try #require(event.deband.flatMap { $0 })
        #expect(report.fitVersion == 1)
        #expect(report.enabled)
        #expect(report.strength == 0.8)
        #expect(report.axis == .horizontal)
        #expect(!report.stale)
        #expect(report.regions.map(\.id) == [1, 4])
        #expect(report.regions[0].displayRect == CGRect(x: 150, y: 5000, width: 7970, height: 1092))
        #expect(report.regions[1].displayRect == CGRect(x: 0, y: 0, width: 512, height: 256))
    }

    @Test("edit_recorded's deband is null for no op, and absent from a pre-25 CLI")
    func editRecordedDebandNullAndAbsent() throws {
        let null = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "rotation_quarter_turns":0,"flipped_horizontally":false,\
                "crop":null,"deband":null,"preview_path":null}
                """)
        )
        // A present null *is* the report ("no op") — distinct from absent.
        guard case .some(let inner) = null.deband else {
            Issue.record("a null deband field must read as a present report")
            return
        }
        #expect(inner == nil)

        let absent = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "rotation_quarter_turns":0,"flipped_horizontally":false,\
                "preview_path":null}
                """)
        )
        #expect(absent.deband == nil)
    }

    // MARK: - crop_suggested (auto-crop)

    @Test("crop_suggested decodes the rect and the fitted preset")
    func cropSuggestedRectDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"crop_suggested","negative_id":"n1",\
                "rect":{"x":212,"y":148,"width":5410,"height":3606},\
                "canvas_width":5832,"canvas_height":3888,\
                "preset":"35mm","refused":null}
                """)
        )
        #expect(event.kind == .cropSuggested)
        #expect(event.negativeID == "n1")
        #expect(event.suggestedRect == CGRect(x: 212, y: 148, width: 5410, height: 3606))
        #expect(event.suggestedPreset == "35mm")
        #expect(event.cropRefusal == nil)
    }

    @Test("crop_suggested decodes a refusal: no rect, a reason, still an answer")
    func cropSuggestedRefusalDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"crop_suggested","negative_id":"n1","rect":null,\
                "canvas_width":5832,"canvas_height":3888,\
                "preset":null,"refused":"ragged"}
                """)
        )
        #expect(event.kind == .cropSuggested)
        #expect(event.suggestedRect == nil)
        #expect(event.suggestedPreset == nil)
        #expect(event.cropRefusal == "ragged")
    }

    @Test("The auto-crop warning codes decode")
    func autoCropWarningCodesDecode() throws {
        #expect(CLICode(name: "AUTO_CROP_FAILED") == .autoCropFailed)
        #expect(CLICode(name: "AUTO_CROP_NO_FORMAT") == .autoCropNoFormat)
        #expect(CLICode.autoCropNoFormat.name == "AUTO_CROP_NO_FORMAT")
    }

    @Test("edit_recorded with a null crop reports no live crop")
    func editRecordedNullCropDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"crop",\
                "params":{"reset":true},"created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":0,"flipped_horizontally":false,\
                "crop":null,"preview_path":null}
                """)
        )
        #expect(event.crop != nil, "the field is present; its report is the null")
        #expect(event.crop.flatMap { $0 } == nil)
    }

    @Test("edit_recorded without a crop field leaves the state untouched")
    func editRecordedAbsentCropDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"edit_recorded","negative_id":"n1",\
                "edit":{"id":1,"negative_id":"n1","position":1,"op":"rotate",\
                "params":{"direction":"cw"},"created_at":"2026-09-01T00:00:00Z"},\
                "rotation_quarter_turns":1,"flipped_horizontally":false,\
                "preview_path":null}
                """)
        )
        #expect(event.crop == nil, "absent means 'no report', not 'no crop'")
    }

    @Test("negative_deleted for an unstitched negative carries a null output")
    func negativeDeletedUnstitchedDecodes() throws {
        let event = try CLIEvent(
            line: #"{"protocol_version":32,"event":"negative_deleted","negative_id":"n1","output":null}"#
        )
        #expect(event.kind == .negativeDeleted)
        #expect(event.output == nil)
    }

    @Test("progress carries the stitch stage")
    func progressStitchStageDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"progress","run_id":"r1",\
                "source_index":0,"step":"warp","completed":1,"total":6,"stage":"stitch"}
                """)
        )
        #expect(event.stage == "stitch")
    }

    @Test("warning")
    func warningDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"warning",\
                "code":"FILENAME_SORT_USED","message":"fell back"}
                """)
        )
        #expect(event.kind == .warning)
        #expect(event.code == .filenameSortUsed)
        #expect(event.message == "fell back")
    }

    @Test("error")
    func errorDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"error",\
                "code":"NON_CONTIGUOUS_SELECTION","message":"gap"}
                """)
        )
        #expect(event.kind == .error)
        #expect(event.code == .nonContiguousSelection)
    }

    @Test("finished")
    func finishedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"finished","run_id":"r1",\
                "status":"cancelled","exit_status":143}
                """)
        )
        #expect(event.kind == .finished)
        #expect(event.status == "cancelled")
        #expect(event.exitStatus == 143)
    }

    @Test("rig_progress")
    func rigProgressDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"rig_progress",\
                "phase":"chromatic","completed":12,"total":20}
                """)
        )
        #expect(event.kind == .rigProgress)
        #expect(event.rigPhase == "chromatic")
        #expect(event.completed == 12)
        #expect(event.total == 20)
        #expect(event.runID == nil)
    }

    @Test("flat_field_reference_set")
    func flatFieldReferenceSetDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"flat_field_reference_set","roll_id":"roll-1",\
                "source_name":"bare.NEF","reference_width":6064,\
                "reference_height":4040,"rig_profile_id":"pid-1","locked":false}
                """)
        )
        #expect(event.kind == .flatFieldReferenceSet)
        #expect(event.flatFieldReferenceSourceName == "bare.NEF")
        #expect(event.flatFieldReferenceWidth == 6064)
        #expect(event.flatFieldReferenceHeight == 4040)
        #expect(event.flatFieldReferenceRigProfileID == "pid-1")
        #expect(event.flatFieldReferenceLocked == false)
    }

    /// Every code in CONTRACT.md maps to a case, and none of them lands in
    /// `unknown`.
    @Test("every stable code maps to a known case", arguments: [
        "NO_FILES", "NON_CONTIGUOUS_SELECTION", "NOT_DIVISIBLE",
        "INVALID_PER_NEGATIVE", "INVALID_GRID", "MISSING_CAPTURE_TIME",
        "FILENAME_SORT_USED",
        "UNSUPPORTED_RAW", "CAPTURE_METADATA_MISSING", "CAPTURE_SETTINGS_DIFFER",
        "UNREADABLE_RAW", "OUTPUT_SAME_AS_INPUT",
        "OUTPUT_NOT_WRITABLE", "OUTPUT_NOT_EMPTY", "OUTPUT_CONFLICT",
        "INSUFFICIENT_DISK", "INSUFFICIENT_MEMORY", "BAD_MANIFEST",
        "MANIFEST_MISMATCH", "ICC_PROFILE_INVALID", "TIFF_WRITE_FAILED",
        "CANCELLED",
        "WORK_SAME_AS_OUTPUT", "WORK_MANIFEST_UNUSABLE", "INTERMEDIATE_MISSING",
        "INTERMEDIATE_CHANGED", "STITCH_INSUFFICIENT_MATCHES",
        "STITCH_UNDERCONSTRAINED", "STITCH_RESIDUAL_TOO_HIGH",
        "STITCH_OUTPUT_TOO_LARGE", "STITCH_FAILED", "STITCH_SCALE_DRIFT",
        "STITCH_LAYOUT_UNEXPECTED",
        "STITCH_REBATE_CHECK_FAILED",
        "OUTPUT_DIMENSIONS_LARGE",
        "ROLL_NOT_FOUND", "ROLL_MANIFEST_UNSUPPORTED", "ROLL_EXISTS",
        "ROLL_RENAME_FAILED",
        "ROLL_INVARIANT_MISMATCH",
        "OUTPUT_MODIFIED_EXTERNALLY", "METADATA_WRITE_FAILED",
        "ORPHAN_FILE_NOT_REMOVED",
        "NEGATIVE_NOT_FOUND", "INVALID_EDIT", "EXPORT_FAILED", "PREVIEW_FAILED",
        // Rig profiles and roll flat-field references.
        "RIG_PROFILE_NOT_FOUND", "RIG_PROFILE_EXISTS",
        "RIG_PROFILE_IN_USE", "FLATFIELD_REFERENCE_LOCKED",
        "FLATFIELD_REFERENCE_RIG_CONFLICT", "FLATFIELD_GAIN_MAP_MISSING",
        "FLATFIELD_ASPECT_MISMATCH", "FLATFIELD_HIGHLIGHT_CLIPPED",
        // Protocol version 7: geometric calibration.
        "GEOMETRY_INSUFFICIENT_FRAMES", "GEOMETRY_BOARD_NOT_DETECTED",
        "GEOMETRY_FRAME_SIZE_MISMATCH", "GEOMETRY_FIT_REJECTED",
        "GEOMETRY_MAGNITUDE_SUSPECT", "GEOMETRY_FEW_FRAMES",
        "CHROMATIC_FIT_REJECTED",
        // Protocol version 8: normalization.
        "SCAN_CLIPPED", "NORMALIZE_DEGENERATE_BOUNDS",
        "NORMALIZE_HEADROOM_CLIPPED",
        "LIBRARY_DB_UNSUPPORTED", "INTERNAL_ERROR",
    ])
    func everyStableCodeIsKnown(name: String) {
        let code = CLICode(name: name)
        #expect(code != .unknown(name))
        #expect(code.name == name)
    }

    @Test("every pipeline step maps to a known case", arguments: [
        "decode", "write_tiff", "add_metadata",
        // The stitch-stage steps.
        "load", "detect", "match", "solve", "warp", "blend", "write_stitched",
        // Protocol version 8's normalization step.
        "normalize",
    ])
    func everyPipelineStepIsKnown(name: String) {
        let step = CLIPipelineStep(name: name)
        #expect(step != .unknown(name))
        #expect(step.name == name)
    }

    // MARK: - Unknown things are preserved, not rejected

    @Test("an unknown event type decodes and keeps its fields")
    func unknownEventTypeIsPreserved() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"negative_previewed","run_id":"r1",\
                "group_id":"g1","preview":{"width":800,"height":600}}
                """)
        )
        #expect(event.kind == .unknown("negative_previewed"))
        #expect(event.kind.isKnown == false)
        #expect(event.kind.name == "negative_previewed")
        #expect(event.runID == "r1")
        #expect(event.groupID == "g1")
        #expect(
            event.fields["preview"]?.objectValue?["width"]?.intValue == 800
        )
    }

    @Test("an unknown code on a known event is kept verbatim")
    func unknownCodeIsPreserved() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"error",\
                "code":"SENSOR_DUST_DETECTED","message":"speck"}
                """)
        )
        #expect(event.kind == .error)
        #expect(event.code == .unknown("SENSOR_DUST_DETECTED"))
        #expect(event.code?.name == "SENSOR_DUST_DETECTED")
    }

    @Test("unknown extra fields on a known event survive")
    func unknownFieldsSurvive() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"item_done","source_index":1,\
                "output":"a.tif","bytes":154340928,"verified":true}
                """)
        )
        #expect(event.kind == .itemDone)
        #expect(event.fields["bytes"]?.intValue == 154_340_928)
        #expect(event.fields["verified"] == .bool(true))
    }

    // MARK: - Lines that are not events

    @Test("a line that is not JSON is a decode failure")
    func nonJSONLineFails() {
        #expect(throws: CLIEventDecodingError.self) {
            try CLIEvent(line: "Traceback (most recent call last):")
        }
    }

    @Test("a JSON array is not an event")
    func jsonArrayIsNotAnEvent() {
        #expect(throws: CLIEventDecodingError.notAnObject) {
            try CLIEvent(line: "[1, 2, 3]")
        }
    }

    @Test("a missing protocol_version is rejected")
    func missingProtocolVersionIsRejected() {
        #expect(throws: CLIEventDecodingError.missingProtocolVersion) {
            try CLIEvent(line: #"{"event":"started","command":"probe"}"#)
        }
    }

    @Test("a different protocol version is rejected rather than guessed at")
    func unsupportedProtocolVersionIsRejected() {
        #expect(throws: CLIEventDecodingError.unsupportedProtocolVersion(1)) {
            try CLIEvent(line: #"{"protocol_version":1,"event":"started","command":"probe"}"#)
        }
    }

    @Test("protocol version two is rejected")
    func testRejectsProtocolVersionTwo() {
        #expect(throws: CLIEventDecodingError.unsupportedProtocolVersion(2)) {
            try CLIEvent(line: #"{"protocol_version":2,"event":"started","command":"probe"}"#)
        }
    }

    @Test("protocol version three is rejected")
    func testRejectsProtocolVersionThree() {
        #expect(throws: CLIEventDecodingError.unsupportedProtocolVersion(3)) {
            try CLIEvent(line: #"{"protocol_version":3,"event":"started","command":"probe"}"#)
        }
    }

    @Test("a missing event type is rejected")
    func missingEventTypeIsRejected() {
        #expect(throws: CLIEventDecodingError.missingEventType) {
            try CLIEvent(line: #"{"protocol_version":32,"command":"probe"}"#)
        }
    }

    @Test("schema.json's protocol_version const matches the app's supported version")
    func schemaVersionMatches() throws {
        let schemaURL = TestSupport.repositoryRoot
            .appending(path: "shared/contract/schema.json", directoryHint: .notDirectory)
        let data = try Data(contentsOf: schemaURL)
        let root = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        let props = root?["properties"] as? [String: Any]
        let versionProp = props?["protocol_version"] as? [String: Any]
        let schemaVersion = versionProp?["const"] as? Int
        #expect(
            schemaVersion == CLIEvent.supportedProtocolVersion,
            "schema.json declares protocol_version \(schemaVersion.map(String.init) ?? "nil"), but the app supports \(CLIEvent.supportedProtocolVersion)"
        )
    }

    // MARK: - spots_reported (protocol 13)

    @Test("spots_reported decodes display-space rects")
    func spotsReportedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"spots_reported","negative_id":"n1",\
                "detector_version":1,"sensitivity":0.5,"repair":false,\
                "spots":[{"id":1,"kind":"blob","polarity":"dense",\
                "rect":[4211,1880,5,4],"score":9.4,"rejected":false},\
                {"id":2,"kind":"streak","polarity":"thin",\
                "rect":[12,20,300,3],"score":7.1,"rejected":true}],\
                "found":2,"preview_path":"/tmp/preview.png"}
                """)
        )
        #expect(event.kind == .spotsReported)
        #expect(event.kind.isKnown)
        #expect(event.spotsNegativeID == "n1")
        #expect(event.spotsDetectorVersion == 1)
        #expect(event.spotsSensitivity == 0.5)
        #expect(event.spotsRepair == false)
        #expect(event.spotsFound == 2)
        #expect(event.previewPath == "/tmp/preview.png")

        let spots = try #require(NegativeSpots(event: event))
        #expect(spots.spots.count == 2)
        #expect(spots.found == 2)
        #expect(spots.accepted.count == 1)
        #expect(spots.spots[0].id == 1)
        #expect(spots.spots[0].kind == "blob")
        #expect(spots.spots[0].polarity == "dense")
        #expect(spots.spots[0].rect == CGRect(x: 4211, y: 1880, width: 5, height: 4))
        #expect(spots.spots[0].score == 9.4)
        #expect(spots.spots[0].rejected == false)
        #expect(spots.spots[1].id == 2)
        #expect(spots.spots[1].kind == "streak")
        #expect(spots.spots[1].rejected == true)
    }

    @Test("spots_reported with an empty list and a null preview path")
    func spotsReportedEmptyDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line("""
                {"event":"spots_reported","negative_id":"n2",\
                "detector_version":1,"sensitivity":0.5,"repair":false,\
                "spots":[],"found":0,"preview_path":null}
                """)
        )
        #expect(event.kind == .spotsReported)
        let spots = try #require(NegativeSpots(event: event))
        #expect(spots.spots.isEmpty)
        #expect(spots.found == 0)
        #expect(event.previewPath == nil)
    }

    @Test("scratches_reported and the roll-info summary decode")
    func scratchesReportedDecodes() throws {
        let event = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"scratches_reported","negative_id":"n1","detector_version":1,"enabled":true,"count":2,"stale":false,"preview_path":null}"#
            )
        )
        #expect(event.kind == .scratchesReported)
        let summary = try #require(event.scratchesSummary)
        #expect(summary.detectorVersion == 1)
        #expect(summary.enabled)
        #expect(summary.count == 2)
        #expect(!summary.stale)
        let block = NegativeScratches.Summary(fields: [
            "detector_version": .int(1),
            "enabled": .bool(false),
            "stale": .bool(true),
            "count": .int(0),
        ])
        #expect(block?.enabled == false)
        #expect(block?.stale == true)
    }

    @Test("the spots summary decodes and a malformed block is no block")
    func spotsSummaryDecodes() throws {
        let good = NegativeSpots.Summary(fields: [
            "detector_version": .int(1),
            "sensitivity": .double(0.5),
            "repair": .bool(true),
            "stale": .bool(false),
            "count": .int(42),
            "rejected": .int(6),
        ])
        #expect(good?.detectorVersion == 1)
        #expect(good?.repair == true)
        #expect(good?.stale == false)
        #expect(good?.count == 42)
        #expect(good?.rejected == 6)
        #expect(NegativeSpots.Summary(fields: ["count": .int(1)]) == nil)
    }

    @Test("the new warning codes decode")
    func spotsWarningCodesDecode() throws {
        let limit = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"warning","code":"SPOT_LIMIT_REACHED","message":"capped"}"#
            )
        )
        #expect(limit.code == .spotLimitReached)
        #expect(limit.code?.name == "SPOT_LIMIT_REACHED")
        let stale = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"warning","code":"SPOTS_STALE","message":"re-stitched"}"#
            )
        )
        #expect(stale.code == .spotsStale)
        #expect(stale.code?.name == "SPOTS_STALE")
    }

    // MARK: - metadata_values film_kinds (protocol 28)

    @Test("metadata_values for film carries the stock-to-kind map")
    func metadataValuesDecodesFilmKinds() throws {
        let event = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"metadata_values","field":"film","values":["Kodak Portra 400","My Stock","Ilford HP5+"],"film_kinds":{"Kodak Portra 400":"colour","Ilford HP5+":"monochrome"}}"#
            )
        )
        #expect(event.kind == .metadataValues)
        #expect(event.metadataField == "film")
        #expect(event.metadataFieldValues == ["Kodak Portra 400", "My Stock", "Ilford HP5+"])
        #expect(
            event.metadataFilmKinds == [
                "Kodak Portra 400": "colour", "Ilford HP5+": "monochrome",
            ])
        // The user-typed stock has no entry.
        #expect(event.metadataFilmKinds?["My Stock"] == nil)
    }

    @Test("metadata_values for another field has no film_kinds")
    func metadataValuesWithoutFilmKinds() throws {
        let event = try CLIEvent(
            line: TestEvents.line(
                #"{"event":"metadata_values","field":"city","values":["Paris"]}"#
            )
        )
        #expect(event.metadataFieldValues == ["Paris"])
        #expect(event.metadataFilmKinds == nil)
    }
}
