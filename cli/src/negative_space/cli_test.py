import dataclasses
import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from negative_space import concurrency, flatfield
from negative_space.cli import MAX_SELECTION_FILES, build_parser, main
from negative_space.deband_support import make_banded_roll
from negative_space.events import PROTOCOL_VERSION
from negative_space.fake_nef_support import write_fake_nef
from negative_space.library import repo
from negative_space.manifest import load_manifest
from negative_space.output_folder import STAGING_SUFFIX
from negative_space.pipeline import ConvertOutcome
from negative_space.roll_folder import create_roll
from negative_space.roll_manifest import load_roll_manifest, write_roll_manifest
from negative_space.roll_manifest_schema_test_support import (
    assert_matches_roll_manifest_schema,
    load_roll_manifest_schema,
)
from negative_space.sample_nef_support import (
    FIXTURES_DIR,
    REAL_SAMPLE_FILES,
    requires_real_samples,
    stage_samples,
)
from negative_space.schema_test_support import assert_matches_schema, load_schema
from negative_space.work_dir_support import (
    make_roll_dir,
    make_work_dir,
    run_stitch_with_defaults,
)

SCHEMA = load_schema()


def _tone_params(snap_gamma: float = 0.2, **overrides: float):
    from negative_space import tone

    params = {
        key: dataclasses.asdict(tone.NEUTRAL)[key] for key in tone.TONE_PARAM_KEYS
    }
    params["snap_gamma"] = snap_gamma
    params.update(overrides)
    return params


def _reset_tone_params():
    from negative_space import tone

    return {key: None for key in tone.TONE_PARAM_KEYS}


def _stdout_events(capsys: pytest.CaptureFixture[str]) -> list[dict]:
    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    for event in events:
        assert_matches_schema(event, SCHEMA)
    return events, captured.err


def test_main_with_no_arguments_returns_status_2():
    assert main([]) == 2


def test_version_prints_one_plain_text_line_and_exits_0(capsys):
    """`--version` is a diagnostic outside the event stream (CONTRACT.md);
    the packaged checks use it as their smoke test."""
    import importlib.metadata

    assert main(["--version"]) == 0
    captured = capsys.readouterr()
    version = importlib.metadata.version("negative-space")
    assert captured.out == f"negative-space {version}\n"
    assert captured.err == ""


def test_probe_with_input_alone_is_accepted(capsys, tmp_path):
    write_fake_nef(tmp_path / "a.NEF", date_time_original="2026:08:02 12:00:00")
    write_fake_nef(tmp_path / "b.NEF", date_time_original="2026:08:02 12:00:05")

    status = main(["probe", "--input", str(tmp_path)])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "probe_result", "finished"]
    assert events[0]["command"] == "probe"
    assert events[1]["catalogue"] == ["a.NEF", "b.NEF"]
    assert events[1]["groups"] == []
    assert err == ""


