import json

from negative_space.events import (
    PROTOCOL_VERSION,
    CaptureChecked,
    CaptureSummary,
    Code,
    EditRecorded,
    ErrorEvent,
    Event,
    EventWriter,
    ExportDone,
    Finished,
    FlatFieldReferenceSet,
    FrameAnalyzed,
    FramelogRoll,
    FramelogRolls,
    GridCreated,
    GridDeleted,
    GridList,
    GridProfileSummary,
    GroupDone,
    GroupFailed,
    ItemDone,
    MetadataApplied,
    MetadataSkipped,
    MetadataUpdated,
    MetadataValues,
    NegativeComposed,
    NegativeDeleted,
    NegativeDone,
    NegativeFailed,
    NegativePublished,
    PipelineStep,
    PreviewRendered,
    ProbeResult,
    Progress,
    RegionRendered,
    RigCreated,
    RigDeleted,
    RigList,
    RigProfileSummary,
    RigProgress,
    RollCreated,
    RollInfo,
    RollList,
    RollListingEntry,
    RollListingReason,
    RollOverlapEntry,
    RollRefreshed,
    RollRenamed,
    SpotsReported,
    Stage,
    Started,
    WarningEvent,
)
from negative_space.schema_test_support import assert_matches_schema, load_schema

SCHEMA = load_schema()

