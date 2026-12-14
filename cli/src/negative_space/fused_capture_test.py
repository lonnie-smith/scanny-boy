"""`prepare --compose-roll`: the fused single-frame (1x1) path.

Tethered capture of one frame used to run `prepare`, `capture check`,
`stitch --compose-only` and `stitch` as four processes, re-reading and
re-hashing the intermediate TIFF at every hop. The fused path keeps the
decoded frame in memory from the prepare to the compose. These tests prove
it changes nothing observable except the redundant I/O: same artifact, same
published negative, same failure and cancellation behaviour.

No real NEFs: a tiny fake NEF carries the EXIF (`fake_nef_support`), the
rawpy-only fields are stubbed, and `raw_decode.decode_raw` returns a small
synthetic frame — the same cut `pipeline_test` makes for its fast tests.
"""

from __future__ import annotations

import datetime
import io
import json
import shutil
import types
from pathlib import Path

import numpy as np
import pytest
import tifffile

from negative_space import (
    capture_check,
    composite,
    hashing,
    metadata,
    raw_decode,
    stitch_pipeline,
)
from negative_space.cancellation import CancellationToken
from negative_space.cli import run_argv
from negative_space.events import Code, EventWriter
from negative_space.fake_nef_support import write_fake_nef
from negative_space.pipeline import run_convert
from negative_space.registration import StitchError
from negative_space.selection import GridSpec
from negative_space.work_dir_support import make_roll_dir

NEF_NAME = "IMG_0001.NEF"
INTERMEDIATE = "IMG_0001.tif"


@pytest.fixture(autouse=True)
def _fast_decode(monkeypatch):
    """A fake NEF's rawpy-only fields, and a small synthetic decode."""
    monkeypatch.setattr(
        metadata,
        "_read_rawpy_fields",
        lambda path: (
            (1.69, 1.0, 1.38, 1.0),
            ((0.7, 0.2, 0.1), (0.3, 0.6, 0.1), (0.1, 0.2, 0.7)),
        ),
    )

    rng = np.random.default_rng(3)
    height, width = 96, 128
    y = np.linspace(0, 60000, height)[:, None]
    x = np.linspace(0, 60000, width)[None, :]
    base = (y + x) / 2
    pixels = np.stack(
        [
            np.clip(base + rng.normal(scale=300, size=(height, width)), 0, 65535),
            np.clip(base * 0.8 + rng.normal(scale=300, size=(height, width)), 0, 65535),
            np.clip(base * 0.6 + rng.normal(scale=300, size=(height, width)), 0, 65535),
        ],
        axis=-1,
    ).astype(np.uint16)

    def _decode(path: Path, **_kwargs) -> raw_decode.DecodedFrame:
        return raw_decode.DecodedFrame(pixels=pixels.copy(), width=width, height=height)

    monkeypatch.setattr(raw_decode, "decode_raw", _decode)
    monkeypatch.setattr(raw_decode, "read_active_size", lambda path: (width, height))


@pytest.fixture
def input_dir(tmp_path) -> Path:
    folder = tmp_path / "in"
    folder.mkdir()
    write_fake_nef(folder / NEF_NAME)
    return folder


def _freeze_time(monkeypatch) -> None:
    """Pin `datetime.now` in the stitch pipeline so two commits of the same
    inputs write byte-identical TIFFs."""

    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 7, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(
        stitch_pipeline,
        "datetime",
        types.SimpleNamespace(datetime=Frozen, UTC=datetime.UTC),
    )


def _run(argv, cancel=None) -> tuple[int, list[dict]]:
    stream = io.StringIO()
    status = run_argv(argv, EventWriter(stream), cancel)
    events = [json.loads(line) for line in stream.getvalue().splitlines() if line]
    return status, events


def _kinds(events) -> list[str]:
    return [e["event"] for e in events]


def _fused_argv(input_dir: Path, work: Path, roll: Path, *extra: str) -> list[str]:
    work.mkdir(exist_ok=True)
    return [
        "prepare",
        "--input",
        str(input_dir),
        "--files",
        NEF_NAME,
        "--grid",
        "1x1",
        "--out",
        str(work),
        "--compose-roll",
        str(roll),
        *extra,
    ]


