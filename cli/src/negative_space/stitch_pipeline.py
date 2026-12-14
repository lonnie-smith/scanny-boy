"""The `stitch` command: read a work directory's Phase 1 intermediates and
publish one stitched TIFF per negative into the output folder.

The order of operations below is not negotiable: each step protects the
next, and a negative's failure, cancellation, and cleanup rules follow
Phase 1's group-failure rule.

Every negative's layout is solved *before* the disk check, because the
free-space formula needs `canvas_width x canvas_height` and a canvas does
not exist until its layout is solved. Solving is cheap next to compositing
and allocates nothing canvas-sized, so the guard still runs before
anything large is written or allocated.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import datetime
import hashlib
import json
import math
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import tifffile
import tifftools
from tifftools.constants import Tag

from negative_space import auto_crop as auto_crop_module
from negative_space import (
    auto_neutral,
    compose_artifact,
    concurrency,
    deband,
    disk_check,
    film_base,
    hashing,
    highlight_lock,
    previews,
    registration,
    scratches,
    tiff_exif,
)
from negative_space import composite as composite_module
from negative_space import layout as layout_module
from negative_space.apply_metadata import (
    ApplyMetadataFailure,
    rewrite_date_time_original,
)
from negative_space.auto_rotate import estimate_rotation
from negative_space.cancellation import CancellationToken, CancelledError
from negative_space.catalogue import read_capture_timestamp
from negative_space.composite import (
    FILL_COLOR,
    GAIN_DRIFT_WARN,
    MAX_OVERLAP_MAD,
    MIN_GAIN_OVERLAP_PX,
    ComposedNegative,
    check_memory_budget,
    check_output_size,
    compose_negative,
    composite,
    estimate_peak_bytes,
    finish_negative,
)
from negative_space.detection import (
    DETECTION_LONG_EDGE,
    USE_CLAHE,
    build_detection_image,
)
from negative_space.events import (
    Code,
    EditRecorded,
    ErrorEvent,
    MetadataApplied,
    MetadataSkipped,
    NegativeComposed,
    NegativeDone,
    NegativeFailed,
    NegativePublished,
    PipelineStep,
    Progress,
    Stage,
    WarningEvent,
)
from negative_space.icc_profile import (
    load_icc_profile,
    profile_record,
    published_profile_kind,
)
from negative_space.layout import (
    MAX_GLOBAL_RMS_PX,
    RMS_WEIGHT_FLOOR_PX,
    STRIP_SPREAD_RATIO,
    Layout,
    largest_valid_rect,
    solve_layout,
)
from negative_space.library import repo
from negative_space.manifest import (
    MANIFEST_FILENAME,
    BadManifestError,
    GroupRecord,
    Manifest,
    load_manifest,
)
from negative_space.normalization import (
    ANALYSIS_BLOCK_PX,
    ANALYSIS_PASSTHROUGH_PX,
    FILM_EXTENT_MIN_REGION_FRACTION,
    HEADROOM_CLIP_WARN_FRACTION,
    NORMALIZED_FILL,
    Bounds,
    FilmKind,
    Rebate,
)
from negative_space.output_folder import (
    ROLL_RULES,
    OutputFolderError,
    apply_recovery_cleanup,
    plan_rerun,
    staging_dir_path,
    validate_writable,
)
from negative_space.rectification_fit import (
    MAX_WEIGHT_EXCURSION,
    MIN_ACCEPTED_PAIRS,
    MIN_RELATIVE_IMPROVEMENT,
    fit_rectification,
)
from negative_space.registration import (
    DETECTOR,
    MAX_PAIR_RMS_PX,
    MIN_PAIR_INLIER_RATIO,
    MIN_PAIR_INLIERS,
    RANSAC_REPROJ_PX,
    RATIO_TEST,
    SCALE_DRIFT_FAIL,
    SCALE_DRIFT_WARN,
    PairResult,
    Rectification,
    StitchError,
    detect_features,
    register_pair,
)
from negative_space.roll_manifest import (
    ROLL_MANIFEST_FORMAT_VERSION,
    ROLL_PROFILE_PROCESSING_PARAMS_KEYS,
    ROLL_PROFILE_STITCH_PARAMS_KEYS,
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
    estimate_roll_manifest_size,
    format_negative_id,
    load_roll_manifest,
    merge_sources,
    mutate_roll_manifest,
)
from negative_space.selection import GridSpec
from negative_space.stitched_tiff import stitched_image_description, write_stitched_tiff
from negative_space.tiff_writer import BaseTiffTags, software_tag_value

EmitFn = Any

# The stitch-stage free-space formula.
_DISK_HEADROOM = 1.05
_DISK_SAFETY_MARGIN = 1.20

# Progress steps this stage emits, as `PipelineStep` values. Per frame:
# load, detect (solving) and warp (compositing). Per negative: match, solve
# (solving), blend, normalize (the analysis pass fused into the encode) and
# write_stitched (compositing). `run`'s combined span is a separate
# concern; these are the concrete step boundaries that actually occur here.
_STEPS_PER_FRAME = 3
_STEPS_PER_NEGATIVE = 5


@dataclasses.dataclass(frozen=True)
class StitchOutcome:
    status: str  # "complete" | "partial" | "cancelled"
    published: list[str]
    failed: list[str]


@dataclasses.dataclass
class _SolvedNegative:
    """One negative after the solving phase: either a layout ready to
    composite, or the failure that stopped it. Held for every negative so
    the disk check can see every canvas before anything is written."""

    group: GroupRecord
    record: NegativeRecord
    pairs: list[PairResult]
    # The fitted rig-tilt rectification, or None when the fit was rejected.
    # When present, the layout and the composite work in rectified space.
    rectification: Rectification | None = None
    # Covered negatives this run removes when this group publishes: records
    # dropped from the manifest, TIFFs unlinked best-effort.
    covered_to_remove: list[NegativeRecord] = dataclasses.field(default_factory=list)
    layout: Layout | None = None
    frame_size: tuple[int, int] | None = None  # (height, width)
    ca_maps: dict | None = None  # profile CA object, "maps" mode only
    failure: tuple[Code, str] | None = None
    # A re-scan's (`stitch --replaces`): the output name of the negative it
    # takes over, which this one publishes under. The record keeps its own
    # provisional `expected_output` until the publish transaction, so a
    # pending or failed re-scan never claims -- and recovery cleanup never
    # deletes -- the old negative's file.
    takes_over_name: str | None = None
    # The rebate-squaring angle `auto_rotate.estimate_rotation` measured on
    # this negative's composite — set at publish when the negative is new
    # this run and auto-rotation is enabled. The op it seeds is appended
    # right after the publish's manifest write, so `sync_previews` renders
    # the net transform that already includes it.
    auto_rotation_deg: float | None = None
    # Set when a valid compose artifact (`stitch --compose-only`) stood in
    # for this negative's solve *and* its roll-independent compose: the
    # composed canvas and the analysis region the solve products imply.
    # `_composite_and_publish` then runs only `finish_negative`.
    composed: ComposedNegative | None = None
    valid_rect: tuple[int, int, int, int] | None = None
    # Set when this process composed the artifact itself, ahead of the
    # publish lock: the compose's progress steps are already spent, so
    # neither the adoption nor the finish advances them again.
    compose_progress_spent: bool = False


@dataclasses.dataclass(frozen=True)
class _CropSeed:
    """One negative's auto-crop assignment (docs/AUTO_CROP_PLAN.md §4.4).

    `ratio` is `None` when the roll has no usable film format: the negative
    only records `no_format`. `adopted` marks a negative this run re-stitches
    in place whose latest crop is still the app's own guess; then `flipped`
    and `fine_angle_deg` carry the rotation state the crop is measured under
    (rotation is never reseeded there). Both are unused for a new negative,
    which is measured under the rotation seeded in the same publish."""

    ratio: float | None
    preset: str | None
    adopted: bool = False
    flipped: bool = False
    fine_angle_deg: float = 0.0


def _crop_seed_for(
    out_dir: Path,
    record: NegativeRecord,
    *,
    is_new: bool,
    ratio: float | None,
    preset: str | None,
) -> _CropSeed | None:
    """Whether this negative gets an auto crop, and under what state.

    A new negative always does. An adopted one does only when its latest
    `crop` op carries `source: "auto"`: a user's crop is never touched, and
    "no crop" on an adopted negative means the user cleared it (or auto-crop
    was off when it was first stitched) — either way not the app's to fill
    in. The op is read from the log, not from `net_edit_state`: a stale
    crop has no live state, but its op is still there."""
    if is_new:
        return _CropSeed(ratio=ratio, preset=preset)
    latest_source = None
    for edit in reversed(repo.edits_for(out_dir, record.negative_id)):
        if edit["op"] == repo.CROP_OP:
            latest_source = (edit["params"] or {}).get("source")
            break
    if latest_source != "auto":
        return None
    state = repo.net_edit_state(out_dir, record.negative_id)
    return _CropSeed(
        ratio=ratio,
        preset=preset,
        adopted=True,
        flipped=state.flipped,
        fine_angle_deg=state.fine_angle_deg,
    )


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat() + "Z"


def _intermediate_name(member: str) -> str:
    """Phase 1 names each intermediate after its source frame, so this maps a
    group member back to the file `convert` wrote for it.

    Not the published name: that comes from
    `roll_manifest.allocate_output_name`, the only place a published name
    is chosen."""
    return f"{Path(member).stem}.tif"


def _stitch_params(profile=None) -> dict[str, Any]:
    """The roll manifest records the stitch parameters and every threshold
    in force, so a file can be interpreted, and its thresholds revisited,
    without knowing which build wrote it.

    With a calibrated profile, the `geometry` bucket carries the profile
    id, the geometry object, and — only in "maps" mode — the chromatic
    aberration object. It is absent, not null, when the profile carries no
    geometry, so a geometry-free profile compares equal to a pre-geometry
    roll."""
    params: dict[str, Any] = {
        "detection_long_edge": DETECTION_LONG_EDGE,
        "use_clahe": USE_CLAHE,
        # `_CLAHE_RETRY_CODES`: whether to fall back to CLAHE for a negative
        # a same-parameters run would otherwise fail (a fixed policy, so it
        # belongs beside `use_clahe` here; which negatives actually needed it
        # is recorded per-negative as `used_clahe_fallback`, not here).
        "clahe_fallback_enabled": not USE_CLAHE,
        # The detection images the fallback tries, in order, after the plain
        # pass. A non-invariant entry (`ROLL_PROFILE_STITCH_PARAMS_KEYS`):
        # it only decides how a negative that would otherwise fail is
        # retried, so it is refreshed by every run rather than failing a
        # roll stitched before the log pass existed.
        "clahe_fallback_passes": ["linear", "log"],
        "detector": DETECTOR,
        "ratio_test": RATIO_TEST,
        "ransac_reproj_px": RANSAC_REPROJ_PX,
        "min_pair_inliers": MIN_PAIR_INLIERS,
        "min_pair_inlier_ratio": MIN_PAIR_INLIER_RATIO,
        "max_pair_rms_px": MAX_PAIR_RMS_PX,
        "scale_drift_warn": SCALE_DRIFT_WARN,
        "scale_drift_fail": SCALE_DRIFT_FAIL,
        "max_overlap_mad": MAX_OVERLAP_MAD,
        # Measured against uncorrected overlaps; now gates the post-gain
        # residual and is pending re-measurement at a user gate
        # (composite.py's module docstring).
        "max_overlap_mad_semantics": "post-gain-residual",
        "min_gain_overlap_px": MIN_GAIN_OVERLAP_PX,
        "gain_drift_warn": GAIN_DRIFT_WARN,
        "max_global_rms_px": MAX_GLOBAL_RMS_PX,
        "strip_spread_ratio": STRIP_SPREAD_RATIO,
        # The grid regularity gates, landed here so `_stitch_params` lands
        # once. Unmeasured starting values, pending a user gate (layout.py's
        # comment).
        "grid_pitch_ratio_min": layout_module.GRID_PITCH_RATIO_MIN,
        "grid_alignment_ratio_max": layout_module.GRID_ALIGNMENT_RATIO_MAX,
        # The separable (grid) feather's floor as a fraction of full
        # weight, likewise unmeasured. Unused until Chunk G-4 wires the
        # two-axis path up.
        "feather_floor_fraction": composite_module._FEATHER_FLOOR_FRACTION,
        # Distinguishes a manifest written before the layout model became a
        # similarity (implicitly rigid, scale forced to 1) from one written
        # after, without consulting the build.
        "layout_model": "similarity",
        # How the layout's three linear solves weight each pairwise row.
        "layout_row_weight": "sqrt(inliers)/rms",
        "rms_weight_floor_px": RMS_WEIGHT_FLOOR_PX,
        # The joint nonlinear refinement run after the linear solves
        # (layout.py stage 3): same similarity model, minimising global_rms
        # itself, falling back to the linear placements unless it strictly
        # improves it. It moves every placement, so it is a roll invariant.
        "layout_refinement": layout_module.LAYOUT_REFINEMENT,
        "layout_refinement_loss": layout_module.REFINEMENT_LOSS,
        "interpolation": "INTER_LANCZOS4",
        "mask_erode_px": composite_module.MASK_ERODE_PX,
        "memory_safety_factor": composite_module.MEMORY_SAFETY_FACTOR,
        "fill_color": list(FILL_COLOR),
        "feather": composite_module.FEATHER,
        # The exponent narrowing the feather's crossfade to a band around
        # the overlap midline. Unmeasured starting value, pending a user
        # gate.
        "feather_exponent": composite_module.FEATHER_EXPONENT,
        # The rig-tilt rectification in force: the model name is fixed
        # policy; whether a given negative actually carried a correction is
        # that negative's own `rectification` block.
        "rectification_model": "global-2-param",
        "rectification_min_accepted_pairs": MIN_ACCEPTED_PAIRS,
        "rectification_min_improvement": MIN_RELATIVE_IMPROVEMENT,
        "rectification_max_excursion": MAX_WEIGHT_EXCURSION,
        # REBATE_ANCHORING §2.5: the film-base measurement's constants.
        # No forward shim is needed (§9): rolls stitched before this feature
        # are invalidated, so no stored stitch_params without a film_base
        # key is ever compared against a fresh one.
        "film_base": film_base.build_params(),
        # The auto-crop detector's constants: a non-invariant entry
        # (`ROLL_PROFILE_STITCH_PARAMS_KEYS`), refreshed by every run, so it
        # never fails a roll stitched before it existed and never locks a
        # roll to one build's provisional thresholds.
        "auto_crop": auto_crop_module.build_params(),
    }
    if profile is not None and profile.geometry is not None:
        bucket: dict[str, Any] = {
            "profile_id": profile.profile_id,
            "geometry": profile.geometry,
        }
        ca = profile.chromatic_aberration
        if ca is not None and ca.get("mode") == "maps":
            bucket["chromatic_aberration"] = ca
        params["geometry"] = bucket
    return params


class _StitchProgress:
    """Counts emitted stitch steps. Single-threaded: feature detection runs
    on a pool, but only the parent thread advances progress, so unlike
    Phase 1's `_ProgressReporter` this needs no lock."""

    def __init__(self, *, total: int, emit: EmitFn, run_id: str) -> None:
        self._total = total
        self._emit = emit
        self._run_id = run_id
        self._completed = 0

    def advance(self, source_index: int, step: PipelineStep) -> None:
        self._completed += 1
        self._emit(
            Progress(
                run_id=self._run_id,
                source_index=source_index,
                step=step,
                completed=min(self._completed, self._total),
                total=self._total,
                stage=Stage.STITCH,
            )
        )


def _read_intermediate(path: Path) -> np.ndarray:
    return tifffile.imread(path)


def _read_intermediate_size(path: Path) -> tuple[int, int]:
    """`(height, width)` from the TIFF header alone, without decoding any
    pixels — the disk and memory guards need dimensions before they can
    afford to load a frame."""
    with tifffile.TiffFile(path) as tf:
        page = tf.pages[0]
        return int(page.imagelength), int(page.imagewidth)


def _rational(value: Any) -> Fraction:
    return Fraction(int(value[0]), int(value[1]))


def _read_curated_exif(
    path: Path,
) -> tuple[tiff_exif.NestedExifFields, str | None, str | None]:
    """Read back the curated EXIF Phase 1 wrote into one intermediate,
    plus its `Make`/`Model`.

    Section 3.11: curated EXIF comes from the negative's first frame in
    canonical order, and the synthetic `DateTimeOriginal` is the one
    Phase 1 computed for that frame. That value lives in the intermediate
    itself and nowhere else — the work manifest's `curated_metadata`
    carries the exposure settings but no per-frame timestamp — so the
    frame's own file is the authoritative source.
    """
    info = tifftools.read_tiff(str(path))
    ifd0 = info["ifds"][0]["tags"]
    exif = info["ifds"][0]["tags"][Tag.ExifIFD.value]["ifds"][0][0]["tags"]

    def ascii_tag(tags: dict, code: int) -> str | None:
        entry = tags.get(code)
        return None if entry is None else str(entry["data"])

    date_text = ascii_tag(exif, tiff_exif.DATE_TIME_ORIGINAL)
    if date_text is None:
        raise StitchError(
            Code.INTERMEDIATE_CHANGED,
            f"{path.name} has no DateTimeOriginal; it was not written by this program",
        )
    date_time_original = datetime.datetime.strptime(  # noqa: DTZ007
        date_text, "%Y:%m:%d %H:%M:%S"
    )
    subsec = ascii_tag(exif, tiff_exif.SUBSEC_TIME_ORIGINAL)
    if subsec:
        # `film_date.format_subsec` writes the fractional digits with
        # trailing zeros stripped, so "45" means 450000 microseconds.
        date_time_original = date_time_original.replace(
            microsecond=int(subsec.ljust(6, "0"))
        )

    fields = tiff_exif.NestedExifFields(
        date_time_original=date_time_original,
        exposure_time=_rational(exif[tiff_exif.EXPOSURE_TIME]["data"]),
        f_number=_rational(exif[tiff_exif.F_NUMBER]["data"]),
        iso=int(exif[tiff_exif.PHOTOGRAPHIC_SENSITIVITY]["data"][0]),
        focal_length=_rational(exif[tiff_exif.FOCAL_LENGTH]["data"]),
        lens_model=ascii_tag(exif, tiff_exif.LENS_MODEL),
        date_time_digitized=ascii_tag(exif, tiff_exif.DATE_TIME_DIGITIZED),
        subsec_time_digitized=ascii_tag(exif, tiff_exif.SUBSEC_TIME_DIGITIZED),
        offset_time_digitized=ascii_tag(exif, tiff_exif.OFFSET_TIME_DIGITIZED),
    )
    return (
        fields,
        ascii_tag(ifd0, Tag.Make.value),
        ascii_tag(ifd0, Tag.Model.value),
    )


