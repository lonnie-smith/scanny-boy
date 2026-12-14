"""SQLAlchemy ORM models for the library database.

One row per domain record, mirroring `roll_manifest.py`'s dataclasses:
`rolls`/`runs`/`sources`/`negatives` carry the fields the app queries or
constrains as real columns, and everything with manifest-schema structure
(`processing_params`, `frames`, `pairs`, `output`, ...) is stored as JSON
text — it is only ever read back whole, never queried piecemeal.

`edits` is the nondestructive editing ops log: an ordered list of operations
per negative, replayed at export time. `negative_id` is the published,
stable identifier from `roll_manifest.format_negative_id`, so an edit
survives re-stitching the negative it belongs to.
"""

from __future__ import annotations

import json
import typing

from sqlalchemy import (
    Float as SQLFloat,
)
from sqlalchemy import (
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

# The extended metadata fields (docs/ARCHITECTURE.md, "extended metadata
# editing"): present on both `rolls` (the roll-level fallback) and
# `negatives` (the explicit per-image value that wins). Everything except
# `caption` is also a `metadata_values` catalog field the typeahead offers.
# `film`, `iso` and `camera` are roll-only (no `negatives` column).
METADATA_FIELDS = ("city", "state", "lens", "caption")
ROLL_ONLY_METADATA_FIELDS = ("film", "iso", "camera")


class JSONText(TypeDecorator):
    """A TEXT column that transparently serialises JSON values."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value: typing.Any, dialect: typing.Any) -> str | None:
        return None if value is None else json.dumps(value, sort_keys=True)

    def process_result_value(
        self, value: str | None, dialect: typing.Any
    ) -> typing.Any:
        return None if value is None else json.loads(value)


class Base(DeclarativeBase):
    pass


class RollRow(Base):
    __tablename__ = "rolls"

    roll_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # The folder the roll was last written to. `roll list` filters on this;
    # `roll rename` updates it when the folder moves.
    folder_path: Mapped[str] = mapped_column(Text, unique=True, index=True)
    roll_name: Mapped[str] = mapped_column(Text)
    negative_space_version: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text)
    processing_params: Mapped[dict] = mapped_column(JSONText)
    icc_profile: Mapped[dict] = mapped_column(JSONText)
    # The density profile the published TIFFs carry; a roll invariant
    # beside `icc_profile`.
    published_icc_profile: Mapped[dict] = mapped_column(JSONText)
    stitch_params: Mapped[dict] = mapped_column(JSONText)
    # `metadata`: two nullable strings rather than a nested object.
    roll_capture_date: Mapped[str | None] = mapped_column(Text)
    last_applied_at: Mapped[str | None] = mapped_column(Text)
    # Roll-only extended metadata: film stock and ISO rating. Nullable
    # throughout — pre-0009 rows read back with NULLs.
    film: Mapped[str | None] = mapped_column(Text)
    iso: Mapped[str | None] = mapped_column(Text)
    # The capturing body's colour response:
    # `{"rgb_xyz_matrix": [[...], [...], [...]], "source": "libraw",
    # "camera_model": ..., "matrix_version": 1}`. Nullable throughout —
    # pre-0010 rolls read back with NULL and no block.
    camera_color: Mapped[dict | None] = mapped_column(JSONText)
    # docs/METADATA_IMPORT_PLAN.md section 4.1: the linked Frame log roll.
    # Nullable throughout — pre-0022 rows read back with NULLs.
    framelog_roll_uid: Mapped[str | None] = mapped_column(Text)
    framelog_roll_number: Mapped[int | None] = mapped_column(Integer)
    # The roll-level extended-metadata fallbacks: what every negative
    # without its own explicit value displays and exports. Nullable
    # throughout — pre-0006 rows (and a roll nothing was typed into) are
    # all-NULL.
    city: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(Text)
    camera: Mapped[str | None] = mapped_column(Text)
    lens: Mapped[str | None] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    # The roll's frozen film-kind decision — a JSON
    # object (`{kind, source, statistic, samples, detector_version}`) or
    # NULL until the first stitch run seeds it. Not to be confused with
    # `film` above, the free-text film-stock metadata string.
    film_kind: Mapped[dict | None] = mapped_column(JSONText)
    # The roll's film-base reference — a JSON object
    # (`density`, `locked_at`, `attached_at`, `source_name`, `source_sha256`,
    # `camera_model`, `chosen_index`, `populations`, `clipped_fractions`,
    # `grid_cells`, `measure_version`, `exposure`) or NULL until
    # `roll set-base-frame` attaches one. Nullable throughout — pre-0012
    # rows read back with NULL and no block.
    film_base: Mapped[dict | None] = mapped_column(JSONText)
    # docs/ROLL_HIGHLIGHT_LOCK.md §1: the roll's highlight-colour estimate —
    # `{"k": [r, g, b], "qualifying_count": n, "measure_version": v}` — or
    # NULL on a mono roll, a roll with no locked film base, or before this
    # build. Recomputed wholesale at the end of every stitch run and every
    # negative removal; nullable throughout, same posture as `film_base`.
    highlight_lock: Mapped[dict | None] = mapped_column(JSONText)
    # The roll's bare-light flat-field reference — a JSON object
    # (`gain_map_path`, `gain_map_sha256`, `source_name`, `source_sha256`,
    # `reference_width`, `reference_height`, `rig_profile_id`, `params`,
    # `locked_at`, `attached_at`) or NULL until `roll set-flatfield-reference`
    # attaches one. Nullable throughout — pre-0016 rows read back with NULL.
    flat_field: Mapped[dict | None] = mapped_column(JSONText)
    # docs/TETHER_PLAN.md §4.4: set by a deferred stitch, cleared by
    # `roll refresh`. Nullable throughout — pre-0017 rows read back as NULL
    # (treated as false).
    refresh_pending: Mapped[bool | None] = mapped_column(Integer, nullable=True)
    # Convenience defaults for the roll's next capture/stitch run —
    # `{"grid", "interval_seconds", "format"}`, editable at any time.
    # Nullable throughout — pre-0018 rows read back with NULL.
    setup: Mapped[dict | None] = mapped_column(JSONText)


class RunRow(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    roll_id: Mapped[str] = mapped_column(
        Text, ForeignKey("rolls.roll_id", ondelete="CASCADE"), index=True
    )
    # Position in the manifest's `runs` list; restores list order on load.
    ordinal: Mapped[int] = mapped_column(Integer)
    short_id: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    convert_run_id: Mapped[str | None] = mapped_column(Text)
    input_folder: Mapped[str | None] = mapped_column(Text)
    source_order: Mapped[list] = mapped_column(JSONText)
    work_dir: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[str] = mapped_column(Text)
    finished_at: Mapped[str | None] = mapped_column(Text)
    # The per-channel median of the run's negatives' bounds; recorded,
    # nothing reads it yet.
    normalization_aggregate: Mapped[dict | None] = mapped_column(JSONText)


class SourceRow(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    roll_id: Mapped[str] = mapped_column(
        Text, ForeignKey("rolls.roll_id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(Text)
    absolute_path: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
    mtime: Mapped[float] = mapped_column(SQLFloat)
    sha256: Mapped[str] = mapped_column(Text)
    run_id: Mapped[str] = mapped_column(Text)
    # Per-channel fraction of pixels at or above sensor white, measured in
    # the prepare stage at decode; null when the contributing run predates
    # the measurement.
    scan_clip_fractions: Mapped[list | None] = mapped_column(JSONText)


class NegativeRow(Base):
    __tablename__ = "negatives"

    negative_id: Mapped[str] = mapped_column(Text, primary_key=True)
    roll_id: Mapped[str] = mapped_column(
        Text, ForeignKey("rolls.roll_id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    run_id: Mapped[str] = mapped_column(Text)
    sequence: Mapped[int | None] = mapped_column(Integer)
    members: Mapped[list] = mapped_column(JSONText)
    expected_output: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    output: Mapped[dict | None] = mapped_column(JSONText)
    frames: Mapped[list] = mapped_column(JSONText)
    pairs: Mapped[list] = mapped_column(JSONText)
    global_rms_px: Mapped[float | None] = mapped_column(SQLFloat)
    canvas: Mapped[dict | None] = mapped_column(JSONText)
    valid_rect: Mapped[list | None] = mapped_column(JSONText)
    fill_color: Mapped[list] = mapped_column(JSONText)
    # The per-negative normalization record and fill value; null/None when
    # this build predates normalization or the negative never published.
    normalization: Mapped[dict | None] = mapped_column(JSONText)
    normalized_fill: Mapped[float | None] = mapped_column(SQLFloat)
    # The auto-crop evidence block (docs/AUTO_CROP_PLAN.md §3.3); null when
    # auto-crop was off for the stitch that published this negative.
    auto_crop: Mapped[dict | None] = mapped_column(JSONText)
    # The fitted rig-tilt rectification; null when the fit was rejected or
    # this build predates it.
    rectification: Mapped[dict | None] = mapped_column(JSONText)
    rebate_deviation_px: Mapped[float | None] = mapped_column(SQLFloat)
    used_clahe_fallback: Mapped[bool] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    capture_time: Mapped[dict] = mapped_column(JSONText)
    # The negative's explicit extended-metadata values. A NULL (or missing,
    # for pre-0006 rows) means "inherit the roll's fallback" — the effective
    # value is the negative's own, else the roll's, per the live-fallback
    # semantics of the extended metadata feature.
    city: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(Text)
    lens: Mapped[str | None] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    # Frame log link and place (docs/METADATA_IMPORT_PLAN.md section 4.1).
    # Negative-only: no roll-level fallback. Nullable throughout — pre-0022
    # rows read back with NULLs.
    framelog_frame_uid: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float | None] = mapped_column(SQLFloat)
    longitude: Mapped[float | None] = mapped_column(SQLFloat)
    gps_accuracy_m: Mapped[float | None] = mapped_column(SQLFloat)
    location_name: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str | None] = mapped_column(Text)
    # Set by the preview generator once a small preview of the published
    # TIFF exists; null until then.
    preview_path: Mapped[str | None] = mapped_column(Text)
    # 2D grid stitching; null/None for pre-grid rows and for failed
    # assignments.
    grid: Mapped[dict | None] = mapped_column(JSONText)
    grid_cells: Mapped[dict | None] = mapped_column(JSONText)
    grid_pitch_ratio: Mapped[float | None] = mapped_column(SQLFloat)
    grid_alignment_ratio: Mapped[float | None] = mapped_column(SQLFloat)


class MetadataValueRow(Base):
    __tablename__ = "metadata_values"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Which metadata field the value belongs to (`city`, `state`, `camera`,
    # `lens` — never `caption`, which is prose rather than a canonical
    # value). The (field, value) pair is unique: the catalog remembers that
    # a value was used, not how many times.
    field: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    # ISO timestamp of the most recent use — the typeahead's
    # most-recently-used ordering key.
    last_used_at: Mapped[str] = mapped_column(Text, nullable=False)
    # The film kind (`colour` | `monochrome`) the stock implies. Only
    # meaningful for field `film`; NULL = unknown (every user-typed stock,
    # and every other field). Seeded by migration 0020 and never overwritten
    # by `upsert_metadata_values`.
    film_kind: Mapped[str | None] = mapped_column(Text)


class EditRow(Base):
    __tablename__ = "edits"
    __table_args__ = (UniqueConstraint("negative_id", "position"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    negative_id: Mapped[str] = mapped_column(
        Text, ForeignKey("negatives.negative_id", ondelete="CASCADE"), index=True
    )
    # 1-based position in the negative's ordered ops log; appended, never
    # reordered.
    position: Mapped[int] = mapped_column(Integer)
    op: Mapped[str] = mapped_column(Text)
    params: Mapped[dict] = mapped_column(JSONText)
    created_at: Mapped[str] = mapped_column(Text)


class RigProfileRow(Base):
    __tablename__ = "rig_profiles"

    profile_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # Unique so the app's profile dropdown is unambiguous.
    name: Mapped[str] = mapped_column(Text, unique=True, index=True)
    negative_space_version: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text)
    board_key: Mapped[str | None] = mapped_column(Text)
    geometry: Mapped[dict | None] = mapped_column(JSONText)
    chromatic_aberration: Mapped[dict | None] = mapped_column(JSONText)
    calibration_report: Mapped[dict | None] = mapped_column(JSONText)


class GridProfileRow(Base):
    __tablename__ = "grid_profiles"

    profile_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # Unique so the app's grouping picker is unambiguous.
    name: Mapped[str] = mapped_column(Text, unique=True, index=True)
    across: Mapped[int] = mapped_column(Integer)
    down: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(Text)