def test_probe_with_input_alone_warns_and_falls_back_on_missing_timestamp(
    capsys, tmp_path
):
    write_fake_nef(tmp_path / "DSC_2.NEF", date_time_original="2026:08:02 12:00:00")
    write_fake_nef(tmp_path / "DSC_10.NEF", date_time_original=None)

    status = main(["probe", "--input", str(tmp_path)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "warning",
        "probe_result",
        "finished",
    ]
    assert events[1]["code"] == "FILENAME_SORT_USED"
    assert events[2]["catalogue"] == ["DSC_2.NEF", "DSC_10.NEF"]
    assert events[2]["warnings"] == ["FILENAME_SORT_USED"]


def test_probe_with_empty_input_folder_is_no_files(capsys, tmp_path):
    status = main(["probe", "--input", str(tmp_path)])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "NO_FILES"
    assert events[2]["status"] == "failed"
    assert events[2]["exit_status"] == 1


@requires_real_samples
def test_probe_with_files_real_samples_emits_groups(capsys, tmp_path):
    # Staged: the shared fixtures directory also holds the gate-B stitching
    # scans and later sessions, which would make this six-file selection
    # non-contiguous in its catalogue.
    input_dir = stage_samples(tmp_path, list(REAL_SAMPLE_FILES))
    status = main(
        [
            "probe",
            "--input",
            str(input_dir),
            "--files",
            *REAL_SAMPLE_FILES,
            "--per-negative",
            "3",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "probe_result", "finished"]
    assert events[1]["groups"] == [
        ["_DSC4638.NEF", "_DSC4639.NEF", "_DSC4640.NEF"],
        ["_DSC4644.NEF", "_DSC4645.NEF", "_DSC4646.NEF"],
    ]


@requires_real_samples
def test_probe_with_out_emits_disk_estimate_and_empty_conflicts(capsys, tmp_path):
    negative_1 = ["_DSC4638.NEF", "_DSC4639.NEF", "_DSC4640.NEF"]
    status = main(
        [
            "probe",
            "--input",
            str(FIXTURES_DIR),
            "--files",
            *negative_1,
            "--per-negative",
            "3",
            "--out",
            str(tmp_path),
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "probe_result", "finished"]
    result = events[1]
    assert result["output_conflicts"] == []
    assert isinstance(result["estimated_required_bytes"], int)
    assert result["estimated_required_bytes"] > 0
    assert isinstance(result["available_bytes"], int)
    assert result["available_bytes"] > 0


def test_probe_without_out_leaves_disk_fields_null(capsys, tmp_path):
    write_fake_nef(tmp_path / "a.NEF", date_time_original="2026:08:02 12:00:00")

    status = main(["probe", "--input", str(tmp_path)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    result = events[1]
    assert result["output_conflicts"] == []
    assert result["estimated_required_bytes"] is None
    assert result["available_bytes"] is None


@requires_real_samples
def test_probe_with_out_same_as_input_reports_structured_error(capsys):
    negative_1 = ["_DSC4638.NEF", "_DSC4639.NEF", "_DSC4640.NEF"]
    status = main(
        [
            "probe",
            "--input",
            str(FIXTURES_DIR),
            "--files",
            *negative_1,
            "--per-negative",
            "3",
            "--out",
            str(FIXTURES_DIR),
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "OUTPUT_SAME_AS_INPUT"


@requires_real_samples
def test_probe_with_files_non_contiguous_selection_reports_structured_error(capsys):
    files = [
        "_DSC4638.NEF",
        "_DSC4639.NEF",
        "_DSC4644.NEF",
        "_DSC4645.NEF",
        "_DSC4646.NEF",
    ]

    status = main(
        [
            "probe",
            "--input",
            str(FIXTURES_DIR),
            "--files",
            *files,
            "--per-negative",
            "3",
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "NON_CONTIGUOUS_SELECTION"


def test_prepare_without_files_is_rejected(capsys):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--out",
            "/tmp/out",
        ]
    )
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert events == []


def test_roll_init_creates_roll_and_emits_roll_created(capsys, tmp_path):
    status = main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_created", "finished"]
    assert events[0]["command"] == "roll init"
    assert events[1]["roll_name"] == "Roll A"
    assert events[1]["path"] == str(tmp_path / "Roll-A")
    manifest = load_roll_manifest(tmp_path / "Roll-A")
    assert manifest.film == {"kind": "colour"}
    assert err == ""


def test_roll_init_without_film_kind(capsys, tmp_path):
    status = main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_created", "finished"]
    manifest = load_roll_manifest(tmp_path / "Roll-A")
    assert manifest.film is None
    assert err == ""


def test_roll_init_per_negative_is_no_longer_a_flag(capsys, tmp_path):
    status = main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--per-negative",
            "3",
            "--film-kind",
            "colour",
        ]
    )

    # A grouping is each batch's choice, not the roll's — the flag is gone.
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert events == []


def test_roll_init_collision_reports_roll_exists(capsys, tmp_path):
    (tmp_path / "roll-a").mkdir()
    status = main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "roll-a",
            "--film-kind",
            "colour",
        ]
    )
    assert status == 0

    events, _err = _stdout_events(capsys)
    assert events[1]["event"] == "roll_created"
    assert events[1]["path"] == str(tmp_path / "roll-a-2")


def test_roll_list_emits_roll_list_with_every_roll(capsys, tmp_path):
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll B",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()

    status = main(["roll", "list", "--library", str(tmp_path)])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_list", "finished"]
    assert events[0]["command"] == "roll list"
    names = {r["roll_name"] for r in events[1]["rolls"]}
    assert names == {"Roll A", "Roll B"}
    assert all(r["status"] == "ok" for r in events[1]["rolls"])
    assert err == ""


def test_roll_list_carries_film_and_format(capsys, tmp_path):
    for name in ("Roll A", "Roll B"):
        main(
            [
                "roll",
                "init",
                "--library",
                str(tmp_path),
                "--name",
                name,
                "--film-kind",
                "colour",
            ]
        )
    roll_a = tmp_path / "Roll-A"
    assert main(["roll", "set-setup", "--roll", str(roll_a), "--format", "6x7"]) == 0
    main(
        [
            "metadata",
            "set",
            "--roll",
            str(roll_a),
            "--payload",
            json.dumps({"roll": {"film": "Kodak Portra 400"}}),
        ]
    )
    capsys.readouterr()

    assert main(["roll", "list", "--library", str(tmp_path)]) == 0

    events, _ = _stdout_events(capsys)
    schema = load_schema()
    for event in events:
        assert_matches_schema(event, schema)
    by_name = {r["roll_name"]: r for r in events[1]["rolls"]}
    assert by_name["Roll A"]["film"] == "Kodak Portra 400"
    assert by_name["Roll A"]["format"] == "6x7"
    assert by_name["Roll B"]["film"] is None
    assert by_name["Roll B"]["format"] is None


def test_roll_list_on_empty_library_reports_no_rolls(capsys, tmp_path):
    status = main(["roll", "list", "--library", str(tmp_path)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert events[1]["rolls"] == []


def test_roll_info_emits_the_manifest(capsys, tmp_path):
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(tmp_path / "Roll-A")])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_info", "finished"]
    assert events[0]["command"] == "roll info"
    assert events[1]["manifest"]["roll_name"] == "Roll A"
    assert err == ""


def test_roll_info_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(["roll", "info", "--roll", str(tmp_path / "nope")])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_NOT_FOUND"


def _set_db_revision(revision: str) -> None:
    import sqlite3

    from negative_space.library.db import library_db_path

    with sqlite3.connect(library_db_path()) as connection:
        connection.execute("UPDATE alembic_version SET version_num = ?", (revision,))


def test_roll_info_on_a_newer_database_reports_library_db_unsupported(capsys, tmp_path):
    """A database migrated by a newer helper must surface as an ordinary
    `error` event, not a stream that stops after `started` — the app's
    "produced no result" hid an Alembic `ResolutionError`."""
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()
    _set_db_revision("9999")

    status = main(["roll", "info", "--roll", str(tmp_path / "Roll-A")])

    assert status == 1
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "LIBRARY_DB_UNSUPPORTED"
    assert "9999" in events[1]["message"]
    assert err == ""


def test_an_internal_crash_reaches_the_stream_as_an_error_event(
    capsys, tmp_path, monkeypatch
):
    """Whatever escapes a command must still produce a decodable failure:
    `INTERNAL_ERROR` plus the exception, rather than a bare `started`."""
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()

    def _raise(make_roll_dir):
        raise RuntimeError("boom")

    monkeypatch.setattr("negative_space.roll_manifest.load_roll_manifest", _raise)

    status = main(["roll", "info", "--roll", str(tmp_path / "Roll-A")])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "INTERNAL_ERROR"
    assert "RuntimeError" in events[1]["message"]
    assert "boom" in events[1]["message"]


def test_roll_rename_moves_the_folder_and_updates_the_name(capsys, tmp_path):
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()

    status = main(
        ["roll", "rename", "--roll", str(tmp_path / "Roll-A"), "--name", "Roll B"]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_renamed", "finished"]
    assert events[0]["command"] == "roll rename"
    assert events[1]["roll_name"] == "Roll B"
    assert events[1]["path"] == str(tmp_path / "Roll-B")
    assert not (tmp_path / "Roll-A").exists()
    assert (tmp_path / "Roll-B").exists()
    assert err == ""


def test_roll_rename_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(
        ["roll", "rename", "--roll", str(tmp_path / "nope"), "--name", "New Name"]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_NOT_FOUND"


# --- roll set-base-frame -----------


def _base_measurement(
    density: tuple[float, float, float] = (-0.42, -0.12, -0.99),
) -> "object":
    from negative_space import film_base

    population = film_base.Population(
        density=density, luma=-0.25, area_fraction=0.44, cells=34100, spread=0.012
    )
    return film_base.BaseMeasurement(
        density=density,
        chosen_index=0,
        populations=(population,),
        clipped_fractions=(0.0, 0.0, 0.0),
        grid_cells=786432,
    )


def _init_roll(capsys, tmp_path, name: str = "Roll A") -> Path:
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            name,
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()
    return tmp_path / name.replace(" ", "-")


def _set_base_frame(capsys, roll_dir: Path, frame: Path, *extra: str) -> int:
    return main(
        [
            "roll",
            "set-base-frame",
            "--roll",
            str(roll_dir),
            "--frame",
            str(frame),
            *extra,
        ]
    )


def test_roll_set_base_frame_attaches_on_an_absent_roll(capsys, tmp_path, monkeypatch):
    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )

    status = _set_base_frame(capsys, roll_dir, frame)

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "base_frame_set",
        "finished",
    ]
    assert events[0]["command"] == "roll set-base-frame"
    assert events[1]["source_name"] == "_DSC5012.NEF"
    assert events[1]["density"] == [-0.42, -0.12, -0.99]
    assert events[1]["area_fraction"] == 0.44
    assert events[1]["population_count"] == 1
    assert events[1]["locked"] is False
    assert err == ""

    manifest = load_roll_manifest(roll_dir)
    block = manifest.film_base
    assert block is not None
    assert block["density"] == [-0.42, -0.12, -0.99]
    assert block["locked_at"] is None
    assert block["source_name"] == "_DSC5012.NEF"
    assert block["source_sha256"] == "f" * 64 or len(block["source_sha256"]) == 64
    assert block["chosen_index"] == 0
    assert block["populations"][0]["area_fraction"] == 0.44
    assert block["grid_cells"] == 786432
    assert block["measure_version"] == 1
    # What the writer really produces must match the published schema; the
    # hand-built fixtures elsewhere cannot catch the two drifting apart.
    assert_matches_roll_manifest_schema(manifest.to_dict(), load_roll_manifest_schema())


def test_roll_set_base_frame_measures_inside_a_region(capsys, tmp_path, monkeypatch):
    from negative_space import film_base

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    seen = []

    def load(_frame, _gain, region=None):
        seen.append(region)
        return _base_measurement()

    monkeypatch.setattr("negative_space.film_base.load", load)

    assert _set_base_frame(capsys, roll_dir, frame, "--region", "0.1,0,0.6,0.25") == 0
    assert seen == [film_base.Region(0.1, 0.0, 0.6, 0.25)]
    manifest = load_roll_manifest(roll_dir)
    assert manifest.film_base["region"] == [0.1, 0.0, 0.6, 0.25]
    assert_matches_roll_manifest_schema(manifest.to_dict(), load_roll_manifest_schema())

    # Without --region the whole frame is measured, recorded as null.
    capsys.readouterr()
    assert _set_base_frame(capsys, roll_dir, frame) == 0
    assert seen[-1] is None
    assert load_roll_manifest(roll_dir).film_base["region"] is None


def test_roll_set_base_frame_rejects_a_malformed_region(capsys, tmp_path):
    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    assert _set_base_frame(capsys, roll_dir, frame, "--region", "0.6,0,0.1,1") == 2
    assert load_roll_manifest(roll_dir).film_base is None


def test_roll_set_base_frame_replaces_on_an_attached_roll(
    capsys, tmp_path, monkeypatch
):
    roll_dir = _init_roll(capsys, tmp_path)
    first = write_fake_nef(tmp_path / "_DSC5012.NEF")
    second = write_fake_nef(tmp_path / "_DSC5013.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )

    assert _set_base_frame(capsys, roll_dir, first) == 0
    capsys.readouterr()
    assert _set_base_frame(capsys, roll_dir, second) == 0

    manifest = load_roll_manifest(roll_dir)
    assert manifest.film_base["source_name"] == "_DSC5013.NEF"
    assert manifest.film_base["locked_at"] is None


def test_roll_set_base_frame_refuses_a_locked_roll(capsys, tmp_path, monkeypatch):
    from negative_space.roll_manifest import write_roll_manifest as write_manifest

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )
    assert _set_base_frame(capsys, roll_dir, frame) == 0
    capsys.readouterr()

    manifest = load_roll_manifest(roll_dir)
    manifest.film_base["locked_at"] = "2026-09-06T19:00:00Z"
    write_manifest(roll_dir, manifest)
    capsys.readouterr()

    status = _set_base_frame(capsys, roll_dir, frame)

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "FILM_BASE_LOCKED"
    assert "2026-09-06" in events[1]["message"]
    # The block is unchanged.
    assert load_roll_manifest(roll_dir).film_base["source_name"] == "_DSC5012.NEF"
    assert load_roll_manifest(roll_dir).film_base["locked_at"] == "2026-09-06T19:00:00Z"


def test_roll_set_base_frame_keeps_a_change_committed_during_the_measurement(
    capsys, tmp_path, monkeypatch
):
    from negative_space.roll_folder import set_setup

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")

    def measure_while_another_writer_commits(_frame, _gain, region=None):
        set_setup(roll_dir, format="6x7")
        return _base_measurement()

    monkeypatch.setattr(
        "negative_space.film_base.load", measure_while_another_writer_commits
    )

    assert _set_base_frame(capsys, roll_dir, frame) == 0

    manifest = load_roll_manifest(roll_dir)
    assert manifest.film_base["source_name"] == "_DSC5012.NEF"
    assert manifest.setup["format"] == "6x7"


def test_roll_set_base_frame_refuses_a_lock_that_appears_after_the_early_check(
    capsys, tmp_path, monkeypatch
):
    from negative_space.roll_manifest import mutate_roll_manifest

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )
    assert _set_base_frame(capsys, roll_dir, frame) == 0
    capsys.readouterr()

    def measure_while_a_publish_locks_the_base(_frame, _gain, region=None):
        def lock(fresh):
            fresh.film_base["locked_at"] = "2026-09-06T19:00:00Z"

        mutate_roll_manifest(roll_dir, lock)
        return _base_measurement(density=(-0.1, -0.2, -0.3))

    monkeypatch.setattr(
        "negative_space.film_base.load", measure_while_a_publish_locks_the_base
    )

    status = _set_base_frame(
        capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5013.NEF")
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "FILM_BASE_LOCKED"
    block = load_roll_manifest(roll_dir).film_base
    assert block["source_name"] == "_DSC5012.NEF"
    assert block["density"] == [-0.42, -0.12, -0.99]
    assert block["locked_at"] == "2026-09-06T19:00:00Z"


# --- roll set-flatfield-reference -----------


def _set_flatfield_reference(capsys, roll_dir: Path, frame: Path) -> int:
    return main(
        [
            "roll",
            "set-flatfield-reference",
            "--roll",
            str(roll_dir),
            "--frame",
            str(frame),
        ]
    )


def _patch_flatfield_build(monkeypatch, tmp_path, *, during_build=None):
    """Replace the gain-map build, so the command runs without decoding a
    RAW. The tiny map is really saved, under the per-test library folder
    (`flatfield_root` follows `NEGATIVE_SPACE_LIBRARY_DB`). `during_build` runs
    while the reference is being built — the window in which another writer
    can commit."""

    def build(_reference, *, chromatic_aberration=None):
        if during_build is not None:
            during_build()
        return np.ones((4, 4, 3), dtype=np.float32), 4000, 3000

    monkeypatch.setattr("negative_space.flatfield.build_gain_map", build)


def _roll_gain_maps() -> set[Path]:
    from negative_space import flatfield

    return set((flatfield.flatfield_root() / "rolls").glob("*.npz"))


def test_roll_set_flatfield_reference_keeps_a_change_committed_during_the_build(
    capsys, tmp_path, monkeypatch
):
    from negative_space.roll_folder import set_setup

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5001.NEF")
    _patch_flatfield_build(
        monkeypatch, tmp_path, during_build=lambda: set_setup(roll_dir, format="6x7")
    )

    assert _set_flatfield_reference(capsys, roll_dir, frame) == 0

    manifest = load_roll_manifest(roll_dir)
    assert manifest.flat_field["source_name"] == "_DSC5001.NEF"
    assert manifest.setup["format"] == "6x7"


def test_roll_set_flatfield_reference_refuses_a_lock_that_appears_mid_build(
    capsys, tmp_path, monkeypatch
):
    from negative_space.roll_manifest import mutate_roll_manifest

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5001.NEF")
    _patch_flatfield_build(monkeypatch, tmp_path)
    assert _set_flatfield_reference(capsys, roll_dir, frame) == 0
    capsys.readouterr()

    def lock():
        def set_lock(fresh):
            fresh.flat_field["locked_at"] = "2026-09-06T19:00:00Z"

        mutate_roll_manifest(roll_dir, set_lock)

    _patch_flatfield_build(monkeypatch, tmp_path, during_build=lock)

    status = _set_flatfield_reference(
        capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5002.NEF")
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "FLATFIELD_REFERENCE_LOCKED"
    block = load_roll_manifest(roll_dir).flat_field
    assert block["source_name"] == "_DSC5001.NEF"
    assert block["locked_at"] == "2026-09-06T19:00:00Z"
    # The locked block's gain map is exactly what it recorded (the refused
    # build never wrote over it), and the refused map left no file behind.
    flatfield.load_gain_map_from_block(block)
    assert _roll_gain_maps() == {Path(block["gain_map_path"])}


def test_roll_set_flatfield_reference_replaces_an_unlocked_gain_map(
    capsys, tmp_path, monkeypatch
):
    roll_dir = _init_roll(capsys, tmp_path)
    _patch_flatfield_build(monkeypatch, tmp_path)
    assert (
        _set_flatfield_reference(
            capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5001.NEF")
        )
        == 0
    )
    first = load_roll_manifest(roll_dir).flat_field

    assert (
        _set_flatfield_reference(
            capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5002.NEF")
        )
        == 0
    )

    second = load_roll_manifest(roll_dir).flat_field
    assert second["source_name"] == "_DSC5002.NEF"
    assert second["gain_map_path"] != first["gain_map_path"]
    flatfield.load_gain_map_from_block(second)
    # The replaced map is removed once the new block has committed.
    assert _roll_gain_maps() == {Path(second["gain_map_path"])}


def test_roll_set_flatfield_reference_refuses_a_busy_roll(
    capsys, tmp_path, monkeypatch
):
    from negative_space.roll_lock import exclusive_roll_lock

    roll_dir = _init_roll(capsys, tmp_path)
    _patch_flatfield_build(monkeypatch, tmp_path)
    assert (
        _set_flatfield_reference(
            capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5001.NEF")
        )
        == 0
    )
    before = load_roll_manifest(roll_dir).flat_field
    capsys.readouterr()

    with exclusive_roll_lock(roll_dir):
        status = _set_flatfield_reference(
            capsys, roll_dir, write_fake_nef(tmp_path / "_DSC5002.NEF")
        )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "ROLL_BUSY"
    assert load_roll_manifest(roll_dir).flat_field == before
    assert _roll_gain_maps() == {Path(before["gain_map_path"])}


def test_roll_set_base_frame_gate_failure_changes_nothing_on_disk(
    capsys, tmp_path, monkeypatch
):
    from negative_space import film_base
    from negative_space.events import Code

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )

    def _too_small(_measurement):
        raise film_base.FilmBaseError(
            Code.FILM_BASE_TOO_SMALL,
            "the largest flat rebate region covers only 9% of the base frame",
        )

    monkeypatch.setattr("negative_space.film_base.gate", _too_small)

    status = _set_base_frame(capsys, roll_dir, frame)

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "FILM_BASE_TOO_SMALL"
    assert load_roll_manifest(roll_dir).film_base is None


def test_roll_set_base_frame_refuses_a_version_7_roll(capsys, tmp_path, monkeypatch):
    """§9: a roll stitched before film-base anchoring cannot be given one.
    The library database does not persist `manifest_format_version` — every
    roll it can produce reads back at the current version — so the v7
    manifest is staged in memory ahead of the load."""
    roll_dir = _init_roll(capsys, tmp_path)
    v7_manifest = load_roll_manifest(roll_dir)
    v7_manifest.manifest_format_version = 7
    monkeypatch.setattr(
        "negative_space.roll_manifest.load_roll_manifest", lambda _dir: v7_manifest
    )
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")

    status = _set_base_frame(capsys, roll_dir, frame)

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_PREDATES_FILM_BASE"
    assert load_roll_manifest(roll_dir).film_base is None


def test_roll_set_base_frame_warns_on_camera_conflict(capsys, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from negative_space.roll_manifest import CameraColor
    from negative_space.roll_manifest import write_roll_manifest as write_manifest

    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )
    monkeypatch.setattr(
        "negative_space.metadata.read_source_settings",
        lambda _frame: SimpleNamespace(
            make="NIKON CORPORATION",
            model="NIKON Z f",
            exposure_time=None,
            f_number=None,
            iso=None,
        ),
    )
    manifest = load_roll_manifest(roll_dir)
    manifest.camera_color = CameraColor(
        rgb_xyz_matrix=((0.7, 0.2, 0.1), (0.1, 0.75, 0.15), (0.05, 0.1, 0.85)),
        source="libraw",
        camera_model="NIKON Z 7",
    )
    write_manifest(roll_dir, manifest)
    capsys.readouterr()

    status = _set_base_frame(capsys, roll_dir, frame)

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "warning",
        "base_frame_set",
        "finished",
    ]
    assert events[1]["code"] == "FILM_BASE_CAMERA_CONFLICT"
    assert load_roll_manifest(roll_dir).film_base["camera_model"] == (
        "NIKON CORPORATION NIKON Z f"
    )


def test_roll_info_reports_the_film_base_block(capsys, tmp_path, monkeypatch):
    roll_dir = _init_roll(capsys, tmp_path)
    frame = write_fake_nef(tmp_path / "_DSC5012.NEF")
    monkeypatch.setattr(
        "negative_space.film_base.load",
        lambda _frame, _gain, region=None: _base_measurement(),
    )
    assert _set_base_frame(capsys, roll_dir, frame) == 0
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(roll_dir)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    info = events[1]["manifest"]
    assert info["film_base"]["density"] == [-0.42, -0.12, -0.99]
    assert info["film_base"]["locked_at"] is None


def test_roll_info_reports_a_null_film_base_block(capsys, tmp_path):
    roll_dir = _init_roll(capsys, tmp_path)

    status = main(["roll", "info", "--roll", str(roll_dir)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert events[1]["manifest"]["film_base"] is None


# --- roll set-film-kind ----------------------------------------------------


def _set_film_kind(capsys, roll_dir: Path, film_kind: str) -> int:
    return main(
        [
            "roll",
            "set-film-kind",
            "--roll",
            str(roll_dir),
            "--film-kind",
            film_kind,
        ]
    )


def test_roll_set_film_kind_attaches_on_an_unseeded_roll(capsys, tmp_path):
    roll_dir = create_roll(tmp_path, "Fresh")
    capsys.readouterr()

    status = _set_film_kind(capsys, roll_dir, "monochrome")

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "finished"]
    assert events[0]["command"] == "roll set-film-kind"
    manifest = load_roll_manifest(roll_dir)
    assert manifest.film == {"kind": "monochrome"}


def test_roll_set_film_kind_refuses_a_stitched_roll(capsys, tmp_path):
    from negative_space.roll_manifest import RunRecord, write_roll_manifest

    roll_dir = create_roll(tmp_path, "Stitched", film_kind="colour")
    manifest = load_roll_manifest(roll_dir)
    manifest.runs = [
        RunRecord(
            run_id="run-1",
            kind="run",
            status="success",
            started_at="2026-01-01T00:00:00Z",
            short_id="abc123",
            finished_at="2026-01-01T00:01:00Z",
        )
    ]
    write_roll_manifest(roll_dir, manifest)
    capsys.readouterr()

    status = _set_film_kind(capsys, roll_dir, "monochrome")

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "FILM_KIND_LOCKED"


def test_roll_delete_unregisters_the_roll_and_leaves_the_folder(capsys, tmp_path):
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    created = _stdout_events(capsys)[0][1]
    roll_dir = tmp_path / "Roll-A"
    capsys.readouterr()

    status = main(["roll", "delete", "--roll", str(roll_dir)])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_deleted", "finished"]
    assert events[0]["command"] == "roll delete"
    assert events[1]["roll_id"] == created["roll_id"]
    assert events[1]["path"] == str(roll_dir)
    assert events[2]["status"] == "success"
    # The folder is the app's to trash; the CLI only unregisters.
    assert roll_dir.exists()
    assert err == ""

    # The deleted roll no longer comes back on the next scan — the bug the
    # app's delete used to hit, when only its folder went to the Trash.
    capsys.readouterr()
    status = main(["roll", "list", "--library", str(tmp_path)])
    assert status == 0
    events, _err = _stdout_events(capsys)
    assert events[1]["rolls"] == []


def test_roll_delete_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(["roll", "delete", "--roll", str(tmp_path / "nope")])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[0]["command"] == "roll delete"
    assert events[1]["code"] == "ROLL_NOT_FOUND"


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["frobnicate"], id="unknown-command"),
        pytest.param(["roll"], id="roll-without-subcommand"),
        pytest.param(
            ["edit", "delete", "--roll", "/tmp/roll"], id="edit-delete-no-negative"
        ),
        pytest.param(
            ["edit", "flip", "--roll", "/tmp/roll"], id="edit-flip-no-negative"
        ),
        pytest.param(
            [
                "export",
                "--roll",
                "/tmp/roll",
                "--output",
                "/tmp/out",
                "--downsample",
                "12000",
            ],
            id="export-bad-downsample",
        ),
        pytest.param(
            ["export", "--roll", "/tmp/roll", "--output", "/tmp/out", "--mode", "raw"],
            id="export-bad-mode",
        ),
        pytest.param(
            [
                "export",
                "--roll",
                "/tmp/roll",
                "--output",
                "/tmp/out",
                "--format",
                "png",
            ],
            id="export-bad-format",
        ),
    ],
)
def test_usage_errors_exit_2_with_a_clean_stdout(argv, capsys):
    """CONTRACT.md: argparse-level rejections exit 2, say why on stderr, and
    put nothing on stdout — stdout carries the event stream and must stay
    parseable even when the invocation was nonsense.

    One table rather than a function per flag: these were four identical
    bodies, and every new command that grows a required argument added a
    fifth. Add a row instead.
    """
    status = main(argv)

    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert err != ""


