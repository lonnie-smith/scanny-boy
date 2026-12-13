import pytest

from negative_space.events import Code
from negative_space.icc_profile import ProfileKind, profile_record
from negative_space.library.repo import RollNotRegisteredError
from negative_space.manifest import BadManifestError, SourceRecord
from negative_space.roll_manifest import (
    CameraColor,
    CaptureTime,
    FrameRecord,
    NegativeRecord,
    PairRecord,
    RollInvariantMismatchError,
    RollInvariants,
    RollManifest,
    RunRecord,
    allocate_output_name,
    append_run,
    check_roll_invariants,
    format_negative_id,
    load_roll_manifest,
    merge_sources,
    mutate_roll_manifest,
    new_roll_manifest,
    stamp_derived_state,
    write_roll_manifest,
)
from negative_space.roll_manifest_schema_test_support import (
    assert_matches_roll_manifest_schema,
    load_roll_manifest_schema,
)

_SHA = "a" * 64
_OTHER_SHA = "b" * 64
_ROLL_ID = "8f14e45f-ea2e-4b3f-9c1d-2b7a6c5d4e3f"


def _source(filename: str = "_DSC4638.NEF", sha256: str = _SHA) -> SourceRecord:
    return SourceRecord(
        filename=filename,
        absolute_path=f"/tmp/{filename}",
        size=123,
        mtime=1.0,
        sha256=sha256,
    )


def _run(run_id: str = "run-1", **overrides) -> RunRecord:
    defaults = {
        "run_id": run_id,
        "short_id": "aaaaaa",
        "kind": "stitch",
        "status": "complete",
        "started_at": "2026-08-02T00:00:00Z",
        "convert_run_id": "convert-1",
        "input_folder": None,
        "source_order": ["_DSC4638.NEF", "_DSC4639.NEF"],
        "work_dir": "/tmp/work",
        "finished_at": "2026-08-02T00:10:00Z",
    }
    defaults.update(overrides)
    return RunRecord(**defaults)


def _negative(**overrides) -> NegativeRecord:
    defaults = {
        "negative_id": "aaaaaa-negative-01",
        "run_id": "run-1",
        "members": ["_DSC4638.NEF", "_DSC4639.NEF"],
        "expected_output": "_DSC4638.tif",
        "fill_color": (0, 0, 0),
    }
    defaults.update(overrides)
    return NegativeRecord(**defaults)


def _invariants(**overrides) -> RollInvariants:
    defaults = {
        "processing_params": {"gamma": [1.8, 16]},
        "icc_profile_sha256": _SHA,
        "published_icc_profile_sha256": _SHA,
        "stitch_params": {"detector": "AKAZE"},
    }
    defaults.update(overrides)
    return RollInvariants(**defaults)


def _manifest(**overrides) -> RollManifest:
    """A seeded roll: one run, its sources, and one negative."""
    defaults = {
        "negative_space_version": "0.3.0",
        "roll_id": _ROLL_ID,
        "roll_name": "Tri-X, Portland 1998",
        "created_at": "2026-08-02T00:00:00Z",
        "updated_at": "2026-08-02T00:00:00Z",
        "processing_params": {"gamma": [1.8, 16]},
        "icc_profile": {"name": "NegativeSpace-Linear-ProPhoto-v1.icc", "sha256": _SHA},
        "published_icc_profile": {
            "name": "NegativeSpace-Density-ProPhoto-v1.icc",
            "sha256": _SHA,
        },
        "stitch_params": {"detector": "AKAZE"},
        "runs": [_run()],
        "negatives": [_negative()],
    }
    defaults.update(overrides)
    manifest = RollManifest(**defaults)
    if "sources" not in overrides:
        merge_sources(
            manifest,
            [_source("_DSC4638.NEF"), _source("_DSC4639.NEF", _OTHER_SHA)],
            "run-1",
        )
    return manifest