def _convert(input_dir: Path, work: Path, retain=None):
    work.mkdir(exist_ok=True)
    outcome = run_convert(
        input_dir,
        [NEF_NAME],
        work,
        1,
        run_id="convert",
        emit=lambda event: None,
        grid=GridSpec(across=1, down=1),
        retain_frames=retain,
    )
    assert outcome.status == "complete"
    return outcome


def _artifact_bytes(work: Path) -> dict[str, bytes]:
    folder = work / ".composed" / "negative-01"
    assert folder.is_dir()
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}


def _tif_hash_counter(monkeypatch) -> list[str]:
    """Every `.tif` path handed to `hashing.sha256_file`. All pipeline
    modules call it as `hashing.sha256_file`, so one patch covers them."""
    seen: list[str] = []
    real = hashing.sha256_file

    def counting(path):
        if str(path).endswith(".tif"):
            seen.append(str(path))
        return real(path)

    monkeypatch.setattr(hashing, "sha256_file", counting)
    return seen


def _forbidden(*_args, **_kwargs):
    raise AssertionError("the fused path should not have needed this")


# --- 1. retain_frames --------------------------------------------------------


def test_retain_frames_holds_exactly_the_intermediates_pixels(input_dir, tmp_path):
    retained: dict = {}
    work = tmp_path / "work"
    _convert(input_dir, work, retained)

    assert list(retained) == [INTERMEDIATE]
    on_disk = tifffile.imread(work / INTERMEDIATE)
    assert retained[INTERMEDIATE].dtype == on_disk.dtype == np.uint16
    assert retained[INTERMEDIATE].shape == on_disk.shape
    assert np.array_equal(retained[INTERMEDIATE], on_disk)


# --- 2. artifact equality ----------------------------------------------------


def test_the_fused_compose_writes_a_byte_identical_artifact(input_dir, tmp_path):
    retained: dict = {}
    work_fused = tmp_path / "work"
    _convert(input_dir, work_fused, retained)
    work_plain = tmp_path / "work-plain"
    shutil.copytree(work_fused, work_plain)

    fused_roll = make_roll_dir(tmp_path, "fused-roll")
    plain_roll = make_roll_dir(tmp_path, "plain")

    def compose(work, roll, **kwargs):
        return stitch_pipeline.run_compose(
            work,
            roll,
            run_id="compose-run",
            jobs=1,
            cancel=CancellationToken(),
            emit=lambda event: None,
            **kwargs,
        )

    assert (
        compose(
            work_fused, fused_roll, frames=retained, verify_intermediates=False
        ).status
        == "complete"
    )
    assert retained == {}  # popped once consumed
    assert compose(work_plain, plain_roll).status == "complete"

    fused, plain = _artifact_bytes(work_fused), _artifact_bytes(work_plain)
    assert fused.keys() == plain.keys() and fused
    for name in fused:
        assert fused[name] == plain[name], name


# --- 3 & 4. the CLI: no read-back, one hash ----------------------------------


def test_the_fused_cli_never_reads_the_intermediate_back(
    input_dir, tmp_path, monkeypatch
):
    monkeypatch.setattr(stitch_pipeline, "_read_intermediate", _forbidden)
    roll = make_roll_dir(tmp_path)

    status, events = _run(_fused_argv(input_dir, tmp_path / "work", roll))

    assert status == 0, json.dumps(events)
    kinds = _kinds(events)
    assert kinds.count("started") == 1 and kinds.count("finished") == 1
    assert kinds[0] == "started" and kinds[-1] == "finished"
    assert events[-1]["status"] == "success" and events[-1]["exit_status"] == 0
    checked = [e for e in events if e["event"] == "capture_checked"]
    assert len(checked) == 1 and checked[0]["passed"] is True
    assert kinds.count("negative_composed") == 1
    assert kinds.index("capture_checked") < kinds.index("negative_composed")
    assert len({e["run_id"] for e in events}) == 1


def test_the_fused_cli_hashes_the_intermediate_once(input_dir, tmp_path, monkeypatch):
    seen = _tif_hash_counter(monkeypatch)
    roll = make_roll_dir(tmp_path)

    status, _events = _run(_fused_argv(input_dir, tmp_path / "work", roll))

    assert status == 0
    assert len(seen) == 1, seen


# --- 5. the commit adopts the artifact ---------------------------------------