def _verify_intermediates(work_dir: Path, group: GroupRecord) -> None:
    """Step 4: every intermediate exists and still matches the work
    manifest's size and SHA-256. Phase 1 requires exactly this, and it is
    the one guarantee the `--allow-partial` amendment does not relax."""
    for output in group.outputs:
        path = work_dir / output.name
        if not path.exists():
            raise StitchError(
                Code.INTERMEDIATE_MISSING,
                f"{output.name} is named by the work manifest but is not in {work_dir}",
            )
        size = path.stat().st_size
        if size != output.size:
            raise StitchError(
                Code.INTERMEDIATE_CHANGED,
                f"{output.name} is {size} bytes, but the work manifest records "
                f"{output.size}",
            )
        digest = hashing.sha256_file(path)
        if digest != output.sha256:
            raise StitchError(
                Code.INTERMEDIATE_CHANGED,
                f"{output.name} does not match the SHA-256 recorded in the work manifest",
            )


def _intermediate_paths(work_dir: Path, group: GroupRecord) -> list[Path]:
    """The group's intermediates in canonical member order. Phase 1 names
    each output after its source frame, so this is `group.members` mapped
    through the same rule."""
    by_name = {output.name: work_dir / output.name for output in group.outputs}
    return [by_name[_intermediate_name(member)] for member in group.members]


def _film_kind_from_manifest(roll: RollManifest) -> FilmKind:
    """The roll's film kind, read from the manifest set at `roll init`.

    Legacy rolls that already have runs but no `film` block predate explicit
    film kind and are treated as frozen colour. An unseeded roll with no
    `film` block cannot be stitched — create a new roll with `--film-kind`.
    """
    if roll.film is not None and roll.film.get("kind") is not None:
        return FilmKind(roll.film["kind"])
    if roll.runs:
        return FilmKind.COLOUR
    raise StitchError(
        Code.FILM_KIND_REQUIRED,
        "this roll has no film kind; choose colour or monochrome on the "
        "Add Scans stage, or run `roll set-film-kind`",
    )


def _detect_all(
    paths: list[Path],
    workers: int,
    cancel: CancellationToken,
    *,
    use_clahe: bool,
    log_encode: bool = False,
) -> list[registration.FrameFeatures]:
    """Build every frame's detection image and detect its features.

    Each frame's full-resolution pixels are released as soon as its
    detection image exists, so peak residency here is one intermediate,
    not the whole negative — `jobs` bounds this step and nothing else.
    """

    def one(path: Path) -> registration.FrameFeatures:
        cancel.raise_if_cancelled()
        pixels = _read_intermediate(path)
        detection = build_detection_image(
            pixels,
            long_edge=DETECTION_LONG_EDGE,
            clahe=use_clahe,
            log_encode=log_encode,
        )
        del pixels
        return detect_features(detection, name=path.name)

    if workers <= 1:
        return [one(path) for path in paths]

    pool = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="negative-space-detect"
    )
    try:
        return list(pool.map(one, paths))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


# Failures caused by too few or too poorly-distributed feature matches —
# exactly what a second pass with more local contrast can fix. Canvas-size
# and memory failures (`STITCH_OUTPUT_TOO_LARGE`, `INSUFFICIENT_MEMORY`) are
# not in this set: a sharper detection image does not change a canvas that
# is already too big to write.
_CLAHE_RETRY_CODES = frozenset(
    {Code.STITCH_UNDERCONSTRAINED, Code.STITCH_RESIDUAL_TOO_HIGH}
)


def _solve_negative(
    work_dir: Path,
    entry: _SolvedNegative,
    *,
    grid: GridSpec | None,
    workers: int,
    cancel: CancellationToken,
    progress: _StitchProgress,
    source_index: int,
    on_warning,
    profile=None,
) -> tuple[Layout, tuple[int, int], dict | None]:
    """Detection, registration, and the global solve for one negative.

    A plain pass first. If it leaves the pair graph disconnected or too far
    off (`_CLAHE_RETRY_CODES`), retry with CLAHE; if that fails the same
    way, retry once more with CLAHE on a log-encoded detection image (see
    `build_detection_image`). The log pass rescues dense negatives whose
    low-texture frames give the linear image almost no features — a pass
    that only runs once both others have failed, so it can change no
    negative the first two already stitch. Raises `StitchError` for
    anything that still fails after that.

    Every progress step this negative is budgeted for
    (`_STEPS_PER_FRAME`/`_STEPS_PER_NEGATIVE`) is spent on the first attempt;
    a retry solves again silently, with no further `Progress` events, so a
    negative needing one does not overrun the run's declared step total.
    """
    group = entry.group
    paths = _intermediate_paths(work_dir, group)
    frame_size = _read_intermediate_size(paths[0])

    def attempt(*, use_clahe: bool, log_encode: bool, budgeted: bool):
        return _attempt_solve(
            group,
            entry,
            paths,
            frame_size,
            grid=grid,
            use_clahe=use_clahe,
            log_encode=log_encode,
            workers=workers,
            cancel=cancel,
            progress=progress if budgeted else None,
            source_index=source_index,
            on_warning=on_warning,
            profile=profile,
        )

    try:
        return attempt(use_clahe=USE_CLAHE, log_encode=False, budgeted=True)
    except StitchError as exc:
        if exc.code not in _CLAHE_RETRY_CODES or USE_CLAHE:
            raise
        entry.record.used_clahe_fallback = True
        on_warning(
            Code.STITCH_CLAHE_FALLBACK_USED,
            f"{group.group_id}: {exc.code.value} on the first pass; retrying "
            f"registration with CLAHE contrast enhancement",
        )
    try:
        return attempt(use_clahe=True, log_encode=False, budgeted=False)
    except StitchError as exc:
        if exc.code not in _CLAHE_RETRY_CODES:
            raise
        on_warning(
            Code.STITCH_CLAHE_FALLBACK_USED,
            f"{group.group_id}: {exc.code.value} with CLAHE too; retrying "
            f"registration with CLAHE on a log-encoded detection image",
        )
    return attempt(use_clahe=True, log_encode=True, budgeted=False)


def _attempt_solve(
    group: GroupRecord,
    entry: _SolvedNegative,
    paths: list[Path],
    frame_size: tuple[int, int],
    *,
    grid: GridSpec | None,
    use_clahe: bool,
    log_encode: bool = False,
    workers: int,
    cancel: CancellationToken,
    progress: _StitchProgress | None,
    source_index: int,
    on_warning,
    profile=None,
) -> tuple[Layout, tuple[int, int], dict | None]:
    """One pass of detection, registration, and the global solve, at a fixed
    `use_clahe` and `log_encode`. Raises `StitchError` for anything that fails the negative.

    Writes the pairs it computes onto `entry` before any gate can raise, so
    a negative that fails still records its per-pair metrics: those
    numbers are exactly what a reader needs to see *why* it failed.
    `progress` is `None` on a CLAHE retry, which spends no further budget.

    With a calibrated profile, matched points are undistorted before RANSAC
    and the memory estimate includes the band-map terms. Registration runs
    twice when the rig-tilt rectification is accepted: pass 1 as always,
    the fit on pass 1's accepted pairs, then pass 2
    re-registers every pair with the rectifier composed into the
    undistorter's slot, so the gates, the layout, and the composite all
    work in rectified space under the model that actually fits them. Pass 2
    re-runs the ratio test and RANSAC per pair — detection is not repeated
    — and rides inside the existing MATCH step budget."""
    if progress is not None:
        for _ in paths:
            progress.advance(source_index, PipelineStep.LOAD)

    undistorter = None
    geometry = None
    ca_maps = None
    if profile is not None and profile.geometry is not None:
        geometry = profile.geometry
        undistorter = registration.undistorter_from_geometry(geometry)
        ca = profile.chromatic_aberration
        if ca is not None and ca.get("mode") == "maps":
            ca_maps = ca

    # A single frame has no pair to register, so its features would be built
    # and thrown away: the 2000 px detection image, CLAHE and the detector
    # are the costliest no-op of a 1x1 scan. The pair list below is empty
    # either way, so everything downstream is unchanged.
    features = (
        []
        if len(paths) == 1
        else _detect_all(
            paths, workers, cancel, use_clahe=use_clahe, log_encode=log_encode
        )
    )
    if progress is not None:
        for _ in paths:
            progress.advance(source_index, PipelineStep.DETECT)
    cancel.raise_if_cancelled()

    def register_all(point_map) -> list[PairResult]:
        return [
            register_pair(features[i], features[j], point_map)
            for i in range(len(features))
            for j in range(i + 1, len(features))
        ]

    pairs = register_all(undistorter)
    entry.pairs = pairs
    cancel.raise_if_cancelled()

    rectification = fit_rectification(pairs, frame_size)
    entry.rectification = rectification
    if rectification is not None:
        record_rectification(entry.record, rectification)

        def undistort_then_rectify(points: np.ndarray) -> np.ndarray:
            undistorted = undistorter(points) if undistorter is not None else points
            return registration.rectify(undistorted, rectification)

        pairs = register_all(undistort_then_rectify)
        entry.pairs = pairs
        cancel.raise_if_cancelled()
    entry.record.pairs = _pair_records(pairs)
    if progress is not None:
        progress.advance(source_index, PipelineStep.MATCH)

    for pair in pairs:
        # With a per-frame scale in the layout solve, `scale_drift` no
        # longer means "this pair should have been scale 1" — it reports
        # how much magnification the pair
        # carries, still gated at SCALE_DRIFT_WARN/FAIL because film cannot
        # plausibly carry more than that between two frames of one strip.
        if pair.accepted and pair.scale_drift > SCALE_DRIFT_WARN:
            on_warning(
                Code.STITCH_SCALE_DRIFT,
                f"{group.group_id}: pair {pair.a}-{pair.b} carries "
                f"{pair.scale_drift:.5f} magnification, exceeding the "
                f"plausible-fit bound {SCALE_DRIFT_WARN}",
            )

    names = [path.name for path in paths]
    layout = solve_layout(names, frame_size, pairs, rectification, grid=grid)
    # The solved cell assignment and regularity measures are recorded from
    # geometry alone.
    entry.record.grid_cells = (
        {name: list(cell) for name, cell in layout.cells.items()}
        if layout.cells is not None
        else None
    )
    entry.record.grid_pitch_ratio = layout.grid_pitch_ratio
    entry.record.grid_alignment_ratio = layout.grid_alignment_ratio
    if progress is not None:
        progress.advance(source_index, PipelineStep.SOLVE)
    cancel.raise_if_cancelled()

    if layout.global_rms_px > MAX_GLOBAL_RMS_PX:
        raise StitchError(
            Code.STITCH_RESIDUAL_TOO_HIGH,
            f"{group.group_id}: global RMS {layout.global_rms_px:.2f}px exceeds "
            f"{MAX_GLOBAL_RMS_PX}px",
        )

    if layout.strip_spread_ratio > STRIP_SPREAD_RATIO and (
        grid is None or grid.is_strip
    ):
        on_warning(
            Code.STITCH_LAYOUT_UNEXPECTED,
            f"{group.group_id}: solved layout is not strip-shaped "
            f"(spread ratio {layout.strip_spread_ratio:.4f} exceeds "
            f"{STRIP_SPREAD_RATIO})",
        )

    if grid is not None and not grid.is_strip:
        # The spread ratio is the wrong question for a grid; the cell
        # assignment and regularity checks are the structural gate instead.
        if layout.cells is None:
            on_warning(
                Code.STITCH_LAYOUT_UNEXPECTED,
                f"{group.group_id}: the solved layout does not match the "
                f"declared {grid.across}x{grid.down} grid — a frame has "
                "drifted into a neighbouring cell's position; the negative "
                "was blended with the isotropic distance transform, which "
                "collapses overlaps at the canvas borders to 50/50 and "
                "smeares misregistration into a curve",
            )
        else:
            worst_pitch = layout.grid_pitch_ratio
            worst_alignment = layout.grid_alignment_ratio
            problems = []
            if (
                worst_pitch is not None
                and worst_pitch < layout_module.GRID_PITCH_RATIO_MIN
            ):
                problems.append(
                    f"cell pitch varies by a factor of {worst_pitch:.3f} "
                    f"(below {layout_module.GRID_PITCH_RATIO_MIN})"
                )
            if (
                worst_alignment is not None
                and worst_alignment > layout_module.GRID_ALIGNMENT_RATIO_MAX
            ):
                problems.append(
                    f"rows and columns are out of alignment by "
                    f"{worst_alignment:.3f} of a cell (above "
                    f"{layout_module.GRID_ALIGNMENT_RATIO_MAX})"
                )
            if problems:
                on_warning(
                    Code.STITCH_LAYOUT_UNEXPECTED,
                    f"{group.group_id}: the solved layout is not a regular "
                    f"{grid.across}x{grid.down} grid: " + "; ".join(problems),
                )

    check_output_size(layout.canvas_size, on_warning=on_warning)
    # `estimate_peak_bytes`'s `frame_bbox_size` is the per-frame bounding box
    # `composite` actually allocates one of per frame — not the canvas. The
    # per-axis max across frames keeps it an upper bound on every frame's
    # box, which is what the `frame_count ×` multiplier assumes (docs/
    # frame_bbox_size).
    boxes = [
        composite_module.frame_bbox(
            placement.matrix(), frame_size[0], frame_size[1], layout.canvas_size
        )
        for placement in layout.placements
    ]
    frame_bbox_size = (max(b[3] for b in boxes), max(b[2] for b in boxes))
    check_memory_budget(
        estimate_peak_bytes(
            layout.canvas_size,
            frame_size,
            frame_bbox_size,
            len(paths),
            geometry=geometry is not None,
            ca_maps=ca_maps is not None,
            rectification=rectification is not None,
        )
    )

    return layout, frame_size, ca_maps


def record_rectification(record: NegativeRecord, rectification: Rectification) -> None:
    """The per-negative `rectification` manifest block: `l` in 1/px about
    `centre`, with the fit's own before/after diagnostics. Interpretable
    without a focal length, like the gauge rule requires."""
    record.rectification = {
        "l": [float(rectification.l[0]), float(rectification.l[1])],
        "centre": [float(rectification.centre[0]), float(rectification.centre[1])],
        "frame_size": [rectification.frame_size[0], rectification.frame_size[1]],
        "rms_before_px": float(rectification.rms_before_px),
        "rms_after_px": float(rectification.rms_after_px),
        "relative_improvement": float(rectification.relative_improvement),
        "pair_count": rectification.pair_count,
    }


def _finite(value: float) -> float:
    """A rejected pair can carry an infinite residual or scale drift, and
    JSON has no way to spell infinity. The roll manifest is a record of what
    happened, so those become the largest finite float rather than being
    dropped — the pair's `accepted: false` is what actually matters, and a
    reader comparing against a threshold still sees "far too large"."""
    return sys.float_info.max if math.isinf(value) else value


def _base_check(roll: RollManifest, rebate: Rebate) -> dict[str, float] | None:
    """REBATE_ANCHORING §6: how this negative's own rebate compares with
    the roll's locked film-base anchor. Recorded whenever both inputs
    exist — the roll has a locked anchor, and this negative's own
    `detect_rebate` fired with an unclipped `base_density` — and read by
    nothing. `level_offset` is the common-mode difference (capture-exposure
    drift across the roll, the quantity §12's deferred level-anchoring
    decision needs); `shape_residual` is the largest per-channel
    disagreement after removing that common mode, the direct measure of
    whether the roll anchor is right. Absent whenever either input is
    missing."""
    block = roll.film_base
    if block is None or not block.get("locked_at"):
        return None
    anchor = block.get("density")
    negative = rebate.base_density
    # A 1-wide (mono) `base_density` cannot be compared with a 3-wide
    # anchor, so it counts as a missing input.
    if (
        not rebate.detected
        or negative is None
        or len(negative) != 3
        or anchor is None
        or len(anchor) != 3
    ):
        return None
    negative_median = float(np.median(negative))
    anchor_median = float(np.median(anchor))
    return {
        "level_offset": negative_median - anchor_median,
        "shape_residual": max(
            abs(
                (negative[channel] - negative_median)
                - (anchor[channel] - anchor_median)
            )
            for channel in range(3)
        ),
    }


def _exposure_matched(
    roll: RollManifest, members: list[str], sources_by_filename: dict | None
) -> bool | None:
    """docs/ROLL_HIGHLIGHT_LOCK.md §3: whether every one of this negative's
    frames shares the base frame's EXIF shutter/aperture/ISO. `None` when
    it cannot be determined (no base exposure recorded, or a member's own
    EXIF was unreadable) — treated the same as `False` by callers (no
    correction), but kept distinct so a caller wanting to skip the warning
    on a plain "unreadable" case can."""
    if sources_by_filename is None or roll.film_base is None:
        return None
    base_exposure = roll.film_base.get("exposure")
    if not base_exposure:
        return None
    base_tuple = (
        base_exposure.get("exposure_time"),
        base_exposure.get("f_number"),
        base_exposure.get("iso"),
    )
    if base_tuple == (None, None, None):
        return None
    for member in members:
        source = sources_by_filename.get(member)
        if source is None:
            return None
        if (source.exposure_time, source.f_number, source.iso) != base_tuple:
            return False
    return True