def _completed_negative(**overrides) -> NegativeRecord:
    defaults = {
        "status": "completed",
        "sequence": 1,
        "capture_time": CaptureTime(
            source_datetime_original="2026-08-02T12:33:41.450000"
        ),
        "output": {
            "name": "_DSC4638.tif",
            "size": 4096,
            "sha256": _SHA,
            "width": 2080,
            "height": 730,
        },
        "frames": [
            FrameRecord(
                name="_DSC4638.tif",
                rotation_deg=0.0,
                translation=(0.0, 0.0),
                gain=(1.0, 1.0, 1.0),
                scale=0.998,
            ),
            FrameRecord(
                name="_DSC4639.tif",
                rotation_deg=1.5,
                translation=(900.0, 3.0),
                gain=(1.05, 0.98, 1.02),
                scale=1.002,
            ),
        ],
        "pairs": [
            PairRecord(
                a="_DSC4638.tif",
                b="_DSC4639.tif",
                inliers=120,
                good_matches=180,
                inlier_ratio=0.667,
                rms_residual_px=1.2,
                scale_drift=0.0004,
                overlap_fraction=0.35,
                overlap_mad=0.04,
                overlap_mad_pregain=0.11,
                accepted=True,
            )
        ],
        "global_rms_px": 1.2,
        "canvas": (2080, 730),
        "valid_rect": (10, 10, 2000, 700),
    }
    defaults.update(overrides)
    return _negative(**defaults)


# --- shape, round trip, and the published contract ------------------------


def test_v7_round_trips(tmp_path):
    """The top-level film-base reference block round-trips beside the
    per-negative rig-tilt rectification record."""
    manifest = _manifest(negatives=[_completed_negative()])
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    assert loaded.to_dict() == manifest.to_dict()
    assert loaded.manifest_format_version == 10
    assert loaded.manifest_kind == "roll"
    assert loaded.roll_id == _ROLL_ID
    assert loaded.run("run-1").short_id == manifest.run("run-1").short_id
    negative = loaded.negative("aaaaaa-negative-01")
    assert negative.canvas == (2080, 730)
    assert negative.valid_rect == (10, 10, 2000, 700)
    assert negative.sequence == 1
    assert (
        negative.capture_time.source_datetime_original == "2026-08-02T12:33:41.450000"
    )
    assert negative.capture_time.applied_datetime_original is None
    assert loaded.all_expected_outputs() == ["_DSC4638.tif"]
    assert loaded.metadata.roll_capture_date is None


def test_write_touches_no_files_in_the_roll_folder(tmp_path):
    """The record lives in the library database; the folder holds only
    stitched TIFFs (and staging directories while a run is in flight)."""
    roll_dir = tmp_path / "Roll"
    roll_dir.mkdir()
    write_roll_manifest(roll_dir, _manifest())
    assert list(roll_dir.iterdir()) == []


def test_new_roll_manifest_is_empty_and_schema_valid(tmp_path):
    manifest = new_roll_manifest(
        roll_id=_ROLL_ID, roll_name="Tri-X, Portland 1998", film_kind="colour"
    )
    assert manifest.runs == []
    assert manifest.sources == []
    assert manifest.negatives == []
    assert manifest.processing_params == {}
    assert manifest.stitch_params == {}
    # The one thing an empty roll can honestly know is which profile it
    # will embed, because there is exactly one.

    assert manifest.icc_profile == profile_record(ProfileKind.LINEAR)
    assert manifest.film == {"kind": "colour"}
    assert manifest.published_icc_profile == profile_record(ProfileKind.DENSITY)

    write_roll_manifest(tmp_path, manifest)
    assert_matches_roll_manifest_schema(manifest.to_dict(), load_roll_manifest_schema())
    assert load_roll_manifest(tmp_path).to_dict() == manifest.to_dict()


def test_persisted_manifest_matches_the_published_schema(tmp_path):
    """`to_dict()` is the `roll info` event payload's shape; the schema file
    that once described the JSON manifest now pins the event contract."""
    manifest = _manifest(negatives=[_completed_negative()])
    write_roll_manifest(tmp_path, manifest)

    assert_matches_roll_manifest_schema(manifest.to_dict(), load_roll_manifest_schema())
    assert_matches_roll_manifest_schema(
        load_roll_manifest(tmp_path).to_dict(), load_roll_manifest_schema()
    )


