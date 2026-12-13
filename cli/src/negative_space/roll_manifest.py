"""One roll's durable record: format version 6, persisted in the library
database instead of `negative-space-roll.json`.

A *roll* is a named folder the user returns to, holding the stitched TIFFs of
one roll of film across many runs. That is the whole reason this record is a
break rather than a patch: a rerun adopts the negative it covers in place
instead of publishing a replacement, one roll can hold negatives stitched
from different scan counts (each stitch batch's grouping lives in its own
work manifest, not the roll), and negatives carry per-frame solved
photometric gains, per-pair pre-gain overlap MAD, and a per-frame solved
scale (the global layout is a similarity, not a rigid transform). The
record's shape is unchanged from the JSON-manifest era
otherwise — `to_dict()` still emits exactly the fields
`roll-manifest.schema.json` and the `roll info` event describe — but the
file is gone: `load_roll_manifest` reads rows through
`negative_space.library.repo`, and every writer changes them through
`mutate_roll_manifest`, one transaction against the roll as it is now
(docs/TRANSACTIONAL_WRITES_PLAN.md). A roll "exists" when it is
registered in the library database (which `roll init` does);
there is no migration from JSON files, because the app never shipped.

The structural-validation layer that guarded against corrupt or foreign JSON
files is gone with the file: the database is written only by this program.
What survives is the output-path containment check on load, which is cheap
and protects the pipelines from a tampered row.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from negative_space.events import Code
from negative_space.icc_profile import ProfileKind, profile_record
from negative_space.library import repo
from negative_space.manifest import (
    BadManifestError,
    SourceRecord,
    resolve_within,
)

ROLL_MANIFEST_FORMAT_VERSION = 10
ROLL_MANIFEST_KIND = "roll"

# The extended metadata fields, in display order. Every one lives on both
# `RollMetadata` (the roll-level fallback) and `NegativeMetadata` (the
# explicit per-image value); `effective_metadata` resolves the pair.
METADATA_FIELDS = ("city", "state", "lens", "caption")
# Roll-only extended metadata: no negative columns, no per-image override.
# A roll is shot on one body, so `camera` has no per-negative value.
ROLL_ONLY_METADATA_FIELDS = ("film", "iso", "camera")

# `short_id` starts at six characters of the run's UUID and lengthens until
# it is free within the roll.
SHORT_ID_LENGTHS = (6, 8, 10)


class RollInvariantMismatchError(Exception):
    """Maps to `ROLL_INVARIANT_MISMATCH`: this run's parameters differ from
    the ones the roll already established. Kept distinct from
    `MANIFEST_MISMATCH`, which is the Phase 1 work manifest's code, so the
    two never share a code."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = Code.ROLL_INVARIANT_MISMATCH
        self.message = message


def _now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat() + "Z"


@dataclasses.dataclass(frozen=True)
class PairRecord:
    a: str
    b: str
    inliers: int
    good_matches: int
    inlier_ratio: float
    rms_residual_px: float
    scale_drift: float
    overlap_fraction: float | None
    # Post-gain residual — the value the MAX_OVERLAP_MAD gate checks.
    overlap_mad: float | None
    # The same measurement taken before per-frame gain compensation; the
    # diagnostic that explains why a gain was applied.
    overlap_mad_pregain: float | None
    accepted: bool

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class FrameRecord:
    name: str
    rotation_deg: float
    translation: tuple[float, float]
    # Solved per-channel (R, G, B) photometric gain; the frame's warped
    # linear values were multiplied by this before the blend. Geometric
    # mean of the gains across a negative's frames is 1 by construction.
    gain: tuple[float, float, float]
    # Solved per-frame isotropic scale: the global layout is a similarity,
    # not a rigid transform. Geometric
    # mean of the scales across a negative's frames is 1 by construction,
    # the same gauge convention as `gain`.
    scale: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "rotation_deg": self.rotation_deg,
            "translation": list(self.translation),
            "gain": list(self.gain),
            "scale": self.scale,
        }