def _normalization_record(
    result: composite_module.CompositeResult,
    analysis_rect: tuple[int, int, int, int],
    base_check: dict[str, float] | None = None,
) -> dict[str, Any]:
    """The per-negative `normalization` block: the bounds the published
    pixels were stretched with, the recorded-not-acted-on metering, the
    observed pre-clip extrema and headroom clipping, the analysis region,
    the rebate finding (recorded but not yet consumed), and the
    dense-border finding and clamp outcome. `source` names D-4's
    per-negative policy; the clamp is a safety net on top of it, not a
    policy change."""
    bounds = result.bounds
    record: dict[str, Any] = {
        "floors": list(bounds.floors),
        "ceils": list(bounds.ceils),
        "shadow_refs": list(result.shadow_refs),
        # The dense end's same-pixel neutral
        # reference (null when the band held no trustworthy neutrals) and
        # the frame's residual neutral offset (null when there was no
        # estimate). Recorded, read by nothing in the stitch stage; the
        # auto cast solve reads them back.
        "highlight_refs": (
            None if result.highlight_refs is None else list(result.highlight_refs)
        ),
        "neutral_residual": (
            None if result.neutral_residual is None else list(result.neutral_residual)
        ),
        "anchor": result.anchor,
        "textural_range": result.textural_range,
        "analysis_rect": list(analysis_rect),
        "observed_min": list(result.observed_min),
        "observed_max": list(result.observed_max),
        "headroom_clipped_highlights": list(result.headroom_clipped_highlights),
        "headroom_clipped_shadows": list(result.headroom_clipped_shadows),
        "rebate": {
            "detected": result.rebate.detected,
            "mask_fraction": result.rebate.mask_fraction,
            "base_density": (
                None
                if result.rebate.base_density is None
                else list(result.rebate.base_density)
            ),
            "clipped": result.rebate.clipped,
        },
        "dense_border": {
            "detected": result.dense_border.detected,
            "mask_fraction": result.dense_border.mask_fraction,
        },
        # The opaque-holder gate's finding. `threshold` is the absolute log
        # density it fired at, null with nothing withheld -- the anchor and
        # the constant are not recoverable from `mask_fraction`, and they
        # are what a measurement of OPAQUE_MAX_DENSITY_BELOW_BASE would
        # revise.
        "opaque": {
            "detected": result.opaque.detected,
            "mask_fraction": result.opaque.mask_fraction,
            "threshold": result.opaque.threshold,
        },
        # The film-extent pass's finding: where the film's own extent was
        # judged to sit. `insets` is
        # (top, bottom, left, right) in GRID CELLS -- the manifest already
        # records `analysis_block_px`, so pixels are one multiplication
        # away; `analysis_rect` beside it is in canvas pixels.
        "film_extent": {
            "detected": result.film_extent.detected,
            "valley": result.film_extent.valley,
            "lobe_fraction": result.film_extent.lobe_fraction,
            "mask_fraction": result.film_extent.mask_fraction,
            "insets": list(result.film_extent.insets),
            "region_fraction": result.film_extent.region_fraction,
            "convergence_steps": result.film_extent.convergence_steps,
            "rebate_agrees": result.film_extent.rebate_agrees,
        },
        "clamped": result.clamped,
        "source": "per-negative",
    }
    if base_check is not None:
        record["base_check"] = base_check
    if result.unclamped_bounds is not None:
        record["unclamped_floors"] = list(result.unclamped_bounds.floors)
        record["unclamped_ceils"] = list(result.unclamped_bounds.ceils)
    return record


def _locked_base_refs(roll: RollManifest) -> tuple[float, ...] | None:
    """The roll's film-base density for normalization (REBATE_ANCHORING
    §4.3). Present whenever `film_base` carries a `density`; the run gate
    ensures one exists before any pixel work."""
    block = roll.film_base
    if block is None:
        return None
    density = block.get("density")
    if not density:
        return None
    return tuple(float(v) for v in density)


def _reference_bounds(roll: RollManifest) -> list[Bounds]:
    """The clamp's reference population: every already-completed negative
    on the roll whose manifest carries a normalization block — prior runs'
    negatives (the same film, the same processing) plus, as the run
    progresses, the negatives published before the current one. The
    per-negative blocks, not the run aggregate: the aggregate is a single
    point and the clamp needs a spread to measure a MAD against."""
    references = []
    for negative in roll.negatives:
        block = negative.normalization
        if not block or "floors" not in block or "ceils" not in block:
            continue
        references.append(
            Bounds(
                floors=tuple(float(v) for v in block["floors"]),
                ceils=tuple(float(v) for v in block["ceils"]),
            )
        )
    return references


def _normalization_aggregate(
    records: list[NegativeRecord],
) -> dict[str, Any] | None:
    """D-4's run-level aggregate: the per-channel median of the run's
    negatives' bounds. Nothing reads it yet; the data for a
    roll-consistency feature exists from day one."""
    normalization_blocks = [r.normalization for r in records if r.normalization]
    if not normalization_blocks:
        return None

    # Sized to the published channel count — 3 on a
    # colour roll, 1 on a mono roll's collapsed image — read from the
    # first block, since every negative in one run shares the roll's
    # frozen film kind.
    channels = len(normalization_blocks[0]["floors"])

    def channel_medians(key: str) -> list[float]:
        columns = [
            [block[key][ch] for block in normalization_blocks] for ch in range(channels)
        ]
        return [float(np.median(column)) for column in columns]

    return {
        "negative_count": len(normalization_blocks),
        "floors": channel_medians("floors"),
        "ceils": channel_medians("ceils"),
        "source": "run-median",
    }


def _pair_records(pairs: list[PairResult]) -> list[PairRecord]:
    return [
        PairRecord(
            a=pair.a,
            b=pair.b,
            inliers=pair.inliers,
            good_matches=pair.good_matches,
            inlier_ratio=pair.inlier_ratio,
            rms_residual_px=_finite(pair.rms_residual_px),
            scale_drift=_finite(pair.scale_drift),
            overlap_fraction=pair.overlap_fraction,
            overlap_mad=pair.overlap_mad,
            overlap_mad_pregain=pair.overlap_mad_pregain,
            accepted=pair.accepted,
        )
        for pair in pairs
    ]


def _required_free_bytes(canvases: list[tuple[int, int]], manifest_size: int) -> int:
    """Section 3.8's stitch-stage formula. `S` is computed per negative
    rather than once, because a roll's canvases differ; the lone extra `S`
    covers the one staged file held alongside the finished ones and uses
    the largest canvas, which is the one that could actually be in flight."""
    per_negative = [
        math.ceil(width * height * 3 * 2 * _DISK_HEADROOM) for width, height in canvases
    ]
    largest = max(per_negative, default=0)
    d = max(disk_check.MIB, manifest_size)
    return math.ceil((sum(per_negative) + largest + d) * _DISK_SAFETY_MARGIN)


def _persist[T](
    out_dir: Path,
    roll: RollManifest,
    *,
    records: Sequence[NegativeRecord] = (),
    run: RunRecord | None = None,
    removed: Sequence[str] = (),
    roll_fields: Sequence[str] = (),
    work_sources: list[Any] | None = None,
    finish: Callable[[RollManifest], T] | None = None,
) -> tuple[RollManifest, T | None]:
    """Copy this run's own state from the working copy `roll` into a fresh
    roll, in one transaction (docs/TRANSACTIONAL_WRITES_PLAN.md §4.2).

    Never a snapshot save: anything not named here is whatever the fresh
    roll already holds, so another writer's committed change survives.

    - `records`: each replaces the same-id negative in the fresh roll with a
      deep copy of the working record, or is appended when absent (new
      ones in the working copy's order).
    - `run`: replaces the run with the same `run_id`, or is appended.
    - `removed`: `negative_id`s dropped from the fresh roll.
    - `roll_fields`: roll attributes copied from the working copy.
      `"sources"` is not a copy: the sources are merged in again from
      `work_sources`, keyed by hash, under `run`'s id, exactly as
      `_append_this_run` did.
    - `finish`: runs last on the fresh roll, inside the transaction, for
      state that must be derived from it (the highlight lock). Its result
      is returned.

    The copies are taken before the transaction opens, so the write lock is
    held only for the cheap splice. The working copy is left as it is; it
    stays accurate because the roll lock excludes other stitches.
    """
    record_copies = [copy.deepcopy(r) for r in records]
    working_order = {n.negative_id: i for i, n in enumerate(roll.negatives)}
    run_copy = copy.deepcopy(run) if run is not None else None
    removed_ids = set(removed)
    field_copies = {
        name: copy.deepcopy(getattr(roll, name))
        for name in roll_fields
        if name != "sources"
    }
    merge_run_id = run.run_id if run is not None else None
    merge_work_sources = work_sources if "sources" in roll_fields else None

    def apply(fresh: RollManifest) -> T | None:
        if removed_ids:
            fresh.negatives = [
                n for n in fresh.negatives if n.negative_id not in removed_ids
            ]
        index_by_id = {n.negative_id: i for i, n in enumerate(fresh.negatives)}
        added: list[NegativeRecord] = []
        for record in record_copies:
            position = index_by_id.get(record.negative_id)
            if position is None:
                added.append(record)
            else:
                fresh.negatives[position] = record
        added.sort(key=lambda n: working_order.get(n.negative_id, len(working_order)))
        fresh.negatives.extend(added)
        if run_copy is not None:
            for i, existing in enumerate(fresh.runs):
                if existing.run_id == run_copy.run_id:
                    fresh.runs[i] = run_copy
                    break
            else:
                fresh.runs.append(run_copy)
        for name, value in field_copies.items():
            setattr(fresh, name, value)
        if merge_work_sources is not None and merge_run_id is not None:
            merge_sources(fresh, merge_work_sources, merge_run_id)
        return finish(fresh) if finish is not None else None

    return mutate_roll_manifest(out_dir, apply)


# --- compose: the roll-independent half of a stitch, run ahead of the commit ---

COMPOSE_FORMAT_VERSION = compose_artifact.COMPOSE_FORMAT_VERSION

# Progress steps `stitch --compose-only` spends: per frame load, detect and
# warp; per negative match, solve and blend. (normalize and write_stitched
# belong to the commit.)
_COMPOSE_STEPS_PER_FRAME = 3
_COMPOSE_STEPS_PER_NEGATIVE = 3