ALL_EVENTS: list[Event] = [
    Started(command="probe"),
    Started(command="prepare", run_id="run-1"),
    Started(command="edit delete"),
    ProbeResult(catalogue=["DSC_0001.NEF", "DSC_0002.NEF"], run_id="run-1"),
    ProbeResult(
        catalogue=["DSC_0001.NEF", "DSC_0002.NEF"],
        warnings=["FILENAME_SORT_USED"],
        groups=[["DSC_0001.NEF"], ["DSC_0002.NEF"]],
    ),
    Progress(
        source_index=0,
        step=PipelineStep.DECODE,
        completed=1,
        total=6,
        run_id="run-1",
    ),
    ItemDone(source_index=0, output="DSC_0001.tif", run_id="run-1"),
    GroupDone(group_id="group-0", run_id="run-1"),
    GroupFailed(
        group_id="group-0",
        code=Code.TIFF_WRITE_FAILED,
        message="disk full",
        run_id="run-1",
    ),
    NegativeDone(
        negative_id="negative-0",
        output="_DSC4638.tif",
        width=13972,
        height=4553,
        global_rms_px=1.12,
        max_overlap_mad=0.004,
        run_id="run-1",
    ),
    NegativeFailed(
        negative_id="negative-0",
        code=Code.STITCH_UNDERCONSTRAINED,
        message="frame not reachable from any other frame",
        run_id="run-1",
    ),
    NegativeComposed(
        group_id="group-0",
        width=7910,
        height=6132,
        artifact_bytes=581959680,
        run_id="run-1",
    ),
    NegativePublished(negative_id="negative-0", output="_DSC4638.tif", run_id="run-1"),
    WarningEvent(
        code=Code.COMPOSE_ARTIFACT_STALE,
        message="group-0: the compose artifact is stale; recomputing",
        run_id="run-1",
    ),
    ErrorEvent(code=Code.FILM_BASE_CHANGED, message="the film base changed"),
    WarningEvent(code=Code.FILENAME_SORT_USED, message="fell back to filenames"),
    ErrorEvent(code=Code.INVALID_PER_NEGATIVE, message="out of range"),
    WarningEvent(
        code=Code.NORMALIZE_FILM_EXTENT_WITHHELD,
        message="neg-0: insets top 168px, bottom 0px, left 0px, right 234px",
    ),
    WarningEvent(
        code=Code.NORMALIZE_FILM_EXTENT_EXCESSIVE,
        message="neg-1: the withheld border band kept only 38% of the region",
    ),
    Finished(status="success", exit_status=0, run_id="run-1"),
    RollCreated(
        roll_id="00000000-0000-4000-8000-000000000001",
        roll_name="Tri-X, Portland 1998",
        path="/Users/me/Pictures/Negative Space/Tri-X-Portland-1998",
    ),
    RollList(
        rolls=[
            RollListingEntry(
                path="/Users/me/Pictures/Negative Space/Tri-X-Portland-1998",
                status="ok",
                roll_id="00000000-0000-4000-8000-000000000001",
                roll_name="Tri-X, Portland 1998",
                negative_count=12,
            ),
            RollListingEntry(
                path="/Users/me/Pictures/Negative Space/broken-roll",
                status="unreadable",
                reason=RollListingReason(
                    code="ROLL_MANIFEST_UNSUPPORTED",
                    message="manifest_format_version must be 4",
                ),
            ),
        ]
    ),
    RollInfo(manifest={"manifest_format_version": 3, "manifest_kind": "roll"}),
    MetadataApplied(negative_id="a1b2c3-negative-01"),
    MetadataSkipped(
        negative_id="a1b2c3-negative-02",
        code=Code.OUTPUT_MODIFIED_EXTERNALLY,
        message="published TIFF hash differs from manifest",
    ),
    EditRecorded(
        negative_id="a1b2c3-negative-03",
        edit={
            "id": 1,
            "negative_id": "a1b2c3-negative-03",
            "position": 1,
            "op": "rotate",
            "params": {"direction": "cw"},
            "created_at": "2026-08-31T12:00:00Z",
        },
        rotation_quarter_turns=1,
        flipped_horizontally=False,
        preview_path="/Users/me/Library/Application Support/NegativeSpace/previews/roll/a1b2c3-negative-03.png",
    ),
    EditRecorded(
        negative_id="a1b2c3-negative-03",
        edit={
            "id": 2,
            "negative_id": "a1b2c3-negative-03",
            "position": 2,
            "op": "deband",
            "params": {
                "fit_version": 1,
                "regions": [{"id": 1, "window": [0, 0, 9, 9, 0]}],
            },
            "created_at": "2026-08-31T12:00:00Z",
        },
        rotation_quarter_turns=0,
        flipped_horizontally=False,
        preview_path=None,
        deband={
            "fit_version": 1,
            "enabled": True,
            "strength": 1.0,
            "axis": "vertical",
            "regions": [{"id": 1, "display_rect": [0, 0, 9, 9]}],
            "stale": False,
        },
    ),
    ExportDone(
        negative_id="a1b2c3-negative-03",
        output="_DSC4638.tif",
        width=4553,
        height=13972,
    ),
    NegativeDeleted(negative_id="a1b2c3-negative-04", output="_DSC4641.tif"),
    NegativeDeleted(negative_id="a1b2c3-negative-05", output=None),
    ProbeResult(
        catalogue=["DSC_0001.NEF"],
        groups=[["DSC_0001.NEF"]],
        roll_overlap=[
            RollOverlapEntry(
                negative_id="a1b2c3-negative-01",
                expected_output="_DSC4638.tif",
                run_id="run-1",
                overlapping_sources=["DSC_0001.NEF"],
                group_index=0,
            )
        ],
    ),
    FrameAnalyzed(
        frame="/tmp/capture/20260911-123325_01.NEF",
        clip_fractions=[0.0, 0.0, 0.0],
        dense_end_stops=[4.0, 4.1, 3.9],
        focus_regions=[1.2, 1.1, None],
        focus_relative=0.98,
        focus_spread=0.05,
        warnings=[],
    ),
    CaptureChecked(
        passed=True,
        code=None,
        message=None,
        global_rms_px=1.2,
        used_clahe_fallback=False,
    ),
    CaptureSummary(
        frames=6,
        warning_counts={"CAPTURE_CLIPPED": 1},
        focus_trend=[0.98, 0.97],
        exposure_mismatches=[],
    ),
    RollRefreshed(lock_changed=True, previews_regenerated=True),
]


def test_every_event_type_validates_against_schema():
    for event in ALL_EVENTS:
        assert_matches_schema(event.to_dict(), SCHEMA)


def test_every_event_serialises_to_one_json_line():
    for event in ALL_EVENTS:
        writer_output = json.dumps(event.to_dict())
        assert "\n" not in writer_output
        # round-trips through json.loads without error
        assert json.loads(writer_output) == event.to_dict()


def test_run_id_omitted_when_absent():
    event = Started(command="probe")
    assert "run_id" not in event.to_dict()


def test_run_id_included_when_present():
    event = Started(command="prepare", run_id="run-7")
    assert event.to_dict()["run_id"] == "run-7"


