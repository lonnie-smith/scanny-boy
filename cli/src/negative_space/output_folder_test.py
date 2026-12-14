import pytest

from negative_space.manifest import (
    BadManifestError,
    CuratedMetadata,
    GroupRecord,
    Manifest,
    ManifestMismatchError,
    OutputRecord,
    SourceRecord,
    write_manifest,
)
from negative_space.output_folder import (
    ROLL_RULES,
    OutputFolderError,
    apply_recovery_cleanup,
    list_non_dot_entries,
    plan_rerun,
    plan_rerun_preview,
    staging_dir_path,
    validate_not_same_as_input,
    validate_writable,
)
from negative_space.roll_manifest import RollInvariants, load_roll_manifest

# The roll tests below need a folder a genuine `stitch` produced (section 4);
# the stitch fixtures are the one place that machinery lives.
from negative_space.work_dir_support import (
    make_roll_dir,
    run_stitch_with_defaults,
)

GOOD_SHA = "a" * 64


def _curated() -> CuratedMetadata:
    return CuratedMetadata(
        exposure_time="1/30",
        f_number="8",
        iso=100,
        focal_length="55",
        lens_model="55mm f/2.8",
        orientation=1,
        camera_whitebalance=(1.691406, 1.0, 1.378906, 1.0),
    )


def _manifest(run_id: str = "run-1", **overrides) -> Manifest:
    defaults = {
        "negative_space_version": "0.1.0",
        "run_id": run_id,
        "status": "complete",
        "input_folder": "/input",
        "film_date": "2026-08-02",
        "shots_per_negative": 3,
        "processing_params": {"output_bps": 16},
        "icc_profile": {"name": "ProPhoto-v4.icc", "sha256": GOOD_SHA},
        "source_order": ["a.NEF", "b.NEF", "c.NEF"],
        "sources": [
            SourceRecord(n, f"/input/{n}", 100, 1.0, GOOD_SHA)
            for n in ["a.NEF", "b.NEF", "c.NEF"]
        ],
        "curated_metadata": _curated(),
        "groups": [
            GroupRecord(
                group_id="negative-01",
                members=["a.NEF", "b.NEF", "c.NEF"],
                expected_outputs=["a.tif", "b.tif", "c.tif"],
                status="completed",
                outputs=[
                    OutputRecord(name=f"{n}.tif", size=1, sha256=GOOD_SHA)
                    for n in ["a", "b", "c"]
                ],
            )
        ],
        "started_at": "2026-08-28T12:00:00+00:00",
        "finished_at": "2026-08-28T12:05:00+00:00",
    }
    defaults.update(overrides)
    return Manifest(**defaults)


# --- basic folder checks ----------------------------------------------------


def test_list_non_dot_entries_ignores_dot_files(tmp_path):
    (tmp_path / "a.tif").touch()
    (tmp_path / ".DS_Store").touch()
    (tmp_path / "._a.tif").touch()

    entries = {p.name for p in list_non_dot_entries(tmp_path)}
    assert entries == {"a.tif"}


def test_validate_not_same_as_input_rejects_identical_resolved_paths(tmp_path):
    with pytest.raises(OutputFolderError) as excinfo:
        validate_not_same_as_input(tmp_path, tmp_path)
    assert excinfo.value.code.value == "OUTPUT_SAME_AS_INPUT"


def test_validate_not_same_as_input_accepts_different_folders(tmp_path):
    other = tmp_path / "out"
    other.mkdir()
    validate_not_same_as_input(tmp_path, other)  # must not raise


def test_validate_writable_rejects_a_missing_directory(tmp_path):
    with pytest.raises(OutputFolderError) as excinfo:
        validate_writable(tmp_path / "does-not-exist")
    assert excinfo.value.code.value == "OUTPUT_NOT_WRITABLE"


# --- plan_rerun --------------------------------------------------------------