class _SolveTrackedRecord(NegativeRecord):
    """A throwaway record that remembers which of its fields were assigned.

    `_solve_negative` writes the solve's findings onto the negative's record
    as it goes (pairs, rectification, grid measures, the CLAHE flag).
    Compose runs the solve on one of these so the artifact can carry exactly
    the fields the solve assigned, however many the solve grows — a field is
    restored on the commit's record if and only if the solve set it, which is
    what makes the artifact path leave the record identical to a plain
    stitch's, including for an adopted record whose old values the solve
    would not have overwritten."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        assigned = self.__dict__.get("_assigned")
        if assigned is not None and name != "_assigned":
            assigned.add(name)

    def assigned_fields(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in sorted(self._assigned)}


def _tracked_record(group: GroupRecord) -> _SolveTrackedRecord:
    record = _SolveTrackedRecord(
        negative_id="compose",
        run_id="compose",
        members=list(group.members),
        expected_output=_intermediate_name(group.members[0]),
        fill_color=FILL_COLOR,
    )
    object.__setattr__(record, "_assigned", set())
    return record


def _compose_fingerprint(
    *,
    work_manifest_sha256: str,
    group: GroupRecord,
    rig_profile_id: str | None,
    profile,
    film_kind: FilmKind,
    roll: RollManifest,
) -> dict[str, Any]:
    """Everything a group's compose artifact was computed from, as the JSON
    object written to `inputs.json`. The writer (`run_compose`) and the
    checker (`run_stitch`) both call this, so they cannot disagree about what
    counts.

    Conservative on purpose: a stale artifact is a lost optimisation, a
    wrongly-accepted one is a wrong result. `compose_negative` does not read
    the auto-rotate or auto-crop settings (they act on the finished image),
    so those are not here; the film-base lock timestamp is not either (it
    moves when the roll's first negative publishes, and means nothing to a
    compose)."""
    film_base_block = roll.film_base or {}
    flat_field_block = roll.flat_field or {}
    density = _locked_base_refs(roll)
    profile_sha256 = None
    if profile is not None:
        profile_sha256 = hashlib.sha256(
            json.dumps(
                dataclasses.asdict(profile), sort_keys=True, default=str
            ).encode()
        ).hexdigest()
    stitch_params_sha256 = hashlib.sha256(
        json.dumps(_stitch_params(profile), sort_keys=True, default=str).encode()
    ).hexdigest()
    return {
        "compose_format_version": COMPOSE_FORMAT_VERSION,
        "negative_space_version": software_tag_value(),
        "work_manifest_sha256": work_manifest_sha256,
        "group_id": group.group_id,
        "members": list(group.members),
        "rig_profile_id": rig_profile_id,
        "rig_profile_sha256": profile_sha256,
        # Every threshold and constant the solve and the warp run under.
        "stitch_params_sha256": stitch_params_sha256,
        "film_kind": film_kind.value,
        "film_base_source_sha256": film_base_block.get("source_sha256"),
        "film_base_density": None if density is None else list(density),
        "flat_field_gain_map_sha256": flat_field_block.get("gain_map_sha256"),
    }


def _compose_kwargs(
    entry: _SolvedNegative,
    *,
    profile,
    valid_rect: tuple[int, int, int, int],
    base_refs: tuple[float, ...] | None,
    film_kind: FilmKind,
) -> dict[str, Any]:
    """The roll-independent keyword arguments `composite()` and
    `compose_negative()` take, assembled in one place so the plain stitch and
    `stitch --compose-only` cannot drift apart."""
    return {
        "geometry": profile.geometry if profile is not None else None,
        "ca": entry.ca_maps if profile is not None else None,
        "rectification": entry.rectification,
        "region": valid_rect,
        "base_refs": base_refs,
        "film_kind": film_kind,
    }


def _require_roll_ready(roll: RollManifest, film_kind: FilmKind) -> None:
    """The roll-level gates both a stitch and a compose need before any
    pixel work: a manifest new enough for film-base anchoring, and — on a
    colour roll — a film-base reference to anchor to."""
    # REBATE_ANCHORING §9: check the version once, before anything else. A
    # roll whose manifest predates film-base anchoring stays readable,
    # editable and exportable, but cannot take new negatives —
    # re-stitching its scans under an anchor its published pixels never
    # had would make the roll internally inconsistent.
    if roll.manifest_format_version < ROLL_MANIFEST_FORMAT_VERSION:
        raise StitchError(
            Code.ROLL_PREDATES_FILM_BASE,
            "this roll was stitched before film-base anchoring; create a "
            "new roll and re-stitch its scans to add more negatives",
        )

    # §3.2 rule 4: a roll with no film-base reference refuses before any
    # pixel work — the user must not wait through ten minutes of stitching
    # to be told the roll has no base frame. A monochrome roll needs none:
    # every consumer of the density (the thin-end colour anchor, the
    # highlight lock, the base check) is a 3-channel measurement that a
    # mono roll's one collapsed channel never reads.
    if roll.film_base is None and film_kind is not FilmKind.MONOCHROME:
        raise StitchError(
            Code.FILM_BASE_REQUIRED,
            "this roll has no film-base reference; add one with the "
            "base-frame field before converting scans "
            "(docs/REBATE_ANCHORING.md)",
        )


def _load_rig_profile(rig_profile_id: str | None, work_dir: Path, groups):
    """The calibration profile, if any: its geometry reaches the stitch
    warp. Raises `StitchError` for an unknown profile or one fitted at other
    frame dimensions."""
    from negative_space import calibration

    if rig_profile_id is None:
        return None
    try:
        profile = repo.load_rig_profile(rig_profile_id)
    except calibration.RigError as exc:
        raise StitchError(exc.code, exc.message) from exc
    if profile.geometry is not None:
        height, width = _read_intermediate_size(
            _intermediate_paths(work_dir, groups[0])[0]
        )
        try:
            calibration.check_geometry_frame_size(profile, width, height)
        except calibration.RigError as exc:
            raise StitchError(exc.code, exc.message) from exc
    return profile


def _adopt_artifact(
    entry: _SolvedNegative,
    loaded: compose_artifact.LoadedArtifact,
    *,
    progress: _StitchProgress,
    source_index: int,
    on_warning,
    advance_progress: bool = True,
) -> None:
    """Stand a valid compose artifact in for the solve: restore the entry's
    solve products and the record fields the solve assigned, replay the
    warnings the solve emitted, and advance the progress steps the solve
    would have spent (unless `advance_progress` is off because this process
    spent them while composing the artifact itself). A failure artifact
    becomes `entry.failure`, to be recorded exactly like a solve failure.

    Everything that can raise (an unknown code string) is converted before
    anything is applied, so a rejected artifact leaves `entry` untouched."""
    products = loaded.products
    warnings = [(Code(code), message) for code, message in products.warnings]
    failure = None
    if loaded.failure is not None:
        failure = (Code(loaded.failure[0]), loaded.failure[1])

    for name, value in products.record_fields.items():
        setattr(entry.record, name, value)
    for code, message in warnings:
        on_warning(code, message)
    if failure is not None:
        entry.failure = failure
        return

    entry.pairs = products.pairs
    entry.rectification = products.rectification
    entry.layout = products.layout
    entry.frame_size = products.frame_size
    entry.ca_maps = products.ca_maps
    entry.valid_rect = products.valid_rect
    entry.composed = loaded.composed
    if not advance_progress:
        return
    members = len(entry.group.members)
    for step in (PipelineStep.LOAD, PipelineStep.DETECT):
        for _ in range(members):
            progress.advance(source_index, step)
    progress.advance(source_index, PipelineStep.MATCH)
    progress.advance(source_index, PipelineStep.SOLVE)


@dataclasses.dataclass
class _GroupCompose:
    """What `_compose_group` did for one group.

    `composed`: the artifact is on disk (`width`, `height`, `artifact_bytes`,
    `canvas_size`). `failed`: a deterministic failure, written as a failure
    artifact and carried in `failure`. `infrastructure`: the compose could
    not finish for a reason unrelated to the negative (`error`); nothing is
    on disk. `cancelled`: the token fired."""

    status: str
    failure: tuple[Code, str] | None = None
    error: BaseException | None = None
    width: int = 0
    height: int = 0
    artifact_bytes: int = 0
    canvas_size: tuple[int, int] | None = None


def _compose_group(
    work_dir: Path,
    group: GroupRecord,
    *,
    source_index: int,
    grid: GridSpec,
    workers: int,
    profile,
    base_refs: tuple[float, ...] | None,
    film_kind: FilmKind,
    channels: int,
    fingerprint: dict[str, Any],
    cancel: CancellationToken,
    progress: _StitchProgress,
    on_warning,
    frames: dict[str, np.ndarray] | None = None,
) -> _GroupCompose:
    """Solve one group, run `compose_negative` and write its artifact (or its
    failure artifact) to `<work>/.composed/<group_id>/`. Shared by `stitch
    --compose-only` (`run_compose`) and by a parallel commit that has no
    usable artifact yet (`_ensure_composed`), so the two cannot drift apart.

    `on_warning` receives each warning the solve emits as it happens; the
    same warnings are also stored in the artifact for the commit to replay.
    A run-level disk shortage raises `StitchError(INSUFFICIENT_DISK)`."""
    record = _tracked_record(group)
    entry = _SolvedNegative(group=group, record=record, pairs=[])
    warnings: list[tuple[str, str]] = []

    def on_group_warning(code: Code, message: str) -> None:
        warnings.append((code.value, message))
        on_warning(code, message)

    # Deterministic failures (a solve gate, an oversized canvas) become
    # failure artifacts the commit records; infrastructure failures
    # (out of memory, a write error) do not, so the commit retries the
    # group in full instead of inheriting a failure a plain stitch
    # would not have had.
    failure: tuple[Code, str] | None = None
    composed = None
    try:
        layout, frame_size, ca_maps = _solve_negative(
            work_dir,
            entry,
            grid=grid,
            workers=workers,
            cancel=cancel,
            progress=progress,
            source_index=source_index,
            on_warning=on_group_warning,
            profile=profile,
        )
        entry.layout = layout
        entry.frame_size = frame_size
        entry.ca_maps = ca_maps
        valid_rect = largest_valid_rect(
            layout, frame_size, rectification=entry.rectification
        )

        required = math.ceil(
            compose_artifact.estimate_artifact_bytes(
                layout.canvas_size,
                channels,
                passthrough=max(layout.canvas_size) <= ANALYSIS_PASSTHROUGH_PX,
            )
            * _DISK_SAFETY_MARGIN
        )
        disk_check.check_disk_space(work_dir, required)

        paths = _intermediate_paths(work_dir, group)
        by_name = {path.name: path for path in paths}

        def load_frame(name: str) -> np.ndarray:
            cancel.raise_if_cancelled()
            # Frames the caller still holds from its own decode (`prepare
            # --compose-roll`) stand in for the TIFF read: they are the
            # very arrays the intermediates were written from. Popped, so
            # each is released once `compose_negative` has consumed it.
            if frames is not None and name in frames:
                return frames.pop(name)
            return _read_intermediate(by_name[name])

        composed = compose_negative(
            layout,
            load_frame,
            cancel=cancel,
            on_progress=lambda: progress.advance(source_index, PipelineStep.WARP),
            **_compose_kwargs(
                entry,
                profile=profile,
                valid_rect=valid_rect,
                base_refs=base_refs,
                film_kind=film_kind,
            ),
        )
        progress.advance(source_index, PipelineStep.BLEND)
        cancel.raise_if_cancelled()
    except CancelledError:
        return _GroupCompose("cancelled")
    except disk_check.DiskCheckError as exc:
        # Run-level, like prepare's and stitch's own disk checks: the
        # queue's waiting-for-disk path keys off this code.
        raise StitchError(exc.code, exc.message) from exc
    except StitchError as exc:
        failure = (exc.code, exc.message)
    except MemoryError as exc:
        return _GroupCompose("infrastructure", error=exc)
    except Exception as exc:  # noqa: BLE001
        failure = (Code.STITCH_FAILED, str(exc))

    try:
        if failure is not None:
            compose_artifact.write_failure(
                work_dir,
                group.group_id,
                fingerprint,
                code=failure[0].value,
                message=failure[1],
                record_fields=record.assigned_fields(),
                warnings=warnings,
            )
            return _GroupCompose("failed", failure=failure)

        assert composed is not None and entry.layout is not None
        products = compose_artifact.SolveProducts(
            layout=entry.layout,
            frame_size=entry.frame_size,
            ca_maps=entry.ca_maps,
            pairs=entry.pairs,
            rectification=entry.rectification,
            valid_rect=valid_rect,
            record_fields=record.assigned_fields(),
            warnings=warnings,
        )
        height, width = composed.img_log.shape[:2]
        artifact_bytes = compose_artifact.write_artifact(
            work_dir, group.group_id, fingerprint, composed, products
        )
    except OSError as exc:
        return _GroupCompose("infrastructure", error=exc)
    finally:
        # Release the canvas before the next group solves.
        composed = None

    return _GroupCompose(
        "composed",
        width=int(width),
        height=int(height),
        artifact_bytes=artifact_bytes,
        canvas_size=entry.layout.canvas_size,
    )


def run_compose(
    work_dir: Path,
    out_dir: Path,
    *,
    run_id: str,
    jobs: int | None,
    cancel: CancellationToken,
    emit: EmitFn,
    rig_profile_id: str | None = None,
    allow_partial: bool = False,
    frames: dict[str, np.ndarray] | None = None,
    verify_intermediates: bool = True,
) -> StitchOutcome:
    """`stitch --compose-only`: the roll-independent half of a stitch,
    saved for the commit to reuse (docs/PARALLEL_STITCH_PLAN.md §3.2).

    For each completed group in the work manifest: solve the layout, run
    `compose_negative`, and write `<work>/.composed/<group_id>/` (see
    `compose_artifact`). A group whose solve or compose fails gets a failure
    artifact instead. Nothing is written to the roll: the roll is read once,
    as a snapshot, for only what composing needs — its film kind, the locked
    film-base density, and the fingerprint fields. The caller holds the
    roll lock *shared*.

    The returned outcome's `published` lists the groups composed, `failed`
    the groups that failed. A failed group also emits an `ErrorEvent` with
    its code; the run then ends `partial` (exit 1), like a stitch.

    `frames` and `verify_intermediates` are for a caller that has just
    written the intermediates in this same process (`prepare
    --compose-roll`): `frames` holds the decoded arrays keyed by
    intermediate name, used in place of reading the TIFFs back, and
    `verify_intermediates=False` skips re-hashing files whose hashes were
    taken as they were written. The commit still verifies them."""
    work_dir = Path(work_dir)
    out_dir = Path(out_dir)

    def on_warning(code: Code, message: str) -> None:
        emit(WarningEvent(run_id=run_id, code=code, message=message))

    # Steps 1-4 of `run_stitch`, minus the roll-folder writability check:
    # a compose writes only into the work folder.
    if work_dir.resolve() == out_dir.resolve():
        raise StitchError(
            Code.WORK_SAME_AS_OUTPUT,
            "the work directory resolves to the same folder as the output folder",
        )
    try:
        work_manifest = load_manifest(work_dir)
    except BadManifestError as exc:
        raise StitchError(exc.code, exc.message) from exc
    if work_manifest.status in ("running", "cancelled"):
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            f"the work manifest's status is {work_manifest.status!r}; only a "
            "complete or partial conversion can be stitched",
        )
    if work_manifest.status == "partial" and not allow_partial:
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            "the work manifest is 'partial'; pass --allow-partial to stitch only "
            "the negatives that converted successfully",
        )
    groups = [g for g in work_manifest.groups if g.status == "completed"]
    if not groups:
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            "the work manifest records no completed negatives to stitch",
        )
    if verify_intermediates:
        for group in groups:
            _verify_intermediates(work_dir, group)

    if not repo.roll_registered(out_dir):
        raise StitchError(
            Code.ROLL_NOT_FOUND,
            f"{out_dir} is not a registered roll; create the roll first",
        )
    try:
        roll = load_roll_manifest(out_dir)
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        raise StitchError(exc.code, exc.message) from exc
    film_kind = _film_kind_from_manifest(roll)
    _require_roll_ready(roll, film_kind)
    profile = _load_rig_profile(rig_profile_id, work_dir, groups)
    base_refs = _locked_base_refs(roll)

    try:
        workers = concurrency.resolve_worker_count(
            work_manifest.shots_per_negative, jobs
        )
    except concurrency.MemoryBudgetError as exc:
        raise StitchError(exc.code, exc.message) from exc

    frame_count = sum(len(g.members) for g in groups)
    progress = _StitchProgress(
        total=frame_count * _COMPOSE_STEPS_PER_FRAME
        + len(groups) * _COMPOSE_STEPS_PER_NEGATIVE,
        emit=emit,
        run_id=run_id,
    )
    work_manifest_sha256 = hashing.sha256_file(work_dir / MANIFEST_FILENAME)
    channels = 1 if film_kind is FilmKind.MONOCHROME else 3

    composed_ids: list[str] = []
    failed_ids: list[str] = []
    cancelled = False
    for source_index, group in enumerate(groups):
        if cancel.cancelled:
            cancelled = True
            break
        fingerprint = _compose_fingerprint(
            work_manifest_sha256=work_manifest_sha256,
            group=group,
            rig_profile_id=rig_profile_id,
            profile=profile,
            film_kind=film_kind,
            roll=roll,
        )
        result = _compose_group(
            work_dir,
            group,
            source_index=source_index,
            grid=work_manifest.grid_spec,
            workers=workers,
            profile=profile,
            base_refs=base_refs,
            film_kind=film_kind,
            channels=channels,
            fingerprint=fingerprint,
            cancel=cancel,
            progress=progress,
            on_warning=on_warning,
            frames=frames,
        )
        if result.status == "cancelled":
            cancelled = True
            break
        if result.status == "infrastructure":
            assert result.error is not None
            _compose_infrastructure_failure(emit, run_id, group, result.error)
            failed_ids.append(group.group_id)
            continue
        if result.status == "failed":
            assert result.failure is not None
            message = result.failure[1]
            emit(
                ErrorEvent(
                    run_id=run_id,
                    code=result.failure[0],
                    message=(
                        message
                        if message.startswith(group.group_id)
                        else f"{group.group_id}: {message}"
                    ),
                )
            )
            failed_ids.append(group.group_id)
            continue

        composed_ids.append(group.group_id)
        emit(
            NegativeComposed(
                run_id=run_id,
                group_id=group.group_id,
                width=result.width,
                height=result.height,
                artifact_bytes=result.artifact_bytes,
            )
        )

    status = "cancelled" if cancelled else "partial" if failed_ids else "complete"
    return StitchOutcome(status=status, published=composed_ids, failed=failed_ids)


def _compose_infrastructure_failure(
    emit: EmitFn, run_id: str, group: GroupRecord, exc: BaseException
) -> None:
    """Report a compose that could not finish for a reason unrelated to the
    negative itself. No failure artifact is written: the commit composes the
    group in full."""
    emit(
        ErrorEvent(
            run_id=run_id,
            code=Code.STITCH_FAILED,
            message=f"{group.group_id}: the compose did not finish ({exc!r}); "
            "the stitch will compose it in full",
        )
    )


def _worker_count(work_manifest: Manifest, jobs: int | None) -> int:
    try:
        return concurrency.resolve_worker_count(work_manifest.shots_per_negative, jobs)
    except concurrency.MemoryBudgetError as exc:
        raise StitchError(exc.code, exc.message) from exc


def _new_progress(
    groups: list[GroupRecord], *, emit: EmitFn, run_id: str
) -> tuple[_StitchProgress, dict[str, int]]:
    """The run's progress counter, sized for `groups`, and each group's
    source index."""
    frame_count = sum(len(g.members) for g in groups)
    progress = _StitchProgress(
        total=frame_count * _STEPS_PER_FRAME + len(groups) * _STEPS_PER_NEGATIVE,
        emit=emit,
        run_id=run_id,
    )
    return progress, {g.group_id: i for i, g in enumerate(groups)}


def _ensure_composed(
    work_dir: Path,
    groups: list[GroupRecord],
    *,
    work_manifest: Manifest,
    work_manifest_sha256: str,
    roll: RollManifest,
    profile,
    rig_profile_id: str | None,
    film_kind: FilmKind,
    workers: int,
    cancel: CancellationToken,
    progress: _StitchProgress,
    source_index_by_group: dict[str, int],
    emit: EmitFn,
    run_id: str,
) -> tuple[dict[str, tuple[int, int]], set[str], bool]:
    """A parallel commit's work ahead of the publish lock: make sure every
    group has a valid compose artifact, composing the ones that have none
    (or a stale one) to disk now, one canvas at a time, so the publish
    section only ever finishes from artifacts. `roll` is a read-only
    snapshot; nothing is written to the roll.

    Returns the canvas size of each group whose artifact is a success
    (for the disk check), the groups this call composed (whose progress
    steps it spent), and whether the run was cancelled.

    A deterministic compose failure is left as a failure artifact: the
    publish section adopts it and records the failure, exactly as it does
    for `stitch --compose-only`'s. An infrastructure failure (memory, a
    write error) leaves nothing, and the publish section falls back to the
    full in-process path for that group."""

    def on_warning(code: Code, message: str) -> None:
        emit(WarningEvent(run_id=run_id, code=code, message=message))

    channels = 1 if film_kind is FilmKind.MONOCHROME else 3
    canvases: dict[str, tuple[int, int]] = {}
    composed_here: set[str] = set()
    for group in groups:
        if cancel.cancelled:
            return canvases, composed_here, True
        fingerprint = _compose_fingerprint(
            work_manifest_sha256=work_manifest_sha256,
            group=group,
            rig_profile_id=rig_profile_id,
            profile=profile,
            film_kind=film_kind,
            roll=roll,
        )
        try:
            loaded = compose_artifact.load_artifact(
                work_dir, group.group_id, fingerprint
            )
        except (compose_artifact.ArtifactUnusableError, ValueError) as exc:
            on_warning(
                Code.COMPOSE_ARTIFACT_STALE,
                f"{group.group_id}: the compose artifact in {work_dir} cannot "
                f"be used ({exc}); composing the negative now",
            )
            loaded = None
        else:
            if loaded is not None:
                if loaded.composed is not None:
                    canvases[group.group_id] = loaded.products.layout.canvas_size
                loaded = None
                continue

        # The solve's warnings are stored in the artifact and replayed when
        # the publish section adopts it, so they are not emitted here too.
        result = _compose_group(
            work_dir,
            group,
            source_index=source_index_by_group[group.group_id],
            grid=work_manifest.grid_spec,
            workers=workers,
            profile=profile,
            base_refs=_locked_base_refs(roll),
            film_kind=film_kind,
            channels=channels,
            fingerprint=fingerprint,
            cancel=cancel,
            progress=progress,
            on_warning=lambda code, message: None,
        )
        if result.status == "cancelled":
            return canvases, composed_here, True
        if result.status == "infrastructure":
            on_warning(
                Code.COMPOSE_ARTIFACT_STALE,
                f"{group.group_id}: the compose did not finish "
                f"({result.error!r}); computing the negative in full",
            )
            continue
        composed_here.add(group.group_id)
        if result.status == "composed":
            assert result.canvas_size is not None
            canvases[group.group_id] = result.canvas_size
    return canvases, composed_here, False


def run_stitch(
    work_dir: Path,
    out_dir: Path,
    *,
    run_id: str,
    overwrite: bool,
    allow_partial: bool,
    jobs: int | None,
    cancel: CancellationToken,
    emit: EmitFn,
    negatives: list[str] | None = None,
    rig_profile_id: str | None = None,
    auto_rotate: bool = True,
    auto_crop: bool = True,
    defer_roll_refresh: bool = False,
    publish_lock: Callable[[], AbstractContextManager[None]] | None = None,
    replaces: str | None = None,
    sequence_as: Path | None = None,
) -> StitchOutcome:
    """Read the Phase 1 manifest in `work_dir`, verify every intermediate,
    and publish one stitched TIFF per negative into `out_dir`.

    Raises `StitchError` for any run-level validation problem. A negative
    that cannot be stitched fails alone: its failure is recorded in the
    roll manifest, reported through `NegativeFailed`, and the run continues
    and ends `partial`. A cancelled negative is abandoned, not failed, and
    emits no `NegativeFailed`.

    `overwrite` is accepted and unused: a stitch replaces a published file
    only by adopting the covered negative in place, which needs no flag.

    `negatives`, when given, restricts this stitch to the work manifest
    groups whose members exactly match one of the roll's existing
    negatives named by `negatives` (the `--negatives` re-stitch path). Each
    match adopts the existing negative in place — same `negative_id`, same
    output name — per the replacement rule.

    `rig_profile_id` names the rig profile whose geometry (and, in "maps"
    mode, CA maps) reach the stitch warp. Omitting it on a roll whose
    `stitch_params` carry geometry fails `ROLL_INVARIANT_MISMATCH` through
    the existing check, with no new code.

    `auto_rotate` (default on, `--no-auto-rotate` to turn it off) seeds each
    *newly published* negative with the rebate-squaring rotation
    `auto_rotate` estimates: one `rotate_fine` ops-log entry per negative,
    emitted as `edit_recorded` — never an adopted negative, whose log (and
    any user edits) already reflects its first publish.

    `auto_crop` (default on, `--no-auto-crop` to turn it off) seeds an
    automatic crop to the roll's film format ratio — one `crop` ops-log
    entry tagged `source: "auto"`, emitted as `edit_recorded` — but only
    when the roll's `setup.auto_crop` is ticked (off until then) and a
    format is set. The flag can only turn seeding off. It seeds every
    new negative and, as the one exception to "never an adopted negative",
    re-seeds an adopted negative whose latest crop is still the automatic
    one, because that only ever replaces the app's own guess; a user's crop
    (or no crop at all) is never touched.

    Film kind is read from the roll manifest (set at `roll init`), not from
    a CLI flag.

    `publish_lock` selects the mode (docs/PARALLEL_STITCH_PLAN.md §3.3). With
    `None` the caller holds the roll lock exclusively for the whole command
    and the stitch runs as it always has. With a callable returning a context
    manager (the per-roll exclusive publish lock) this is a *parallel
    commit*: the caller holds the roll lock only shared, so another commit
    of the same roll may be running. Then the roll-independent work — any
    compose the commit has no valid artifact for — runs first, with no roll
    write; planning, the clamp, naming, the TIFF write and the publish
    transaction run inside the lock, against a working copy loaded inside
    it; and the order-independent tail (scratch detection, the deband refit,
    the seeds, the end-of-run write, previews, `negative_done`) runs after
    the release. It requires `defer_roll_refresh` and no `negatives`: a
    stitch that recomputes the highlight lock or re-stitches existing
    negatives needs the exclusive roll lock.

    `replaces` and `sequence_as` make this a *re-scan* (docs/TETHER_PLAN.md
    §4.5): the work folder must hold exactly one negative. With `replaces`
    the new negative takes over that existing negative's slot when it
    publishes -- see `_take_over_slot` -- and until then the old negative
    is untouched. With `sequence_as` (a target that never reached the roll)
    the new negative only ranks at that file's capture time. Both work in
    either lock mode.
    """
    work_dir = Path(work_dir)
    out_dir = Path(out_dir)

    parallel = publish_lock is not None
    if parallel and not defer_roll_refresh:
        raise ValueError("a parallel commit must defer the roll refresh")
    if parallel and negatives:
        raise ValueError("a parallel commit cannot re-stitch named negatives")
    if (replaces is not None or sequence_as is not None) and (
        negatives or (replaces is not None and sequence_as is not None)
    ):
        raise ValueError("a re-scan names one target and re-stitches nothing")

    # `roll` below is a *working copy*, loaded once by `plan_rerun`, that
    # drives planning, naming, the clamp's reference bounds and the
    # previews. It is accurate because it is loaded while the caller holds
    # either the roll lock exclusively or the publish lock (so no other
    # stitch can be publishing), and every field it is used for is
    # order-dependent state only a publish section changes. It is never saved
    # wholesale: each database write goes through `_persist`, which copies
    # just this run's own pieces into a fresh roll inside one transaction.
    # Anything that reads `roll` for another writer's state after the
    # publish lock is released must not (docs/TRANSACTIONAL_WRITES_PLAN.md §7).

    def on_warning(code: Code, message: str) -> None:
        emit(WarningEvent(run_id=run_id, code=code, message=message))

    # 1. --work and --out must be different directories.
    if work_dir.resolve() == out_dir.resolve():
        raise StitchError(
            Code.WORK_SAME_AS_OUTPUT,
            "the work directory resolves to the same folder as the output folder",
        )

    # 2. The output folder must exist and be writable.
    try:
        validate_writable(out_dir)
    except OutputFolderError as exc:
        raise StitchError(exc.code, exc.message) from exc

    # 3. The work manifest must be usable.
    try:
        work_manifest = load_manifest(work_dir)
    except BadManifestError as exc:
        raise StitchError(exc.code, exc.message) from exc

    if work_manifest.status in ("running", "cancelled"):
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            f"the work manifest's status is {work_manifest.status!r}; only a "
            "complete or partial conversion can be stitched",
        )
    if work_manifest.status == "partial" and not allow_partial:
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            "the work manifest is 'partial'; pass --allow-partial to stitch only "
            "the negatives that converted successfully",
        )

    groups = [g for g in work_manifest.groups if g.status == "completed"]
    if not groups:
        raise StitchError(
            Code.WORK_MANIFEST_UNUSABLE,
            "the work manifest records no completed negatives to stitch",
        )
    rescan_anchor: str | None = None
    if replaces is not None or sequence_as is not None:
        if len(work_manifest.groups) != 1:
            raise StitchError(
                Code.REPLACE_REQUIRES_SINGLE_NEGATIVE,
                f"a re-scan must be one negative, but {work_dir} holds "
                f"{len(work_manifest.groups)}",
            )
        if sequence_as is not None:
            rescan_anchor = _file_rank_time(sequence_as)
            if rescan_anchor is None:
                # Never a refusal: an old frame the decoder rejected is the
                # likeliest reason to re-scan at all. The re-scan publishes
                # and ranks at its own capture time instead.
                emit(
                    WarningEvent(
                        run_id=run_id,
                        code=Code.MISSING_CAPTURE_TIME,
                        message=f"{sequence_as} has no readable capture time; "
                        "the re-scan is placed by its own capture time",
                    )
                )

    # 4. Every intermediate must be present and unchanged.
    for group in groups:
        _verify_intermediates(work_dir, group)

    # 5. The roll must already exist (`stitch` never creates one). Load it
    #    early: film kind and invariants both come from the manifest.
    if not repo.roll_registered(out_dir):
        raise StitchError(
            Code.ROLL_NOT_FOUND,
            f"{out_dir} is not a registered roll; create the roll first",
        )
    try:
        roll_peek = load_roll_manifest(out_dir)
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        raise StitchError(exc.code, exc.message) from exc

    film_kind = _film_kind_from_manifest(roll_peek)

    # The calibration profile, if any: its geometry reaches the stitch
    # warp. Loaded before the invariants are built, because the geometry
    # bucket is part of them.
    profile = _load_rig_profile(rig_profile_id, work_dir, groups)

    invariants = RollInvariants(
        processing_params=work_manifest.processing_params,
        icc_profile_sha256=work_manifest.icc_profile.get("sha256", ""),
        # The density profile the published TIFFs are tagged with is a
        # second invariant, sourced from `icc_profile.PROFILES` — not from
        # the work manifest, which only knows the intermediates'. It is
        # film-kind-dependent
        # A mono roll seeds DENSITY_GREY, via
        # the roll's film kind set at init.
        published_icc_profile_sha256=profile_record(published_profile_kind(film_kind))[
            "sha256"
        ],
        stitch_params=_stitch_params(profile),
    )

    work_manifest_sha256 = hashing.sha256_file(work_dir / MANIFEST_FILENAME)
    cancelled = False
    # Parallel mode only: the canvases of the groups whose compose artifact
    # exists before the publish lock is taken (the disk check ran on them
    # already), and the groups this process composed itself, whose compose
    # progress is already spent.
    precomposed_canvases: dict[str, tuple[int, int]] = {}
    composed_here: set[str] = set()

    # -------------------------------------------------------------------
    # BEFORE THE PUBLISH LOCK (parallel mode). Nothing here writes the
    # roll: it reads a snapshot, and composes whatever the commit has no
    # valid artifact for, onto disk, one canvas at a time. The shared roll
    # lock (held by the caller) keeps every exclusive writer out, so the
    # snapshot's film kind, film base, flat field and rig cannot change
    # under us; only the order-dependent state (names, ids, the clamp's
    # references, first-run seeding) can, and that is read again inside the
    # lock.
    # -------------------------------------------------------------------
    if parallel:
        # The invariants and the roll gates are checked again inside the
        # lock, against the fresh copy. Checking the snapshot first only
        # spares the user a compose that the publish section would refuse.
        try:
            check_roll_invariants(roll_peek, invariants)
        except RollInvariantMismatchError as exc:
            raise StitchError(exc.code, exc.message) from exc
        _require_roll_ready(roll_peek, film_kind)
        workers = _worker_count(work_manifest, jobs)
        progress, source_index_by_group = _new_progress(
            groups, emit=emit, run_id=run_id
        )
        precomposed_canvases, composed_here, cancelled = _ensure_composed(
            work_dir,
            groups,
            work_manifest=work_manifest,
            work_manifest_sha256=work_manifest_sha256,
            roll=roll_peek,
            profile=profile,
            rig_profile_id=rig_profile_id,
            film_kind=film_kind,
            workers=workers,
            cancel=cancel,
            progress=progress,
            source_index_by_group=source_index_by_group,
            emit=emit,
            run_id=run_id,
        )
        if not cancelled:
            # 6. Disk check on the output volume, from the artifacts'
            #    canvases.
            required = _required_free_bytes(
                list(precomposed_canvases.values()),
                estimate_roll_manifest_size(roll_peek),
            )
            try:
                disk_check.check_disk_space(out_dir, required)
            except disk_check.DiskCheckError as exc:
                raise StitchError(exc.code, exc.message) from exc

    published: list[str] = []
    failed: list[str] = []
    auto_edits: list[dict] = []
    # The negatives published, in publish order, whose `negative_published`
    # event waits for the publish lock to be released (parallel mode only).
    awaiting_announcement: list[_PublishedNegative] = []
    # The last group's after-publish work, run once the lock is released.
    deferred_tail: _PublishedNegative | None = None

    def announce(pub: _PublishedNegative) -> None:
        """`negative_published` says the TIFF and its record are out and the
        publish lock is free, so the app may start the roll's next commit.
        In parallel mode it therefore waits for the release; with no lock to
        wait for it goes out at once."""
        if parallel:
            awaiting_announcement.append(pub)
        else:
            emit(
                NegativePublished(
                    run_id=run_id,
                    negative_id=pub.record.negative_id,
                    output=pub.record.expected_output,
                )
            )

    def run_tail(pub: _PublishedNegative) -> None:
        """The order-independent work after a negative is published:
        scratch detection, the deband refit, the rotate/crop seeds and
        `negative_done`. A failure here is recorded like any other failure
        of the negative, as it was when this ran before the TIFF was
        moved into place."""
        try:
            fields = _finish_published(
                pub, out_dir=out_dir, film_kind=film_kind, run_id=run_id, emit=emit
            )
        except Exception as exc:  # noqa: BLE001
            _record_failure(
                out_dir, roll, pub.record, Code.STITCH_FAILED, str(exc), emit, run_id
            )
            failed.append(pub.entry.group.group_id)
            published.remove(pub.record.expected_output)
            return
        auto_edits.extend(fields)

    # -------------------------------------------------------------------
    # THE PUBLISH SECTION. Parallel mode: under the exclusive publish
    # lock, so commits of one roll run it one at a time, in order. The
    # working copy `roll` is loaded here, inside the lock, and is therefore
    # exact for everything order-dependent: the clamp's references, the
    # tethered `NN` numbers and collision suffixes, short ids, first-run
    # seeding. Exclusive mode: the same code with no lock to take, because
    # the caller holds the roll lock exclusively for the whole command.
    # -------------------------------------------------------------------
    with publish_lock() if publish_lock is not None else contextlib.nullcontext():
        try:
            plan = plan_rerun(out_dir, invariants, rules=ROLL_RULES)
        except (
            OutputFolderError,
            BadManifestError,
            repo.RollNotRegisteredError,
            RollInvariantMismatchError,
        ) as exc:
            raise StitchError(exc.code, exc.message) from exc

        # Section 5.4 decision 3: there is no `OUTPUT_CONFLICT` here. Section
        # 3.4's naming rule makes one impossible — `allocate_output_name` cannot
        # return a name another negative already claims — so the only outputs
        # `plan.conflicting_outputs` can name are earlier runs' files this run
        # does not touch. Recovery cleanup of never-finished negatives stays.
        apply_recovery_cleanup(out_dir, plan)

        roll = plan.existing_manifest
        assert roll is not None

        _require_roll_ready(roll, film_kind)

        if negatives:
            wanted_members = {
                frozenset(n.members)
                for n in roll.negatives
                if n.negative_id in negatives
            }
            groups = [g for g in groups if frozenset(g.members) in wanted_members]
            if not groups:
                raise StitchError(
                    Code.WORK_MANIFEST_UNUSABLE,
                    "none of the requested --negatives match a group in this work manifest",
                )

        # A re-scan's target is looked up here, against the working copy
        # loaded inside the publish lock, so it is exactly what this
        # publish will replace.
        replace_target: NegativeRecord | None = None
        if replaces is not None:
            try:
                replace_target = roll.negative(replaces)
            except KeyError:
                raise StitchError(
                    Code.REPLACE_TARGET_NOT_FOUND,
                    f"the roll has no negative {replaces!r} to replace",
                ) from None
            rescan_anchor = _negative_rank_time(roll, replace_target)

        run_record, records_by_group, removals_by_group, new_negative_ids = (
            _append_this_run(
                roll,
                work_manifest,
                groups,
                run_id,
                invariants,
                work_dir,
                emit=emit,
            )
        )
        replace_names: dict[str, str] = {}
        if replaces is not None or sequence_as is not None:
            (group,) = groups
            record = records_by_group[group.group_id]
            if record.negative_id not in new_negative_ids:
                raise StitchError(
                    Code.WORK_MANIFEST_UNUSABLE,
                    f"{record.negative_id} already holds this re-scan's frames; "
                    "re-stitch it instead",
                )
            if rescan_anchor is not None:
                record.capture_time.sequence_datetime_original = rescan_anchor
            if replace_target is not None:
                _carry_over_target(record, replace_target)
                removals_by_group[group.group_id] = [replace_target]
                replace_names[group.group_id] = (
                    replace_target.output["name"]
                    if replace_target.output is not None
                    else replace_target.expected_output
                )

        # §3.3: the camera comparison's second home. `roll set-base-frame`
        # compares only when the roll already has a `camera_color` block; a
        # fresh roll has none until this run seeds one, so the first run
        # compares here. A warning, not an error: the measurement may still be
        # fine (§7.2).
        base_camera_model = (roll.film_base or {}).get("camera_model")
        roll_camera_model = (
            roll.camera_color.camera_model if roll.camera_color is not None else None
        )
        if (
            base_camera_model
            and roll_camera_model
            and base_camera_model != roll_camera_model
        ):
            on_warning(
                Code.FILM_BASE_CAMERA_CONFLICT,
                "the roll's film-base reference was shot on a "
                f"{base_camera_model}, but this roll's scans were made on a "
                f"{roll_camera_model}; the measurement may still be fine",
            )

        # Auto-crop is a roll setting (`setup.auto_crop`, off until ticked),
        # read here so the checkbox's current value reaches every negative this
        # run stitches; `--no-auto-crop` can only turn it off (§4.3).
        setup = roll.setup or {}
        roll_format = setup.get("format")
        crop_enabled = auto_crop and bool(setup.get("auto_crop", False))
        crop_ratio = (
            auto_crop_module.FORMAT_RATIOS.get(roll_format) if crop_enabled else None
        )
        if crop_enabled and crop_ratio is None:
            # Once per run, whatever the negative count; each negative records
            # `no_format` in its own evidence block.
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.AUTO_CROP_NO_FORMAT,
                    message="auto-crop is enabled but the roll has no film format "
                    "set; choose one (`roll set-setup --format`)",
                )
            )

        if not parallel:
            workers = _worker_count(work_manifest, jobs)
            progress, source_index_by_group = _new_progress(
                groups, emit=emit, run_id=run_id
            )

        # Solve every layout before the disk check, so the free-space formula
        # has real canvas sizes (see the module docstring). A valid compose
        # artifact (`stitch --compose-only`, or this commit's own compose
        # ahead of the lock) stands in for a group's solve and its
        # roll-independent compose; anything else about it — missing, stale,
        # unreadable — means today's full path. Correctness never depends on
        # the artifact.
        solved: list[_SolvedNegative] = []
        for group in groups:
            record = records_by_group[group.group_id]
            if cancel.cancelled:
                cancelled = True
                break
            entry = _SolvedNegative(
                group=group,
                record=record,
                pairs=[],
                covered_to_remove=removals_by_group.get(group.group_id, []),
                takes_over_name=replace_names.get(group.group_id),
            )
            fingerprint = _compose_fingerprint(
                work_manifest_sha256=work_manifest_sha256,
                group=group,
                rig_profile_id=rig_profile_id,
                profile=profile,
                film_kind=film_kind,
                roll=roll,
            )
            try:
                loaded = compose_artifact.load_artifact(
                    work_dir, group.group_id, fingerprint
                )
                if loaded is not None:
                    spent = group.group_id in composed_here
                    _adopt_artifact(
                        entry,
                        loaded,
                        progress=progress,
                        source_index=source_index_by_group[group.group_id],
                        on_warning=on_warning,
                        advance_progress=not spent,
                    )
                    entry.compose_progress_spent = spent and entry.composed is not None
                    solved.append(entry)
                    continue
            except (compose_artifact.ArtifactUnusableError, ValueError) as exc:
                on_warning(
                    Code.COMPOSE_ARTIFACT_STALE,
                    f"{group.group_id}: the compose artifact in {work_dir} cannot "
                    f"be used ({exc}); computing the negative in full",
                )
            try:
                layout, frame_size, ca_maps = _solve_negative(
                    work_dir,
                    entry,
                    grid=work_manifest.grid_spec,
                    workers=workers,
                    cancel=cancel,
                    progress=progress,
                    source_index=source_index_by_group[group.group_id],
                    on_warning=on_warning,
                    profile=profile,
                )
            except CancelledError:
                cancelled = True
                break
            except StitchError as exc:
                entry.failure = (exc.code, exc.message)
                solved.append(entry)
                continue
            except Exception as exc:  # noqa: BLE001
                entry.failure = (Code.STITCH_FAILED, str(exc))
                solved.append(entry)
                continue
            entry.layout = layout
            entry.frame_size = frame_size
            entry.ca_maps = ca_maps
            solved.append(entry)

        if not cancelled:
            # 6. Disk check on the output volume, now that canvases are known.
            #    In parallel mode the artifacts' canvases were checked before
            #    the lock; only a group solved in here (its artifact was
            #    missing or unusable) is left to check.
            canvases = [
                e.layout.canvas_size
                for e in solved
                if e.layout is not None and e.group.group_id not in precomposed_canvases
            ]
            if canvases or not parallel:
                required = _required_free_bytes(
                    canvases, estimate_roll_manifest_size(roll)
                )
                try:
                    disk_check.check_disk_space(out_dir, required)
                except disk_check.DiskCheckError as exc:
                    raise StitchError(exc.code, exc.message) from exc

        # 7. Write the `running` roll manifest before publishing anything:
        #    this run's record, its sources and its negatives, plus the roll
        #    fields `_append_this_run` seeded.
        _persist(
            out_dir,
            roll,
            records=list(records_by_group.values()),
            run=run_record,
            roll_fields=(
                "processing_params",
                "stitch_params",
                "icc_profile",
                "camera_color",
                "sources",
            ),
            work_sources=work_manifest.sources,
        )

        # Section 3.4's clamp: the reference population the per-negative bounds
        # are pulled back toward — prior runs' negatives, extended by each
        # negative this run publishes.
        reference_bounds = _reference_bounds(roll)
        base_refs = _locked_base_refs(roll)
        sources_by_filename = {s.filename: s for s in work_manifest.sources}

        # 8. Composite and publish, negative by negative, in canonical order.
        # Auto-rotation seeds only the negatives this run created fresh: an
        # adopted one's ops log already reflects its first publish, and
        # re-seeding would stack a second fine rotation on top of the first
        # (and on top of any user edits made since). Auto-crop has one
        # exception: an adopted negative whose latest crop is still
        # `source: "auto"` gets a fresh one (`_crop_seed_for`), since a crop is
        # a state op — the new one replaces the app's own guess rather than
        # stacking on it.
        #
        # What runs inside the lock, per negative: the clamp and the encode
        # (`finish_negative`), the gates and measurements, the TIFF write, the
        # move into place, the publish transaction, and the removal of the
        # negative's staging directory (which must be gone before the lock
        # is released, or the next commit's plan sees it as unrelated). The
        # order-independent tail — scratch detection, the deband refit, the
        # rotate/crop seeds, `negative_done` — needs the encoded image, which
        # is why it is not simply deferred for every negative: each one would
        # hold a canvas in memory until the lock was released. So the tail
        # of every group but the last runs here, inside the lock; only the
        # last group's tail (the one a one-negative commit has) and the
        # end-of-run work run after the release.
        last_index = len(solved) - 1
        for index, entry in enumerate(solved):
            if cancelled or cancel.cancelled:
                cancelled = True
                break
            if entry.failure is not None:
                code, message = entry.failure
                _record_failure(
                    out_dir, roll, entry.record, code, message, emit, run_id
                )
                failed.append(entry.group.group_id)
                compose_artifact.remove_artifact(work_dir, entry.group.group_id)
                continue

            try:
                crop_seed = (
                    _crop_seed_for(
                        out_dir,
                        entry.record,
                        is_new=entry.record.negative_id in new_negative_ids,
                        ratio=crop_ratio,
                        preset=roll_format,
                    )
                    if crop_enabled
                    else None
                )

                pub = _publish_negative(
                    work_dir=work_dir,
                    out_dir=out_dir,
                    entry=entry,
                    roll=roll,
                    run_id=run_id,
                    cancel=cancel,
                    emit=emit,
                    progress=progress,
                    source_index=source_index_by_group[entry.group.group_id],
                    profile=profile,
                    reference_bounds=reference_bounds,
                    base_refs=base_refs,
                    sources_by_filename=sources_by_filename,
                    film_kind=film_kind,
                    is_new=entry.record.negative_id in new_negative_ids,
                    seed_rotation=(
                        auto_rotate and entry.record.negative_id in new_negative_ids
                    ),
                    crop_seed=crop_seed,
                )
            except CancelledError:
                cancelled = True
                break
            except StitchError as exc:
                _record_failure(
                    out_dir, roll, entry.record, exc.code, exc.message, emit, run_id
                )
                failed.append(entry.group.group_id)
                continue
            except Exception as exc:  # noqa: BLE001
                _record_failure(
                    out_dir,
                    roll,
                    entry.record,
                    Code.STITCH_FAILED,
                    str(exc),
                    emit,
                    run_id,
                )
                failed.append(entry.group.group_id)
                continue

            published.append(entry.record.expected_output)
            # The artifact has done its job (or was never used): best effort.
            compose_artifact.remove_artifact(work_dir, entry.group.group_id)
            # The published negative joins the clamp's reference population for
            # the negatives still to come.
            block = entry.record.normalization
            if block:
                reference_bounds.append(
                    Bounds(
                        floors=tuple(float(v) for v in block["floors"]),
                        ceils=tuple(float(v) for v in block["ceils"]),
                    )
                )
            announce(pub)
            if parallel and index == last_index:
                deferred_tail = pub
            else:
                run_tail(pub)

    # -------------------------------------------------------------------
    # AFTER THE PUBLISH LOCK. Nothing below depends on the order commits
    # ran in: each write is its own transaction against fresh state. The
    # caller still holds the roll lock (shared, in parallel mode) until the
    # command exits, so no exclusive writer can interleave.
    # -------------------------------------------------------------------
    for pub in awaiting_announcement:
        emit(
            NegativePublished(
                run_id=run_id,
                negative_id=pub.record.negative_id,
                output=pub.record.expected_output,
            )
        )
    if deferred_tail is not None:
        run_tail(deferred_tail)
        deferred_tail = None

    if cancelled:
        status = "cancelled"
    elif all(r.status == "completed" for r in records_by_group.values()):
        status = "complete"
    else:
        status = "partial"

    # The status belongs to *this run*, not to the roll: a roll is additive
    # and has no single status.
    run_record.status = status
    run_record.finished_at = _now_iso()
    # D-4: record the run's aggregate bounds. Nothing reads it yet.
    run_record.normalization_aggregate = _normalization_aggregate(
        list(records_by_group.values())
    )

    # docs/ROLL_HIGHLIGHT_LOCK.md §1/§4: recompute the roll's highlight-lock
    # estimate wholesale — never merged — because this run may have
    # published negatives whose `highlight_refs` newly qualify (or, on a
    # partial run, failed to). Every trigger that changes the roll's
    # negative set must recompute this; the removal path in
    # `_remove_covered_negatives` and `edits.run_edit_delete` are the
    # other two. A change here is exactly when older negatives' previews
    # go stale, hence the forced `sync_previews` below.
    #
    # The lock is recomputed inside the transaction, from the *fresh* roll
    # (never copied from the working copy: it is a whole-roll aggregate and
    # the fresh roll is the truth), and the transaction is what says
    # whether it changed. Measuring `auto_neutral` reads TIFFs, so it runs
    # afterwards, outside any transaction, against the committed lock, and
    # its blocks are written by one more small mutation.
    def finish_run(fresh: RollManifest) -> bool:
        """Inside the transaction: returns whether the lock changed."""
        if defer_roll_refresh:
            fresh.refresh_pending = True
            return False
        previous = fresh.highlight_lock
        recomputed = highlight_lock.compute_roll_highlight_lock(fresh)
        fresh.highlight_lock = None if recomputed is None else recomputed.to_dict()
        return fresh.highlight_lock != previous

    committed, lock_changed = _persist(out_dir, roll, run=run_record, finish=finish_run)
    assert lock_changed is not None
    roll.highlight_lock = copy.deepcopy(committed.highlight_lock)
    roll.refresh_pending = committed.refresh_pending

    auto_neutral_changed = False
    if not defer_roll_refresh:
        measure_ids: set[str] | None
        if lock_changed:
            measure_ids = None
        else:
            published_names = set(published)
            measure_ids = {
                negative.negative_id
                for negative in roll.negatives
                if negative.output is not None
                and negative.output["name"] in published_names
            }
        auto_neutral_changed = auto_neutral.recompute_roll_auto_neutral(
            roll, out_dir, negative_ids=measure_ids
        )
    if auto_neutral_changed:
        # Only the `auto_neutral` key of each measured negative: the rest
        # of its `normalization` is the fresh roll's.
        measured = {
            negative.negative_id: copy.deepcopy(negative.normalization["auto_neutral"])
            for negative in roll.negatives
            if (measure_ids is None or negative.negative_id in measure_ids)
            and negative.status == "completed"
            and negative.normalization is not None
            and "auto_neutral" in negative.normalization
        }

        def store_auto_neutral(fresh: RollManifest) -> None:
            for negative in fresh.negatives:
                block = measured.get(negative.negative_id)
                if block is not None and negative.normalization is not None:
                    negative.normalization["auto_neutral"] = copy.deepcopy(block)

        _persist(out_dir, roll, finish=store_auto_neutral)

    # Previews for the newly published negatives: the app's Edit tab shows
    # the CLI's rendering, never its own (Python owns every decision). The
    # previews regenerate from the net ops-log transform, which — for the
    # negatives just seeded — already carries the auto-rotation.
    #
    # docs/ROLL_HIGHLIGHT_LOCK.md §5: when this run changed the roll's
    # highlight-colour lock, every already-published colour negative's
    # displayed appearance may have moved, not just the ones this run
    # touched — `force=True` regenerates every completed negative's cached
    # preview PNG rather than only the newly published set, so a stale
    # colour never lingers in the filmstrip.
    #
    # In parallel mode the working copy was loaded when this commit took the
    # publish lock, so it holds the negatives of commits that published
    # before it, whose own previews and seeds may still be in progress in
    # their process. Rendering those here would race them; this run
    # previews only its own negatives (a view sharing their records, so the
    # preview paths land on the working copy as usual).
    preview_roll = roll
    if parallel:
        preview_roll = copy.copy(roll)
        preview_roll.negatives = [n for n in roll.negatives if n.run_id == run_id]
    try:
        previews.sync_previews(
            out_dir,
            preview_roll,
            published,
            force=lock_changed or auto_neutral_changed,
        )
    except Exception as exc:  # noqa: BLE001 — a preview failure must not fail the stitch
        emit(
            WarningEvent(
                code=Code.PREVIEW_FAILED,
                message=f"could not generate previews: {exc}",
            )
        )

    # The seeded auto edits report through `edit_recorded` exactly as a user
    # edit does, now that the previews exist to name. A preview failure
    # above left the op recorded either way.
    for fields in auto_edits:
        negative = roll.negative(fields["negative_id"])
        fields["preview_path"] = negative.preview_path
        emit(EditRecorded(run_id=run_id, **fields))

    return StitchOutcome(status=status, published=published, failed=failed)


def _covered_negatives(roll: RollManifest, members: list[str]) -> list[NegativeRecord]:
    """Every existing negative whose members are all covered by `members` —
    the replacement rule's subset test. The status is irrelevant: a covered
    negative that never published (`pending`/`failed`, no file) is still
    adopted or removed."""
    covering = set(members)
    return [n for n in roll.negatives if set(n.members) <= covering]


def _pick_adopted(covered: list[NegativeRecord], first_member: str) -> NegativeRecord:
    """Which covered negative a group adopts, deterministically: the one
    whose `expected_output` is the group's natural stem name when one does,
    otherwise the first in manifest order."""
    stem = f"{Path(first_member).stem}.tif"
    for negative in covered:
        if negative.expected_output == stem:
            return negative
    return covered[0]


def _seed_camera_color(
    roll: RollManifest, work_manifest: Manifest, emit: EmitFn
) -> None:
    """The roll manifest's `camera_color` block: the capturing body's
    colour response, taken from the work manifest's curated metadata — the
    run's first source.

    Written on the roll's first run and then frozen: the block is a
    property of the camera body, and a roll is shot on one rig. A later
    run whose source reports a different matrix — a different body
    mid-roll — emits a `CAMERA_MATRIX_CONFLICT` warning and keeps the
    frozen value — a warning, not an error, because half the roll may
    already be exported. Rolls whose run predates the block have none —
    the export decides what that means (§3.4).

    `daylight_whitebalance` is deliberately not consulted here: the
    stitch stage's per-channel normalization is the white balance, and
    layering a second one on top would double-correct (§3.1)."""
    curated = work_manifest.curated_metadata
    if curated.rgb_xyz_matrix is None:
        return
    candidate = CameraColor(
        rgb_xyz_matrix=curated.rgb_xyz_matrix,
        source="libraw",
        camera_model=curated.camera_model,
    )
    if roll.camera_color is None:
        roll.camera_color = candidate
        return
    if roll.camera_color.rgb_xyz_matrix != candidate.rgb_xyz_matrix:
        emit(
            WarningEvent(
                code=Code.CAMERA_MATRIX_CONFLICT,
                message=(
                    "this run's source reports a different camera colour "
                    "matrix than the roll's; keeping the roll's recorded "
                    f"one ({roll.camera_color.camera_model or 'unknown camera'})"
                ),
            )
        )


def _append_this_run(
    roll: RollManifest,
    work_manifest: Manifest,
    groups: list[GroupRecord],
    run_id: str,
    invariants: RollInvariants,
    work_dir: Path,
    emit: EmitFn = lambda event: None,
) -> tuple[
    RunRecord, dict[str, NegativeRecord], dict[str, list[NegativeRecord]], set[str]
]:
    """Add this stitch to the roll: its run record, its sources, and one
    negative per group, all per sections 3.3 and 3.4.

    The replacement rule: a group that covers existing negatives adopts one
    of them — its `negative_id` and `expected_output` are kept, and the
    record is updated in place with this run's identity (`run_id`, members;
    frames, pairs, output, and status follow at publish). Any other covered
    negative is marked for removal, executed when this group publishes. A
    group that covers nothing gets a fresh id and name exactly as before.

    The adopted record's existing output, capture time, and rank data stay
    in place until publish replaces them, so a crash before the staged
    `os.replace` leaves the roll describing exactly what was there before.

    Section 5.4 decision 1: the first run establishes the three invariants an
    empty roll cannot know. `check_roll_invariants` has already passed, so
    assigning them here is a seeding, never an overwrite. The flat-field
    profile is not one of those invariants (a roll may mix runs against
    different profiles), so its processing-params keys and its stitch-params
    geometry bucket are instead refreshed from every run, keeping the roll's
    recorded params in step with whichever profile this run actually used.

    Returns the run record, this run's negatives keyed by work-manifest
    group id (because the group id is what the solving loop carries), per
    group the covered records to remove at publish, and the ids of the
    negatives this run created fresh — the set the auto-rotation seeding
    distinguishes from adopted records.
    """
    if not roll.runs:
        roll.processing_params = invariants.processing_params
        roll.stitch_params = invariants.stitch_params
        roll.icc_profile = work_manifest.icc_profile
    else:
        for key in ROLL_PROFILE_PROCESSING_PARAMS_KEYS:
            if key in invariants.processing_params:
                roll.processing_params[key] = invariants.processing_params[key]
            else:
                roll.processing_params.pop(key, None)
        for key in ROLL_PROFILE_STITCH_PARAMS_KEYS:
            if key in invariants.stitch_params:
                roll.stitch_params[key] = invariants.stitch_params[key]
            else:
                roll.stitch_params.pop(key, None)

    _seed_camera_color(roll, work_manifest, emit)

    run_record = RunRecord(
        run_id=run_id,
        kind="stitch",
        status="running",
        started_at=_now_iso(),
        convert_run_id=work_manifest.run_id,
        # Section 3.3: a `stitch` has no input folder of its own — it reads a
        # work directory someone else's `convert` produced.
        input_folder=None,
        source_order=list(work_manifest.source_order),
        # Section 3.6: `stitch` never deletes the work directory it was
        # given, so the intermediates are kept by definition and the roll
        # records where, which is what makes a re-stitch target discoverable.
        work_dir=str(work_dir),
        finished_at=None,
    )
    append_run(roll, run_record)
    merge_sources(roll, work_manifest.sources, run_id)

    records: dict[str, NegativeRecord] = {}
    removals: dict[str, list[NegativeRecord]] = {}
    new_negative_ids: set[str] = set()
    next_index = 1
    for group in groups:
        covered = _covered_negatives(roll, group.members)
        grid_dict = work_manifest.grid_spec.to_dict()
        if covered:
            adopted = _pick_adopted(covered, group.members[0])
            adopted.run_id = run_id
            adopted.members = list(group.members)
            adopted.status = "pending"
            adopted.used_clahe_fallback = False
            adopted.error_code = None
            adopted.error_message = None
            adopted.grid = grid_dict
            adopted.grid_cells = None
            adopted.grid_pitch_ratio = None
            adopted.grid_alignment_ratio = None
            records[group.group_id] = adopted
            removals[group.group_id] = [n for n in covered if n is not adopted]
        else:
            negative_id = format_negative_id(run_record.short_id, next_index)
            next_index += 1
            record = NegativeRecord(
                negative_id=negative_id,
                run_id=run_id,
                members=list(group.members),
                expected_output=allocate_output_name(
                    roll, group.members[0], negative_id
                ),
                fill_color=FILL_COLOR,
                grid=grid_dict,
            )
            roll.negatives.append(record)
            records[group.group_id] = record
            new_negative_ids.add(negative_id)

    return run_record, records, removals, new_negative_ids


def _file_rank_time(path: Path) -> str | None:
    """A frame file's capture time in the roll's rank terms -- the same
    `isoformat()` of DateTimeOriginal (plus sub-seconds) the publish records
    as `source_datetime_original` -- or `None` when it has none."""
    try:
        stamp = read_capture_timestamp(Path(path))
    except OSError:
        return None
    if stamp is None:
        return None
    when = stamp.when.replace(microsecond=round(stamp.subsec_fraction * 1_000_000))
    return when.isoformat()


def _negative_rank_time(roll: RollManifest, negative: NegativeRecord) -> str | None:
    """The time `negative` ranks at in the roll's sequence: its own anchor
    (it is itself a re-scan), else its first frame's recorded capture time,
    else -- a negative that never published records none -- read off its
    first member's source file."""
    capture_time = negative.capture_time
    recorded = (
        capture_time.sequence_datetime_original or capture_time.source_datetime_original
    )
    if recorded is not None:
        return recorded
    for source in roll.sources:
        if source.filename == negative.members[0]:
            return _file_rank_time(Path(source.absolute_path))
    return None