def test_event_writer_writes_one_flushed_line_per_event():
    class RecordingStream:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def write(self, text: str) -> None:
            self.calls.append(("write", text))

        def flush(self) -> None:
            self.calls.append(("flush", ""))

    stream = RecordingStream()
    writer = EventWriter(stream)

    writer.write(Started(command="probe"))
    writer.write(Finished(status="success", exit_status=0))

    # Every write is immediately followed by a flush, for both events.
    assert stream.calls == [
        ("write", stream.calls[0][1]),
        ("flush", ""),
        ("write", stream.calls[2][1]),
        ("flush", ""),
    ]
    assert stream.calls[0][1].endswith("\n")
    assert json.loads(stream.calls[0][1])["event"] == "started"
    assert json.loads(stream.calls[2][1])["event"] == "finished"


def test_event_writer_line_is_valid_json_per_write():
    import io

    stream = io.StringIO()
    writer = EventWriter(stream)
    writer.write(
        Progress(source_index=2, step=PipelineStep.WRITE_TIFF, completed=3, total=6)
    )

    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["step"] == "write_tiff"


def test_protocol_version_is_current():
    """Pins the current wire protocol version; bump alongside
    CONTRACT.md whenever the protocol changes."""
    assert PROTOCOL_VERSION == 32


def test_metadata_values_film_kinds_only_serialised_when_present():
    plain = MetadataValues(field="city", values=["Porto"]).to_dict()
    assert "film_kinds" not in plain
    film = MetadataValues(
        field="film", values=["Kodak Gold 200"], film_kinds={"Kodak Gold 200": "colour"}
    ).to_dict()
    assert film["film_kinds"] == {"Kodak Gold 200": "colour"}
    empty = MetadataValues(field="film", values=[], film_kinds={}).to_dict()
    assert empty["film_kinds"] == {}


def test_new_event_kinds_round_trip():
    events = [
        RollCreated(roll_id="id", roll_name="name", path="/tmp/roll"),
        RollList(rolls=[]),
        RollInfo(manifest={"manifest_kind": "roll"}),
        RollRenamed(roll_id="id", roll_name="new name", path="/tmp/roll-2"),
        MetadataApplied(negative_id="neg-1"),
        MetadataUpdated(manifest={"manifest_kind": "roll"}),
        MetadataValues(field="city", values=["Porto", "Lisbon"]),
        FramelogRolls(rolls=[{"uid": "k3j9x0a1bc", "roll_number": 42}]),
        FramelogRoll(
            roll={"uid": "k3j9x0a1bc"},
            frames=[],
            alignment=[{"negative_id": "n-1", "frame_number": None}],
            linked=False,
        ),
        MetadataSkipped(
            negative_id="neg-2",
            code=Code.METADATA_WRITE_FAILED,
            message="verify failed",
        ),
        EditRecorded(
            negative_id="neg-3",
            edit={"position": 1, "op": "rotate", "params": {"direction": "cw"}},
            rotation_quarter_turns=1,
            flipped_horizontally=True,
            preview_path=None,
        ),
        ExportDone(negative_id="neg-4", output="out.tif", width=4, height=3),
        RigCreated(
            profile=RigProfileSummary(
                profile_id="pid-1",
                name="Copy stand",
                created_at="2026-09-01T00:00:00Z",
            )
        ),
        RigList(profiles=[]),
        RigDeleted(profile_id="pid-1"),
        RigProgress(phase="detect", completed=3, total=12),
        RigProgress(phase="chromatic", completed=12, total=12),
        FlatFieldReferenceSet(
            roll_id="roll-1",
            source_name="bare.NEF",
            reference_width=6064,
            reference_height=4040,
            rig_profile_id="pid-1",
            locked=False,
        ),
        GridCreated(
            profile=GridProfileSummary(
                profile_id="pid-1",
                name="Hasselblad",
                across=4,
                down=2,
                created_at="2026-09-06T00:00:00Z",
            )
        ),
        GridList(profiles=[]),
        GridDeleted(profile_id="pid-1"),
        NegativeDeleted(negative_id="neg-5", output="out.tif"),
        NegativeDeleted(negative_id="neg-6", output=None),
        RegionRendered(
            negative_id="neg-7",
            path="/tmp/region.png",
            x=4,
            y=2,
            width=10,
            height=6,
        ),
        PreviewRendered(
            negative_id="neg-8",
            path="/tmp/preview.png",
            width=1024,
            height=683,
        ),
        SpotsReported(
            negative_id="neg-9",
            detector_version=1,
            sensitivity=0.5,
            repair=False,
            spots=[
                {
                    "id": 1,
                    "kind": "blob",
                    "polarity": "dense",
                    "rect": [4211, 1880, 5, 4],
                    "score": 9.4,
                    "rejected": False,
                }
            ],
            found=1,
            preview_path="/tmp/preview.png",
        ),
        SpotsReported(
            negative_id="neg-10",
            detector_version=1,
            sensitivity=0.5,
            repair=True,
            spots=[],
            found=0,
            preview_path=None,
        ),
    ]
    for event in events:
        data = event.to_dict()
        assert data["protocol_version"] == PROTOCOL_VERSION
        assert json.loads(json.dumps(data)) == data