def test_apply_metadata_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(["apply-metadata", "--roll", str(tmp_path / "nope")])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[0]["command"] == "apply-metadata"
    assert events[1]["code"] == "ROLL_NOT_FOUND"


def test_apply_metadata_with_nothing_dirty_exits_0(capsys, tmp_path):
    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Roll A",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()

    status = main(["apply-metadata", "--roll", str(tmp_path / "Roll-A")])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "finished"]
    assert events[1]["status"] == "success"
    assert err == ""


def test_edit_delete_removes_the_negative_and_its_tiff(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    output_name = load_roll_manifest(roll_dir).negatives[0].output["name"]
    assert (roll_dir / output_name).exists()
    capsys.readouterr()

    status = main(
        ["edit", "delete", "--roll", str(roll_dir), "--negative", negative_id]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "negative_deleted", "finished"]
    assert events[0]["command"] == "edit delete"
    assert events[1]["negative_id"] == negative_id
    assert events[1]["output"] == output_name
    assert events[2]["status"] == "success"
    assert not (roll_dir / output_name).exists()
    assert load_roll_manifest(roll_dir).negatives == []
    assert err == ""


def test_edit_delete_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(
        ["edit", "delete", "--roll", str(tmp_path / "nope"), "--negative", "x"]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[0]["command"] == "edit delete"
    assert events[1]["code"] == "ROLL_NOT_FOUND"


def test_edit_render_region_renders_the_requested_region(work_dir, capsys, tmp_path):
    import cv2
    import tifffile

    from negative_space import color, render

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    roll = load_roll_manifest(roll_dir)
    negative = roll.negatives[0]
    tiff = tifffile.imread(roll_dir / negative.output["name"])
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    capsys.readouterr()

    destination = tmp_path / "region.png"
    status = main(
        [
            "edit",
            "render-region",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "4",
            "--y",
            "2",
            "--width",
            "10",
            "--height",
            "6",
            "--output",
            str(destination),
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "region_rendered", "finished"]
    assert events[0]["command"] == "edit render-region"
    assert events[1]["negative_id"] == negative.negative_id
    assert events[1]["path"] == str(destination)
    assert (
        events[1]["x"],
        events[1]["y"],
        events[1]["width"],
        events[1]["height"],
    ) == (4, 2, 10, 6)
    assert events[2]["status"] == "success"
    assert err == ""

    stored = cv2.imread(str(destination), cv2.IMREAD_UNCHANGED)
    # The positive encode is the shared render — the negative's metering
    # (auto-neutral bands included) and the roll's camera matrix — not the
    # bare density LUT; the negative view is the one that stays flat.
    meter = color.read_metering(
        negative.normalization, highlight_lock=roll.highlight_lock
    )
    display = render.encode_positive_uint8(
        tiff[2:8, 4:14],
        render.camera_matrix_from_roll(roll),
        state.tone,
        color_params=state.color,
        metering=meter,
    )
    np.testing.assert_array_equal(stored, cv2.cvtColor(display, cv2.COLOR_RGB2BGR))


def test_edit_render_region_folds_in_the_net_transform(work_dir, capsys, tmp_path):
    """The region comes back in display space — the net transform applied —
    so a region asked for in preview coordinates matches the preview."""
    import cv2
    import tifffile

    from negative_space import color, render
    from negative_space.library import repo

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    roll = load_roll_manifest(roll_dir)
    negative = roll.negatives[0]
    repo.append_edit(
        roll_dir, negative.negative_id, repo.ROTATE_OP, {"direction": "cw"}
    )
    capsys.readouterr()

    destination = tmp_path / "region.png"
    status = main(
        [
            "edit",
            "render-region",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "2",
            "--y",
            "3",
            "--width",
            "8",
            "--height",
            "5",
            "--output",
            str(destination),
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "region_rendered", "finished"]

    # One cw turn: display space is the TIFF rotated clockwise. The pixels
    # are what the cached preview shows at those display coordinates — the
    # shared positive encode, metering and camera matrix included.
    tiff = tifffile.imread(roll_dir / negative.output["name"])
    rotated = np.ascontiguousarray(np.rot90(tiff, k=3))
    window = rotated[
        events[1]["y"] : events[1]["y"] + events[1]["height"],
        events[1]["x"] : events[1]["x"] + events[1]["width"],
    ]
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    meter = color.read_metering(
        negative.normalization, highlight_lock=roll.highlight_lock
    )
    expected = cv2.cvtColor(
        render.encode_positive_uint8(
            window,
            render.camera_matrix_from_roll(roll),
            state.tone,
            color_params=state.color,
            metering=meter,
        ),
        cv2.COLOR_RGB2BGR,
    )
    stored = cv2.imread(str(destination), cv2.IMREAD_UNCHANGED)
    np.testing.assert_array_equal(stored, expected)


def test_edit_render_region_rejects_a_bad_region(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    capsys.readouterr()

    destination = tmp_path / "region.png"
    status = main(
        [
            "edit",
            "render-region",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "0",
            "--y",
            "0",
            "--width",
            "0",
            "--height",
            "6",
            "--output",
            str(destination),
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "INVALID_EDIT"
    assert not destination.exists()


def test_edit_render_region_negative_mode_encodes_without_inversion(
    work_dir, capsys, tmp_path
):
    """`--mode negative` renders the same display-space rect through the
    un-inverted density LUT — the published TIFF's own appearance, which
    the region route also honours."""
    import cv2
    import tifffile

    from negative_space.previews import NEGATIVE_DISPLAY_LUT, NORMALIZED_DISPLAY_LUT

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    tiff = tifffile.imread(roll_dir / negative.output["name"])
    capsys.readouterr()

    destination = tmp_path / "region.png"
    status = main(
        [
            "edit",
            "render-region",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "4",
            "--y",
            "2",
            "--width",
            "10",
            "--height",
            "6",
            "--output",
            str(destination),
            "--mode",
            "negative",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "region_rendered", "finished"]
    assert events[1]["path"] == str(destination)
    assert err == ""

    stored = cv2.imread(str(destination), cv2.IMREAD_UNCHANGED)
    negative_view = cv2.cvtColor(
        NEGATIVE_DISPLAY_LUT[tiff[2:8, 4:14]], cv2.COLOR_RGB2BGR
    )
    np.testing.assert_array_equal(stored, negative_view)
    # And it is genuinely the other view, not the default encode.
    positive_view = cv2.cvtColor(
        NORMALIZED_DISPLAY_LUT[tiff[2:8, 4:14]], cv2.COLOR_RGB2BGR
    )
    assert not np.array_equal(stored, positive_view)


def test_edit_render_region_unknown_mode_is_a_usage_error(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    capsys.readouterr()

    status = main(
        [
            "edit",
            "render-region",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "0",
            "--y",
            "0",
            "--width",
            "4",
            "--height",
            "4",
            "--output",
            str(tmp_path / "region.png"),
            "--mode",
            "grayscale",
        ]
    )

    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert err != ""


def test_edit_render_preview_renders_the_underlying_negative(
    work_dir, capsys, tmp_path
):
    """`edit render-preview --mode negative` writes the whole display image
    — net transform folded in — through the un-inverted LUT, and
    `preview_rendered` carries the written PNG's pixel dimensions."""
    import cv2
    import tifffile

    from negative_space.library import repo
    from negative_space.previews import NEGATIVE_DISPLAY_LUT

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    repo.append_edit(
        roll_dir, negative.negative_id, repo.ROTATE_OP, {"direction": "cw"}
    )
    capsys.readouterr()

    destination = tmp_path / "preview.png"
    status = main(
        [
            "edit",
            "render-preview",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--mode",
            "negative",
            "--output",
            str(destination),
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "preview_rendered", "finished"]
    assert events[0]["command"] == "edit render-preview"
    assert events[1]["negative_id"] == negative.negative_id
    assert events[1]["path"] == str(destination)
    assert events[2]["status"] == "success"
    assert err == ""

    # One cw turn: the display is the TIFF rotated clockwise. The preview
    # is capped at PREVIEW_MAX_EDGE on its longest edge, in density space,
    # exactly as the managed preview's downscale — so replay that here.
    from negative_space.previews import PREVIEW_MAX_EDGE

    tiff = tifffile.imread(roll_dir / negative.output["name"])
    display = np.ascontiguousarray(np.rot90(tiff, k=3))
    edge = max(display.shape[0], display.shape[1])
    if edge > PREVIEW_MAX_EDGE:
        scale = PREVIEW_MAX_EDGE / edge
        display = cv2.resize(
            display,
            (round(display.shape[1] * scale), round(display.shape[0] * scale)),
            interpolation=cv2.INTER_AREA,
        )
    assert (events[1]["width"], events[1]["height"]) == (
        display.shape[1],
        display.shape[0],
    )
    stored = cv2.imread(str(destination), cv2.IMREAD_UNCHANGED)
    np.testing.assert_array_equal(
        stored, cv2.cvtColor(NEGATIVE_DISPLAY_LUT[display], cv2.COLOR_RGB2BGR)
    )


def test_edit_render_preview_negative_mode_ignores_the_tone(work_dir, capsys, tmp_path):
    """The negative view is a density view: a recorded tone adjustment is
    composed into the positive render's display LUT and never reaches the
    negative render."""
    import cv2
    import numpy as np
    import tifffile

    from negative_space import render
    from negative_space.previews import PREVIEW_MAX_EDGE
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    capsys.readouterr()

    def _render(mode: str, name: str) -> Path:
        destination = tmp_path / name
        status = main(
            [
                "edit",
                "render-preview",
                "--roll",
                str(roll_dir),
                "--negative",
                negative.negative_id,
                "--mode",
                mode,
                "--output",
                str(destination),
            ]
        )
        assert status == 0
        capsys.readouterr()
        return destination

    negative_before = _render("negative", "negative-before.png").read_bytes()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--snap",
            "0.3",
        ]
    )
    assert status == 0
    capsys.readouterr()

    # The negative view is byte-for-byte unaffected...
    assert _render("negative", "negative-after.png").read_bytes() == negative_before
    # ...while the positive render carries the tone curve through the shared
    # render — after the same PREVIEW_MAX_EDGE density-space downscale.
    _render("positive", "positive-after.png")

    roll = load_roll_manifest(roll_dir)
    negative = roll.negatives[0]
    matrix = render.camera_matrix_from_roll(roll)
    from negative_space import color
    from negative_space.edits_test import _tone_params

    tone_params = _tone_params(0.3)

    meter = color.read_metering(
        negative.normalization, highlight_lock=roll.highlight_lock
    )
    tiff = tifffile.imread(roll_dir / negative.output["name"])
    edge = max(tiff.shape[0], tiff.shape[1])
    if edge > PREVIEW_MAX_EDGE:
        scale = PREVIEW_MAX_EDGE / edge
        tiff = cv2.resize(
            tiff,
            (round(tiff.shape[1] * scale), round(tiff.shape[0] * scale)),
            interpolation=cv2.INTER_AREA,
        )
    graded = cv2.cvtColor(
        render.encode_positive_uint8(tiff, matrix, tone_params, metering=meter),
        cv2.COLOR_RGB2BGR,
    )
    stored = cv2.imread(str(tmp_path / "positive-after.png"), cv2.IMREAD_UNCHANGED)
    np.testing.assert_array_equal(stored, graded)


def test_edit_render_preview_missing_roll_reports_roll_not_found(capsys, tmp_path):
    status = main(
        [
            "edit",
            "render-preview",
            "--roll",
            str(tmp_path / "nope"),
            "--negative",
            "x",
            "--output",
            str(tmp_path / "preview.png"),
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[0]["command"] == "edit render-preview"
    assert events[1]["code"] == "ROLL_NOT_FOUND"


def test_edit_flip_records_the_flip_and_refreshes_the_preview(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(["edit", "flip", "--roll", str(roll_dir), "--negative", negative_id])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    assert events[0]["command"] == "edit flip"
    assert events[1]["negative_id"] == negative_id
    assert events[1]["edit"]["op"] == "flip"
    assert events[1]["rotation_quarter_turns"] == 0
    assert events[1]["flipped_horizontally"] is True
    assert Path(events[1]["preview_path"]).exists()
    assert events[2]["status"] == "success"
    assert err == ""


def test_edit_rotate_accepts_a_selection(capsys, tmp_path):
    work_dir = make_work_dir(tmp_path, negatives=2)
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_ids = [n.negative_id for n in load_roll_manifest(roll_dir).negatives]
    capsys.readouterr()

    status = main(
        [
            "edit",
            "rotate",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_ids[0],
            "--negative",
            negative_ids[1],
            "--direction",
            "cw",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    edit_recorded = [e for e in events if e["event"] == "edit_recorded"]
    assert [e["negative_id"] for e in edit_recorded] == negative_ids
    assert all(
        e["rotation_quarter_turns"] == 1 and e["flipped_horizontally"] is False
        for e in edit_recorded
    )
    assert events[-1]["status"] == "success"
    assert err == ""


def test_edit_tone_records_the_adjustment_and_refreshes_the_preview(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--snap",
            "0.2",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    assert events[0]["command"] == "edit tone"
    assert events[1]["edit"]["op"] == "tone"
    assert events[1]["edit"]["params"] == _tone_params(0.2)
    assert Path(events[1]["preview_path"]).exists()
    assert events[2]["status"] == "success"
    assert err == ""


def test_edit_tone_reset_records_null_params(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    assert (
        main(
            [
                "edit",
                "tone",
                "--roll",
                str(roll_dir),
                "--negative",
                negative_id,
                "--snap",
                "0.2",
            ]
        )
        == 0
    )
    capsys.readouterr()

    status = main(
        ["edit", "tone", "--roll", str(roll_dir), "--negative", negative_id, "--reset"]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    edit_recorded = events[1]
    assert edit_recorded["edit"]["params"] == _reset_tone_params()
    # The trailing tone op was updated in place: the log holds the single
    # coalesced op, not one per commit.  The scratch detection run during
    # stitching adds a scratches op, so we see two total.
    edits = repo.edits_for(roll_dir, negative_id)
    assert len(edits) == 2
    assert edits[0]["op"] == "scratches"
    assert edits[1]["op"] == "tone"
    assert edits[1]["params"] == _reset_tone_params()


def test_edit_tone_needs_at_least_one_flag_or_reset(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "INVALID_EDIT"


def test_edit_tone_accepts_snap_only(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--snap",
            "0.2",
        ]
    )

    assert status == 0


def test_edit_tone_round_trips_all_four_flags_through_roll_info(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--snap",
            "0.2",
            "--density",
            "1.2",
            "--shadow-density",
            "0.1",
            "--highlight-density",
            "-0.1",
        ]
    )
    assert status == 0
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(roll_dir)])
    assert status == 0
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    assert negative["tone_snap_gamma"] == 0.2
    assert negative["tone_density"] == 1.2
    assert negative["tone_shadow_density"] == 0.1
    assert negative["tone_highlight_density"] == -0.1
    assert "tone_grade_r" not in negative
    assert "tone_toe" not in negative


def _color_params(**overrides: float):
    import dataclasses

    from negative_space import color

    params = dataclasses.asdict(color.NEUTRAL_COLOR)
    params.update(overrides)
    return params


def test_edit_color_records_the_adjustment_and_refreshes_the_preview(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--warmth",
            "0.1",
            "--tint",
            "0.2",
            "--cast-removal",
            "0.1",
            "--dye-separation",
            "1.1",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    assert events[0]["command"] == "edit color"
    assert events[0]["protocol_version"] == PROTOCOL_VERSION
    assert events[1]["edit"]["op"] == "color"
    assert events[1]["edit"]["params"]["warmth"] == pytest.approx(0.1)
    assert Path(events[1]["preview_path"]).exists()
    assert events[2]["status"] == "success"
    assert err == ""


def test_edit_color_partial_update_preserves_recorded_values(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    base = _color_params(warmth=0.1, tint=0.2, cast_removal=0.3)
    assert (
        main(
            [
                "edit",
                "color",
                "--roll",
                str(roll_dir),
                "--negative",
                negative_id,
                "--warmth",
                str(base["warmth"]),
                "--tint",
                str(base["tint"]),
                "--cast-removal",
                str(base["cast_removal"]),
            ]
        )
        == 0
    )
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--warmth",
            "0.5",
        ]
    )
    assert status == 0
    events, _err = _stdout_events(capsys)
    params = events[1]["edit"]["params"]
    assert params["warmth"] == pytest.approx(0.5)
    assert params["tint"] == pytest.approx(0.2)
    assert params["cast_removal"] == pytest.approx(0.3)


def test_edit_color_rejects_a_reversing_curve(work_dir, capsys, tmp_path):
    """curve_red_25=0.2, curve_red_50=-0.2 reverses the curve (0.45 -> 0.30)
    — CURVE_MIN_GAP's ordering rule must fail this with INVALID_EDIT, not
    record it."""
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--red-25",
            "0.2",
            "--red-50",
            "-0.2",
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "INVALID_EDIT"


def test_edit_color_round_trips_through_roll_info(work_dir, capsys, tmp_path):
    import dataclasses

    from negative_space import color

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    params = _color_params(
        warmth=0.1,
        tint=0.2,
        cast_removal=0.15,
        dye_separation=1.1,
        separation_damping=0.2,
    )
    flag_for_key = {
        "warmth": "--warmth",
        "tint": "--tint",
        "cast_removal": "--cast-removal",
        "cast_removal_highlights": "--cast-removal-highlights",
        "dye_separation": "--dye-separation",
        "separation_damping": "--separation-damping",
    }
    argv = [
        "edit",
        "color",
        "--roll",
        str(roll_dir),
        "--negative",
        negative_id,
    ]
    for key, value in params.items():
        if key not in flag_for_key:
            continue
        argv.extend([flag_for_key[key], str(value)])
    assert main(argv) == 0
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(roll_dir)])
    assert status == 0
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    defaults = dataclasses.asdict(color.NEUTRAL_COLOR)
    for key in color.COLOR_PARAM_KEYS:
        assert negative[f"color_{key}"] == pytest.approx(params.get(key, defaults[key]))


def test_edit_tone_auto_density_records_a_solved_value(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--auto-density",
            "--snap",
            "0",
        ]
    )
    assert status == 0
    events, _err = _stdout_events(capsys)
    density = events[1]["edit"]["params"]["density"]
    assert density != 1.0
    assert "grade_r" not in events[1]["edit"]["params"]


def test_edit_tone_auto_on_missing_normalization_warns(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    roll = load_roll_manifest(roll_dir)
    negative_id = roll.negatives[0].negative_id
    roll.negatives[0].normalization = None
    write_roll_manifest(roll_dir, roll)
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--auto-density",
            "--snap",
            "0",
        ]
    )
    assert status == 0
    events, _err = _stdout_events(capsys)
    warnings = [event for event in events if event["event"] == "warning"]
    assert len(warnings) == 1
    assert warnings[0]["code"] == "TONE_METERING_UNAVAILABLE"


def test_edit_tone_rejects_density_with_auto_density(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "tone",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--density",
            "1.2",
            "--auto-density",
            "--snap",
            "0",
        ]
    )
    assert status == 2


def test_exit_status_one_when_anything_was_skipped(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"

    roll = load_roll_manifest(roll_dir)
    negative = roll.negatives[0]
    negative.capture_time.intended_datetime_original = "2026-01-15T09:30:00"
    write_roll_manifest(roll_dir, roll)

    # An externally-modified TIFF is skipped rather than rewritten.
    tiff_path = roll_dir / negative.output["name"]
    tiff_path.write_bytes(tiff_path.read_bytes() + b"\x00")

    capsys.readouterr()
    status = main(["apply-metadata", "--roll", str(roll_dir)])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "metadata_skipped", "finished"]
    assert events[1]["code"] == "OUTPUT_MODIFIED_EXTERNALLY"
    assert events[2]["status"] == "failed"
    assert events[2]["exit_status"] == 1


def test_film_date_argument_is_rejected(capsys):
    """`--film-date` is removed from every command,
    so `convert` (and `run`) no longer recognize it at all."""
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--film-date",
            "2026-08-02",
        ]
    )
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert events == []


@pytest.mark.parametrize("per_negative", ["0", "13", "-1"])
def test_per_negative_out_of_range_returns_structured_error(capsys, per_negative):
    status = main(["probe", "--input", "/tmp/in", "--per-negative", per_negative])
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert events[0]["code"] == "INVALID_PER_NEGATIVE"


def test_probe_catalogue_only_needs_no_per_negative(capsys, tmp_path):
    """Without `--files` there is no selection to group, so `--per-negative`
    is not required."""
    write_fake_nef(tmp_path / "a.NEF")
    status = main(["probe", "--input", str(tmp_path)])
    assert status == 0


def test_probe_with_files_requires_per_negative(capsys):
    status = main(["probe", "--input", "/tmp/in", "--files", "a.NEF"])
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "--per-negative" in err


@pytest.mark.parametrize("jobs", ["0", "13", "-1"])
def test_job_count_out_of_range_returns_status_2(capsys, jobs):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--jobs",
            jobs,
        ]
    )
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert events == []


def test_selection_above_5000_files_is_a_usage_error(capsys, tmp_path):
    files = [f"DSC_{i:05d}.NEF" for i in range(MAX_SELECTION_FILES + 1)]
    status = main(["probe", "--input", str(tmp_path), "--files", *files])
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert err != ""


def test_selection_at_5000_files_is_not_rejected_by_the_usage_cap(capsys, tmp_path):
    # The 5000-file usage cap is checked purely from argv, before any
    # catalogue work. At exactly the cap it must not be rejected there; it
    # proceeds to real catalogue validation and fails differently instead
    # (the input folder is empty).
    files = [f"DSC_{i:05d}.NEF" for i in range(MAX_SELECTION_FILES)]
    status = main(
        ["probe", "--input", str(tmp_path), "--files", *files, "--per-negative", "3"]
    )
    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "NO_FILES"


def test_stderr_never_contains_machine_readable_events(capsys):
    scenarios = [
        [],
        ["frobnicate"],
        ["probe", "--input", "/tmp/in", "--per-negative", "99"],
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--per-negative",
            "not-a-number",
        ],
    ]
    for argv in scenarios:
        main(argv)
        err = capsys.readouterr().err
        for line in err.splitlines():
            if not line.strip():
                continue
            with pytest.raises(json.JSONDecodeError):
                json.loads(line)


def test_prepare_started_carries_a_run_id_even_when_validation_fails_immediately(
    capsys,
):
    # `--input`/`--files` don't need to exist yet for `started` itself to
    # carry a run_id — the run "exists" as soon as convert begins, even if
    # it fails validation a moment later (here: the input folder is
    # missing, so this fails with NO_FILES before any real work starts).
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "b.NEF",
            "--out",
            "/tmp/out",
            "--per-negative",
            "3",
            "--jobs",
            "2",
            "--overwrite",
        ]
    )
    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[0]["command"] == "prepare"
    run_id = events[0]["run_id"]
    assert run_id
    assert all(e["run_id"] == run_id for e in events)
    assert events[1]["code"] == "NO_FILES"
    assert events[2]["exit_status"] == 1


@pytest.mark.slow
@requires_real_samples
def test_convert_with_real_samples_writes_six_tiffs_and_completes(capsys, tmp_path):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    input_dir = stage_samples(tmp_path, list(REAL_SAMPLE_FILES))

    status = main(
        [
            "prepare",
            "--input",
            str(input_dir),
            "--files",
            *REAL_SAMPLE_FILES,
            "--per-negative",
            "3",
            "--out",
            str(out_dir),
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert events[0]["event"] == "started"
    assert events[-1] == {
        "protocol_version": PROTOCOL_VERSION,
        "event": "finished",
        "run_id": events[0]["run_id"],
        "status": "success",
        "exit_status": 0,
    }
    assert {e["event"] for e in events} >= {
        "started",
        "progress",
        "item_done",
        "group_done",
        "finished",
    }
    for name in REAL_SAMPLE_FILES:
        assert (out_dir / f"{Path(name).stem}.tif").exists()
    assert (out_dir / "negative-space-manifest.json").exists()


# =========================================================================
# --jobs, cancellation, and exit status 143
# =========================================================================


def _convert_argv(input_dir, out_dir, files, **extra) -> list[str]:
    argv = [
        "prepare",
        "--input",
        str(input_dir),
        "--files",
        *files,
        "--per-negative",
        "3",
        "--out",
        str(out_dir),
    ]
    for key, value in extra.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    return argv


@pytest.mark.parametrize("jobs", ["0", "13", "-1"])
def test_jobs_outside_1_to_12_is_a_usage_error(capsys, jobs, tmp_path):
    status = main(_convert_argv("/tmp/in", tmp_path, ["a.NEF"], jobs=jobs))
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "--jobs" in err


def test_an_explicit_jobs_over_the_memory_budget_reports_insufficient_memory(
    capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        concurrency,
        "physical_memory_bytes",
        lambda: 2 * concurrency.WORKER_MEMORY_BUDGET_BYTES,
    )

    status = main(_convert_argv("/tmp/in", tmp_path, ["a.NEF", "b.NEF"], jobs=12))

    # Not a usage error (exit 2): the command is well formed, this
    # machine just cannot honour it. Same shape as INSUFFICIENT_DISK.
    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "INSUFFICIENT_MEMORY"
    assert events[2]["exit_status"] == 1


def test_a_cancelled_run_emits_cancelled_and_exits_143(capsys, monkeypatch, tmp_path):
    """The exit status and event tail of a cooperative cancellation,
    without paying for a real conversion. The real signal path is covered
    by `test_sigterm_during_a_real_conversion_exits_143` below."""

    def _cancelled_run(*args, **kwargs):
        return ConvertOutcome(
            run_id=kwargs["run_id"],
            status="cancelled",
            manifest=None,
            workers=1,
        )

    monkeypatch.setattr("negative_space.pipeline.run_convert", _cancelled_run)

    status = main(_convert_argv("/tmp/in", tmp_path, ["a.NEF", "b.NEF"]))

    assert status == 143  # 128 + SIGTERM
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "CANCELLED"
    assert events[2]["status"] == "cancelled"
    assert events[2]["exit_status"] == 143


def _capture_prepare_kwargs(monkeypatch) -> dict:
    seen: dict = {}

    def _fake_run(*args, **kwargs):
        seen.update(kwargs)
        return ConvertOutcome(
            run_id=kwargs["run_id"], status="cancelled", manifest=None, workers=1
        )

    monkeypatch.setattr("negative_space.pipeline.run_convert", _fake_run)
    return seen


def test_prepare_with_roll_applies_the_rolls_flat_field(capsys, monkeypatch, tmp_path):
    """Tethered `prepare --roll` loads the roll's gain map and flat-field
    block, as `run` does; otherwise the published pixels are uncorrected
    while the roll claims correction."""
    block = {"gain_map_path": "x.npz", "gain_map_sha256": "abc"}
    gain = object()
    monkeypatch.setattr(
        "negative_space.roll_manifest.load_roll_manifest",
        lambda path: SimpleNamespace(flat_field=block),
    )
    monkeypatch.setattr(
        "negative_space.flatfield.load_gain_map_from_block",
        lambda b: gain if b is block else None,
    )
    seen = _capture_prepare_kwargs(monkeypatch)

    main(_convert_argv("/tmp/in", tmp_path, ["a.NEF"], roll=tmp_path / "roll"))

    assert seen["gain_map"] is gain
    assert seen["flat_field_block"] is block


def test_prepare_without_roll_applies_no_flat_field(capsys, monkeypatch, tmp_path):
    seen = _capture_prepare_kwargs(monkeypatch)

    main(_convert_argv("/tmp/in", tmp_path, ["a.NEF"]))

    assert seen["gain_map"] is None
    assert seen["flat_field_block"] is None


# --- real subprocesses, driven by their own event stream -----------------


def _spawn_convert(
    input_dir: Path, out_dir: Path, files: list[str], **extra
) -> subprocess.Popen:
    argv = [
        sys.executable,
        "-m",
        "negative_space.cli",
        *_convert_argv(input_dir, out_dir, files, **extra),
    ]
    return subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    )


def _read_until(proc: subprocess.Popen, predicate, *, timeout: float = 120) -> dict:
    """Read the child's event stream until `predicate` matches an event.

    This is the "controlled" half of the chunk's "cancels only after work
    has definitely started; do not use a race-prone fixed sleep": the
    signal is sent in response to the child telling us where it is, not
    after an interval we guessed.
    """
    deadline = time.monotonic() + timeout
    for line in proc.stdout:
        if time.monotonic() > deadline:
            break
        line = line.strip()
        if not line:
            continue
        event = json.loads(line)
        if predicate(event):
            return event
    raise AssertionError("the child never emitted a matching event")


@pytest.mark.slow
@requires_real_samples
def test_sigterm_during_a_real_conversion_exits_143(tmp_path):
    """End to end: a real child process, a real SIGTERM, exit 143, the
    first negative kept and the second discarded."""
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    input_dir = stage_samples(tmp_path, list(REAL_SAMPLE_FILES))
    proc = _spawn_convert(input_dir, out_dir, REAL_SAMPLE_FILES, per_negative=3, jobs=1)
    try:
        # Wait until the first negative has been published in full, so
        # "completed groups remain" is actually being tested.
        _read_until(proc, lambda e: e["event"] == "group_done")
        # ...and until the second negative is genuinely under way.
        _read_until(
            proc,
            lambda e: e["event"] == "progress" and e["source_index"] >= 3,
        )
        proc.send_signal(signal.SIGTERM)
        remaining = proc.stdout.read()
        status = proc.wait(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        proc.stdout.close()

    assert status == 143

    tail = [json.loads(line) for line in remaining.splitlines() if line.strip()]
    assert tail, "the child emitted no events after the signal"
    assert tail[-1]["event"] == "finished"
    assert tail[-1]["status"] == "cancelled"
    assert tail[-1]["exit_status"] == 143
    assert any(e.get("code") == "CANCELLED" for e in tail)

    # The first negative survived; the second was discarded whole.
    for name in REAL_SAMPLE_FILES[:3]:
        assert (out_dir / f"{Path(name).stem}.tif").exists()
    for name in REAL_SAMPLE_FILES[3:]:
        assert not (out_dir / f"{Path(name).stem}.tif").exists()

    manifest = load_manifest(out_dir)
    assert manifest.status == "cancelled"
    assert [g.status for g in manifest.groups] == ["completed", "pending"]
    assert [p for p in out_dir.iterdir() if p.name.endswith(STAGING_SUFFIX)] == []


@pytest.mark.slow
@requires_real_samples
def test_forced_termination_leaves_running_state_that_the_next_run_recovers(tmp_path):
    """Section 3.8: "A forced stop cannot clean files, update the
    manifest, or emit a final event... The next probe or conversion
    detects a manifest left as `running` and staging directories owned by
    that run. It removes those staging directories before rerunning."

    SIGKILL, not SIGTERM: the point is the state a *forced* stop leaves.
    """
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    input_dir = stage_samples(tmp_path, list(REAL_SAMPLE_FILES))
    proc = _spawn_convert(input_dir, out_dir, REAL_SAMPLE_FILES, per_negative=3, jobs=2)
    try:
        _read_until(proc, lambda e: e["event"] == "progress")
        proc.kill()
        status = proc.wait(timeout=120)
    finally:
        proc.stdout.close()

    assert status == -signal.SIGKILL

    # The forced stop leaves exactly this wreckage: with
    # jobs=2 the run-wide pool stages every group up front, so one staging
    # directory per negative of the abandoned run remains.
    abandoned = load_manifest(out_dir)
    assert abandoned.status == "running"
    assert abandoned.finished_at is None
    staging = [p for p in out_dir.iterdir() if p.name.endswith(STAGING_SUFFIX)]
    assert len(staging) == len(abandoned.groups)

    # The next run cleans it up and completes the incomplete group.
    status = main(_convert_argv(input_dir, out_dir, REAL_SAMPLE_FILES))

    assert status == 0
    recovered = load_manifest(out_dir)
    assert recovered.status == "complete"
    assert recovered.run_id != abandoned.run_id
    assert all(g.status == "completed" for g in recovered.groups)
    for name in REAL_SAMPLE_FILES:
        assert (out_dir / f"{Path(name).stem}.tif").exists()
    assert [p for p in out_dir.iterdir() if p.name.endswith(STAGING_SUFFIX)] == []


# --- rig ------------------------------------------------------------------


def _save_rig_profile(name: str = "Copy stand") -> None:
    from negative_space.calibration import RigProfile
    from negative_space.library import repo

    repo.save_rig_profile(
        RigProfile(
            profile_id=f"pid-{name}",
            name=name,
            negative_space_version="0.3.0",
            created_at="2026-09-01T00:00:00Z",
        )
    )


def test_rig_list_reports_an_empty_library(capsys):
    status = main(["rig", "list"])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "rig_list", "finished"]
    assert events[0]["command"] == "rig list"
    assert events[1]["profiles"] == []


def test_rig_create_rejects_a_taken_name_without_decoding(capsys, tmp_path):
    _save_rig_profile("Copy stand")

    status = main(
        [
            "rig",
            "create",
            "--calibration",
            str(tmp_path / "does-not-matter.NEF"),
            "--name",
            "Copy stand",
        ]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "RIG_PROFILE_EXISTS"


def test_rig_delete_unknown_profile_is_not_found(capsys):
    status = main(["rig", "delete", "--profile", "nope"])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "RIG_PROFILE_NOT_FOUND"


def test_rig_delete_refuses_a_profile_locked_into_a_roll(capsys, tmp_path):
    _save_rig_profile("Copy stand")
    from negative_space.library import repo
    from negative_space.roll_manifest import new_roll_manifest, write_roll_manifest

    roll_dir = tmp_path / "Roll"
    roll_dir.mkdir()
    manifest = new_roll_manifest(roll_id="rid-1", roll_name="Roll", film_kind="colour")
    manifest.stitch_params = {
        "geometry": {"profile_id": "pid-Copy stand", "geometry": {"k1": 0.0}},
    }
    write_roll_manifest(roll_dir, manifest)

    status = main(["rig", "delete", "--profile", "pid-Copy stand"])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "RIG_PROFILE_IN_USE"
    assert repo.load_rig_profile("pid-Copy stand") is not None


def test_rig_delete_removes_the_row(capsys, tmp_path):
    _save_rig_profile("Copy stand")
    from negative_space.library import repo

    status = main(["rig", "delete", "--profile", "pid-Copy stand"])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "rig_deleted",
        "finished",
    ]
    assert events[1]["profile_id"] == "pid-Copy stand"
    assert repo.list_rig_profiles() == []


def _save_grid_profile(name: str, *, across: int = 4, down: int = 2) -> str:
    from negative_space.grid_profile import new_grid_profile
    from negative_space.library import repo

    profile = new_grid_profile(name=name, across=across, down=down)
    repo.save_grid_profile(profile)
    return profile.profile_id


def test_grid_list_reports_an_empty_library(capsys):
    status = main(["grid", "list"])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "grid_list", "finished"]
    assert events[0]["command"] == "grid list"
    assert events[1]["profiles"] == []


def test_grid_create_persists_a_preset(capsys):
    status = main(
        ["grid", "create", "--name", "Hasselblad", "--across", "4", "--down", "2"]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert events[1]["event"] == "grid_created"
    profile = events[1]["profile"]
    assert profile["name"] == "Hasselblad"
    assert profile["across"] == 4
    assert profile["down"] == 2

    from negative_space.library import repo

    loaded = repo.list_grid_profiles()
    assert len(loaded) == 1
    assert loaded[0].name == "Hasselblad"
    assert loaded[0].across == 4
    assert loaded[0].down == 2


def test_grid_create_rejects_a_taken_name(capsys):
    _save_grid_profile("Hasselblad")

    status = main(
        ["grid", "create", "--name", "Hasselblad", "--across", "3", "--down", "1"]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "GRID_PROFILE_EXISTS"


def test_grid_create_rejects_an_invalid_shape(capsys):
    status = main(
        ["grid", "create", "--name", "Too big", "--across", "4", "--down", "4"]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "INVALID_GRID"


def test_grid_delete_unknown_profile_is_not_found(capsys):
    status = main(["grid", "delete", "--profile", "nope"])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "GRID_PROFILE_NOT_FOUND"


def test_grid_delete_removes_the_row(capsys):
    _save_grid_profile("Hasselblad")
    from negative_space.library import repo

    profile = repo.load_grid_profile_by_name("Hasselblad")

    status = main(["grid", "delete", "--profile", profile.profile_id])

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "grid_deleted", "finished"]
    assert events[1]["profile_id"] == profile.profile_id
    assert repo.list_grid_profiles() == []


# --- --grid ----------------


@requires_real_samples
def test_probe_with_grid_emits_the_implied_count_groups(capsys, tmp_path):
    """`--grid 3x2` groups by the implied count `across * down`, exactly as
    `--per-negative 6` would."""
    input_dir = stage_samples(tmp_path, list(REAL_SAMPLE_FILES))
    status = main(
        [
            "probe",
            "--input",
            str(input_dir),
            "--files",
            *REAL_SAMPLE_FILES,
            "--grid",
            "3x2",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "probe_result", "finished"]
    assert events[1]["groups"] == [
        [
            "_DSC4638.NEF",
            "_DSC4639.NEF",
            "_DSC4640.NEF",
            "_DSC4644.NEF",
            "_DSC4645.NEF",
            "_DSC4646.NEF",
        ],
    ]


def test_grid_and_per_negative_are_mutually_exclusive(capsys):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--grid",
            "3x2",
            "--per-negative",
            "6",
        ]
    )
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "mutually exclusive" in err


@pytest.mark.parametrize("command", ["prepare", "run"])
def test_omitting_both_grid_and_per_negative_is_a_usage_error(capsys, command):
    """The changed failure mode: argparse used to demand --per-negative by
    name; now the exactly-one-of check names both flags."""
    argv = [command, "--input", "/tmp/in", "--files", "a.NEF"]
    if command == "prepare":
        argv += ["--out", "/tmp/out"]
    else:
        argv += ["--roll", "/tmp/roll"]
    status = main(argv)
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "--grid" in err and "--per-negative" in err


@pytest.mark.parametrize(
    ("grid", "files"),
    [("2x1", ["a.NEF"]), ("1x1", ["a.NEF", "b.NEF"])],
)
def test_prepare_compose_roll_needs_exactly_one_single_frame_negative(
    capsys, grid, files
):
    """`--compose-roll` holds one decoded frame in memory: anything but one
    file at `--grid 1x1` is a usage error, before any work starts."""
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            *files,
            "--grid",
            grid,
            "--out",
            "/tmp/out",
            "--compose-roll",
            "/tmp/roll",
        ]
    )
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "--compose-roll" in err