def _prune_orphaned_sources(roll: RollManifest, members: list[str]) -> None:
    """Drop the source records of a replaced negative's frames that no
    remaining negative uses, so the roll no longer points at files the app
    is about to move to the Trash. Runs inside the publish transaction, on
    the fresh roll, after the replaced record is gone."""
    in_use = {m for n in roll.negatives for m in n.members}
    doomed = set(members) - in_use
    roll.sources = [s for s in roll.sources if s.filename not in doomed]


def _carry_over_target(record: NegativeRecord, target: NegativeRecord) -> None:
    """What a re-scan keeps of the negative it replaces: the negative-level
    metadata, the place and Frame log link, the date override and logged
    time, and the applied capture time (so the new TIFF is re-stamped with
    it at publish, `_maybe_reapply_metadata`). Never the edits ops log --
    those ops were fitted to the old pixels and go with the old record."""
    record.metadata = copy.deepcopy(target.metadata)
    record.place = copy.deepcopy(target.place)
    record.framelog_frame_uid = target.framelog_frame_uid
    old = target.capture_time
    record.capture_time.date_override = old.date_override
    record.capture_time.logged_datetime_original = old.logged_datetime_original
    record.capture_time.logged_offset = old.logged_offset
    record.capture_time.applied_datetime_original = old.applied_datetime_original
    record.capture_time.intended_datetime_original = old.intended_datetime_original