def test_plan_rerun_empty_folder_has_no_prior_manifest(tmp_path):
    plan = plan_rerun(tmp_path, _manifest())
    assert plan.existing_manifest is None
    assert plan.conflicting_outputs == []
    assert plan.stale_outputs == []
    assert plan.stale_staging_dirs == []


def test_plan_rerun_nonempty_folder_without_manifest_is_output_not_empty(tmp_path):
    (tmp_path / "some-other-file.tif").touch()

    with pytest.raises(OutputFolderError) as excinfo:
        plan_rerun(tmp_path, _manifest())
    assert excinfo.value.code.value == "OUTPUT_NOT_EMPTY"


def test_plan_rerun_accepts_a_folder_with_only_dot_files_alongside_outputs(tmp_path):
    existing = _manifest()
    write_manifest(tmp_path, existing)
    (tmp_path / "a.tif").touch()
    (tmp_path / "b.tif").touch()
    (tmp_path / "c.tif").touch()
    (tmp_path / ".DS_Store").touch()
    (tmp_path / "._a.tif").touch()
    (tmp_path / ".Spotlight-V100").mkdir()

    plan = plan_rerun(tmp_path, _manifest())  # candidate matches existing

    assert plan.existing_manifest is not None
    assert plan.conflicting_outputs == ["a.tif", "b.tif", "c.tif"]


def test_plan_rerun_rejects_unrelated_content_alongside_a_valid_manifest(tmp_path):
    write_manifest(tmp_path, _manifest())
    (tmp_path / "unrelated.jpg").touch()

    with pytest.raises(OutputFolderError) as excinfo:
        plan_rerun(tmp_path, _manifest())
    assert excinfo.value.code.value == "OUTPUT_NOT_EMPTY"


def test_plan_rerun_bad_manifest_propagates(tmp_path):
    (tmp_path / "negative-space-manifest.json").write_text("not json")
    (tmp_path / "a.tif").touch()

    with pytest.raises(BadManifestError):
        plan_rerun(tmp_path, _manifest())


def test_plan_rerun_mismatch_propagates(tmp_path):
    write_manifest(tmp_path, _manifest())

    different = _manifest(film_date="2026-09-01")
    with pytest.raises(ManifestMismatchError):
        plan_rerun(tmp_path, different)


def test_plan_rerun_reports_conflicts_for_completed_groups_whose_outputs_exist(
    tmp_path,
):
    existing = _manifest()
    write_manifest(tmp_path, existing)
    (tmp_path / "a.tif").touch()
    (tmp_path / "b.tif").touch()
    (tmp_path / "c.tif").touch()

    plan = plan_rerun(tmp_path, _manifest())

    assert sorted(plan.conflicting_outputs) == ["a.tif", "b.tif", "c.tif"]
    assert plan.stale_outputs == []


def test_plan_rerun_treats_non_completed_groups_outputs_as_stale_not_conflicting(
    tmp_path,
):
    existing = _manifest(
        groups=[
            GroupRecord(
                group_id="negative-01",
                members=["a.NEF", "b.NEF", "c.NEF"],
                expected_outputs=["a.tif", "b.tif", "c.tif"],
                status="pending",
            )
        ]
    )
    write_manifest(tmp_path, existing)
    (tmp_path / "a.tif").touch()  # a stray leftover from an interrupted run
    staging = staging_dir_path(tmp_path, existing.run_id, "negative-01")
    staging.mkdir()

    plan = plan_rerun(tmp_path, _manifest())

    assert plan.conflicting_outputs == []
    assert plan.stale_outputs == ["a.tif"]
    assert plan.stale_staging_dirs == [staging]


# --- rolls (additive semantics) ---------------------------------------------


def _candidate_from(manifest) -> RollInvariants:
    """The invariants of a rerun with the same parameters the roll already
    established, read back from the roll itself rather than restated."""
    return RollInvariants(
        processing_params=manifest.processing_params,
        icc_profile_sha256=manifest.icc_profile.get("sha256", ""),
        published_icc_profile_sha256=manifest.published_icc_profile.get("sha256", ""),
        stitch_params=manifest.stitch_params,
    )