def test_malformed_grid_is_a_usage_error(capsys):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--grid",
            "3z2",
        ]
    )
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "AxD" in err


def test_grid_3x3_is_invalid_grid_with_the_rebate_rule(capsys):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--grid",
            "3x3",
        ]
    )
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["error", "finished"]
    assert events[0]["code"] == "INVALID_GRID"
    assert "rebate" in events[0]["message"]


def test_grid_above_the_count_cap_is_invalid_grid(capsys):
    status = main(
        [
            "prepare",
            "--input",
            "/tmp/in",
            "--files",
            "a.NEF",
            "--out",
            "/tmp/out",
            "--grid",
            "13x1",
        ]
    )
    assert status == 2
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["error", "finished"]
    assert events[0]["code"] == "INVALID_GRID"
    assert "12" in events[0]["message"]


def test_grid_2x5_is_a_legal_shape(capsys, tmp_path):
    """`2x5` is legal and CLI-only (the UI caps Down at 2): it must pass
    `validate_grid` and fail later, on the catalogue, rather than with
    INVALID_GRID."""
    status = main(["probe", "--input", str(tmp_path), "--grid", "2x5"])
    assert status == 1
    events, _err = _stdout_events(capsys)
    assert events[1]["code"] == "NO_FILES"


# --- the spotting commands --------------------------