# --- the camera_color block -------------------------------------------


def test_camera_color_round_trips_through_the_database(tmp_path):
    manifest = _manifest(
        camera_color=CameraColor(
            rgb_xyz_matrix=(
                (0.7, 0.2, 0.1),
                (0.1, 0.75, 0.15),
                (0.05, 0.1, 0.85),
            ),
            source="libraw",
            camera_model="NIKON Z 7",
        )
    )
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    assert loaded.camera_color == manifest.camera_color
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_roll_manifest_without_camera_color_loads_and_validates(tmp_path):
    """An optional object: a roll whose runs predate the block (or a build
    whose sources report no matrix) has no `camera_color` — the export
    decides what that means, the loader does not."""
    write_roll_manifest(tmp_path, _manifest())
    loaded = load_roll_manifest(tmp_path)

    assert loaded.camera_color is None
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


# --- the film_base block ---------------------------------------------


def _film_base_block(locked_at: str | None = None) -> dict:
    return {
        "density": [-0.4213, -0.1187, -0.9902],
        "locked_at": locked_at,
        "attached_at": "2026-09-06T18:04:11Z",
        "source_name": "_DSC5012.NEF",
        "source_sha256": _OTHER_SHA,
        "camera_model": "NIKON Z f",
        "chosen_index": 0,
        "populations": [
            {
                "density": [-0.4213, -0.1187, -0.9902],
                "luma": -0.21,
                "area_fraction": 0.44,
                "cells": 34100,
                "spread": 0.012,
            },
            {
                "density": [-0.5, -0.2, -1.05],
                "luma": -0.68,
                "area_fraction": 0.09,
                "cells": 7020,
                "spread": 0.031,
            },
        ],
        "clipped_fractions": [0.0, 0.0, 0.0],
        "grid_cells": 786432,
        "measure_version": 1,
        "exposure": {"exposure_time": "1/30", "f_number": "8", "iso": 100},
    }


def test_film_base_round_trips_through_the_database(tmp_path):
    """§3.1: one nullable JSON object on the roll row, sibling to `film`
    and `camera_color`, round-tripping through to_dict/from_dict/repo —
    and the whole manifest, block included, validates against the schema."""
    manifest = _manifest(film_base=_film_base_block())
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    assert loaded.film_base == manifest.film_base
    assert loaded.to_dict() == manifest.to_dict()
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_a_legacy_film_base_with_a_flat_field_profile_id_still_validates(tmp_path):
    """A base frame attached before protocol 22 was measured through a
    flat-field profile and recorded `flat_field_profile_id`. Nothing writes
    it now, but such a roll must still load and validate."""
    legacy = {
        **_film_base_block(),
        "flat_field_profile_id": "a1b2c3d4-0000-4000-8000-000000000001",
    }
    write_roll_manifest(tmp_path, _manifest(film_base=legacy))

    loaded = load_roll_manifest(tmp_path)

    assert loaded.film_base == legacy
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_roll_manifest_without_film_base_loads_and_validates(tmp_path):
    """Optional: a roll predating the feature (or with nothing attached
    yet) has none; run/stitch refuse it with FILM_BASE_REQUIRED (§3.2
    rule 4)."""
    write_roll_manifest(tmp_path, _manifest())
    loaded = load_roll_manifest(tmp_path)

    assert loaded.film_base is None
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_film_base_locked_round_trips(tmp_path):
    manifest = _manifest(film_base=_film_base_block(locked_at="2026-09-06T19:00:00Z"))
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    assert loaded.film_base["locked_at"] == "2026-09-06T19:00:00Z"
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_schema_rejects_a_frame_record_missing_scale():
    manifest = _manifest(negatives=[_completed_negative()])
    data = manifest.to_dict()
    del data["negatives"][0]["frames"][0]["scale"]

    with pytest.raises(AssertionError):
        assert_matches_roll_manifest_schema(data, load_roll_manifest_schema())