def _commit(work: Path, roll: Path) -> tuple[int, list[dict]]:
    return _run(
        ["stitch", "--work", str(work), "--roll", str(roll), "--defer-roll-refresh"]
    )


def test_the_commit_adopts_the_fused_artifact_and_matches_the_four_step_path(
    input_dir, tmp_path, monkeypatch
):
    _freeze_time(monkeypatch)
    fused_work = tmp_path / "work"
    fused_roll = make_roll_dir(tmp_path, "fused-roll")
    status, _events = _run(_fused_argv(input_dir, fused_work, fused_roll))
    assert status == 0

    # The four-step reference: the same prepared work folder (the fused run's
    # own, minus its artifact), composed by a plain `--compose-only`.
    plain_work = tmp_path / "work-plain"
    shutil.copytree(fused_work, plain_work, ignore=shutil.ignore_patterns(".composed"))
    plain_roll = make_roll_dir(tmp_path, "plain")
    status, _events = _run(
        [
            "stitch",
            "--work",
            str(plain_work),
            "--roll",
            str(plain_roll),
            "--compose-only",
        ]
    )
    assert status == 0

    # The fused artifact must stand in for the solve and the compose.
    monkeypatch.setattr(stitch_pipeline, "_compose_group", _forbidden)
    monkeypatch.setattr(stitch_pipeline, "compose_negative", _forbidden)
    monkeypatch.setattr(composite, "compose_negative", _forbidden)
    monkeypatch.setattr(stitch_pipeline, "_solve_negative", _forbidden)
    status, events = _commit(fused_work, fused_roll)

    assert status == 0
    kinds = _kinds(events)
    assert kinds.count("negative_published") == 1
    assert "negative_failed" not in kinds
    assert not [
        e
        for e in events
        if e["event"] == "warning" and e["code"] == Code.COMPOSE_ARTIFACT_STALE.value
    ]

    # The reference commit adopts its own artifact the same way.
    status, _events = _commit(plain_work, plain_roll)
    assert status == 0

    fused_tifs = sorted(fused_roll.glob("*.tif"))
    plain_tifs = sorted(plain_roll.glob("*.tif"))
    assert len(fused_tifs) == len(plain_tifs) == 1
    assert fused_tifs[0].read_bytes() == plain_tifs[0].read_bytes()


# --- 6. a failed check -------------------------------------------------------


def test_a_failed_check_exits_1_and_never_composes(input_dir, tmp_path, monkeypatch):
    def failing_solve(*_args, **_kwargs):
        raise StitchError(Code.STITCH_UNDERCONSTRAINED, "the frames do not constrain")

    monkeypatch.setattr(stitch_pipeline, "_solve_negative", failing_solve)
    monkeypatch.setattr(stitch_pipeline, "run_compose", _forbidden)
    roll = make_roll_dir(tmp_path)

    status, events = _run(_fused_argv(input_dir, tmp_path / "work", roll))

    assert status == 1
    kinds = _kinds(events)
    checked = [e for e in events if e["event"] == "capture_checked"]
    assert len(checked) == 1 and checked[0]["passed"] is False
    assert "negative_composed" not in kinds
    assert kinds[0] == "started" and kinds[-1] == "finished"
    assert events[-1]["status"] == "failed" and events[-1]["exit_status"] == 1
    assert not (tmp_path / "work" / ".composed").exists()


# --- 7. cancellation ---------------------------------------------------------


def test_a_cancel_after_the_check_exits_143_without_composing(
    input_dir, tmp_path, monkeypatch
):
    token = CancellationToken()
    real_check = capture_check.run_capture_check

    def check_then_cancel(*args, **kwargs):
        outcome = real_check(*args, **kwargs)
        token.cancel()
        return outcome

    monkeypatch.setattr(capture_check, "run_capture_check", check_then_cancel)
    roll = make_roll_dir(tmp_path)

    status, events = _run(_fused_argv(input_dir, tmp_path / "work", roll), token)

    assert status == 143
    kinds = _kinds(events)
    assert "negative_composed" not in kinds
    assert events[-1]["event"] == "finished"
    assert events[-1]["status"] == "cancelled" and events[-1]["exit_status"] == 143
    assert not (tmp_path / "work" / ".composed" / "negative-01" / "log.npy").exists()