def _spots_roll(capsys, tmp_path):
    """A registered roll with one completed negative (a small published
    TIFF), built the way `roll init` plus a stitch leaves one — without
    paying for the stitch."""
    import tifffile

    from negative_space.roll_manifest import CaptureTime
    from negative_space.roll_manifest_test import _negative, _run

    main(
        [
            "roll",
            "init",
            "--library",
            str(tmp_path),
            "--name",
            "Spots",
            "--film-kind",
            "colour",
        ]
    )
    capsys.readouterr()
    roll_dir = tmp_path / "Spots"
    manifest = load_roll_manifest(roll_dir)
    from negative_space.manifest import SourceRecord
    from negative_space.roll_manifest import append_run, merge_sources

    append_run(manifest, _run(run_id="stitch-run", short_id="stitch"))
    merge_sources(
        manifest,
        [
            SourceRecord(
                filename="a.NEF", absolute_path="/x", size=1, mtime=1.0, sha256="a" * 64
            )
        ],
        "stitch-run",
    )
    manifest.negatives.append(
        _negative(
            negative_id="spots-negative-01",
            run_id="stitch-run",
            status="completed",
            sequence=1,
            capture_time=CaptureTime(source_datetime_original="2026-08-01T12:00:00"),
            output={
                "name": "_DSC0001.tif",
                "size": 0,
                "sha256": "0" * 64,
                "width": 64,
                "height": 48,
            },
        )
    )
    write_roll_manifest(roll_dir, manifest)
    tifffile.imwrite(
        roll_dir / "_DSC0001.tif", np.full((48, 64, 3), 30000, dtype=np.uint16)
    )
    return roll_dir, "spots-negative-01"