def test_rectification_round_trips(tmp_path):
    """The per-negative rig-tilt rectification block survives the library
    round trip and matches the schema."""
    rectification = {
        "l": [3.1e-07, -3.8e-07],
        "centre": [3032.0, 2020.0],
        "frame_size": [4040, 6064],
        "rms_before_px": 1.41,
        "rms_after_px": 0.83,
        "relative_improvement": 0.41,
        "pair_count": 3,
    }
    manifest = _manifest(negatives=[_completed_negative(rectification=rectification)])
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)
    assert loaded.negatives[0].rectification == rectification
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_rectification_is_null_when_the_fit_was_rejected(tmp_path):
    """A fit-rejected negative omits the block entirely — absent, not a
    stub object, the same convention normalization follows."""
    manifest = _manifest(negatives=[_completed_negative()])
    write_roll_manifest(tmp_path, manifest)

    for negative in load_roll_manifest(tmp_path).negatives:
        assert negative.rectification is None


def test_schema_rejects_a_rectification_block_missing_fields():
    rectification = {
        "l": [3.1e-07, -3.8e-07],
        "centre": [3032.0, 2020.0],
        "frame_size": [4040, 6064],
        "rms_before_px": 1.41,
        "rms_after_px": 0.83,
        "relative_improvement": 0.41,
        "pair_count": 3,
    }
    manifest = _manifest(negatives=[_completed_negative(rectification=rectification)])
    data = manifest.to_dict()
    del data["negatives"][0]["rectification"]["relative_improvement"]

    with pytest.raises(AssertionError):
        assert_matches_roll_manifest_schema(data, load_roll_manifest_schema())


def test_write_refreshes_updated_at(tmp_path):
    manifest = _manifest()
    before = manifest.updated_at
    write_roll_manifest(tmp_path, manifest)
    assert manifest.updated_at != before
    assert manifest.created_at == "2026-08-02T00:00:00Z"


def test_stamp_derived_state_refreshes_updated_at_and_sequence():
    manifest = _manifest(negatives=[_completed_negative(sequence=99)])
    before = manifest.updated_at

    stamp_derived_state(manifest)

    assert manifest.updated_at != before
    assert manifest.negatives[0].sequence == 1
    assert manifest.created_at == "2026-08-02T00:00:00Z"


def test_mutate_roll_manifest_applies_fn_and_returns_the_committed_roll(tmp_path):
    write_roll_manifest(tmp_path, _manifest(negatives=[_completed_negative()]))

    def rename(fresh):
        fresh.roll_name = "Renamed"
        return "result"

    manifest, result = mutate_roll_manifest(tmp_path, rename)

    assert result == "result"
    assert manifest.roll_name == "Renamed"
    assert manifest.negatives[0].sequence == 1
    assert load_roll_manifest(tmp_path).to_dict() == manifest.to_dict()


def test_mutate_roll_manifest_passes_roll_id_and_folder_through(tmp_path):
    write_roll_manifest(tmp_path, _manifest())
    moved = tmp_path.parent / (tmp_path.name + "-moved")
    tmp_path.rename(moved)

    manifest, _ = mutate_roll_manifest(
        moved,
        lambda fresh: setattr(fresh, "roll_name", "Moved"),
        roll_id=_ROLL_ID,
        folder=moved,
    )

    assert manifest.roll_name == "Moved"
    assert load_roll_manifest(moved).roll_name == "Moved"


def test_mutate_roll_manifest_rejects_an_output_escaping_the_folder(tmp_path):
    write_roll_manifest(tmp_path, _manifest())

    def escape(fresh):
        fresh.negatives[0].expected_output = "../escape.tif"

    with pytest.raises(BadManifestError):
        mutate_roll_manifest(tmp_path, escape)
    # Validated inside the transaction, so the escaping name never landed.
    assert load_roll_manifest(tmp_path).negatives[0].expected_output != "../escape.tif"


def test_mutate_roll_manifest_rejects_an_unregistered_folder(tmp_path):
    with pytest.raises(RollNotRegisteredError) as exc_info:
        mutate_roll_manifest(tmp_path, lambda fresh: None)
    assert exc_info.value.code == Code.ROLL_NOT_FOUND