def test_retired_code_absent():
    assert not hasattr(Code, "CAPTURE_SPAN_TOO_LONG")
    assert "CAPTURE_SPAN_TOO_LONG" not in {member.value for member in Code}
    assert not hasattr(Code, "SUPERSEDED_FILE_NOT_REMOVED")
    assert "SUPERSEDED_FILE_NOT_REMOVED" not in {member.value for member in Code}
    assert Code.ORPHAN_FILE_NOT_REMOVED.value == "ORPHAN_FILE_NOT_REMOVED"


def test_negative_done_round_trips():
    event = NegativeDone(
        negative_id="negative-0",
        output="_DSC4638.tif",
        width=13972,
        height=4553,
        global_rms_px=1.12,
        max_overlap_mad=0.004,
        run_id="run-1",
    )
    data = event.to_dict()
    assert data["event"] == "negative_done"
    assert data["negative_id"] == "negative-0"
    assert data["output"] == "_DSC4638.tif"
    assert data["width"] == 13972
    assert data["height"] == 4553
    assert data["global_rms_px"] == 1.12
    assert data["max_overlap_mad"] == 0.004
    assert json.loads(json.dumps(data)) == data


def test_negative_failed_round_trips():
    event = NegativeFailed(
        negative_id="negative-0",
        code=Code.STITCH_UNDERCONSTRAINED,
        message="frame not reachable from any other frame",
        run_id="run-1",
    )
    data = event.to_dict()
    assert data["event"] == "negative_failed"
    assert data["negative_id"] == "negative-0"
    assert data["code"] == "STITCH_UNDERCONSTRAINED"
    assert data["message"] == "frame not reachable from any other frame"
    assert json.loads(json.dumps(data)) == data


def test_compose_events_round_trip():
    composed = NegativeComposed(
        group_id="group-0", width=7910, height=6132, artifact_bytes=1234, run_id="r"
    ).to_dict()
    assert composed["event"] == "negative_composed"
    assert composed["group_id"] == "group-0"
    assert composed["artifact_bytes"] == 1234
    published = NegativePublished(
        negative_id="negative-0", output="_DSC4638.tif", run_id="r"
    ).to_dict()
    assert published["event"] == "negative_published"
    assert published["output"] == "_DSC4638.tif"
    for data in (composed, published):
        assert json.loads(json.dumps(data)) == data


def test_progress_defaults_to_prepare_stage():
    event = Progress(source_index=0, step=PipelineStep.DECODE, completed=1, total=6)
    assert event.stage == Stage.PREPARE
    assert event.to_dict()["stage"] == "prepare"


def test_progress_carries_stitch_stage():
    event = Progress(
        source_index=0,
        step=PipelineStep.WARP,
        completed=1,
        total=6,
        stage=Stage.STITCH,
    )
    assert event.to_dict()["stage"] == "stitch"


def test_edit_recorded_always_carries_a_deband_field():
    """Like `crop`, the deband report rides every edit confirmation (null
    when there is none), so the app can overwrite without caring which op
    was recorded."""
    data = EditRecorded(
        negative_id="n",
        edit={"op": "rotate", "params": {}},
        rotation_quarter_turns=0,
        flipped_horizontally=False,
        preview_path=None,
    ).to_dict()

    assert data["protocol_version"] == PROTOCOL_VERSION
    assert "deband" in data and data["deband"] is None


def test_the_deband_refit_warning_code_is_stable():
    assert Code.DEBAND_REFIT_FAILED.value == "DEBAND_REFIT_FAILED"