@dataclasses.dataclass(frozen=True)
class RollSourceRecord:
    """As Phase 1's `SourceRecord`, plus `run_id` naming the run that first
    contributed it. Phase 1's `SourceRecord` is shared with the work
    manifest and must not grow a field, so the roll keeps its own record."""

    filename: str
    absolute_path: str
    size: int
    mtime: float
    sha256: str
    run_id: str
    # Per-channel fraction of pixels at or above sensor white, measured in
    # the prepare stage at decode. Null when the contributing run predates
    # the measurement.
    scan_clip_fractions: tuple[float, float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["scan_clip_fractions"] = (
            None if self.scan_clip_fractions is None else list(self.scan_clip_fractions)
        )
        return data


@dataclasses.dataclass
class CaptureTime:
    """`source_datetime_original` is what the negative's first frame actually
    carries; `intended_` is what the metadata stage wants; `applied_` is
    what was last written into the published TIFF. A negative is *dirty*
    when the last two differ."""

    source_datetime_original: str | None = None
    intended_datetime_original: str | None = None
    applied_datetime_original: str | None = None
    date_override: str | None = None
    # Frame log's logged local wall time (`YYYY-MM-DDTHH:MM:SS`) and UTC
    # offset (`±HH:MM`). Older rows lack both keys and read back as None.
    logged_datetime_original: str | None = None
    logged_offset: str | None = None
    # The time this negative ranks at in the roll's sequence when it is not
    # its own first frame's: a re-scan that took over an earlier negative in
    # place (`stitch --replaces`, `--sequence-as`) keeps that negative's slot.
    # Same camera-clock terms as `source_datetime_original`. Older rows lack
    # the key and read back as None.
    sequence_datetime_original: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaptureTime:
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


@dataclasses.dataclass
class RunRecord:
    """One invocation of `run` or `stitch` that added negatives to this
    roll. `short_id` is assigned by `append_run` and never recomputed, so
    `negative_id`s are stable for the life of the roll."""

    run_id: str
    kind: str
    status: str
    started_at: str
    short_id: str = ""
    convert_run_id: str | None = None
    input_folder: str | None = None
    source_order: list[str] = dataclasses.field(default_factory=list)
    work_dir: str | None = None
    finished_at: str | None = None
    # D-4: the per-channel median of the run's negatives' bounds, recorded
    # so the data for a roll-consistency feature exists from day one.
    # Nothing reads it yet.
    normalization_aggregate: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "short_id": self.short_id,
            "kind": self.kind,
            "status": self.status,
            "convert_run_id": self.convert_run_id,
            "input_folder": self.input_folder,
            "source_order": self.source_order,
            "work_dir": self.work_dir,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "normalization_aggregate": self.normalization_aggregate,
        }


@dataclasses.dataclass
class NegativeMetadata:
    """The extended metadata fields a negative carries *explicitly* (the
    extended-metadata editing feature). A `None` means "inherit the roll's
    fallback" — the effective value is the negative's own, else the roll's.
    Serialized as the negative's nested `metadata` object; every key is
    required-nullable in `roll-manifest.schema.json`, so rows written before
    the feature existed (which carry NULLs) read back unchanged. `camera` is
    roll-only and has no field here."""

    city: str | None = None
    state: str | None = None
    lens: str | None = None
    caption: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class NegativePlace:
    """Where a negative was shot, as imported from the Frame log. Belongs to
    the negative only: it has no roll-level fallback, so it is not part of
    `NegativeMetadata`."""

    latitude: float | None = None
    longitude: float | None = None
    gps_accuracy_m: float | None = None
    location_name: str | None = None
    address: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> NegativePlace:
        data = data or {}
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