def test_mutate_roll_manifest_propagates_fns_exception_without_saving(tmp_path):
    write_roll_manifest(tmp_path, _manifest())

    def fail(fresh):
        fresh.roll_name = "half-applied"
        raise BadManifestError("refused")

    with pytest.raises(BadManifestError, match="refused"):
        mutate_roll_manifest(tmp_path, fail)

    assert load_roll_manifest(tmp_path).roll_name == "Tri-X, Portland 1998"


def test_load_rejects_an_output_escaping_the_folder(tmp_path):
    manifest = _manifest(negatives=[_negative(expected_output="../escape.tif")])
    write_roll_manifest(tmp_path, manifest)
    with pytest.raises(BadManifestError):
        load_roll_manifest(tmp_path)


def test_load_rejects_an_unregistered_folder(tmp_path):
    with pytest.raises(RollNotRegisteredError) as exc_info:
        load_roll_manifest(tmp_path)
    assert exc_info.value.code == Code.ROLL_NOT_FOUND


# --- invariants ------------------------------------------------------------


def test_check_roll_invariants_ignores_changed_per_negative():
    """`shots_per_negative` is each batch's choice, never the roll's, so a
    run at a different grouping than every earlier run still passes."""
    check_roll_invariants(_manifest(), _invariants())


@pytest.mark.parametrize(
    "overrides",
    [
        {"processing_params": {"gamma": [1, 1]}},
        {"icc_profile_sha256": _OTHER_SHA},
        {"stitch_params": {"detector": "ORB"}},
    ],
)
def test_check_roll_invariants_rejects_a_changed_invariant(overrides):
    with pytest.raises(RollInvariantMismatchError):
        check_roll_invariants(_manifest(), _invariants(**overrides))


def test_check_roll_invariants_ignores_changed_input_folder():
    """Input folder, source list, order, and grouping are *expected* to
    differ between runs and are never compared. This is precisely what
    Phase 2's `check_roll_rerun_matches` refused."""
    manifest = _manifest()
    append_run(
        manifest,
        _run(
            run_id="run-2",
            input_folder="/somewhere/else/entirely",
            source_order=["_DSC9001.NEF"],
        ),
    )
    merge_sources(manifest, [_source("_DSC9001.NEF", "c" * 64)], "run-2")
    manifest.negatives.append(
        _negative(
            negative_id="run-2-negative-01",
            run_id="run-2",
            members=["_DSC9001.NEF"],
            expected_output="_DSC9001.tif",
        )
    )

    check_roll_invariants(manifest, _invariants())


def test_check_roll_invariants_seeds_on_an_unseeded_roll():
    """An empty roll has no `processing_params` or `stitch_params` yet, so
    the first run establishes them rather than being compared against
    `{}`."""
    empty = new_roll_manifest(roll_id=_ROLL_ID, roll_name="Fresh", film_kind="colour")

    check_roll_invariants(empty, _invariants())
    assert empty.processing_params == {}, "check must never mutate"


# --- runs and negative ids -------------------------------------------------


def test_append_run_preserves_earlier_negatives():
    manifest = _manifest()
    first = list(manifest.negatives)

    append_run(manifest, _run(run_id="run-2"))

    assert manifest.negatives == first
    assert [r.run_id for r in manifest.runs] == ["run-1", "run-2"]


def test_append_run_lengthens_a_colliding_short_id():
    """`run_id` is a UUID, so six hex characters can collide. Uniqueness is
    enforced, not assumed."""
    manifest = _manifest(runs=[], negatives=[])
    a = _run(run_id="abcdef01-2345-4678-9abc-def012345678")
    b = _run(run_id="abcdef01-9999-4678-9abc-def012345678")
    c = _run(run_id="abcdef01-2345-4111-9abc-def012345678")

    append_run(manifest, a)
    append_run(manifest, b)
    append_run(manifest, c)

    assert a.short_id == "abcdef"
    assert b.short_id == "abcdef01"
    # `c` collides at six *and* eight characters, so it lengthens twice.
    assert c.short_id == "abcdef01-2"
    assert len({r.short_id for r in manifest.runs}) == 3