def test_roll_folder_with_prior_outputs_is_valid(work_dir, tmp_path):
    """A nonempty roll folder holding published outputs from
    earlier runs is normal, not `OUTPUT_NOT_EMPTY`, and under `ROLL_RULES`
    those outputs are neither conflicts nor stale. The roll is built by a
    genuine `stitch` through the real writer — a hand-authored
    manifest proves nothing about what the folder really holds. The dot-dir
    skip covers `.work`, which `run --roll` will use for scratch."""
    out_dir = make_roll_dir(tmp_path)
    run_stitch_with_defaults(work_dir, out_dir)

    manifest = load_roll_manifest(out_dir)
    [negative] = manifest.negatives
    assert negative.status == "completed"
    published = out_dir / negative.expected_output
    assert published.exists()

    # The scratch and metadata dot-directories a run may leave behind.
    (out_dir / ".work").mkdir()
    (out_dir / ".work" / "scratch").write_text("scratch")
    (out_dir / ".DS_Store").write_bytes(b"")

    plan = plan_rerun(out_dir, _candidate_from(manifest), rules=ROLL_RULES)

    assert plan.conflicting_outputs == []
    assert plan.stale_outputs == []
    assert plan.stale_staging_dirs == []
    assert plan.existing_manifest is not None
    assert [n.negative_id for n in plan.existing_manifest.negatives] == [
        negative.negative_id
    ]


def test_roll_staging_dirs_of_every_run_are_known_and_stale(work_dir, tmp_path):
    """Under `ROLL_RULES` a staging directory left by *any* run the roll
    records is known content and is reported stale (cleaned), not refused.
    A stitch killed between its publish transaction and removing its staging
    directory leaves one, and further runs are appended before the next
    plan. Planning is safe against a live stitch only because the caller
    holds the roll or publish lock."""
    out_dir = make_roll_dir(tmp_path)
    run_stitch_with_defaults(work_dir, out_dir, run_id="first0")
    run_stitch_with_defaults(work_dir, out_dir, run_id="second")
    manifest = load_roll_manifest(out_dir)
    assert [r.run_id for r in manifest.runs] == ["first0", "second"]
    [negative] = manifest.negatives
    assert negative.status == "completed"

    # The first run's negative is completed, yet its leftover staging
    # directory is still stale; so is the last run's.
    first = staging_dir_path(out_dir, "first0", negative.negative_id)
    last = staging_dir_path(out_dir, "second", "negative-x")
    for staging in (first, last):
        staging.mkdir()
        (staging / "partial.tif").write_bytes(b"partial")

    plan = plan_rerun(out_dir, _candidate_from(manifest), rules=ROLL_RULES)

    assert sorted(plan.stale_staging_dirs) == sorted([first, last])
    assert plan.stale_outputs == []
    assert plan.conflicting_outputs == []

    apply_recovery_cleanup(out_dir, plan)

    assert not first.exists() and not last.exists()
    assert (out_dir / negative.expected_output).exists()


def test_roll_staging_dir_of_an_unknown_run_is_still_unrelated_content(
    work_dir, tmp_path
):
    out_dir = make_roll_dir(tmp_path)
    run_stitch_with_defaults(work_dir, out_dir, run_id="first0")
    manifest = load_roll_manifest(out_dir)
    staging_dir_path(out_dir, "stranger", "negative-x").mkdir()

    with pytest.raises(OutputFolderError) as excinfo:
        plan_rerun(out_dir, _candidate_from(manifest), rules=ROLL_RULES)
    assert excinfo.value.code.value == "OUTPUT_NOT_EMPTY"