@dataclasses.dataclass
class NegativeRecord:
    negative_id: str
    run_id: str
    members: list[str]
    expected_output: str
    fill_color: tuple[int, int, int]
    status: str = "pending"
    # The 1-based position in the roll, recomputed by `roll_sequence.py`.
    # Null while unranked (pending/failed).
    sequence: int | None = None
    capture_time: CaptureTime = dataclasses.field(default_factory=CaptureTime)
    # The negative's explicit extended-metadata values (None = inherit the
    # roll's fallback).
    metadata: NegativeMetadata = dataclasses.field(default_factory=NegativeMetadata)
    # The linked Frame log frame's uid, and the frame's place.
    framelog_frame_uid: str | None = None
    place: NegativePlace = dataclasses.field(default_factory=NegativePlace)
    # `{name, size, sha256, width, height}`; a plain dict rather than a
    # dataclass because Phase 1's `OutputRecord` has no dimensions and this
    # module's dataclass list is fixed by the plan.
    output: dict[str, Any] | None = None
    frames: list[FrameRecord] = dataclasses.field(default_factory=list)
    pairs: list[PairRecord] = dataclasses.field(default_factory=list)
    global_rms_px: float | None = None
    canvas: tuple[int, int] | None = None  # (width, height)
    valid_rect: tuple[int, int, int, int] | None = None
    # The normalization record: per-negative bounds, metering, observed
    # extrema, headroom clipping, and the rebate finding. Null when this
    # build predates normalization or the negative never published.
    normalization: dict[str, Any] | None = None
    # The auto-crop evidence block — `{"result": "seeded" | "reseeded" |
    # "refused" | "no_format", "reason": str | None, "picture_fraction":
    # float | None, "fill_fraction": float | None, "version": int}`. Written
    # by the stitch only, recorded, read by nothing: it lets the measurement
    # gate (docs/AUTO_CROP_PLAN.md §9) see refusal rates on real rolls
    # without re-running the stitch. Null when auto-crop was off.
    auto_crop: dict[str, Any] | None = None
    # The fitted rig-tilt rectification: `l` in 1/px, the centre it acts
    # about, and the fit's before/after diagnostics. Null when the fit was
    # rejected, the negative failed before it ran, or this build predates
    # it.
    rectification: dict[str, Any] | None = None
    # The normalized fill value, recorded beside `fill_color` for the same
    # reason: a file is interpretable without knowing which build wrote it.
    normalized_fill: float | None = None
    # Never set: the rebate is not cleanly detectable with a generic
    # straight-edge finder. The field stays in the contract; its value is
    # always null.
    rebate_deviation_px: float | None = None
    # Whether registration needed the CLAHE retry (stitch_pipeline.py's
    # `_solve_negative`) to solve this negative's layout — recorded per
    # negative because the roll-level `stitch_params` records the fallback
    # threshold as a fixed policy, not which negatives actually needed it.
    used_clahe_fallback: bool = False
    error_code: str | None = None
    error_message: str | None = None
    # CLI-generated small preview of the published TIFF, as rendered with
    # the negative's edits applied so far; set by `previews.py`, consumed
    # by the app's Edit tab. Null until first generated.
    preview_path: str | None = None
    # 2D grid stitching. All four are null for a negative written by a
    # pre-grid build, and
    # for one whose cell assignment failed (`grid_cells` then carries no
    # solved map, and the pitch/alignment ratios nothing to measure).
    grid: dict[str, int] | None = None  # {"across": A, "down": D} as declared
    grid_cells: dict[str, list[int]] | None = None  # member name -> [row, col], solved
    grid_pitch_ratio: float | None = None  # §4.2(a); null when unmeasurable
    grid_alignment_ratio: float | None = None  # §4.2(b)

    def to_dict(self) -> dict[str, Any]:
        return {
            "negative_id": self.negative_id,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "members": self.members,
            "expected_output": self.expected_output,
            "status": self.status,
            "output": self.output,
            "frames": [f.to_dict() for f in self.frames],
            "pairs": [p.to_dict() for p in self.pairs],
            "global_rms_px": self.global_rms_px,
            "canvas": (
                None
                if self.canvas is None
                else {"width": self.canvas[0], "height": self.canvas[1]}
            ),
            "valid_rect": None if self.valid_rect is None else list(self.valid_rect),
            "fill_color": list(self.fill_color),
            "normalized_fill": self.normalized_fill,
            "normalization": self.normalization,
            "auto_crop": self.auto_crop,
            "rectification": self.rectification,
            "rebate_deviation_px": self.rebate_deviation_px,
            "used_clahe_fallback": self.used_clahe_fallback,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "capture_time": self.capture_time.to_dict(),
            "metadata": self.metadata.to_dict(),
            "framelog_frame_uid": self.framelog_frame_uid,
            "place": self.place.to_dict(),
            "preview_path": self.preview_path,
            "grid": self.grid,
            "grid_cells": self.grid_cells,
            "grid_pitch_ratio": self.grid_pitch_ratio,
            "grid_alignment_ratio": self.grid_alignment_ratio,
        }