def test_append_run_falls_back_to_the_whole_run_id():
    """Six, eight, and ten characters can all be taken. The fourth run whose
    id agrees that far gets the whole `run_id`."""
    manifest = _manifest(runs=[], negatives=[])
    ids = [f"abcdef01-2345-4678-9abc-def01234567{n}" for n in range(4)]
    runs = [_run(run_id=run_id) for run_id in ids]
    for run in runs:
        append_run(manifest, run)

    assert [r.short_id for r in runs] == [
        "abcdef",
        "abcdef01",
        "abcdef01-2",
        ids[3],
    ]
    assert len({r.short_id for r in manifest.runs}) == 4


def test_negative_ids_unique_across_two_runs():
    manifest = _manifest(runs=[], negatives=[])
    a = _run(run_id="abcdef01-2345-4678-9abc-def012345678")
    b = _run(run_id="abcdef01-9999-4678-9abc-def012345678")
    append_run(manifest, a)
    append_run(manifest, b)

    ids = [format_negative_id(a.short_id, i) for i in (1, 2)]
    ids += [format_negative_id(b.short_id, i) for i in (1, 2)]

    assert ids == [
        "abcdef-negative-01",
        "abcdef-negative-02",
        "abcdef01-negative-01",
        "abcdef01-negative-02",
    ]
    assert len(set(ids)) == 4


# --- sources -----------------------------------------------------------


def test_merge_sources_deduplicates_by_hash():
    """`sources` is keyed by `sha256`, so a file already present is never
    appended twice — not from a different folder, and not under a
    different name."""
    manifest = _manifest(sources=[], runs=[], negatives=[])
    merge_sources(manifest, [_source("a.NEF", _SHA)], "run-1")
    merge_sources(
        manifest,
        [
            SourceRecord(
                filename="renamed.NEF",
                absolute_path="/elsewhere/renamed.NEF",
                size=123,
                mtime=99.0,
                sha256=_SHA,
            ),
            _source("b.NEF", _OTHER_SHA),
        ],
        "run-2",
    )

    assert [s.sha256 for s in manifest.sources] == [_SHA, _OTHER_SHA]
    # The first contributor keeps the entry, name and run id included.
    assert manifest.sources[0].filename == "a.NEF"
    assert manifest.sources[0].run_id == "run-1"
    assert manifest.sources[1].run_id == "run-2"


# --- output naming -----------------------------------------------------


def test_allocate_output_name_suffixes_on_collision():
    manifest = _manifest(negatives=[_negative(expected_output="_DSC4638.tif")])

    name = allocate_output_name(manifest, "_DSC4638.NEF", "run-2-negative-01")

    assert name == "_DSC4638-2.tif"
    manifest.negatives.append(
        _negative(negative_id="run-2-negative-01", expected_output=name)
    )
    assert (
        allocate_output_name(manifest, "_DSC4638.NEF", "run-3-negative-01")
        == "_DSC4638-3.tif"
    )


def test_tethered_negatives_are_numbered_in_publish_order():
    """Every tethered negative's first frame ends `_01`, so the plain stem
    rule named them all `..._01.tif`. They are numbered through the roll."""
    manifest = _manifest(negatives=[])
    published: list[str] = []
    for index, stamp in enumerate(
        ["20260920-164837", "20260920-164919", "20260920-165001"], start=1
    ):
        negative_id = f"run-negative-{index:02d}"
        name = allocate_output_name(manifest, f"{stamp}_01.NEF", negative_id)
        published.append(name)
        manifest.negatives.append(
            _negative(negative_id=negative_id, expected_output=name)
        )

    assert published == [
        "20260920-164837_01.tif",
        "20260920-164919_02.tif",
        "20260920-165001_03.tif",
    ]
    # Asking again for an existing negative gives the same name.
    assert (
        allocate_output_name(manifest, "20260920-164919_01.NEF", "run-negative-02")
        == "20260920-164919_02.tif"
    )