def test_prepare_rules_still_know_only_the_current_runs_staging_dirs(tmp_path):
    existing = _manifest(run_id="run-1")
    write_manifest(tmp_path, existing)
    staging_dir_path(tmp_path, "run-0", "negative-01").mkdir()

    with pytest.raises(OutputFolderError) as excinfo:
        plan_rerun(tmp_path, _manifest(run_id="run-1"))
    assert excinfo.value.code.value == "OUTPUT_NOT_EMPTY"


# --- plan_rerun_preview (probe --out, before a film date is known) --------


def _known_fields(manifest: Manifest) -> dict:
    return {
        "source_order": manifest.source_order,
        "source_hashes": {s.filename: s.sha256 for s in manifest.sources},
        "shots_per_negative": manifest.shots_per_negative,
        "groups": [(g.group_id, g.members) for g in manifest.groups],
        "icc_sha256": manifest.icc_profile.get("sha256"),
    }


def test_plan_rerun_preview_empty_folder_has_no_prior_manifest(tmp_path):
    plan = plan_rerun_preview(tmp_path, **_known_fields(_manifest()))
    assert plan.existing_manifest is None
    assert plan.conflicting_outputs == []


def test_plan_rerun_preview_nonempty_folder_without_manifest_is_output_not_empty(
    tmp_path,
):
    (tmp_path / "some-other-file.tif").touch()

    with pytest.raises(OutputFolderError) as excinfo:
        plan_rerun_preview(tmp_path, **_known_fields(_manifest()))
    assert excinfo.value.code.value == "OUTPUT_NOT_EMPTY"


def test_plan_rerun_preview_reports_conflicts_for_completed_groups_whose_outputs_exist(
    tmp_path,
):
    existing = _manifest()
    write_manifest(tmp_path, existing)
    (tmp_path / "a.tif").touch()
    (tmp_path / "b.tif").touch()
    (tmp_path / "c.tif").touch()

    plan = plan_rerun_preview(tmp_path, **_known_fields(_manifest()))

    assert sorted(plan.conflicting_outputs) == ["a.tif", "b.tif", "c.tif"]


def test_plan_rerun_preview_mismatch_on_source_order_propagates(tmp_path):
    write_manifest(tmp_path, _manifest())

    different = _manifest(source_order=["a.NEF", "b.NEF"])
    with pytest.raises(ManifestMismatchError):
        plan_rerun_preview(tmp_path, **_known_fields(different))


def test_plan_rerun_preview_accepts_a_different_film_date(tmp_path):
    """The reason this function exists separately from `plan_rerun`: at
    probe time the film date is not known yet (the preview runs
    before `convert`), so a difference there must not be treated as a
    mismatch — only `convert`'s full `plan_rerun` call does that, once the
    film date is entered."""
    write_manifest(tmp_path, _manifest(film_date="2026-08-02"))
    (tmp_path / "a.tif").touch()

    different_date = _manifest(film_date="2026-09-01")
    plan = plan_rerun_preview(
        tmp_path, **_known_fields(different_date)
    )  # must not raise

    assert plan.conflicting_outputs == ["a.tif"]
    with pytest.raises(ManifestMismatchError):
        plan_rerun(tmp_path, different_date)


def test_apply_recovery_cleanup_deletes_stale_outputs_and_staging_dirs(tmp_path):
    existing = _manifest(
        groups=[
            GroupRecord(
                group_id="negative-01",
                members=["a.NEF", "b.NEF", "c.NEF"],
                expected_outputs=["a.tif", "b.tif", "c.tif"],
                status="pending",
            )
        ]
    )
    write_manifest(tmp_path, existing)
    (tmp_path / "a.tif").touch()
    staging = staging_dir_path(tmp_path, existing.run_id, "negative-01")
    staging.mkdir()
    (staging / "leftover.tif").touch()

    plan = plan_rerun(tmp_path, _manifest())
    apply_recovery_cleanup(tmp_path, plan)

    assert not (tmp_path / "a.tif").exists()
    assert not staging.exists()