@dataclasses.dataclass
class RollMetadata:
    """The roll's metadata stage record. `roll_capture_date` is the
    fallback date every negative without a `date_override` ranks on; the
    extended-metadata fields are the roll-level fallbacks each negative
    without its own value inherits (`film`, `iso` and `camera` are
    roll-only: no negative overrides them)."""

    roll_capture_date: str | None = None
    last_applied_at: str | None = None
    film: str | None = None
    iso: str | None = None
    city: str | None = None
    state: str | None = None
    camera: str | None = None
    lens: str | None = None
    caption: str | None = None
    # The linked Frame log roll (docs/METADATA_IMPORT_PLAN.md section 4.2).
    framelog_roll_uid: str | None = None
    framelog_roll_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def effective_metadata(
    roll_metadata: RollMetadata, negative_metadata: NegativeMetadata
) -> dict[str, str | None]:
    """The extended-metadata live fallback: per field, the negative's own
    explicit value when it has one, else the roll's. Nothing is copied
    between rows — changing a roll-level value instantly covers every
    negative without an explicit one, and a negative added later inherits
    the roll's values without a write. A negative's value that is `None`,
    empty or whitespace-only is not an override. The roll-only fields
    (`film`, `iso`, `camera`) always come from the roll."""
    result: dict[str, str | None] = {}
    for field in METADATA_FIELDS:
        # A blank or whitespace-only override is "not defined": it falls
        # back to the roll's value.
        result[field] = _present(getattr(negative_metadata, field)) or _present(
            getattr(roll_metadata, field)
        )
    for field in ROLL_ONLY_METADATA_FIELDS:
        result[field] = _present(getattr(roll_metadata, field))
    return result


def _present(value: str | None) -> str | None:
    """The stripped value, or `None` when it is missing or blank."""
    if value is None:
        return None
    return value.strip() or None


@dataclasses.dataclass(frozen=True)
class RollInvariants:
    """The roll-invariant set. Everything else — input folder, source list,
    order, grouping, and the batch's `shots_per_negative` — is expected to
    differ between runs and is never compared.

    `icc_profile_sha256` is the *intermediates'* linear profile, sourced
    from the work manifest; `published_icc_profile_sha256` is the density
    profile the published TIFF is tagged with."""

    processing_params: dict[str, Any]
    icc_profile_sha256: str
    stitch_params: dict[str, Any]
    published_icc_profile_sha256: str = ""


MATRIX_VERSION = 1


@dataclasses.dataclass(frozen=True)
class CameraColor:
    """The roll manifest's `camera_color` block: the capturing body's
    colour response, written by the stitch stage from the run's first
    source and then **frozen** — a property of the camera body, and a roll
    is shot on one rig.

    This is recorded data, not a roll invariant: it affects no
    published pixel — the export's render reads it — so it must not sit in
    `processing_params`, whose exact-dict equality is the
    `ROLL_INVARIANT_MISMATCH` check; that would break every existing roll
    and drag in the upgrade-shim machinery for a value the decode never
    uses. A later run whose source reports a different matrix (a different
    body mid-roll) warns `CAMERA_MATRIX_CONFLICT` and keeps the frozen
    value — a warning, not an error, because half the roll may already be
    exported."""

    rgb_xyz_matrix: tuple[
        tuple[float, float, float],
        tuple[float, float, float],
        tuple[float, float, float],
    ]
    source: str  # "libraw"
    camera_model: str | None
    matrix_version: int = MATRIX_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "rgb_xyz_matrix": [list(row) for row in self.rgb_xyz_matrix],
            "source": self.source,
            "camera_model": self.camera_model,
            "matrix_version": self.matrix_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CameraColor:
        matrix = data["rgb_xyz_matrix"]
        return cls(
            rgb_xyz_matrix=tuple((row[0], row[1], row[2]) for row in matrix),
            source=data["source"],
            camera_model=data.get("camera_model"),
            matrix_version=data.get("matrix_version", MATRIX_VERSION),
        )