def _hand_spots_op(repair=False):
    from negative_space import spots

    return spots.spots_params(
        canvas=(64, 48),
        spots=[
            {
                "id": 1,
                "kind": "blob",
                "polarity": "dense",
                "bbox": [10, 12, 4, 3],
                "rle": [0, 4, 0, 4, 0, 4],
                "area": 12,
                "score": 9.0,
                "rejected": False,
            },
            {
                "id": 2,
                "kind": "streak",
                "polarity": "thin",
                "bbox": [40, 30, 12, 3],
                "rle": [0, 3, 9, 0, 3, 9, 0, 3, 9],
                "area": 24,
                "score": 8.0,
                "rejected": False,
            },
        ],
        sensitivity=0.5,
        repair=repair,
    )


def test_edit_detect_spots_records_and_reports(capsys, tmp_path):
    roll_dir, negative_id = _spots_roll(capsys, tmp_path)

    status = main(
        [
            "edit",
            "detect-spots",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--sensitivity",
            "0.5",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "spots_reported", "finished"]
    assert events[0]["command"] == "edit detect-spots"
    reported = events[1]
    assert reported["negative_id"] == negative_id
    assert reported["detector_version"] == 1
    assert reported["sensitivity"] == 0.5
    assert reported["repair"] is False
    assert reported["preview_path"] is not None
    for spot in reported["spots"]:
        assert "rle" not in spot
        assert set(spot) == {"id", "kind", "polarity", "rect", "score", "rejected"}
    assert events[2]["status"] == "success"
    assert err == ""


def test_edit_spots_reject_accept_and_repair_flags(capsys, tmp_path):
    from negative_space.library import repo

    roll_dir, negative_id = _spots_roll(capsys, tmp_path)
    repo.append_spots_edit(roll_dir, negative_id, _hand_spots_op())
    capsys.readouterr()

    status = main(
        [
            "edit",
            "spots",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--reject",
            "1",
            "--reject",
            "2",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "spots_reported", "finished"]
    reported = events[1]
    assert [spot["rejected"] for spot in reported["spots"]] == [True, True]
    assert reported["repair"] is False

    capsys.readouterr()
    status = main(
        [
            "edit",
            "spots",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--accept",
            "2",
            "--repair",
        ]
    )
    assert status == 0
    events, _err = _stdout_events(capsys)
    reported = events[1]
    assert [spot["rejected"] for spot in reported["spots"]] == [True, False]
    assert reported["repair"] is True


def test_edit_list_spots_is_a_pure_query(capsys, tmp_path):
    from negative_space.library import repo

    roll_dir, negative_id = _spots_roll(capsys, tmp_path)
    repo.append_spots_edit(roll_dir, negative_id, _hand_spots_op(repair=True))
    capsys.readouterr()
    before = repo.edits_for(roll_dir, negative_id)

    status = main(
        ["edit", "list-spots", "--roll", str(roll_dir), "--negative", negative_id]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "spots_reported", "finished"]
    reported = events[1]
    assert reported["repair"] is True
    assert reported["preview_path"] is None
    assert len(reported["spots"]) == 2
    assert repo.edits_for(roll_dir, negative_id) == before
    assert err == ""


def test_edit_list_spots_on_a_stale_set_warns(capsys, tmp_path):
    from negative_space import spots
    from negative_space.library import repo

    roll_dir, negative_id = _spots_roll(capsys, tmp_path)
    stale = spots.spots_params(
        canvas=(100, 100),
        spots=[
            {
                "id": 1,
                "kind": "blob",
                "polarity": "dense",
                "bbox": [10, 12, 4, 3],
                "rle": [0, 4, 0, 4, 0, 4],
                "area": 12,
                "score": 9.0,
                "rejected": False,
            }
        ],
        sensitivity=0.5,
        repair=True,
    )
    repo.append_spots_edit(roll_dir, negative_id, stale)
    capsys.readouterr()

    status = main(
        ["edit", "list-spots", "--roll", str(roll_dir), "--negative", negative_id]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "warning",
        "spots_reported",
        "finished",
    ]
    assert events[1]["code"] == "SPOTS_STALE"
    assert events[2]["spots"] == []
    assert err == ""


def test_roll_info_survives_a_failed_negative_with_no_output(capsys, tmp_path):
    """A failed stitch is stored with `output: None`. That must not crash
    `roll info` — it would hide every other negative in the roll."""
    from negative_space.roll_manifest_test import _negative

    roll_dir, _negative_id = _spots_roll(capsys, tmp_path)
    manifest = load_roll_manifest(roll_dir)
    manifest.negatives.append(
        _negative(
            negative_id="failed-negative-02",
            run_id="stitch-run",
            status="failed",
            output=None,
            error_code="STITCH_FAILED",
            error_message="boom",
        )
    )
    write_roll_manifest(roll_dir, manifest)
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(roll_dir)])

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "roll_info", "finished"]
    negatives = events[1]["manifest"]["negatives"]
    assert [n["status"] for n in negatives] == ["completed", "failed"]
    assert negatives[1]["output"] is None
    assert err == ""


def test_roll_info_carries_the_spots_summary(capsys, tmp_path):
    from negative_space.library import repo

    roll_dir, negative_id = _spots_roll(capsys, tmp_path)

    main(["roll", "info", "--roll", str(roll_dir)])
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    assert negative["spots"] is None

    repo.append_spots_edit(roll_dir, negative_id, _hand_spots_op(repair=True))
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    assert negative["spots"] == {
        "detector_version": 1,
        "sensitivity": 0.5,
        "repair": True,
        "stale": False,
        "count": 2,
        "rejected": 0,
    }

    stale = _hand_spots_op()
    stale["canvas"] = [100, 100]
    repo.append_spots_edit(roll_dir, negative_id, stale)
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    assert negative["spots"]["stale"] is True
    assert negative["spots"]["count"] == 0
    assert negative["spots"]["rejected"] == 0


# --- --cast-removal-highlights and --auto-balance


def test_cast_removal_highlights_round_trips_through_roll_info(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--cast-removal-highlights",
            "0.4",
        ]
    )
    assert status == 0
    capsys.readouterr()

    status = main(["roll", "info", "--roll", str(roll_dir)])
    assert status == 0
    events, _err = _stdout_events(capsys)
    negative = events[1]["manifest"]["negatives"][0]
    assert negative["color_cast_removal_highlights"] == pytest.approx(0.4)
    # A single flag leaves the other twelve at their recorded values.
    assert negative["color_warmth"] == pytest.approx(0.0)
    assert negative["color_cast_removal"] == pytest.approx(0.0)
    assert negative["color_dye_separation"] == pytest.approx(1.0)


def test_auto_cast_writes_nulling_filtration(work_dir, capsys, tmp_path, monkeypatch):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    # Record an auto-neutral estimate for the manual Auto button to read.
    roll = load_roll_manifest(roll_dir)
    roll.negatives[0].normalization["auto_neutral"] = {
        "shadow": [0.03, -0.015],
        "highlight": None,
        "highlight_lock": roll.highlight_lock,
        "measure_version": 1,
    }
    write_roll_manifest(roll_dir, roll)
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--auto-balance",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    params = events[1]["edit"]["params"]
    from negative_space import color as color_mod

    balance = color_mod.balance_offsets(
        color_mod.ColorParams(
            warmth=params["warmth"],
            tint=params["tint"],
        )
    )
    # The solve projects the nulling density offsets onto the balance axes;
    # balance_offsets recovers those offsets exactly (the axes are
    # W-orthonormal and the target is luma-zero, so this round-trips
    # before clamping — auto_color_test.py checks the general case).
    assert balance[1] - balance[0] == pytest.approx(0.03, abs=1e-6)
    assert balance[1] - balance[2] == pytest.approx(-0.015, abs=1e-6)


def test_auto_cast_without_a_residual_warns_and_records_unchanged(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    manifest = load_roll_manifest(roll_dir)
    negative_id = manifest.negatives[0].negative_id
    # No stored auto-neutral estimate — the automatic correction has nothing
    # to read and the manual Auto button must warn rather than invent sliders.
    manifest.negatives[0].normalization["auto_neutral"] = {
        "shadow": None,
        "highlight": None,
        "highlight_lock": manifest.highlight_lock,
        "measure_version": 1,
    }
    write_roll_manifest(roll_dir, manifest)
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--auto-balance",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "warning",
        "edit_recorded",
        "finished",
    ]
    assert events[1]["code"] == "TONE_METERING_UNAVAILABLE"
    assert "no neutral estimate" in events[1]["message"]
    params = events[2]["edit"]["params"]
    assert params["warmth"] == pytest.approx(0.0)
    assert params["cast_removal"] == pytest.approx(0.0)


def test_auto_cast_is_exclusive_with_reset_and_global_sliders(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    capsys.readouterr()

    for extra in (
        ["--reset"],
        ["--warmth", "0.1"],
        ["--tint", "0.1"],
    ):
        status = main(
            [
                "edit",
                "color",
                "--roll",
                str(roll_dir),
                "--negative",
                negative_id,
                "--auto-balance",
                *extra,
            ]
        )
        assert status == 1
        events, _err = _stdout_events(capsys)
        assert events[1]["code"] == "INVALID_EDIT"
        capsys.readouterr()


def test_auto_cast_result_is_independent_of_cast_removal_in_the_one_point_branch(
    work_dir, capsys, tmp_path
):
    """§7.3's tie-compensation test at the CLI level: with the highlight
    strength at rest, the solved warmth/tint does not move when a shadow tie is
    already recorded."""
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    roll = load_roll_manifest(roll_dir)
    roll.negatives[0].normalization["auto_neutral"] = {
        "shadow": [0.06, -0.03],
        "highlight": None,
        "highlight_lock": roll.highlight_lock,
        "measure_version": 1,
    }
    write_roll_manifest(roll_dir, roll)
    capsys.readouterr()

    main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--auto-balance",
        ]
    )
    first = _stdout_events(capsys)[0][1]["edit"]["params"]
    capsys.readouterr()
    main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--cast-removal",
            "0.8",
            "--auto-balance",
        ]
    )
    second = _stdout_events(capsys)[0][1]["edit"]["params"]

    assert second["warmth"] == pytest.approx(first["warmth"], abs=1e-9)
    assert second["tint"] == pytest.approx(first["tint"], abs=1e-9)