def test_tethered_numbering_continues_after_older_same_numbered_names():
    """Rolls stitched before the numbering existed hold `..._01.tif` names;
    the next negative carries on from the highest number, not from 01."""
    manifest = _manifest(
        negatives=[
            _negative(
                negative_id="run-negative-01", expected_output="20260920-164837_01.tif"
            ),
            _negative(
                negative_id="run-negative-02", expected_output="20260920-164919_01.tif"
            ),
        ]
    )

    assert (
        allocate_output_name(manifest, "20260920-165001_01.NEF", "run-negative-03")
        == "20260920-165001_02.tif"
    )


def test_camera_named_sources_keep_the_plain_stem_rule():
    manifest = _manifest(negatives=[])

    assert allocate_output_name(manifest, "_DSC4638.NEF", "run-negative-01") == (
        "_DSC4638.tif"
    )


def test_allocate_output_name_is_stable_across_reordering():
    """Section 3.4: names are assigned once, at publish, and are never
    changed afterwards by reordering, renaming, or re-stitching. Asking again
    for the *same* `negative_id` gets the same answer, whatever order the
    records are in."""
    mine = _negative(negative_id="run-1-negative-01", expected_output="_DSC4638.tif")
    other = _negative(negative_id="run-2-negative-01", expected_output="_DSC4638-2.tif")
    manifest = _manifest(negatives=[mine, other])

    assert allocate_output_name(manifest, "_DSC4638.NEF", "run-1-negative-01") == (
        "_DSC4638.tif"
    )

    manifest.negatives = [other, mine]
    assert allocate_output_name(manifest, "_DSC4638.NEF", "run-1-negative-01") == (
        "_DSC4638.tif"
    )
    assert allocate_output_name(manifest, "_DSC4638.NEF", "run-2-negative-01") == (
        "_DSC4638-2.tif"
    )


def test_adopted_names_are_free_for_allocation():
    """The replacement rule: a name held by a negative the current group
    covers is adoptable, not claimed, so a fresh group can take it back."""
    covered = _negative(
        negative_id="run-1-negative-01",
        members=["_DSC4638.NEF"],
        expected_output="_DSC4638.tif",
    )
    neighbour = _negative(
        negative_id="run-1-negative-02",
        members=["_DSC4639.NEF"],
        expected_output="_DSC4639.tif",
    )
    manifest = _manifest(negatives=[covered, neighbour])

    assert (
        allocate_output_name(
            manifest, "_DSC4638.NEF", "run-2-negative-01", adoptable={"_DSC4638.tif"}
        )
        == "_DSC4638.tif"
    )
    # Without the adopt set, the name stays claimed as usual.
    assert allocate_output_name(manifest, "_DSC4638.NEF", "run-2-negative-01") == (
        "_DSC4638-2.tif"
    )


# --- the replacement rule: adopt, remove, free ---------------------------


def _roll_with(members_by_id: dict[str, list[str]]) -> RollManifest:
    return _manifest(
        negatives=[
            _negative(
                negative_id=nid,
                members=members,
                expected_output=f"{members[0].split('.')[0]}.tif",
                status="completed",
                sequence=i,
            )
            for i, (nid, members) in enumerate(members_by_id.items(), start=1)
        ]
    )


def test_covered_negatives_include_an_exact_member_match():
    manifest = _roll_with({"old-negative-01": ["a.NEF", "b.NEF"]})
    covered = [n for n in manifest.negatives if set(n.members) <= {"a.NEF", "b.NEF"}]
    assert [n.negative_id for n in covered] == ["old-negative-01"]


def test_covered_negatives_include_a_merging_regroup():
    """Two negatives merged into one: every member of each old negative is
    present in the new one, so both are covered."""
    manifest = _roll_with(
        {
            "old-negative-01": ["a.NEF", "b.NEF"],
            "old-negative-02": ["c.NEF"],
            "old-negative-03": ["z.NEF"],
        }
    )
    covered = [
        n for n in manifest.negatives if set(n.members) <= {"a.NEF", "b.NEF", "c.NEF"}
    ]
    assert [n.negative_id for n in covered] == [
        "old-negative-01",
        "old-negative-02",
    ]