@dataclasses.dataclass
class RollManifest:
    negative_space_version: str
    roll_id: str
    roll_name: str
    created_at: str
    updated_at: str
    processing_params: dict[str, Any] = dataclasses.field(default_factory=dict)
    icc_profile: dict[str, str] = dataclasses.field(default_factory=dict)
    # The density profile the published TIFFs carry (section 3.12); the
    # other two profile facts are `icc_profile` (the intermediates', from
    # the work manifest) and `stitch_params`.
    published_icc_profile: dict[str, str] = dataclasses.field(default_factory=dict)
    stitch_params: dict[str, Any] = dataclasses.field(default_factory=dict)
    runs: list[RunRecord] = dataclasses.field(default_factory=list)
    sources: list[RollSourceRecord] = dataclasses.field(default_factory=list)
    negatives: list[NegativeRecord] = dataclasses.field(default_factory=list)
    metadata: RollMetadata = dataclasses.field(default_factory=RollMetadata)
    # The capturing body's colour response — written by the stitch stage's
    # first run, frozen thereafter. Recorded data for the export path,
    # deliberately NOT a roll invariant. `None` on a roll whose runs predate
    # the block; a colour roll in that state fails the export
    # (`CAMERA_MATRIX_MISSING`).
    camera_color: CameraColor | None = None
    # The roll's film kind — set via `roll set-film-kind` on the Add Scans
    # stage (or optionally at `roll init`), never rewritten once the roll
    # has runs. `None` only on manifests predating explicit film kind (§5.2:
    # treated as frozen colour when the roll already has runs).
    film: dict[str, Any] | None = None
    # REBATE_ANCHORING §3.1: the roll's film-base reference. `None` until
    # `roll set-base-frame` attaches one; replaceable while `locked_at` is
    # None; frozen for the life of the roll once the first negative has been
    # published against it (§3.2). A roll cannot be stitched without one.
    film_base: dict[str, Any] | None = None
    # docs/FLATFIELD_REFERENCE.md §3.1: the roll's bare-light flat-field
    # reference. `None` until `roll set-flatfield-reference` attaches one;
    # replaceable while `locked_at` is None; frozen once the first negative
    # publishes.
    flat_field: dict[str, Any] | None = None
    # Convenience defaults for starting the roll's *next* capture/stitch
    # run — `{"grid": {"across", "down"} | None, "interval_seconds": int |
    # None, "format": str | None, "auto_crop": bool}`. Pre-fill hints
    # for the next capture/stitch run; stitching reads `format` and
    # `auto_crop` to seed auto-crop when enabled. Unlike `film`, they
    # stay editable for the life of the roll (`roll set-setup`). `None`
    # on a roll predating this feature or one nothing has been set on yet.
    setup: dict[str, Any] | None = None
    # docs/ROLL_HIGHLIGHT_LOCK.md §1: the roll's highlight-colour estimate —
    # `{"k": [r, g, b], "qualifying_count": n, "measure_version": v}` or
    # `None` on a mono roll, a roll with no locked film base, or a colour
    # roll with no qualifying negative yet. Recomputed wholesale (never
    # merged) at the end of every stitch run and every negative removal —
    # `highlight_lock.compute_roll_highlight_lock` is the only writer.
    # Additive and NOT a roll invariant (§3.3, same posture as
    # `camera_color`): it shapes no published pixel, only the render path,
    # so an old roll benefits immediately without re-stitching and without
    # tripping the `ROLL_PREDATES_FILM_BASE` gate.
    highlight_lock: dict[str, Any] | None = None
    # Library metadata only — not part of the on-disk manifest schema. Set
    # when a stitch runs with ``--defer-roll-refresh``; cleared by
    # ``roll refresh``. Loaded from the database on every read.
    refresh_pending: bool = False
    manifest_format_version: int = ROLL_MANIFEST_FORMAT_VERSION
    manifest_kind: str = ROLL_MANIFEST_KIND

    def negative(self, negative_id: str) -> NegativeRecord:
        for n in self.negatives:
            if n.negative_id == negative_id:
                return n
        raise KeyError(negative_id)

    def run(self, run_id: str) -> RunRecord:
        for r in self.runs:
            if r.run_id == run_id:
                return r
        raise KeyError(run_id)

    def all_expected_outputs(self) -> list[str]:
        return [n.expected_output for n in self.negatives]

    def invariants(self) -> RollInvariants:
        return RollInvariants(
            processing_params=self.processing_params,
            icc_profile_sha256=self.icc_profile.get("sha256", ""),
            stitch_params=self.stitch_params,
            published_icc_profile_sha256=self.published_icc_profile.get("sha256", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_format_version": self.manifest_format_version,
            "manifest_kind": self.manifest_kind,
            "negative_space_version": self.negative_space_version,
            "roll_id": self.roll_id,
            "roll_name": self.roll_name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "processing_params": self.processing_params,
            "icc_profile": self.icc_profile,
            "published_icc_profile": self.published_icc_profile,
            "stitch_params": self.stitch_params,
            "runs": [r.to_dict() for r in self.runs],
            "sources": [s.to_dict() for s in self.sources],
            "negatives": [n.to_dict() for n in self.negatives],
            "metadata": self.metadata.to_dict(),
            "camera_color": (
                None if self.camera_color is None else self.camera_color.to_dict()
            ),
            "film": self.film,
            "film_base": self.film_base,
            "flat_field": self.flat_field,
            "highlight_lock": self.highlight_lock,
            "setup": self.setup,
        }


def new_roll_manifest(
    *, roll_id: str, roll_name: str, film_kind: str | None = None
) -> RollManifest:
    """The one constructor of an empty roll. No runs, no sources, no
    negatives — and no grouping of its own, since `shots_per_negative` is
    each stitch batch's choice, not the roll's.

    `icc_profile` is seeded from the bundled linear profile's compile-time
    constants and `published_icc_profile` from the density profile matching
    `film_kind` when set (DENSITY vs DENSITY_GREY), because both hashes are
    roll invariants. `film.kind` is chosen on the Add Scans
    stage via `roll set-film-kind` when `film_kind` is omitted here.
    `processing_params` and `stitch_params` stay empty — they are
    established by the first run, and `check_roll_invariants` knows not to
    compare them until then.
    """
    from negative_space.icc_profile import published_profile_kind
    from negative_space.manifest import current_negative_space_version

    now = _now_iso()
    return RollManifest(
        negative_space_version=current_negative_space_version(),
        roll_id=roll_id,
        roll_name=roll_name,
        created_at=now,
        updated_at=now,
        processing_params={},
        icc_profile=profile_record(ProfileKind.LINEAR),
        published_icc_profile=profile_record(
            published_profile_kind(film_kind or "colour")
        ),
        stitch_params={},
        film=None if film_kind is None else {"kind": film_kind},
    )


def stamp_derived_state(manifest: RollManifest) -> None:
    """Rewrite `updated_at` and recompute every negative's `sequence`, in
    place. The one implementation shared by `write_roll_manifest` and
    `repo.mutate_roll` / `repo.insert_roll`. `sequence` depends on every
    negative and run, so it must run on the manifest about to be saved.
    The import is local to avoid a circular import: this module builds
    `RollManifest`, and `roll_sequence` reads it."""
    from negative_space.roll_sequence import sequence_negatives

    manifest.updated_at = _now_iso()
    rank_by_id = {
        negative_id: rank
        for rank, negative_id in enumerate(sequence_negatives(manifest), start=1)
    }
    for negative in manifest.negatives:
        negative.sequence = rank_by_id.get(negative.negative_id)


def write_roll_manifest(output_dir: Path, manifest: RollManifest) -> None:
    """Snapshot save: make the library database equal the given copy,
    registering (or moving) the roll row for `output_dir` as a side effect.

    Every run and negative row missing from `manifest` is deleted (a
    negative's edits go with it), so a stale copy silently reverts or deletes
    another writer's work. It is kept for building test fixtures only, and
    must never run against a roll another writer may be using. Production
    code changes a roll with `mutate_roll_manifest` (or `repo.insert_roll`
    for a new one); `transactional_writes_test.py` fails if a production
    module calls this.

    The derived state (`stamp_derived_state`) is rewritten on every write, so
    this mutates the manifest it is given."""
    stamp_derived_state(manifest)
    repo.save_roll(output_dir, manifest)


def mutate_roll_manifest[T](
    output_dir: Path | None,
    fn: Callable[[RollManifest], T],
    **kw: Any,
) -> tuple[RollManifest, T]:
    """`repo.mutate_roll` for the roll at `output_dir`: one read-modify-write
    transaction against fresh state, returning `(committed manifest, fn's
    result)`. Production code calls this, not `repo.mutate_roll`.

    `**kw` is `repo.mutate_roll`'s `roll_id=` / `folder=`. When `roll_id` is
    given it identifies the roll and `output_dir` is only the folder the
    output paths are checked against (pass the roll's current folder, or
    None to check against `folder`). The mutated manifest's output paths
    are validated like `load_roll_manifest` does, inside the transaction:
    `BadManifestError` rolls the change back."""
    roll_dir = None if kw.get("roll_id") is not None else output_dir
    base = output_dir if output_dir is not None else kw.get("folder")

    def validated(manifest: RollManifest) -> T:
        result = fn(manifest)
        if base is not None:
            _validate_output_paths_within(base, manifest)
        return result

    return repo.mutate_roll(roll_dir, validated, **kw)


def estimate_roll_manifest_size(manifest: RollManifest) -> int:
    """A stand-in for the roll record's storage cost in the disk-space
    check: the JSON encoding of the manifest is a fine proxy for the rows it
    becomes in the database."""
    return len(json.dumps(manifest.to_dict()).encode("utf-8"))


def _validate_output_paths_within(output_dir: Path, manifest: RollManifest) -> None:
    for negative in manifest.negatives:
        names = [negative.expected_output]
        if negative.output is not None:
            names.append(negative.output["name"])
        for name in names:
            try:
                resolve_within(output_dir, name)
            except ValueError as exc:
                raise BadManifestError(str(exc)) from exc


def load_roll_manifest(output_dir: Path) -> RollManifest:
    """Load the roll registered at `output_dir` from the library database.
    Raises `repo.RollNotRegisteredError` (code `ROLL_NOT_FOUND`) when no roll
    is registered there, and `BadManifestError` when a loaded negative names
    an output that escapes `output_dir`."""
    manifest = repo.load_roll(output_dir)
    _validate_output_paths_within(output_dir, manifest)
    return manifest


# --- Invariants, additive runs, naming ------------------------------------

# `flat_field`/`chromatic_aberration` name the flat-field profile a run
# used. A roll does not lock to one profile: different runs into the same
# roll may each choose a different profile, so these two keys are excluded
# from the processing-params comparison below. Everything else in
# `processing_params` (the raw decode settings, the normalization
# constants) is still established by the first run and held invariant.
ROLL_PROFILE_PROCESSING_PARAMS_KEYS = ("flat_field", "chromatic_aberration")

# `stitch_params["geometry"]` (`_stitch_params` in stitch_pipeline.py) is
# the same profile's optional geometric calibration bucket — excluded here
# for the same reason. `"auto_crop"` is the auto-crop detector's constants:
# it shapes an ops-log seed, never published pixels, so it is refreshed by
# every run rather than held invariant (and a roll stitched before it
# existed must not mismatch). `"clahe_fallback_passes"` is the list of
# fallback detection images a failing negative is retried with; it only
# rescues negatives that would otherwise fail, so a roll stitched before the
# log pass existed must not mismatch either.
ROLL_PROFILE_STITCH_PARAMS_KEYS = ("geometry", "auto_crop", "clahe_fallback_passes")


def _processing_params_for_invariant_check(params: dict[str, Any]) -> dict[str, Any]:
    """The stored `normalize` block is upgraded through
    `normalization.upgrade_normalize_params` before comparison, so
    a v1 roll compares equal to a v2 build whose new constants sit at their
    defaults. Idempotent; a no-op for v2+ blocks."""
    from negative_space.normalization import upgrade_normalize_params

    compared = dict(params)
    if "normalize" in compared:
        compared["normalize"] = upgrade_normalize_params(compared["normalize"])
    return {
        key: value
        for key, value in compared.items()
        if key not in ROLL_PROFILE_PROCESSING_PARAMS_KEYS
    }


def _stitch_params_for_invariant_check(params: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in params.items()
        if key not in ROLL_PROFILE_STITCH_PARAMS_KEYS
    }


def check_roll_invariants(
    manifest: RollManifest, candidate_params: RollInvariants
) -> None:
    """The roll-invariant check, replacing Phase 2's
    `check_roll_rerun_matches` entirely. Input folder, source list, order,
    grouping, each batch's `shots_per_negative`, and the flat-field profile
    (including its optional geometric calibration) are *expected* to differ
    between runs and are never compared.

    The other three invariants are established by the first run, so a roll
    with no runs yet is unseeded and passes; the caller then assigns them.
    This function never mutates. Raises `RollInvariantMismatchError`.
    """
    if not manifest.runs:
        return

    if _processing_params_for_invariant_check(
        manifest.processing_params
    ) != _processing_params_for_invariant_check(candidate_params.processing_params):
        raise RollInvariantMismatchError(
            "this run's processing settings differ from the roll's"
        )
    if manifest.icc_profile.get("sha256") != candidate_params.icc_profile_sha256:
        raise RollInvariantMismatchError(
            "this run's ICC profile differs from the roll's"
        )
    if (
        manifest.published_icc_profile.get("sha256", "")
        != candidate_params.published_icc_profile_sha256
    ):
        raise RollInvariantMismatchError(
            "this run's published ICC profile differs from the roll's"
        )
    if _stitch_params_for_invariant_check(
        manifest.stitch_params
    ) != _stitch_params_for_invariant_check(candidate_params.stitch_params):
        raise RollInvariantMismatchError(
            "this run's stitch settings differ from the roll's"
        )


def append_run(manifest: RollManifest, run: RunRecord) -> None:
    """Append `run` to the roll, assigning its `short_id`.

    `run_id` is a UUID, so six hex characters can collide between two runs
    of one roll. Lengthen to eight, then ten, then the whole `run_id`, until
    the value is free. The chosen value is stored on the record and never
    recomputed, so `negative_id`s are stable for the life of the roll.
    """
    taken = {r.short_id for r in manifest.runs}
    for length in SHORT_ID_LENGTHS:
        candidate = run.run_id[:length]
        if candidate not in taken:
            run.short_id = candidate
            break
    else:
        run.short_id = run.run_id
    manifest.runs.append(run)


def merge_sources(
    manifest: RollManifest, sources: list[SourceRecord], run_id: str
) -> None:
    """`sources` is keyed by `sha256`. A file already present is never
    appended twice, even from a different folder or under a different
    name, and keeps the `run_id` of the run that *first* contributed it."""
    known = {s.sha256 for s in manifest.sources}
    for source in sources:
        if source.sha256 in known:
            continue
        known.add(source.sha256)
        manifest.sources.append(
            RollSourceRecord(
                filename=source.filename,
                absolute_path=source.absolute_path,
                size=source.size,
                mtime=source.mtime,
                sha256=source.sha256,
                run_id=run_id,
                scan_clip_fractions=source.scan_clip_fractions,
            )
        )


def format_negative_id(short_id: str, index: int) -> str:
    """`<run.short_id>-negative-NN`, `NN` being the existing per-run
    two-digit index."""
    return f"{short_id}-negative-{index:02d}"


def _claimed_output_names(
    manifest: RollManifest, negative_id: str, adoptable: set[str] | None = None
) -> set[str]:
    """Every name held by some *other* negative, minus `adoptable` — names
    the current group is about to adopt or free, so they are available."""
    claimed: set[str] = set()
    for n in manifest.negatives:
        if n.negative_id == negative_id:
            continue
        claimed.add(n.expected_output)
        if n.output is not None:
            claimed.add(n.output["name"])
    return claimed - (adoptable or set())


# A tethered capture's frames are `<yyyymmdd-HHMMSS>_<shot>.NEF`; the `_<shot>`
# is the frame's place *within* its negative, so every negative's first frame
# ends `_01` and the plain stem rule would publish them all as `..._01.tif`.
_TETHERED_MEMBER_STEM = re.compile(r"^(?P<stamp>\d{8}-\d{6}(?:-\d+)?)_\d{2}$")
_TETHERED_OUTPUT_NAME = re.compile(
    r"^\d{8}-\d{6}(?:-\d+)?_(?P<number>\d+)(?:-\d+)?\.tif$"
)


def _tethered_output_stem(
    manifest: RollManifest, first_member: str, negative_id: str
) -> str | None:
    """For a tethered capture's group, `<stamp>_<NN>` where `NN` runs through
    the roll's negatives in the order they are first published (01, 02, …);
    `None` for any other source name, which keeps the plain stem rule.

    A negative that already holds such a name keeps it, so asking again for
    the same `negative_id` gives the same answer."""
    match = _TETHERED_MEMBER_STEM.match(Path(first_member).stem)
    if match is None:
        return None
    numbers: list[int] = []
    for negative in manifest.negatives:
        named = _TETHERED_OUTPUT_NAME.match(negative.expected_output)
        if named is None:
            continue
        if negative.negative_id == negative_id:
            return Path(negative.expected_output).stem
        numbers.append(int(named.group("number")))
    return f"{match.group('stamp')}_{max(numbers, default=0) + 1:02d}"


def allocate_output_name(
    manifest: RollManifest,
    first_member: str,
    negative_id: str,
    adoptable: set[str] | None = None,
) -> str:
    """The output-naming rule, and the **only** place a published
    name is chosen.

    Phase 2's rule unchanged — the stem of the group's first member in
    canonical order, plus `.tif` — with one addition: if that name is already
    claimed by a *different* `negative_id`, append `-2`, `-3`, … until free.
    `adoptable` names names of negatives the current group covers, which this
    run is about to adopt or remove, so they count as free. Re-stitching an
    adopted negative keeps its existing name, which the pipeline reuses
    rather than re-allocating.
    """
    claimed = _claimed_output_names(manifest, negative_id, adoptable)
    stem = (
        _tethered_output_stem(manifest, first_member, negative_id)
        or Path(first_member).stem
    )
    candidate = f"{stem}.tif"
    suffix = 1
    while candidate in claimed:
        suffix += 1
        candidate = f"{stem}-{suffix}.tif"
    return candidate