def _friendly_failure_message(
    code: Code, negative_id: str, members: list[str], detail: str
) -> str:
    """Turns a technical `StitchError`/exception message into a sentence a
    user scanning film can act on, naming the negative and its source files
    rather than the intermediate names or internal metrics a developer would
    want. `CONTRACT.md` is explicit that message text isn't the app's
    machine interface, so rewording it here changes nothing about `code`,
    which is what the app actually keys behavior off of."""
    files = ", ".join(members)
    if code is Code.STITCH_UNDERCONSTRAINED:
        return f"Could not find a stitching solution for {negative_id} ({files})"
    if code is Code.STITCH_RESIDUAL_TOO_HIGH:
        return f"The images for {negative_id} did not align closely enough ({files})"
    if code is Code.STITCH_OUTPUT_TOO_LARGE:
        return f"The stitched result for {negative_id} would be too large to save ({files})"
    if code in (Code.INTERMEDIATE_MISSING, Code.INTERMEDIATE_CHANGED):
        return f"{negative_id}'s saved intermediates are missing or changed ({files})"
    return f"Could not stitch {negative_id} ({files}): {detail}"


def _record_failure(
    out_dir: Path,
    roll: RollManifest,
    record: NegativeRecord,
    code: Code,
    message: str,
    emit: EmitFn,
    run_id: str,
) -> None:
    """Section 3.5: a negative that cannot be stitched fails alone. Its
    failure is recorded, the run continues, and the run ends `partial`."""
    message = _friendly_failure_message(
        code, record.negative_id, record.members, message
    )
    record.status = "failed"
    record.error_code = code.value
    record.error_message = message
    _persist(out_dir, roll, records=[record])
    emit(
        NegativeFailed(
            run_id=run_id, negative_id=record.negative_id, code=code, message=message
        )
    )