def test_cast_removal_highlights_warns_without_a_highlight_reference(
    work_dir, capsys, tmp_path
):
    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    # R-1's stitch may well have measured a usable highlight reference;
    # this test needs the fallback signal.
    roll = load_roll_manifest(roll_dir)
    roll.negatives[0].normalization["highlight_refs"] = None
    write_roll_manifest(roll_dir, roll)
    capsys.readouterr()

    status = main(
        [
            "edit",
            "color",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            "--cast-removal-highlights",
            "0.5",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == [
        "started",
        "warning",
        "edit_recorded",
        "finished",
    ]
    assert events[1]["code"] == "TONE_METERING_UNAVAILABLE"
    params = events[2]["edit"]["params"]
    assert params["cast_removal_highlights"] == pytest.approx(0.5)


def test_edit_crop_records_the_window_and_roll_info_reports_it(
    work_dir, capsys, tmp_path
):
    """`edit crop` records the tilted window, emits `edit_recorded` with
    the net crop report, and `roll info` carries the same report; `--reset`
    clears it."""
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    tiff_w, tiff_h = negative.output["width"], negative.output["height"]
    rect_w, rect_h = min(120, tiff_w // 2), min(80, tiff_h // 2)
    capsys.readouterr()

    status = main(
        [
            "edit",
            "crop",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "10",
            "--y",
            "10",
            "--width",
            str(rect_w),
            "--height",
            str(rect_h),
            "--tilt",
            "2.5",
            "--preset",
            "35mm",
        ]
    )

    assert status == 0
    events, err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    assert events[0]["command"] == "edit crop"
    assert events[1]["edit"]["op"] == "crop"
    assert events[1]["crop"]["width"] == rect_w
    assert events[1]["crop"]["height"] == rect_h
    assert abs(events[1]["crop"]["tilt_deg"] - 2.5) < 0.51
    assert events[1]["crop"]["preset"] == "35mm"
    assert Path(events[1]["preview_path"]).exists()
    recorded_crop = events[1]["crop"]

    capsys.readouterr()
    status = main(["roll", "info", "--roll", str(roll_dir)])
    assert status == 0
    events, _ = _stdout_events(capsys)
    reported = events[1]["manifest"]["negatives"][0]["crop"]
    assert reported == recorded_crop
    assert reported["canvas_width"] == tiff_w
    assert reported["canvas_height"] == tiff_h

    capsys.readouterr()
    status = main(
        [
            "edit",
            "crop",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--reset",
        ]
    )
    assert status == 0
    events, _ = _stdout_events(capsys)
    assert events[1]["crop"] is None
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _ = _stdout_events(capsys)
    assert events[1]["manifest"]["negatives"][0]["crop"] is None
    assert err == ""


def test_roll_set_setup_auto_crop_round_trips_through_roll_info(capsys, tmp_path):
    from negative_space.roll_folder import create_roll

    roll_dir = create_roll(tmp_path, "Setup-Roll")
    capsys.readouterr()

    assert (
        main(["roll", "set-setup", "--roll", str(roll_dir), "--auto-crop", "on"]) == 0
    )
    assert main(["roll", "set-setup", "--roll", str(roll_dir), "--format", "6x7"]) == 0
    capsys.readouterr()
    assert main(["roll", "info", "--roll", str(roll_dir)]) == 0
    events, _ = _stdout_events(capsys)
    setup = events[1]["manifest"]["setup"]
    assert setup["auto_crop"] is True
    assert setup["format"] == "6x7"

    assert (
        main(["roll", "set-setup", "--roll", str(roll_dir), "--auto-crop", "off"]) == 0
    )
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _ = _stdout_events(capsys)
    assert events[1]["manifest"]["setup"]["auto_crop"] is False
    assert events[1]["manifest"]["setup"]["format"] == "6x7"


def test_stitch_on_a_folder_with_no_work_manifest_reports_bad_manifest(
    capsys, tmp_path
):
    """A folder that never held a work manifest fails `BAD_MANIFEST` before
    `stitch` looks at whether `--roll` itself is real. The roll lock
    resolves `--roll` to a library id first, so the work manifest is read
    ahead of it."""
    work = tmp_path / "empty"
    roll = tmp_path / "out"
    work.mkdir()
    roll.mkdir()

    status = main(["stitch", "--work", str(work), "--roll", str(roll)])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "BAD_MANIFEST"


def test_stitch_into_an_unregistered_roll_reports_roll_not_found(
    work_dir, capsys, tmp_path
):
    """With a usable work manifest, an `--roll` the library does not know is
    `ROLL_NOT_FOUND` — the lock's own lookup — not an unexpected
    exception."""
    roll = tmp_path / "out"
    roll.mkdir()

    status = main(["stitch", "--work", str(work_dir), "--roll", str(roll)])

    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_NOT_FOUND"


def test_no_auto_crop_flag_parses_on_stitch_and_run():
    parser = build_parser()

    stitch_args = ["stitch", "--work", "w", "--roll", "r"]
    assert parser.parse_args(stitch_args).auto_crop is True
    assert parser.parse_args([*stitch_args, "--no-auto-crop"]).auto_crop is False
    run_args = ["run", "--input", "i", "--files", "f", "--roll", "r", "--work", "w"]
    assert parser.parse_args(run_args).auto_crop is True
    assert parser.parse_args([*run_args, "--no-auto-crop"]).auto_crop is False


def _record_crop(roll_dir, negative, capsys, *extra):
    capsys.readouterr()
    status = main(
        [
            "edit",
            "crop",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            "10",
            "--y",
            "10",
            "--width",
            str(min(120, negative.output["width"] // 2)),
            "--height",
            str(min(80, negative.output["height"] // 2)),
            *extra,
        ]
    )
    events, _err = _stdout_events(capsys)
    return status, events


def test_edit_crop_source_auto_is_stored_and_reported(work_dir, capsys, tmp_path):
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]

    status, events = _record_crop(
        roll_dir, negative, capsys, "--preset", "35mm", "--source", "auto"
    )

    assert status == 0
    assert events[1]["edit"]["params"]["source"] == "auto"
    assert events[1]["crop"]["source"] == "auto"
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    info, _ = _stdout_events(capsys)
    assert info[1]["manifest"]["negatives"][0]["crop"]["source"] == "auto"

    # A crop without --source is the user's: the tag does not carry over.
    status, events = _record_crop(roll_dir, negative, capsys, "--full-frame")
    assert status == 0
    assert "source" not in events[1]["edit"]["params"]
    assert "source" not in events[1]["crop"]


def test_edit_crop_rejects_a_source_other_than_auto(work_dir, capsys, tmp_path):
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]

    status, events = _record_crop(roll_dir, negative, capsys, "--source", "user")

    assert status == 1
    assert events[-2]["code"] == "INVALID_EDIT"


def _suggest(roll_dir, negative_id, capsys, *extra):
    capsys.readouterr()
    status = main(
        [
            "edit",
            "suggest-crop",
            "--roll",
            str(roll_dir),
            "--negative",
            negative_id,
            *extra,
        ]
    )
    events, _err = _stdout_events(capsys)
    return status, events


def _stitch_a_negative_with_a_picture(work_dir, roll_dir, monkeypatch):
    """The synthetic scans carry no rebate, so stand in a detector result:
    the CLI plumbing is under test, not the detector."""
    from negative_space import auto_crop

    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    seen = {}

    def fake(analysis, *, full_size, ratio, exclude=None):
        seen["ratio"] = ratio
        seen["full_size"] = full_size
        height, width = full_size
        return auto_crop.AutoCrop(
            rect=(width // 10, height // 10, width // 2, height // 2),
            ratio=ratio,
            picture_fraction=0.9,
            fill_fraction=0.9,
        )

    monkeypatch.setattr(auto_crop, "estimate_crop", fake)
    return seen


def test_suggest_crop_reports_a_rect_and_records_nothing(
    work_dir, capsys, tmp_path, monkeypatch
):
    from negative_space.library import repo
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    seen = _stitch_a_negative_with_a_picture(work_dir, roll_dir, monkeypatch)
    negative = load_roll_manifest(roll_dir).negatives[0]
    before = repo.edits_for(roll_dir, negative.negative_id)

    status, events = _suggest(roll_dir, negative.negative_id, capsys, "--preset", "645")

    assert status == 0
    assert [e["event"] for e in events] == ["started", "crop_suggested", "finished"]
    suggested = events[1]
    assert suggested["negative_id"] == negative.negative_id
    assert suggested["preset"] == "645"
    assert suggested["refused"] is None
    rect = suggested["rect"]
    assert suggested["canvas_width"] == negative.output["width"]
    assert suggested["canvas_height"] == negative.output["height"]
    assert rect["x"] + rect["width"] <= suggested["canvas_width"]
    assert rect["y"] + rect["height"] <= suggested["canvas_height"]
    assert seen["ratio"] == pytest.approx(56 / 41.5)
    assert repo.edits_for(roll_dir, negative.negative_id) == before


def test_suggest_crop_falls_back_to_the_roll_format_then_to_unconstrained(
    work_dir, capsys, tmp_path, monkeypatch
):
    from negative_space.roll_folder import set_setup
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    seen = _stitch_a_negative_with_a_picture(work_dir, roll_dir, monkeypatch)
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id

    _status, events = _suggest(roll_dir, negative_id, capsys)
    assert seen["ratio"] is None
    assert events[1]["preset"] is None

    set_setup(roll_dir, format="6x6")
    _status, events = _suggest(roll_dir, negative_id, capsys)
    assert seen["ratio"] == 1.0
    assert events[1]["preset"] == "6x6"  # the app lands its session on it

    _status, events = _suggest(roll_dir, negative_id, capsys, "--preset", "xpan")
    assert seen["ratio"] == pytest.approx(65 / 24)
    assert events[1]["preset"] == "xpan"


def test_suggest_crop_reports_a_refusal_with_exit_zero(
    work_dir, capsys, tmp_path, monkeypatch
):
    from negative_space import auto_crop
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id
    monkeypatch.setattr(
        auto_crop,
        "estimate_crop",
        lambda *args, **kwargs: auto_crop.Refusal("ragged"),
    )

    status, events = _suggest(roll_dir, negative_id, capsys, "--preset", "6x9")

    assert status == 0
    assert events[1]["rect"] is None
    assert events[1]["refused"] == "ragged"
    assert events[-1]["status"] == "success"


def test_suggest_crop_runs_the_real_detector_under_the_negatives_transform(
    work_dir, capsys, tmp_path
):
    """No stand-in detector: the real image path (TIFF load, display
    transform, hint, fit) answers with a rect inside the *display* canvas —
    whose dimensions swap under an odd quarter turn — or a refusal, never a
    crash. The synthetic scans carry no rebate, so either is a fair answer;
    what matters is that the plumbing holds."""
    from negative_space.library import repo
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    repo.append_edit(
        roll_dir, negative.negative_id, repo.ROTATE_OP, {"direction": "cw"}
    )
    repo.append_edit(roll_dir, negative.negative_id, repo.FLIP_OP, {})

    status, events = _suggest(
        roll_dir, negative.negative_id, capsys, "--preset", "35mm"
    )

    assert status == 0
    suggested = events[1]
    assert suggested["canvas_width"] == negative.output["height"]  # turned
    assert suggested["canvas_height"] == negative.output["width"]
    if suggested["rect"] is None:
        assert suggested["refused"]
    else:
        rect = suggested["rect"]
        assert rect["x"] + rect["width"] <= suggested["canvas_width"]
        assert rect["y"] + rect["height"] <= suggested["canvas_height"]
    assert not repo.net_edit_state(roll_dir, negative.negative_id).crop


def test_suggest_crop_rejects_an_unknown_preset(work_dir, capsys, tmp_path):
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    negative_id = load_roll_manifest(roll_dir).negatives[0].negative_id

    status, events = _suggest(roll_dir, negative_id, capsys, "--preset", "8x10")

    assert status == 1
    assert events[-2]["code"] == "INVALID_EDIT"


def test_edit_crop_rejects_an_out_of_bounds_rect(work_dir, capsys, tmp_path):
    from negative_space.roll_manifest import load_roll_manifest

    roll_dir = make_roll_dir(tmp_path)
    outcome = run_stitch_with_defaults(work_dir, roll_dir)
    assert outcome.status == "complete"
    negative = load_roll_manifest(roll_dir).negatives[0]
    tiff_w = negative.output["width"]
    capsys.readouterr()

    status = main(
        [
            "edit",
            "crop",
            "--roll",
            str(roll_dir),
            "--negative",
            negative.negative_id,
            "--x",
            str(tiff_w - 8),
            "--y",
            "10",
            "--width",
            "60",
            "--height",
            "60",
        ]
    )

    assert status == 1
    events, err = _stdout_events(capsys)
    assert events[1]["event"] == "error"
    assert events[1]["code"] == "INVALID_EDIT"
    assert events[-1]["status"] == "failed"
    assert err == ""


# --- export --downsample ------------------------------------------------------


def test_export_downsample_flows_through_main(capsys, tmp_path):
    """The app sends `--downsample 6048`; the event stream reports the
    downsampled dimensions. A 6048 target on a 3x4 source is skipped
    silently, so the same wiring covers both the applied and the
    skip-silently branch."""
    import tifffile

    from negative_space.roll_manifest_test import _negative, _run

    roll_dir = make_roll_dir(tmp_path)
    manifest = load_roll_manifest(roll_dir)
    from negative_space.roll_manifest import append_run

    append_run(manifest, _run(run_id="stitch-run", short_id="stitch"))
    manifest.negatives.append(
        _negative(
            negative_id="stitch-negative-01",
            run_id="stitch-run",
            status="completed",
            sequence=1,
            output={
                "name": "_DSC0001.tif",
                "size": 0,
                "sha256": "0" * 64,
                "width": 4,
                "height": 3,
            },
        )
    )
    write_roll_manifest(roll_dir, manifest)
    tifffile.imwrite(roll_dir / "_DSC0001.tif", np.zeros((3, 4), dtype=np.uint16))
    capsys.readouterr()

    output_dir = tmp_path / "export"
    status = main(
        [
            "export",
            "--roll",
            str(roll_dir),
            "--output",
            str(output_dir),
            "--downsample",
            "6048",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    done = next(e for e in events if e["event"] == "export_done")
    assert done["width"] == 4
    assert done["height"] == 3
    assert (output_dir / "_DSC0001.jxl").exists()


def test_export_mode_and_format_choices_match_the_exporter():
    """The parser spells the choices out literally (no exporter import at
    parser build); this pins them to the exporter's own lists."""
    from negative_space.cli import build_parser
    from negative_space.exporter import FORMAT_CHOICES, MODE_CHOICES

    parser = build_parser()
    export = next(
        action
        for action in parser._subparsers._group_actions[0].choices["export"]._actions
        if action.dest == "mode"
    )
    assert tuple(export.choices) == MODE_CHOICES
    fmt = next(
        action
        for action in parser._subparsers._group_actions[0].choices["export"]._actions
        if action.dest == "format"
    )
    assert tuple(fmt.choices) == FORMAT_CHOICES


def test_export_mode_and_format_flow_through_main(capsys, tmp_path):
    """`--mode negative --format tiff` reaches the exporter: the stitched
    negative lands as `<stem>-negative.tif`."""
    import tifffile

    from negative_space.roll_manifest import append_run
    from negative_space.roll_manifest_test import _negative, _run

    roll_dir = make_roll_dir(tmp_path)
    manifest = load_roll_manifest(roll_dir)
    append_run(manifest, _run(run_id="stitch-run", short_id="stitch"))
    manifest.negatives.append(
        _negative(
            negative_id="stitch-negative-01",
            run_id="stitch-run",
            status="completed",
            sequence=1,
            normalization={"floors": [-1.8], "ceils": [-0.3]},
            output={
                "name": "_DSC0001.tif",
                "size": 0,
                "sha256": "0" * 64,
                "width": 4,
                "height": 3,
            },
        )
    )
    write_roll_manifest(roll_dir, manifest)
    tifffile.imwrite(roll_dir / "_DSC0001.tif", np.zeros((3, 4), dtype=np.uint16))
    capsys.readouterr()

    output_dir = tmp_path / "export"
    status = main(
        [
            "export",
            "--roll",
            str(roll_dir),
            "--output",
            str(output_dir),
            "--mode",
            "negative",
            "--format",
            "tiff",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    done = next(e for e in events if e["event"] == "export_done")
    assert done["output"] == "_DSC0001-negative.tif"
    assert (output_dir / "_DSC0001-negative.tif").exists()


def test_export_defaults_to_no_downsample(capsys, tmp_path):
    """The flag is optional: an export without it keeps full resolution —
    the same event stream the app has always parsed."""
    import tifffile

    from negative_space.roll_manifest import append_run
    from negative_space.roll_manifest_test import _negative, _run

    roll_dir = make_roll_dir(tmp_path)
    manifest = load_roll_manifest(roll_dir)
    append_run(manifest, _run(run_id="stitch-run", short_id="stitch"))
    manifest.negatives.append(
        _negative(
            negative_id="stitch-negative-01",
            run_id="stitch-run",
            status="completed",
            sequence=1,
            output={
                "name": "_DSC0001.tif",
                "size": 0,
                "sha256": "0" * 64,
                "width": 4,
                "height": 3,
            },
        )
    )
    write_roll_manifest(roll_dir, manifest)
    tifffile.imwrite(roll_dir / "_DSC0001.tif", np.zeros((3, 4), dtype=np.uint16))
    capsys.readouterr()

    output_dir = tmp_path / "export"
    status = main(["export", "--roll", str(roll_dir), "--output", str(output_dir)])

    assert status == 0
    events, _err = _stdout_events(capsys)
    done = next(e for e in events if e["event"] == "export_done")
    assert done["width"] == 4
    assert done["height"] == 3


def _deband_cli(capsys, roll_dir, negative_id, *argv):
    capsys.readouterr()
    status = main(
        ["edit", "deband", "--roll", str(roll_dir), "--negative", negative_id, *argv]
    )
    events, _err = _stdout_events(capsys)
    return status, events


def test_edit_deband_records_regions_and_roll_info_reports_them(capsys, tmp_path):
    """`edit deband` fits and records a region, emits `edit_recorded` with
    the net deband report (no correction tables), and `roll info` carries
    the same block; every option round-trips; `--clear` empties it."""
    roll_dir, nid = make_banded_roll(tmp_path)
    negative = load_roll_manifest(roll_dir).negatives[0]
    tiff_w, tiff_h = negative.output["width"], negative.output["height"]
    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _ = _stdout_events(capsys)
    assert events[1]["manifest"]["negatives"][0]["deband"] is None

    status, events = _deband_cli(
        capsys, roll_dir, nid, "--add-region", f"0,0,{tiff_w},{tiff_h}"
    )

    assert status == 0, events
    assert [e["event"] for e in events] == ["started", "edit_recorded", "finished"]
    assert events[0]["command"] == "edit deband"
    recorded = events[1]
    assert recorded["edit"]["op"] == "deband"
    assert all("corr" not in region for region in recorded["edit"]["params"]["regions"])
    assert recorded["deband"] == {
        "fit_version": 1,
        "enabled": True,
        "strength": 1.0,
        "axis": "vertical",
        "regions": [{"id": 1, "display_rect": [0, 0, tiff_w, tiff_h]}],
        "stale": False,
    }
    assert Path(recorded["preview_path"]).exists()

    capsys.readouterr()
    main(["roll", "info", "--roll", str(roll_dir)])
    events, _ = _stdout_events(capsys)
    assert events[1]["manifest"]["negatives"][0]["deband"] == recorded["deband"]

    status, events = _deband_cli(capsys, roll_dir, nid, "--off", "--strength", "0.5")
    assert status == 0
    assert events[1]["deband"]["enabled"] is False
    assert events[1]["deband"]["strength"] == 0.5
    assert [r["id"] for r in events[1]["deband"]["regions"]] == [1]

    status, events = _deband_cli(capsys, roll_dir, nid, "--axis", "horizontal")
    assert status == 0
    assert events[1]["deband"]["axis"] == "horizontal"

    status, events = _deband_cli(capsys, roll_dir, nid, "--clear")
    assert status == 0
    assert events[1]["deband"]["regions"] == []
    assert events[1]["deband"]["enabled"] is False  # settings survive a clear


def test_edit_deband_invalid_values_are_invalid_edit_events(work_dir, capsys, tmp_path):
    roll_dir = make_roll_dir(tmp_path)
    assert run_stitch_with_defaults(work_dir, roll_dir).status == "complete"
    nid = load_roll_manifest(roll_dir).negatives[0].negative_id

    for argv in (
        ["--add-region", "1,2,3"],
        ["--add-region", "a,b,c,d"],
        ["--strength", "2"],
        ["--remove-region", "9"],
        [],
        ["--tilt", "5"],
    ):
        status, events = _deband_cli(capsys, roll_dir, nid, *argv)
        assert status == 1, argv
        assert [e["event"] for e in events] == ["started", "error", "finished"], argv
        assert events[1]["code"] == "INVALID_EDIT", argv
    assert repo.net_edit_state(roll_dir, nid).deband is None


# --- PS-2: `stitch --compose-only` ---


def test_compose_only_flag_parses_and_defaults_off():
    parser = build_parser()
    args = ["stitch", "--work", "w", "--roll", "r"]
    assert parser.parse_args(args).compose_only is False
    assert parser.parse_args([*args, "--compose-only"]).compose_only is True


def test_stitch_compose_only_streams_started_progress_composed_finished(
    work_dir, capsys, tmp_path
):
    from negative_space.library.db import library_db_path

    roll = make_roll_dir(tmp_path)
    db_before = library_db_path().read_bytes()
    manifest_before = load_roll_manifest(roll).to_dict()

    status = main(
        [
            "stitch",
            "--work",
            str(work_dir),
            "--roll",
            str(roll),
            "--allow-partial",
            "--defer-roll-refresh",
            "--compose-only",
        ]
    )

    assert status == 0
    events, _err = _stdout_events(capsys)
    kinds = [e["event"] for e in events]
    assert kinds[0] == "started" and events[0]["command"] == "stitch"
    assert kinds[-1] == "finished"
    assert events[-1]["status"] == "success" and events[-1]["exit_status"] == 0
    assert "progress" in kinds
    assert kinds.count("negative_composed") == 1
    assert kinds.index("negative_composed") > max(
        i for i, kind in enumerate(kinds) if kind == "progress"
    )
    # Nothing a stitch publishes is announced: it is not a stitch.
    assert not {"negative_done", "negative_failed", "negative_published"} & set(kinds)
    composed = events[kinds.index("negative_composed")]
    assert composed["group_id"] == "negative-01"
    assert composed["artifact_bytes"] > 0
    run_ids = {e["run_id"] for e in events}
    assert len(run_ids) == 1

    assert library_db_path().read_bytes() == db_before
    assert load_roll_manifest(roll).to_dict() == manifest_before
    assert (work_dir / ".composed" / "negative-01" / "log.npy").is_file()


def test_stitch_compose_only_reports_a_failed_group_and_exits_1(capsys, tmp_path):
    work = make_work_dir(tmp_path, overlapping=False)
    roll = make_roll_dir(tmp_path)

    status = main(
        ["stitch", "--work", str(work), "--roll", str(roll), "--compose-only"]
    )

    assert status == 1
    events, _err = _stdout_events(capsys)
    kinds = [e["event"] for e in events]
    assert kinds[0] == "started" and kinds[-1] == "finished"
    assert events[-1]["status"] == "failed" and events[-1]["exit_status"] == 1
    errors = [e for e in events if e["event"] == "error"]
    assert [e["code"] for e in errors] == ["STITCH_UNDERCONSTRAINED"]
    assert "negative_composed" not in kinds
    assert (work / ".composed" / "negative-01" / "failure.json").is_file()


def test_stitch_compose_only_with_negatives_is_a_usage_error(
    work_dir, capsys, tmp_path
):
    roll = make_roll_dir(tmp_path)

    status = main(
        [
            "stitch",
            "--work",
            str(work_dir),
            "--roll",
            str(roll),
            "--compose-only",
            "--negatives",
            "stitch-negative-01",
        ]
    )

    assert status == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "mutually exclusive" in captured.err
    assert not (work_dir / ".composed").exists()


def test_stitch_compose_only_cannot_overlap_an_exclusive_writer(
    work_dir, capsys, tmp_path
):
    from negative_space.roll_lock import exclusive_roll_lock, shared_roll_lock

    roll = make_roll_dir(tmp_path)
    args = ["stitch", "--work", str(work_dir), "--roll", str(roll), "--compose-only"]

    with exclusive_roll_lock(roll):
        status = main(args)
    assert status == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_BUSY"
    assert not (work_dir / ".composed").exists()

    # A shared holder (another compose, an export) does not block it.
    with shared_roll_lock(roll):
        assert main(args) == 0
    capsys.readouterr()
    assert (work_dir / ".composed" / "negative-01" / "log.npy").is_file()


# --- PS-3: the publish lock (docs/PARALLEL_STITCH_PLAN.md §3.4) ---


def _deferred_stitch(work, roll) -> list[str]:
    return ["stitch", "--work", str(work), "--roll", str(roll), "--defer-roll-refresh"]


def _lock_busy(lock, roll) -> bool:
    from negative_space.roll_lock import RollBusyError

    try:
        with lock(roll):
            return False
    except RollBusyError:
        return True


def test_a_deferred_stitch_fails_roll_busy_midrun_without_writing_the_roll(
    work_dir, capsys, tmp_path
):
    """The publish lock is taken after `started` and the compose's progress
    but before the roll's first write, so a busy lock is a clean `ROLL_BUSY`
    failure that recorded nothing."""
    from negative_space.library.db import library_db_path
    from negative_space.roll_lock import exclusive_publish_lock

    roll = make_roll_dir(tmp_path)
    db_before = library_db_path().read_bytes()
    manifest_before = load_roll_manifest(roll).to_dict()

    with exclusive_publish_lock(roll):
        status = main(_deferred_stitch(work_dir, roll))

    assert status == 1
    events, _err = _stdout_events(capsys)
    kinds = [e["event"] for e in events]
    assert kinds[0] == "started"
    assert "progress" in kinds
    assert kinds[-2:] == ["error", "finished"]
    assert events[-2]["code"] == "ROLL_BUSY"
    assert events[-1]["status"] == "failed" and events[-1]["exit_status"] == 1
    assert {"negative_done", "negative_published", "negative_failed"}.isdisjoint(kinds)
    assert library_db_path().read_bytes() == db_before
    assert load_roll_manifest(roll).to_dict() == manifest_before
    assert not list(roll.glob("*.tif"))
    # The compose is kept, so the retry only has to publish.
    assert (work_dir / ".composed" / "negative-01" / "log.npy").is_file()

    assert main(_deferred_stitch(work_dir, roll)) == 0
    events, _err = _stdout_events(capsys)
    kinds = [e["event"] for e in events]
    assert kinds.index("negative_published") < kinds.index("negative_done")
    published = events[kinds.index("negative_published")]
    assert published["negative_id"] and published["output"].endswith(".tif")


def test_a_deferred_stitch_holds_the_locks_it_documents(
    work_dir, capsys, tmp_path, monkeypatch
):
    """Probed from inside the run with real flock contention: the roll lock is
    held shared for the whole command (an exclusive writer or `roll refresh`
    fails, another shared holder does not), the publish lock exclusively
    during the publish section (an export fails) and not at all in the tail."""
    from negative_space import stitch_pipeline
    from negative_space.roll_lock import (
        exclusive_publish_lock,
        exclusive_roll_lock,
        shared_publish_lock,
        shared_roll_lock,
    )

    roll = make_roll_dir(tmp_path)
    probes: dict[str, object] = {}

    def probe(where: str) -> None:
        probes[where] = {
            "exclusive_roll_busy": _lock_busy(exclusive_roll_lock, roll),
            "shared_roll_busy": _lock_busy(shared_roll_lock, roll),
            "exclusive_publish_busy": _lock_busy(exclusive_publish_lock, roll),
            "shared_publish_busy": _lock_busy(shared_publish_lock, roll),
        }

    real_publish = stitch_pipeline._publish_negative

    def publish_probe(**kwargs):
        probe("publish")
        capsys.readouterr()
        probes["refresh_status"] = main(["roll", "refresh", "--roll", str(roll)])
        probes["export_status"] = main(
            ["export", "--roll", str(roll), "--output", str(tmp_path / "export")]
        )
        probes["nested"] = capsys.readouterr().out
        return real_publish(**kwargs)

    real_finish = stitch_pipeline._finish_published

    def finish_probe(*args, **kwargs):
        probe("tail")
        return real_finish(*args, **kwargs)

    monkeypatch.setattr(stitch_pipeline, "_publish_negative", publish_probe)
    monkeypatch.setattr(stitch_pipeline, "_finish_published", finish_probe)

    assert main(_deferred_stitch(work_dir, roll)) == 0

    assert probes["publish"] == {
        "exclusive_roll_busy": True,
        "shared_roll_busy": False,
        "exclusive_publish_busy": True,
        "shared_publish_busy": True,
    }
    assert probes["tail"] == {
        "exclusive_roll_busy": True,
        "shared_roll_busy": False,
        "exclusive_publish_busy": False,
        "shared_publish_busy": False,
    }
    # An exclusive roll writer, and an export, are refused mid-publish.
    assert probes["refresh_status"] == 1
    assert probes["export_status"] == 1
    assert str(probes["nested"]).count('"code":"ROLL_BUSY"') == 2
    # Nothing is held once the command ends.
    assert not _lock_busy(exclusive_roll_lock, roll)
    assert not _lock_busy(exclusive_publish_lock, roll)


@pytest.mark.parametrize(
    "extra",
    [[], ["--negatives", "stitch-negative-01"]],
    ids=["not-deferred", "negatives"],
)
def test_other_stitches_keep_the_exclusive_roll_lock(
    work_dir, capsys, tmp_path, monkeypatch, extra
):
    from negative_space import stitch_pipeline
    from negative_space.roll_lock import (
        exclusive_publish_lock,
        shared_roll_lock,
    )

    roll = make_roll_dir(tmp_path)
    seen: dict[str, object] = {}
    real = stitch_pipeline.run_stitch

    def spy(*args, **kwargs):
        seen["shared_roll_busy"] = _lock_busy(shared_roll_lock, roll)
        seen["publish_lock"] = kwargs.get("publish_lock")
        seen["publish_free"] = not _lock_busy(exclusive_publish_lock, roll)
        return real(*args, **kwargs)

    monkeypatch.setattr(stitch_pipeline, "run_stitch", spy)
    args = ["stitch", "--work", str(work_dir), "--roll", str(roll), *extra]
    if "--negatives" in extra:
        args.append("--defer-roll-refresh")
    main(args)

    assert seen == {
        "shared_roll_busy": True,
        "publish_lock": None,
        "publish_free": True,
    }


def test_export_holds_the_publish_lock_shared_for_its_run(
    capsys, tmp_path, monkeypatch
):
    """A commit's publish section cannot start under a running export, and
    an export cannot start under a publish section."""
    from negative_space import exporter
    from negative_space.roll_lock import exclusive_publish_lock

    roll = make_roll_dir(tmp_path)
    output = tmp_path / "export"

    with exclusive_publish_lock(roll):
        assert main(["export", "--roll", str(roll), "--output", str(output)]) == 1
    events, _err = _stdout_events(capsys)
    assert [e["event"] for e in events] == ["started", "error", "finished"]
    assert events[1]["code"] == "ROLL_BUSY"

    seen: dict[str, bool] = {}
    real = exporter.run_export

    def spy(*args, **kwargs):
        seen["publish_busy"] = _lock_busy(exclusive_publish_lock, roll)
        return real(*args, **kwargs)

    monkeypatch.setattr(exporter, "run_export", spy)
    main(["export", "--roll", str(roll), "--output", str(output)])
    assert seen == {"publish_busy": True}
    assert not _lock_busy(exclusive_publish_lock, roll)


@pytest.mark.parametrize(
    "extra",
    [
        ["--replaces", "a", "--sequence-as", "/tmp/x.NEF"],
        ["--replaces", "a", "--negatives", "b"],
        ["--sequence-as", "/tmp/x.NEF", "--compose-only"],
    ],
)
def test_a_rescan_flag_with_another_target_is_a_usage_error(capsys, extra):
    status = main(["stitch", "--work", "/tmp/w", "--roll", "/tmp/r", *extra])
    assert status == 2
    events, err = _stdout_events(capsys)
    assert events == []
    assert "mutually exclusive" in err