def test_covered_negatives_ignore_a_splitting_regroup():
    """A regrouping that *splits* one negative covers only part of it, so
    nothing is covered and nothing is replaced; the new negatives get `-2`
    suffixes and coexist with the old."""
    manifest = _roll_with({"old-negative-01": ["a.NEF", "b.NEF", "c.NEF"]})
    covered = [n for n in manifest.negatives if set(n.members) <= {"a.NEF", "b.NEF"}]
    assert covered == []


def test_covered_negatives_do_not_require_completed():
    """The subset test does not require `completed`: a covered negative that
    never published (`pending`/`failed`, no file) is still adoptable."""
    manifest = _roll_with({"old-negative-01": ["a.NEF"]})
    manifest.negative("old-negative-01").status = "failed"
    manifest.negative("old-negative-01").output = None
    covered = [n for n in manifest.negatives if set(n.members) <= {"a.NEF"}]
    assert [n.negative_id for n in covered] == ["old-negative-01"]


# --- the flat-field profile is not a roll invariant -------------------------


def _flat_field_token(suffix: str) -> dict:
    return {
        "gain_map_sha256": "c" * 64 if suffix == "a" else "d" * 64,
        "params": {"gain_map_max_edge": 256},
    }


def test_check_roll_invariants_allows_a_different_flatfield_profile():
    """A roll does not lock to one profile with its first run: a later run
    is free to use a different profile, or none, without tripping the
    processing-params invariant. `flat_field`/`chromatic_aberration` are
    excluded from that comparison; everything else is still checked."""
    seeded = _manifest(
        processing_params={
            "gamma": [1.8, 16],
            "flat_field": _flat_field_token("a"),
        }
    )

    check_roll_invariants(
        seeded,
        _invariants(
            processing_params={
                "gamma": [1.8, 16],
                "flat_field": _flat_field_token("b"),
            }
        ),
    )
    check_roll_invariants(seeded, _invariants(processing_params={"gamma": [1.8, 16]}))
    check_roll_invariants(
        seeded,
        _invariants(
            processing_params={
                "gamma": [1.8, 16],
                "flat_field": _flat_field_token("a"),
            }
        ),
    )


def test_check_roll_invariants_still_rejects_other_processing_param_changes():
    """Excluding the flat-field profile from the comparison must not widen
    the hole any further: a change to an unrelated processing param is
    still refused."""
    seeded = _manifest(
        processing_params={
            "gamma": [1.8, 16],
            "flat_field": _flat_field_token("a"),
        }
    )

    with pytest.raises(RollInvariantMismatchError):
        check_roll_invariants(
            seeded,
            _invariants(
                processing_params={
                    "gamma": [2.2, 16],
                    "flat_field": _flat_field_token("a"),
                }
            ),
        )


# --- grid fields ---------------------------------------------------------


def test_grid_fields_round_trip_through_the_library(tmp_path):
    """The declared grid, the solved cell assignment, and both regularity
    measures survive a save/load cycle and validate against the schema."""
    manifest = _manifest(
        negatives=[
            _negative(
                status="completed",
                grid={"across": 5, "down": 2},
                grid_cells={"_DSC4638.NEF": [0, 0], "_DSC4639.NEF": [0, 1]},
                grid_pitch_ratio=0.94,
                grid_alignment_ratio=0.03,
            )
        ]
    )
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    negative = loaded.negatives[0]
    assert negative.grid == {"across": 5, "down": 2}
    assert negative.grid_cells == {"_DSC4638.NEF": [0, 0], "_DSC4639.NEF": [0, 1]}
    assert negative.grid_pitch_ratio == pytest.approx(0.94)
    assert negative.grid_alignment_ratio == pytest.approx(0.03)
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())


def test_pre_grid_negative_reads_back_with_null_grid_fields(tmp_path):
    """A negative written by a pre-grid build carries four nulls, and the
    schema still accepts it."""
    manifest = _manifest()
    write_roll_manifest(tmp_path, manifest)

    loaded = load_roll_manifest(tmp_path)

    negative = loaded.negatives[0]
    assert negative.grid is None
    assert negative.grid_cells is None
    assert negative.grid_pitch_ratio is None
    assert negative.grid_alignment_ratio is None
    assert_matches_roll_manifest_schema(loaded.to_dict(), load_roll_manifest_schema())