def _covered_applied_source(
    roll: RollManifest, record: NegativeRecord, previous: CaptureTime
) -> CaptureTime | None:
    """Section 3.9: the capture time to re-apply when `record` republishes
    an existing negative's result — the adopted record's own previous
    applied time when it had one, otherwise an applied capture time held by
    another negative `record` covers (the replacement rule's subset test).

    Returns the `CaptureTime` whose `applied_datetime_original` should be
    carried forward, or `None` when there is nothing to re-apply."""
    if previous.applied_datetime_original is not None:
        return previous
    covering = set(record.members)
    for other in roll.negatives:
        if other.negative_id == record.negative_id:
            continue
        if not set(other.members) <= covering:
            continue
        if other.capture_time.applied_datetime_original is not None:
            return other.capture_time
    return None


def _maybe_reapply_metadata(
    out_dir: Path,
    roll: RollManifest,
    record: NegativeRecord,
    previous: CaptureTime,
    run_id: str,
    emit: EmitFn,
) -> None:
    """Section 3.9: a negative that republishes one whose capture time was
    already applied re-applies it automatically, as the final step before
    the manifest is written — the user is not asked, and nothing is left
    dirty. A failed re-apply leaves `record` `completed` with
    `applied_datetime_original` cleared (dirty, recoverable with Apply) and
    never fails the stitch."""
    source = _covered_applied_source(roll, record, previous)
    if source is None:
        return

    assert record.output is not None
    record.capture_time.intended_datetime_original = source.applied_datetime_original
    intended = datetime.datetime.fromisoformat(
        record.capture_time.intended_datetime_original
    )
    tiff_path = out_dir / record.output["name"]

    try:
        rewrite_date_time_original(tiff_path, intended)
    except ApplyMetadataFailure as exc:
        record.capture_time.applied_datetime_original = None
        emit(
            MetadataSkipped(
                run_id=run_id,
                negative_id=record.negative_id,
                code=exc.code,
                message=exc.message,
            )
        )
        return

    record.output["size"] = tiff_path.stat().st_size
    record.output["sha256"] = hashing.sha256_file(tiff_path)
    record.capture_time.applied_datetime_original = (
        record.capture_time.intended_datetime_original
    )
    emit(MetadataApplied(run_id=run_id, negative_id=record.negative_id))


def _remove_covered_negatives(
    out_dir: Path,
    roll: RollManifest,
    covered: list[NegativeRecord],
    run_id: str,
    emit: EmitFn,
    *,
    keep_name: str | None = None,
) -> None:
    """The replacement rule's removal half: the covered negatives a publish
    did not adopt are dropped from the manifest outright, and their TIFFs
    are unlinked best-effort — a failed delete emits
    `ORPHAN_FILE_NOT_REMOVED` and never fails the run. Records go first and
    the manifest is written after, so a crash here leaves an orphan file
    rather than a dangling record.

    `keep_name` is the name the publishing negative itself was just written
    under: a re-scan takes over its target's file name, so that file is the
    new TIFF now and is never unlinked."""
    for old in covered:
        roll.negatives.remove(old)
        if old.output is None or old.output["name"] == keep_name:
            continue
        old_path = out_dir / old.output["name"]
        try:
            old_path.unlink()
        except OSError as exc:
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.ORPHAN_FILE_NOT_REMOVED,
                    message=f"{old_path} could not be removed: {exc}",
                )
            )


def _crop_evidence(
    seed: _CropSeed,
    outcome: auto_crop_module.AutoCrop | auto_crop_module.Refusal | None,
    errored: bool,
) -> dict[str, Any]:
    """The negative's `auto_crop` evidence block (docs/AUTO_CROP_PLAN.md
    §3.3): what the detector concluded, so the measurement gate can see
    refusal rates on real rolls without re-running the stitch. Recorded,
    read by nothing."""
    block: dict[str, Any] = {
        "result": "no_format",
        "reason": None,
        "picture_fraction": None,
        "fill_fraction": None,
        "version": auto_crop_module.AUTO_CROP_VERSION,
    }
    if seed.ratio is None:
        return block
    if errored or outcome is None:
        block.update(result="refused", reason="error")
    elif isinstance(outcome, auto_crop_module.Refusal):
        block.update(
            result="refused",
            reason=outcome.reason,
            picture_fraction=outcome.picture_fraction,
            fill_fraction=outcome.fill_fraction,
        )
    else:
        block.update(
            result="reseeded" if seed.adopted else "seeded",
            picture_fraction=outcome.picture_fraction,
            fill_fraction=outcome.fill_fraction,
        )
    return block


def _auto_edit_fields(out_dir: Path, record: NegativeRecord, edit: dict) -> dict:
    """The deferred `edit_recorded` field set for one seeded op — the net
    transform and crop *after that op*, so a negative seeded with a rotation
    and a crop reports two ordinary events and the second carries both."""
    state = repo.net_edit_state(out_dir, record.negative_id)
    tiff_size = (record.output["height"], record.output["width"])
    return {
        "negative_id": record.negative_id,
        "edit": edit,
        "rotation_quarter_turns": state.quarter_turns,
        "flipped_horizontally": state.flipped,
        "fine_rotation_deg": state.fine_angle_deg,
        "crop": previews.crop_report(
            state.crop if previews.crop_is_live(state.crop, tiff_size) else None,
            tiff_size,
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
        ),
    }


def _refit_deband(
    out_dir: Path,
    record: NegativeRecord,
    image: np.ndarray,
    scratches_params: dict | None,
    run_id: str,
    emit: EmitFn,
) -> None:
    """Carry a negative's earlier deband op onto the freshly stitched canvas.

    When a `deband` op exists, live or stale: each region's window is clamped
    to the new canvas and refitted, in order, on the new pixels (with the
    just-seeded scratch correction applied, as replay runs them); `enabled`,
    `strength` and `axis` are preserved; the result is appended as the new
    op. The windows can be off by the canvas shift between stitches (tens of
    pixels), which is fine — regions are coarse and the fit recomputes the
    correction from the new pixels. Any failure emits `DEBAND_REFIT_FAILED`,
    records nothing (the old op stays, stale and inert), and never fails
    the stitch."""
    try:
        previous = repo.net_edit_state(out_dir, record.negative_id).deband
        if previous is None:
            return
        height, width = image.shape[0], image.shape[1]
        norm = record.normalization
        spans = tuple(
            float(norm["ceils"][ch]) - float(norm["floors"][ch]) for ch in range(3)
        )
        fit_image = scratches.apply(image, scratches_params)
        axis = previous["axis"]
        ids: list[int] = []
        fits: list[deband.RegionFit] = []
        for region in previous["regions"]:
            window = deband.clamp_window(tuple(region["window"]), (width, height))
            try:
                fits.append(
                    deband.fit_region(
                        fit_image, spans, window, axis, prior_regions=list(fits)
                    )
                )
            except ValueError as exc:
                raise ValueError(f"region {region['id']}: {exc}") from exc
            ids.append(region["id"])
        params = deband.deband_params(
            (width, height),
            axis,
            fits,
            previous["enabled"],
            previous["strength"],
            spans,
            ids=ids,
        )
        repo.append_deband_edit(out_dir, record.negative_id, params)
    except Exception as exc:  # noqa: BLE001
        emit(
            WarningEvent(
                run_id=run_id,
                code=Code.DEBAND_REFIT_FAILED,
                message=(
                    f"{record.negative_id}: could not refit the band-removal "
                    f"regions onto the new canvas ({exc}); the negative was "
                    "published without band removal"
                ),
            )
        )


@dataclasses.dataclass
class _PublishedNegative:
    """A negative whose TIFF and record are published, with what its
    order-independent tail still needs: the encoded image (scratch
    detection and the deband refit read it) and the seeds measured before
    the TIFF was written. Dropped once `_finish_published` has run."""

    entry: _SolvedNegative
    record: NegativeRecord
    image: np.ndarray
    width: int
    height: int
    worst_overlap_mad: float
    auto_rotation_deg: float | None
    crop_seed: _CropSeed | None
    crop_outcome: auto_crop_module.AutoCrop | auto_crop_module.Refusal | None
    crop_flipped: bool
    crop_fine_angle: float


def _reference_identity(roll: RollManifest) -> tuple[Any, Any, Any]:
    """What a negative normalized against `roll` depends on in its roll-level
    references: the film base's source hash and density, and the flat field's
    gain-map hash."""
    base = roll.film_base or {}
    flat = roll.flat_field or {}
    density = base.get("density")
    return (
        base.get("source_sha256"),
        None if density is None else list(density),
        flat.get("gain_map_sha256"),
    )


def _lock_references(
    fresh: RollManifest, expected: tuple[Any, Any, Any], stamp: str
) -> None:
    """Inside a publish transaction: verify that the roll's film-base and
    flat-field references are still the ones the negative being published
    was normalized against, then lock them (`locked_at`) if this is the
    first publish (REBATE_ANCHORING §3.2 rule 5; docs/PARALLEL_STITCH_PLAN.md
    §3.5).

    The roll lock already keeps `set-base-frame` and the flat-field setter
    out, so a mismatch means a stale compose artifact or a bug; raising
    `FILM_BASE_CHANGED` rolls the whole publish transaction back, and the
    negative is recorded as failed instead of being published against the
    wrong reference. Only `locked_at` is written, never the whole block."""
    source_sha256, density, gain_map_sha256 = expected
    base = fresh.film_base
    # A monochrome roll may have no film base at all; it then expects none.
    base_identity = (
        (None, None)
        if base is None
        else (
            base.get("source_sha256"),
            None if base.get("density") is None else list(base["density"]),
        )
    )
    if base_identity != (source_sha256, density):
        raise StitchError(
            Code.FILM_BASE_CHANGED,
            "the roll's film-base reference changed while this negative was "
            "being stitched, so its pixels no longer match the roll; "
            "stitch it again",
        )
    flat = fresh.flat_field
    if (flat or {}).get("gain_map_sha256") != gain_map_sha256:
        raise StitchError(
            Code.FILM_BASE_CHANGED,
            "the roll's flat-field reference changed while this negative was "
            "being stitched, so its pixels no longer match the roll; "
            "stitch it again",
        )
    if base is not None and base.get("locked_at") is None:
        base["locked_at"] = stamp
    if flat is not None and flat.get("locked_at") is None:
        flat["locked_at"] = stamp


def _publish_negative(
    *,
    work_dir: Path,
    out_dir: Path,
    entry: _SolvedNegative,
    roll: RollManifest,
    run_id: str,
    cancel: CancellationToken,
    emit: EmitFn,
    progress: _StitchProgress,
    source_index: int,
    profile=None,
    reference_bounds: list[Bounds] | None = None,
    base_refs: tuple[float, ...] | None = None,
    sources_by_filename: dict | None = None,
    film_kind: FilmKind = FilmKind.COLOUR,
    is_new: bool = True,
    seed_rotation: bool = False,
    crop_seed: _CropSeed | None = None,
) -> _PublishedNegative:
    """The order-dependent half of a negative: composite it (or finish its
    compose artifact against `reference_bounds`), apply the remaining gates,
    and stage-then-publish it atomically, exactly as Phase 1 publishes a
    group. In a parallel commit this runs inside the publish lock.

    With a calibrated profile, the warp folds in the profile's geometry and
    — in "maps" mode only — its chromatic aberration maps.

    With `seed_rotation` set, the composite also gets one pass of
    `auto_rotate.estimate_rotation`, and with `crop_seed` set one pass of
    `auto_crop.estimate_crop` — measured under the rotation to be seeded
    (or an adopted negative's existing one). Both are measured here, while
    the pixels are in memory; the ops-log entries they produce are appended
    by `_finish_published`, after the publish.

    Returns the `_PublishedNegative` carrying what `_finish_published`
    needs. The negative's staging directory is removed before this returns:
    the next commit's plan must not find it.

    The published TIFF itself is never rotated or cropped: the rotation
    and crop are nondestructive ops-log entries, and their pixels are
    transformed only at preview generation and export, exactly like a
    user's quarter turns and crop.
    """
    layout = entry.layout
    assert layout is not None
    record = entry.record
    # The adopted record's previous capture time, kept aside before this
    # publish overwrites it: its applied time is what carries forward onto
    # the new file.
    previous_capture_time = record.capture_time
    paths = _intermediate_paths(work_dir, entry.group)
    by_name = {path.name: path for path in paths}

    staging_dir = staging_dir_path(out_dir, run_id, record.negative_id)
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True)

    try:
        cancel.raise_if_cancelled()

        def load_frame(name: str) -> np.ndarray:
            cancel.raise_if_cancelled()
            return _read_intermediate(by_name[name])

        def on_frame_warped() -> None:
            progress.advance(source_index, PipelineStep.WARP)

        # The analysis region must be computed *before* compositing (section
        # 1.5): it takes only `layout` and `entry.frame_size`, both of which
        # exist at solve time. It restricts the meters only — it never crops
        # the output. A compose artifact carries the one its compose used.
        valid_rect = (
            entry.valid_rect
            if entry.valid_rect is not None
            else largest_valid_rect(
                layout, entry.frame_size, rectification=entry.rectification
            )
        )

        if entry.composed is not None:
            # The roll-independent half already ran in `stitch
            # --compose-only`; only the clamp and everything after it
            # remain. The warp steps it spent are advanced here so the
            # run's declared step total still adds up.
            if not entry.compose_progress_spent:
                for _ in paths:
                    on_frame_warped()
            composed, entry.composed = entry.composed, None
            result = finish_negative(composed, reference_bounds)
            del composed
        else:
            result = composite(
                layout,
                load_frame,
                cancel=cancel,
                on_progress=on_frame_warped,
                reference_bounds=reference_bounds,
                **_compose_kwargs(
                    entry,
                    profile=profile,
                    valid_rect=valid_rect,
                    base_refs=base_refs,
                    film_kind=film_kind,
                ),
            )
        if not entry.compose_progress_spent:
            progress.advance(source_index, PipelineStep.BLEND)
        progress.advance(source_index, PipelineStep.NORMALIZE)
        cancel.raise_if_cancelled()

        # Section 3.6: the observed extrema are recorded so the two
        # headroom constants can be tuned from real scans; the warning is
        # the signal that they are too tight for this film and scanner —
        # named by side, since the highlight and shadow rails are tuned
        # independently (`NORMALIZED_HEADROOM_LOW`/`_HIGH`).
        worst_highlight = max(result.headroom_clipped_highlights)
        worst_shadow = max(result.headroom_clipped_shadows)
        clipped_sides = [
            (side, worst)
            for side, worst in (
                ("highlights", worst_highlight),
                ("shadows", worst_shadow),
            )
            if worst > HEADROOM_CLIP_WARN_FRACTION
        ]
        if clipped_sides:
            detail = " and ".join(
                f"{worst * 100:.2f}% of one channel's {side}"
                for side, worst in clipped_sides
            )
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.NORMALIZE_HEADROOM_CLIPPED,
                    message=(
                        f"{record.negative_id}: normalizing pushed {detail} "
                        "past full scale, clipping them; scan a little darker "
                        "to keep them"
                    ),
                )
            )

        # The film-extent pass's findings. The withheld rect is applied
        # inside `composite`; what reaches here
        # is the record. The informational event names the four insets in
        # *canvas pixels* — the user thinks in pixels; the cells they come
        # from are one multiplication by ANALYSIS_BLOCK_PX away.
        if result.film_extent.detected:
            top, bottom, left, right = result.film_extent.insets
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.NORMALIZE_FILM_EXTENT_WITHHELD,
                    message=(
                        f"{record.negative_id}: withheld a non-film border band "
                        f"(likely the negative carrier) from the metering: "
                        f"insets top {top * ANALYSIS_BLOCK_PX}px, bottom "
                        f"{bottom * ANALYSIS_BLOCK_PX}px, left "
                        f"{left * ANALYSIS_BLOCK_PX}px, right "
                        f"{right * ANALYSIS_BLOCK_PX}px"
                    ),
                )
            )
            if result.film_extent.region_fraction < FILM_EXTENT_MIN_REGION_FRACTION:
                emit(
                    WarningEvent(
                        run_id=run_id,
                        code=Code.NORMALIZE_FILM_EXTENT_EXCESSIVE,
                        message=(
                            f"{record.negative_id}: the withheld border band "
                            f"kept only {result.film_extent.region_fraction * 100:.0f}% "
                            "of the metering region; this frame is unusual — "
                            "check what the analysis region is on"
                        ),
                    )
                )

        # Fold the measured photometric numbers back into the pairs and the
        # frames, warn on solved gains far from unity, then apply the
        # honest gate. `overlap_mad` is now the post-gain residual —
        # the gate is a registration check, not a lamp-drift check — while
        # `overlap_mad_pregain` records why a gain was applied. The gate's
        # threshold was measured against uncorrected overlaps and is pending
        # re-measurement (composite.py's module docstring).
        merged_pairs = [
            dataclasses.replace(
                pair,
                overlap_fraction=result.overlap_fraction.get((pair.a, pair.b)),
                overlap_mad=result.overlap_mad.get((pair.a, pair.b)),
                overlap_mad_pregain=result.overlap_mad_pregain.get((pair.a, pair.b)),
            )
            for pair in entry.pairs
        ]
        record.pairs = _pair_records(merged_pairs)
        record.frames = [
            FrameRecord(
                name=placement.name,
                rotation_deg=placement.rotation_deg,
                translation=(placement.translation[0], placement.translation[1]),
                gain=result.gains[placement.name],
                scale=placement.scale,
            )
            for placement in layout.placements
        ]
        for placement in layout.placements:
            gain = result.gains[placement.name]
            drift = max(abs(c - 1.0) for c in gain)
            if drift > GAIN_DRIFT_WARN:
                emit(
                    WarningEvent(
                        run_id=run_id,
                        code=Code.STITCH_GAIN_DRIFT,
                        message=(
                            f"{record.negative_id}: frame {placement.name}'s "
                            "brightness needed a larger correction than "
                            "expected; its exposure may be inconsistent with "
                            "the rest of the scan"
                        ),
                    )
                )
        record.global_rms_px = layout.global_rms_px
        record.canvas = layout.canvas_size

        measured = [
            p.overlap_mad
            for p in merged_pairs
            if p.accepted and p.overlap_mad is not None
        ]
        worst = max(measured, default=0.0)
        if worst > MAX_OVERLAP_MAD:
            raise StitchError(
                Code.STITCH_RESIDUAL_TOO_HIGH,
                f"{record.negative_id}: overlap MAD {worst:.4f} exceeds "
                f"{MAX_OVERLAP_MAD}",
            )

        exposure_matched = _exposure_matched(
            roll, entry.group.members, sources_by_filename
        )
        if exposure_matched is False:
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.FILM_BASE_EXPOSURE_MISMATCH,
                    message=(
                        f"{record.negative_id}: EXIF exposure differs from the "
                        "base frame's; no highlight-lock correction will apply "
                        "to it"
                    ),
                )
            )

        record.valid_rect = valid_rect
        record.normalization = _normalization_record(
            result, valid_rect, _base_check(roll, result.rebate)
        )
        # docs/ROLL_HIGHLIGHT_LOCK.md §3: recorded so the render path (and a
        # later `compute_roll_highlight_lock`) never has to re-read EXIF.
        record.normalization["exposure_matched"] = bool(exposure_matched)
        record.normalized_fill = NORMALIZED_FILL

        exif, make, model = _read_curated_exif(paths[0])

        # The auto-rotation is measured on the composite while its pixels
        # are still in memory — the encoded image is exactly what previews
        # and exports will see, fill sentinel and all.
        auto_rotation_deg = estimate_rotation(result.image) if seed_rotation else None

        # Auto-crop is measured on the composite while it is still in memory,
        # under the fine rotation the display will carry: the one just
        # seeded for a new negative, the existing net one for an adopted
        # negative (rotation is never reseeded there). The crop is stored in
        # TIFF space, so quarter turns never matter; the mirror does, because
        # it negates the net fine angle.
        crop_outcome: auto_crop_module.AutoCrop | auto_crop_module.Refusal | None = None
        crop_error = False
        crop_flipped = False
        crop_fine_angle = 0.0
        if crop_seed is not None and crop_seed.ratio is not None:
            if crop_seed.adopted:
                crop_flipped = crop_seed.flipped
                crop_fine_angle = crop_seed.fine_angle_deg
            else:
                crop_fine_angle = auto_rotation_deg or 0.0
            try:
                analysis, _scale = auto_crop_module.analysis_display(
                    result.image,
                    flipped=crop_flipped,
                    fine_angle_deg=crop_fine_angle,
                )
                crop_outcome = auto_crop_module.estimate_crop(
                    analysis,
                    full_size=result.image.shape[:2],
                    ratio=crop_seed.ratio,
                    exclude=auto_crop_module.exclusion_hint(
                        record.normalization,
                        result.image.shape[:2],
                        quarter_turns=0,
                        flipped=crop_flipped,
                        fine_angle_deg=crop_fine_angle,
                        analysis_size=analysis.shape[:2],
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                crop_error = True
                emit(
                    WarningEvent(
                        run_id=run_id,
                        code=Code.AUTO_CROP_FAILED,
                        message=(
                            f"{record.negative_id}: auto-crop failed ({exc}); "
                            "the negative was published without a new "
                            "automatic crop"
                        ),
                    )
                )

        if crop_seed is not None:
            record.auto_crop = _crop_evidence(crop_seed, crop_outcome, crop_error)

        # The roll records the capture time the negative's first frame
        # actually carries, which is exactly the value just read.
        # `intended_`, `applied_`, and `date_override` stay null — they are
        # the metadata stage's, not the stitch stage's.
        #
        # Two things survive the overwrite. A sequence anchor always does: it
        # is a re-scan's slot in the roll, kept across a later re-stitch. A
        # re-scan also keeps what it carried over from the negative it
        # replaces (`_carry_over_target`).
        record.capture_time = CaptureTime(
            source_datetime_original=exif.date_time_original.isoformat(),
            sequence_datetime_original=(
                previous_capture_time.sequence_datetime_original
            ),
        )
        if entry.takes_over_name is not None:
            record.capture_time.date_override = previous_capture_time.date_override
            record.capture_time.logged_datetime_original = (
                previous_capture_time.logged_datetime_original
            )
            record.capture_time.logged_offset = previous_capture_time.logged_offset
            # Kept even when never applied: the slot's intended time is the
            # same, and Apply must still stamp it. `_maybe_reapply_metadata`
            # overrides it with the applied time when there is one.
            record.capture_time.intended_datetime_original = (
                previous_capture_time.intended_datetime_original
            )

        # A re-scan publishes under the name of the negative it takes over;
        # the record adopts that name only with the publish transaction.
        provisional_name = record.expected_output
        published_name = entry.takes_over_name or provisional_name
        staged_path = staging_dir / published_name
        write_stitched_tiff(
            staged_path,
            result.image,
            tags=BaseTiffTags(
                description=stitched_image_description(
                    entry.group.members[0], len(entry.group.members)
                ),
                software=software_tag_value(),
                conversion_time=datetime.datetime.now(datetime.UTC).replace(
                    tzinfo=None
                ),
                icc_profile=b"",  # replaced by write_stitched_tiff's icc_bytes
                make=make,
                model=model,
            ),
            exif=exif,
            # The primary published-TIFF tag site: the profile is
            # film-kind-dependent — DENSITY_GREY on a mono roll — via
            # this run's decided (or already-frozen) film kind, exactly as
            # the invariant seed above.
            icc_bytes=load_icc_profile(published_profile_kind(film_kind)),
        )
        progress.advance(source_index, PipelineStep.WRITE_STITCHED)

        height, width = result.image.shape[0], result.image.shape[1]

        cancel.raise_if_cancelled()
        image = result.image
        # The rest of the composite (the meters, the extrema) is no longer
        # needed; the image stays for the tail.
        del result

        dest = out_dir / published_name
        # A re-scan's publish overwrites the old negative's TIFF. Keep a hard
        # link to the old file in the staging directory (same volume) until
        # the transaction commits, so a rolled-back publish puts it back.
        replaced_backup: Path | None = None
        if entry.takes_over_name is not None and dest.exists():
            replaced_backup = staging_dir / ".replaced-original"
            try:
                os.link(dest, replaced_backup)
            except OSError:
                # A volume without hard links (exFAT, FAT): copy instead.
                shutil.copy2(dest, replaced_backup)
        staged_path.replace(dest)
        try:
            size = dest.stat().st_size
            digest = hashing.sha256_file(dest)
        except BaseException:
            if replaced_backup is not None:
                os.replace(replaced_backup, dest)
            raise
        record.expected_output = published_name
        record.output = {
            "name": published_name,
            "size": size,
            "sha256": digest,
            "width": width,
            "height": height,
        }
        record.status = "completed"
        _maybe_reapply_metadata(
            out_dir, roll, record, previous_capture_time, run_id, emit
        )
        _remove_covered_negatives(
            out_dir,
            roll,
            entry.covered_to_remove,
            run_id,
            emit,
            keep_name=published_name,
        )
        # REBATE_ANCHORING §3.2 rule 5: the roll's first negative published
        # against the film-base reference locks it, in the same manifest
        # write as the negative. This is the only lock write, and rule 7's
        # "a run that fails before publishing anything leaves the roll
        # ATTACHED" is automatic because of it: a run that fails mid-way
        # has published nothing, so `locked_at` stays null.
        #
        # The references are *verified* inside the transaction, against the
        # fresh roll, never copied from the working copy: if they are no
        # longer what this negative was normalized against, the whole
        # transaction rolls back (`FILM_BASE_CHANGED`) and the caller records
        # the negative as failed in a separate write.
        expected_references = _reference_identity(roll)
        stamp = _now_iso()
        replaced_members = (
            [m for old in entry.covered_to_remove for m in old.members]
            if entry.takes_over_name is not None
            else []
        )

        def finish_publish(fresh: RollManifest) -> None:
            if replaced_members:
                _prune_orphaned_sources(fresh, replaced_members)
            _lock_references(fresh, expected_references, stamp)

        try:
            committed, _ = _persist(
                out_dir,
                roll,
                records=[record],
                removed=[old.negative_id for old in entry.covered_to_remove],
                finish=finish_publish,
            )
        except BaseException as exc:
            # The TIFF is in place, but the record that would own it never
            # committed. Leave no stray file behind for a negative that is
            # new this run; the failure record is written by the caller.
            # Only a StitchError ever did this for an ordinary negative; a
            # re-scan restores the old file whatever went wrong.
            if not isinstance(exc, StitchError) and entry.takes_over_name is None:
                raise
            # A re-scan puts the old negative's file back and returns to its
            # provisional name, so its failure record claims nothing the old
            # negative still owns.
            if replaced_backup is not None:
                os.replace(replaced_backup, dest)
            elif is_new:
                dest.unlink(missing_ok=True)
            if is_new:
                record.output = None
            if entry.takes_over_name is not None:
                record.expected_output = provisional_name
                roll.negatives.extend(
                    old for old in entry.covered_to_remove if old not in roll.negatives
                )
            raise
        # A re-scan's replaced negative is gone from the roll now; its
        # rendered preview goes too, best-effort, as `edit delete` does.
        if entry.takes_over_name is not None:
            for old in entry.covered_to_remove:
                if old.preview_path:
                    try:
                        Path(old.preview_path).unlink(missing_ok=True)
                    except OSError:
                        pass
        # Keep the working copy's lock stamps in step with the roll's.
        for name in ("film_base", "flat_field"):
            working_block = getattr(roll, name)
            committed_block = getattr(committed, name)
            if working_block is not None and committed_block is not None:
                working_block["locked_at"] = committed_block.get("locked_at")

        # Removed here, before the caller releases the publish lock: left
        # behind, the staging directory of this run would be unrelated
        # content to the next commit's plan. (The `finally` below is only a
        # safety net for the paths that never got this far.)
        shutil.rmtree(staging_dir, ignore_errors=True)

        return _PublishedNegative(
            entry=entry,
            record=record,
            image=image,
            width=width,
            height=height,
            worst_overlap_mad=worst,
            auto_rotation_deg=auto_rotation_deg,
            crop_seed=crop_seed,
            crop_outcome=crop_outcome,
            crop_flipped=crop_flipped,
            crop_fine_angle=crop_fine_angle,
        )
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _finish_published(
    pub: _PublishedNegative,
    *,
    out_dir: Path,
    film_kind: FilmKind,
    run_id: str,
    emit: EmitFn,
) -> list[dict]:
    """A published negative's order-independent tail: scratch detection,
    the deband refit, the rotate and crop seeds, and `negative_done`. Each
    write is its own transaction against fresh state, so none of it needs the
    publish lock. Frees the image when it returns.

    Returns the `edit_recorded` field sets to emit, one per seeded op (each
    built from the net state after that op, minus the preview path, which
    `sync_previews` fills in later); empty when nothing was seeded."""
    entry = pub.entry
    record = pub.record
    image = pub.image
    width, height = pub.width, pub.height

    # Scratch detection on colour rolls.  Runs at stitch time on the
    # published representation; the result is recorded as an ordinary
    # edit op.  Failure never fails the stitch.
    seeded_scratches: dict | None = None
    if film_kind is FilmKind.COLOUR:
        try:
            spans = tuple(
                record.normalization["ceils"][ch] - record.normalization["floors"][ch]
                for ch in range(3)
            )
            film_extent = record.normalization.get("film_extent")
            analysis_rect = record.normalization.get("analysis_rect")
            candidates = scratches.detect(image, spans, film_extent, analysis_rect)
            fits = [scratches.fit(image, c) for c in candidates]
            # Carry forward the previous enabled state when it exists,
            # defaulting to True for a fresh detection.
            prev = repo.net_edit_state(out_dir, record.negative_id).scratches
            enabled = prev["enabled"] if prev and "enabled" in prev else True
            params = scratches.scratches_params(
                canvas=(width, height),
                fits=fits,
                enabled=enabled,
            )
            repo.append_scratches_edit(out_dir, record.negative_id, params)
            seeded_scratches = params
        except Exception:  # noqa: BLE001
            # Detection failure must never fail the stitch.
            emit(
                WarningEvent(
                    run_id=run_id,
                    code=Code.SCRATCH_DETECTION_FAILED,
                    message=(
                        f"{record.negative_id}: scratch detection "
                        "failed; the negative was published without "
                        "scratch removal"
                    ),
                )
            )

    # Band-removal regions the user drew on an earlier stitch are refitted
    # onto this canvas (docs/DEBAND_PLAN.md §5.1).  Never fails the stitch.
    if film_kind is FilmKind.COLOUR:
        _refit_deband(out_dir, record, image, seeded_scratches, run_id, emit)

    pub.image = None  # type: ignore[assignment]
    del image

    # The seeding happens last: the negative row exists (the earlier
    # `running` manifest write merged it), the ops log entry lands
    # before `sync_previews` renders the net transform, and the
    # `edit_recorded` event is deferred until the preview path exists.
    auto_edit_fields_list: list[dict] = []
    if pub.auto_rotation_deg is not None:
        entry.auto_rotation_deg = pub.auto_rotation_deg
        edit = repo.append_edit(
            out_dir,
            record.negative_id,
            repo.ROTATE_FINE_OP,
            {"angle_deg": pub.auto_rotation_deg, "source": "auto"},
        )
        auto_edit_fields_list.append(_auto_edit_fields(out_dir, record, edit))

    # The crop is seeded after the rotation it was measured under.
    crop_seed = pub.crop_seed
    if crop_seed is not None and isinstance(
        pub.crop_outcome, auto_crop_module.AutoCrop
    ):
        tiff_size = (height, width)
        tx, ty, tw, th, tilt = previews.display_crop_window_to_tiff(
            pub.crop_outcome.rect,
            tiff_size,
            tilt_deg=0.0,
            quarter_turns=0,
            flipped_horizontally=pub.crop_flipped,
            fine_angle_deg=pub.crop_fine_angle,
            crop_params=None,
            full_frame=True,
        )
        tx = min(max(tx, 0), width - 1)
        ty = min(max(ty, 0), height - 1)
        tw = min(tw, width - tx)
        th = min(th, height - ty)
        crop_params = repo.validated_crop_params(
            {
                "canvas": [width, height],
                "x": tx,
                "y": ty,
                "w": tw,
                "h": th,
                "tilt_deg": tilt,
                "preset": crop_seed.preset,
                "source": "auto",
            }
        )
        # An adopted negative whose live crop already is this window
        # keeps its op: a re-stitch that changed nothing adds nothing.
        existing = repo.net_edit_state(out_dir, record.negative_id).crop
        if not (
            crop_seed.adopted
            and previews.crop_is_live(existing, tiff_size)
            and existing == crop_params
        ):
            crop_edit = repo.append_edit(
                out_dir, record.negative_id, repo.CROP_OP, crop_params
            )
            auto_edit_fields_list.append(_auto_edit_fields(out_dir, record, crop_edit))

    emit(
        NegativeDone(
            run_id=run_id,
            negative_id=record.negative_id,
            output=record.expected_output,
            width=width,
            height=height,
            global_rms_px=entry.layout.global_rms_px,
            max_overlap_mad=pub.worst_overlap_mad,
        )
    )
    return auto_edit_fields_list
