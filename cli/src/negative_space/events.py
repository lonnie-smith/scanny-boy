"""Typed event protocol for negative-space's stdout stream.

See `shared/contract/CONTRACT.md` and `shared/contract/schema.json`, which
this module must stay consistent with.
"""

from __future__ import annotations

import dataclasses
import enum
import json
from typing import IO, Any, ClassVar

PROTOCOL_VERSION = 32


class EventType(enum.StrEnum):
    STARTED = "started"
    PROBE_RESULT = "probe_result"
    PROGRESS = "progress"
    ITEM_DONE = "item_done"
    GROUP_DONE = "group_done"
    GROUP_FAILED = "group_failed"
    WARNING = "warning"
    ERROR = "error"
    FINISHED = "finished"
    NEGATIVE_DONE = "negative_done"
    NEGATIVE_FAILED = "negative_failed"
    NEGATIVE_COMPOSED = "negative_composed"
    # Defined with the compose protocol bump; emitted by the commit's
    # publish section (docs/PARALLEL_STITCH_PLAN.md PS-3), not yet.
    NEGATIVE_PUBLISHED = "negative_published"
    ROLL_CREATED = "roll_created"
    ROLL_LIST = "roll_list"
    ROLL_INFO = "roll_info"
    ROLL_RENAMED = "roll_renamed"
    ROLL_DELETED = "roll_deleted"
    METADATA_APPLIED = "metadata_applied"
    METADATA_SKIPPED = "metadata_skipped"
    METADATA_UPDATED = "metadata_updated"
    METADATA_VALUES = "metadata_values"
    FRAMELOG_ROLLS = "framelog_rolls"
    FRAMELOG_ROLL = "framelog_roll"
    EDIT_RECORDED = "edit_recorded"
    NEGATIVE_DELETED = "negative_deleted"
    REGION_RENDERED = "region_rendered"
    PREVIEW_RENDERED = "preview_rendered"
    EXPORT_DONE = "export_done"
    RIG_CREATED = "rig_created"
    RIG_LIST = "rig_list"
    RIG_DELETED = "rig_deleted"
    RIG_PROGRESS = "rig_progress"
    FLAT_FIELD_REFERENCE_SET = "flat_field_reference_set"
    GRID_CREATED = "grid_created"
    GRID_LIST = "grid_list"
    GRID_DELETED = "grid_deleted"
    BASE_FRAME_SET = "base_frame_set"
    SPOTS_REPORTED = "spots_reported"
    SCRATCHES_REPORTED = "scratches_reported"
    FRAME_ANALYZED = "frame_analyzed"
    CAPTURE_CHECKED = "capture_checked"
    CAPTURE_SUMMARY = "capture_summary"
    ROLL_REFRESHED = "roll_refreshed"
    CROP_SUGGESTED = "crop_suggested"


class Stage(enum.StrEnum):
    # "Convert" is reserved, unambiguously, for the whole `run`, so stage 1
    # — decode + flat-field + write intermediates — is `prepare`.
    PREPARE = "prepare"
    STITCH = "stitch"


class PipelineStep(enum.StrEnum):
    DECODE = "decode"
    WRITE_TIFF = "write_tiff"
    ADD_METADATA = "add_metadata"
    LOAD = "load"
    DETECT = "detect"
    MATCH = "match"
    SOLVE = "solve"
    WARP = "warp"
    BLEND = "blend"
    # Emitted per negative in the stitch stage between BLEND and
    # WRITE_STITCHED.
    NORMALIZE = "normalize"
    WRITE_STITCHED = "write_stitched"


class Code(enum.StrEnum):
    """Stable error and warning codes from CONTRACT.md."""

    NO_FILES = "NO_FILES"
    NON_CONTIGUOUS_SELECTION = "NON_CONTIGUOUS_SELECTION"
    NOT_DIVISIBLE = "NOT_DIVISIBLE"
    INVALID_PER_NEGATIVE = "INVALID_PER_NEGATIVE"
    INVALID_GRID = "INVALID_GRID"
    MISSING_CAPTURE_TIME = "MISSING_CAPTURE_TIME"
    FILENAME_SORT_USED = "FILENAME_SORT_USED"
    UNSUPPORTED_RAW = "UNSUPPORTED_RAW"
    CAPTURE_METADATA_MISSING = "CAPTURE_METADATA_MISSING"
    CAPTURE_SETTINGS_DIFFER = "CAPTURE_SETTINGS_DIFFER"
    UNREADABLE_RAW = "UNREADABLE_RAW"
    OUTPUT_SAME_AS_INPUT = "OUTPUT_SAME_AS_INPUT"
    OUTPUT_NOT_WRITABLE = "OUTPUT_NOT_WRITABLE"
    OUTPUT_NOT_EMPTY = "OUTPUT_NOT_EMPTY"
    OUTPUT_CONFLICT = "OUTPUT_CONFLICT"
    INSUFFICIENT_DISK = "INSUFFICIENT_DISK"
    INSUFFICIENT_MEMORY = "INSUFFICIENT_MEMORY"
    BAD_MANIFEST = "BAD_MANIFEST"
    MANIFEST_MISMATCH = "MANIFEST_MISMATCH"
    ICC_PROFILE_INVALID = "ICC_PROFILE_INVALID"
    TIFF_WRITE_FAILED = "TIFF_WRITE_FAILED"
    CANCELLED = "CANCELLED"
    WORK_SAME_AS_OUTPUT = "WORK_SAME_AS_OUTPUT"
    WORK_MANIFEST_UNUSABLE = "WORK_MANIFEST_UNUSABLE"
    INTERMEDIATE_MISSING = "INTERMEDIATE_MISSING"
    INTERMEDIATE_CHANGED = "INTERMEDIATE_CHANGED"
    STITCH_INSUFFICIENT_MATCHES = "STITCH_INSUFFICIENT_MATCHES"
    STITCH_UNDERCONSTRAINED = "STITCH_UNDERCONSTRAINED"
    STITCH_RESIDUAL_TOO_HIGH = "STITCH_RESIDUAL_TOO_HIGH"
    STITCH_OUTPUT_TOO_LARGE = "STITCH_OUTPUT_TOO_LARGE"
    STITCH_FAILED = "STITCH_FAILED"
    STITCH_SCALE_DRIFT = "STITCH_SCALE_DRIFT"
    STITCH_GAIN_DRIFT = "STITCH_GAIN_DRIFT"
    STITCH_LAYOUT_UNEXPECTED = "STITCH_LAYOUT_UNEXPECTED"
    STITCH_REBATE_CHECK_FAILED = "STITCH_REBATE_CHECK_FAILED"
    STITCH_CLAHE_FALLBACK_USED = "STITCH_CLAHE_FALLBACK_USED"
    OUTPUT_DIMENSIONS_LARGE = "OUTPUT_DIMENSIONS_LARGE"
    ROLL_NOT_FOUND = "ROLL_NOT_FOUND"
    ROLL_MANIFEST_UNSUPPORTED = "ROLL_MANIFEST_UNSUPPORTED"
    ROLL_EXISTS = "ROLL_EXISTS"
    ROLL_RENAME_FAILED = "ROLL_RENAME_FAILED"
    ROLL_INVARIANT_MISMATCH = "ROLL_INVARIANT_MISMATCH"
    OUTPUT_MODIFIED_EXTERNALLY = "OUTPUT_MODIFIED_EXTERNALLY"
    METADATA_WRITE_FAILED = "METADATA_WRITE_FAILED"
    ORPHAN_FILE_NOT_REMOVED = "ORPHAN_FILE_NOT_REMOVED"
    NEGATIVE_NOT_FOUND = "NEGATIVE_NOT_FOUND"
    INVALID_EDIT = "INVALID_EDIT"
    INVALID_METADATA = "INVALID_METADATA"
    FRAMELOG_NO_TOKEN = "FRAMELOG_NO_TOKEN"
    FRAMELOG_UNAUTHORIZED = "FRAMELOG_UNAUTHORIZED"
    FRAMELOG_NOT_FOUND = "FRAMELOG_NOT_FOUND"
    FRAMELOG_RATE_LIMITED = "FRAMELOG_RATE_LIMITED"
    FRAMELOG_UNREACHABLE = "FRAMELOG_UNREACHABLE"
    REPLACE_TARGET_NOT_FOUND = "REPLACE_TARGET_NOT_FOUND"
    REPLACE_REQUIRES_SINGLE_NEGATIVE = "REPLACE_REQUIRES_SINGLE_NEGATIVE"
    FRAMELOG_BAD_RESPONSE = "FRAMELOG_BAD_RESPONSE"
    EXPORT_FAILED = "EXPORT_FAILED"
    # libjxl could not be reached through the process's symbol namespace. A
    # packaging failure, not a user error.
    JXL_ENCODER_UNAVAILABLE = "JXL_ENCODER_UNAVAILABLE"
    # The camera colour matrix recorded in the roll manifest is missing.
    CAMERA_MATRIX_MISSING = "CAMERA_MATRIX_MISSING"
    CAMERA_MATRIX_CONFLICT = "CAMERA_MATRIX_CONFLICT"
    PREVIEW_FAILED = "PREVIEW_FAILED"
    RIG_PROFILE_NOT_FOUND = "RIG_PROFILE_NOT_FOUND"
    RIG_PROFILE_EXISTS = "RIG_PROFILE_EXISTS"
    RIG_PROFILE_IN_USE = "RIG_PROFILE_IN_USE"
    FLATFIELD_REFERENCE_LOCKED = "FLATFIELD_REFERENCE_LOCKED"
    FLATFIELD_REFERENCE_RIG_CONFLICT = "FLATFIELD_REFERENCE_RIG_CONFLICT"
    FLATFIELD_GAIN_MAP_MISSING = "FLATFIELD_GAIN_MAP_MISSING"
    FLATFIELD_ASPECT_MISMATCH = "FLATFIELD_ASPECT_MISMATCH"
    FLATFIELD_HIGHLIGHT_CLIPPED = "FLATFIELD_HIGHLIGHT_CLIPPED"
    GRID_PROFILE_NOT_FOUND = "GRID_PROFILE_NOT_FOUND"
    GRID_PROFILE_EXISTS = "GRID_PROFILE_EXISTS"
    GEOMETRY_INSUFFICIENT_FRAMES = "GEOMETRY_INSUFFICIENT_FRAMES"
    GEOMETRY_BOARD_NOT_DETECTED = "GEOMETRY_BOARD_NOT_DETECTED"
    GEOMETRY_FRAME_SIZE_MISMATCH = "GEOMETRY_FRAME_SIZE_MISMATCH"
    GEOMETRY_FIT_REJECTED = "GEOMETRY_FIT_REJECTED"
    GEOMETRY_MAGNITUDE_SUSPECT = "GEOMETRY_MAGNITUDE_SUSPECT"
    GEOMETRY_FEW_FRAMES = "GEOMETRY_FEW_FRAMES"
    CHROMATIC_FIT_REJECTED = "CHROMATIC_FIT_REJECTED"
    SCAN_CLIPPED = "SCAN_CLIPPED"
    NORMALIZE_DEGENERATE_BOUNDS = "NORMALIZE_DEGENERATE_BOUNDS"
    NORMALIZE_HEADROOM_CLIPPED = "NORMALIZE_HEADROOM_CLIPPED"
    # The film-extent pass. WITHHELD is informational (a carrier band was
    # found and the meters inset past it); EXCESSIVE warns that what was
    # withheld kept less than half the analysis region — the frame is
    # unusual.
    NORMALIZE_FILM_EXTENT_WITHHELD = "NORMALIZE_FILM_EXTENT_WITHHELD"
    NORMALIZE_FILM_EXTENT_EXCESSIVE = "NORMALIZE_FILM_EXTENT_EXCESSIVE"
    # Also raised for the colour-only "no stitch-time meter" condition,
    # despite the tone-specific name: renaming a live contract code costs
    # more than the wart.
    TONE_METERING_UNAVAILABLE = "TONE_METERING_UNAVAILABLE"
    FILM_KIND_REQUIRED = "FILM_KIND_REQUIRED"
    FILM_KIND_LOCKED = "FILM_KIND_LOCKED"
    # The film-base reference. Some of these codes exist before anything
    # raises them; the consumers land separately.
    FILM_BASE_REQUIRED = "FILM_BASE_REQUIRED"
    FILM_BASE_LOCKED = "FILM_BASE_LOCKED"
    FILM_BASE_NOT_FOUND = "FILM_BASE_NOT_FOUND"
    FILM_BASE_TOO_SMALL = "FILM_BASE_TOO_SMALL"
    FILM_BASE_CLIPPED = "FILM_BASE_CLIPPED"
    FILM_BASE_TOO_DARK = "FILM_BASE_TOO_DARK"
    FILM_BASE_AMBIGUOUS = "FILM_BASE_AMBIGUOUS"
    ROLL_PREDATES_FILM_BASE = "ROLL_PREDATES_FILM_BASE"
    FILM_BASE_CAMERA_CONFLICT = "FILM_BASE_CAMERA_CONFLICT"
    # docs/ROLL_HIGHLIGHT_LOCK.md §3: the base frame is now shot at the
    # roll's own exposure so its absolute density level can be used; a
    # scan whose EXIF shutter/aperture/ISO differs from the base frame's
    # gets no highlight-lock correction and does not count toward the
    # roll's K.
    FILM_BASE_EXPOSURE_MISMATCH = "FILM_BASE_EXPOSURE_MISMATCH"
    # The detector found more spots than it may propose; the
    # highest-scoring ones were kept. The remedy is a lower --sensitivity.
    SPOT_LIMIT_REACHED = "SPOT_LIMIT_REACHED"
    # The negative's spot set was recorded against a canvas a re-stitch has
    # replaced; it repairs nothing and needs re-detecting.
    SPOTS_STALE = "SPOTS_STALE"
    # The scratch detector failed at stitch time; the negative was published
    # without scratch removal.  The message carries the exception.
    SCRATCH_DETECTION_FAILED = "SCRATCH_DETECTION_FAILED"
    # The negative's scratches op was recorded against a canvas a re-stitch
    # has replaced; it corrects nothing and needs re-detecting.
    SCRATCHES_STALE = "SCRATCHES_STALE"
    # A re-stitch could not refit the negative's deband regions onto the new
    # canvas (a region fell outside it, too small, or had no background
    # left). The stitch itself succeeded; the old deband op is left
    # recorded but stale, and applies nothing until the user redraws.
    DEBAND_REFIT_FAILED = "DEBAND_REFIT_FAILED"
    ROLL_BUSY = "ROLL_BUSY"
    # Warning: a `stitch --compose-only` artifact in the work folder no
    # longer matches this stitch's inputs (or could not be read); the
    # negative is recomputed in full, so the result is unaffected.
    COMPOSE_ARTIFACT_STALE = "COMPOSE_ARTIFACT_STALE"
    # The roll's film-base (or flat-field) reference changed between a
    # negative's compose and its publish. Defined with the compose protocol
    # bump; raised by the commit's verified first-publish lock (PS-3).
    FILM_BASE_CHANGED = "FILM_BASE_CHANGED"
    ROLL_REFRESH_PENDING = "ROLL_REFRESH_PENDING"
    CAPTURE_CLIPPED = "CAPTURE_CLIPPED"
    CAPTURE_DENSE_END_LOW = "CAPTURE_DENSE_END_LOW"
    CAPTURE_FOCUS_DRIFT = "CAPTURE_FOCUS_DRIFT"
    CAPTURE_FOCUS_TILT = "CAPTURE_FOCUS_TILT"
    LIBRARY_DB_UNSUPPORTED = "LIBRARY_DB_UNSUPPORTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    # The auto-crop detector raised on one negative (a refusal is not a
    # failure: it is recorded in the negative's evidence block only). The
    # message carries the exception.
    AUTO_CROP_FAILED = "AUTO_CROP_FAILED"
    # Auto-crop was enabled but the roll has no format set.
    AUTO_CROP_NO_FORMAT = "AUTO_CROP_NO_FORMAT"


@dataclasses.dataclass(frozen=True, kw_only=True)
class Event:
    """Base class for one line of the stdout event protocol.

    Subclasses fix `event_type` and add their own fields. `to_dict` always
    puts `protocol_version`, `event`, and (when present) `run_id` first, then
    the subclass's own fields, matching schema.json's required base
    properties.
    """

    event_type: ClassVar[EventType]

    run_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "event": self.event_type.value,
        }
        if self.run_id is not None:
            data["run_id"] = self.run_id
        for field in dataclasses.fields(self):
            if field.name == "run_id":
                continue
            value = getattr(self, field.name)
            data[field.name] = _jsonable(value)
        return data


def _jsonable(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return value


@dataclasses.dataclass(frozen=True, kw_only=True)
class Started(Event):
    event_type: ClassVar[EventType] = EventType.STARTED

    command: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollOverlapEntry:
    negative_id: str
    expected_output: str
    run_id: str
    overlapping_sources: list[str]
    group_index: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class ProbeResult(Event):
    event_type: ClassVar[EventType] = EventType.PROBE_RESULT

    catalogue: list[str]
    warnings: list[str] = dataclasses.field(default_factory=list)
    groups: list[list[str]] = dataclasses.field(default_factory=list)
    # Present (non-empty/non-null) only when `--out` was given alongside
    # `--files` and validation reached the disk estimate.
    output_conflicts: list[str] = dataclasses.field(default_factory=list)
    estimated_required_bytes: int | None = None
    available_bytes: int | None = None
    # Present only when `--roll` was given alongside a validated `--files`
    # selection.
    roll_overlap: list[RollOverlapEntry] = dataclasses.field(default_factory=list)
    # The roll's film-base reference block, verbatim from the roll manifest,
    # when `--roll` was given — how the app gates Convert without starting
    # a run.
    film_base: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class Progress(Event):
    event_type: ClassVar[EventType] = EventType.PROGRESS

    source_index: int
    step: PipelineStep
    completed: int
    total: int
    stage: Stage = Stage.PREPARE


@dataclasses.dataclass(frozen=True, kw_only=True)
class ItemDone(Event):
    event_type: ClassVar[EventType] = EventType.ITEM_DONE

    source_index: int
    output: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class GroupDone(Event):
    event_type: ClassVar[EventType] = EventType.GROUP_DONE

    group_id: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class GroupFailed(Event):
    event_type: ClassVar[EventType] = EventType.GROUP_FAILED

    group_id: str
    code: Code
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class NegativeDone(Event):
    event_type: ClassVar[EventType] = EventType.NEGATIVE_DONE

    negative_id: str
    output: str
    width: int
    height: int
    global_rms_px: float
    max_overlap_mad: float


@dataclasses.dataclass(frozen=True, kw_only=True)
class NegativeFailed(Event):
    event_type: ClassVar[EventType] = EventType.NEGATIVE_FAILED

    negative_id: str
    code: Code
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class NegativeComposed(Event):
    """`stitch --compose-only` wrote one group's compose artifact."""

    event_type: ClassVar[EventType] = EventType.NEGATIVE_COMPOSED

    group_id: str
    width: int
    height: int
    artifact_bytes: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class NegativePublished(Event):
    """A negative's TIFF and record are published and, for a parallel commit,
    the publish lock is released: the caller may start the roll's next
    commit. Emitted before the negative's post-publish tail (`negative_done`
    follows it)."""

    event_type: ClassVar[EventType] = EventType.NEGATIVE_PUBLISHED

    negative_id: str
    output: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class WarningEvent(Event):
    event_type: ClassVar[EventType] = EventType.WARNING

    code: Code
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class ErrorEvent(Event):
    event_type: ClassVar[EventType] = EventType.ERROR

    code: Code
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class Finished(Event):
    event_type: ClassVar[EventType] = EventType.FINISHED

    status: str
    exit_status: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollCreated(Event):
    event_type: ClassVar[EventType] = EventType.ROLL_CREATED

    roll_id: str
    roll_name: str
    path: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollRenamed(Event):
    """Section 5.5: `roll rename`'s counterpart to `RollCreated`, carrying
    the roll's new location."""

    event_type: ClassVar[EventType] = EventType.ROLL_RENAMED

    roll_id: str
    roll_name: str
    path: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollDeleted(Event):
    """`roll delete`'s counterpart to `RollCreated`, carrying the deleted
    roll's id and the (now unregistered) folder path."""

    event_type: ClassVar[EventType] = EventType.ROLL_DELETED

    roll_id: str
    path: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollListingReason:
    code: str
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollListingEntry:
    path: str
    status: str
    reason: RollListingReason | None = None
    roll_id: str | None = None
    roll_name: str | None = None
    negative_count: int | None = None
    # The roll's film-stock string and setup format; null when unset (and
    # for an unreadable roll).
    film: str | None = None
    format: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollList(Event):
    event_type: ClassVar[EventType] = EventType.ROLL_LIST

    rolls: list[RollListingEntry]


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollInfo(Event):
    event_type: ClassVar[EventType] = EventType.ROLL_INFO

    manifest: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataApplied(Event):
    event_type: ClassVar[EventType] = EventType.METADATA_APPLIED

    negative_id: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataSkipped(Event):
    event_type: ClassVar[EventType] = EventType.METADATA_SKIPPED

    negative_id: str
    code: Code
    message: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataUpdated(Event):
    """`metadata set`'s confirmation: the updated roll manifest, whole, in
    the same shape a `roll_info` event carries — so the app can swap its
    in-memory roll without a `roll info` round trip, exactly as an
    `edit_recorded` preview-path update lands in place."""

    event_type: ClassVar[EventType] = EventType.METADATA_UPDATED

    manifest: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class MetadataValues(Event):
    """`metadata values`' answer: the catalog of previously-entered values
    for one extended-metadata field, most-recently-used first — the list the
    app's typeahead offers."""

    event_type: ClassVar[EventType] = EventType.METADATA_VALUES

    field: str
    values: list[str]
    # Only for field `film`: stock name -> `colour`|`monochrome` for every
    # returned value that has a kind (possibly empty). Omitted for every
    # other field.
    film_kinds: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        if self.film_kinds is None:
            del data["film_kinds"]
        return data


@dataclasses.dataclass(frozen=True, kw_only=True)
class FramelogRolls(Event):
    """`framelog rolls`' answer: the Frame log rolls, snake-cased."""

    event_type: ClassVar[EventType] = EventType.FRAMELOG_ROLLS

    rolls: list[dict[str, Any]]


@dataclasses.dataclass(frozen=True, kw_only=True)
class FramelogRoll(Event):
    """`framelog roll`'s answer: one Frame log roll, its frames' display
    fields, and the default alignment of the roll's sequenced negatives."""

    event_type: ClassVar[EventType] = EventType.FRAMELOG_ROLL

    roll: dict[str, Any]
    frames: list[dict[str, Any]]
    alignment: list[dict[str, Any]]
    linked: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class EditRecorded(Event):
    """`edit rotate`/`edit flip`'s confirmation: the ops log entry as
    appended, the negative's net transform after it (quarter turns plus the
    horizontal-mirror flag plus the net fine angle — a flip and a rotation
    do not commute, so one number cannot carry them), and the regenerated
    preview the app should now display. `crop` is the net crop state as a
    full report — display-space dimensions plus the stored tilt and preset
    label, or None — carried by *every* edit confirmation so the app can
    overwrite without caring which op was recorded. `deband` is likewise the
    net development-band state as `roll info` reports it (display-space
    region rects, the axis as displayed), or None; a rotation or flip moves
    those rects, so every confirmation carries it. No pixel data of the
    published TIFF changes."""

    event_type: ClassVar[EventType] = EventType.EDIT_RECORDED

    negative_id: str
    edit: dict[str, Any]
    rotation_quarter_turns: int
    flipped_horizontally: bool
    preview_path: str | None
    fine_rotation_deg: float = 0.0
    crop: dict | None = None
    deband: dict | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class NegativeDeleted(Event):
    """`edit delete`'s confirmation: the negative's record is gone from the
    library database (its edits log cascaded away) and its published TIFF
    was unlinked from the roll folder. `output` is the deleted TIFF's name,
    or None when the negative had never been stitched."""

    event_type: ClassVar[EventType] = EventType.NEGATIVE_DELETED

    negative_id: str
    output: str | None


@dataclasses.dataclass(frozen=True, kw_only=True)
class RegionRendered(Event):
    """`edit render-region`'s confirmation: one display-space region of a
    negative's published TIFF rendered at 1:1 — net rotation folded in,
    display encode identical to `generate_preview` — as a lossless PNG at
    `path`. `x`/`y`/`width`/`height` are the rect actually rendered,
    post-clamp against the image bounds; no pixel data of the published
    TIFF changes and nothing is recorded anywhere."""

    event_type: ClassVar[EventType] = EventType.REGION_RENDERED

    negative_id: str
    path: str
    x: int
    y: int
    width: int
    height: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class PreviewRendered(Event):
    """`edit render-preview`'s confirmation: a negative's whole display
    image — net transform folded in, downscaled like the cached preview —
    rendered in the display encode the command's `--mode` named, as a
    lossless PNG at `path`; `width`/`height` are the written PNG's pixel
    dimensions. No tone ever reaches the negative mode's un-inverted
    density view. No pixel data of the published TIFF changes and nothing
    is recorded anywhere."""

    event_type: ClassVar[EventType] = EventType.PREVIEW_RENDERED

    negative_id: str
    path: str
    width: int
    height: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class ExportDone(Event):
    """One negative's edits applied and written into the export folder."""

    event_type: ClassVar[EventType] = EventType.EXPORT_DONE

    negative_id: str
    output: str
    width: int
    height: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class BaseFrameSet(Event):
    """`roll set-base-frame`'s confirmation: the attached (or replaced)
    film-base reference's identity and
    measurement summary. `density` is the per-channel median log10 density
    of the chosen population; `area_fraction` is its share of the frame;
    `population_count` is every population the detector found; `locked` is
    always false — a locked roll refuses the command outright."""

    event_type: ClassVar[EventType] = EventType.BASE_FRAME_SET

    roll_id: str
    source_name: str
    density: list[float]
    area_fraction: float
    population_count: int
    locked: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class SpotsReported(Event):
    """The three spotting commands' shared event: a negative's spot set as
    the app draws it. Every rect is **display space**, already transformed
    by the net rotation/flip/fine angle — the app never converts
    coordinates, and rejection is by `id`, never by position. The RLE masks
    stay in the ops log; they are an implementation detail of the repair
    and would multiply the payload for nothing. `found` is the detector's
    count before the `MAX_SPOTS` cap. `preview_path` is null for
    `list-spots`, which is a pure query."""

    event_type: ClassVar[EventType] = EventType.SPOTS_REPORTED

    negative_id: str
    detector_version: int
    sensitivity: float
    repair: bool
    spots: list[dict[str, Any]]  # display space, no rle
    found: int
    preview_path: str | None


@dataclasses.dataclass(frozen=True, kw_only=True)
class ScratchesReported(Event):
    """The scratch command family's event: summary fields for one negative.
    ``count`` is the number of accepted scratches. ``enabled`` defaults on
    when a fresh detection finds scratches. ``preview_path`` is set when
    the command regenerated the preview (toggle); null for
    ``detect-scratches`` and ``list-scratches``."""

    event_type: ClassVar[EventType] = EventType.SCRATCHES_REPORTED

    negative_id: str
    detector_version: int
    enabled: bool
    count: int
    stale: bool
    preview_path: str | None


@dataclasses.dataclass(frozen=True, kw_only=True)
class RigProfileSummary:
    """The profile fields a `rig` event carries."""

    profile_id: str
    name: str
    created_at: str
    board_key: str | None = None
    has_geometry: bool = False
    chromatic_aberration_mode: str | None = None
    calibration_report: dict | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class RigCreated(Event):
    event_type: ClassVar[EventType] = EventType.RIG_CREATED

    profile: RigProfileSummary


@dataclasses.dataclass(frozen=True, kw_only=True)
class RigList(Event):
    event_type: ClassVar[EventType] = EventType.RIG_LIST

    profiles: list[RigProfileSummary]


@dataclasses.dataclass(frozen=True, kw_only=True)
class RigDeleted(Event):
    event_type: ClassVar[EventType] = EventType.RIG_DELETED

    profile_id: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class RigProgress(Event):
    """Progress of a long `rig create`. Deliberately carries no
    `run_id`: the `rig` family is not a pipeline run, and this keeps
    that rule."""

    event_type: ClassVar[EventType] = EventType.RIG_PROGRESS

    phase: str  # "detect" | "fit" | "chromatic"
    completed: int
    total: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class FlatFieldReferenceSet(Event):
    """`roll set-flatfield-reference`'s confirmation."""

    event_type: ClassVar[EventType] = EventType.FLAT_FIELD_REFERENCE_SET

    roll_id: str
    source_name: str
    reference_width: int
    reference_height: int
    rig_profile_id: str | None
    locked: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class GridProfileSummary:
    """The fields a `grid` event carries — a label and its grid shape."""

    profile_id: str
    name: str
    across: int
    down: int
    created_at: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class GridCreated(Event):
    event_type: ClassVar[EventType] = EventType.GRID_CREATED

    profile: GridProfileSummary


@dataclasses.dataclass(frozen=True, kw_only=True)
class GridList(Event):
    event_type: ClassVar[EventType] = EventType.GRID_LIST

    profiles: list[GridProfileSummary]


@dataclasses.dataclass(frozen=True, kw_only=True)
class GridDeleted(Event):
    event_type: ClassVar[EventType] = EventType.GRID_DELETED

    profile_id: str


@dataclasses.dataclass(frozen=True, kw_only=True)
class FrameAnalyzed(Event):
    event_type: ClassVar[EventType] = EventType.FRAME_ANALYZED

    frame: str
    clip_fractions: list[float]
    dense_end_stops: list[float]
    focus_regions: list[float | None]
    focus_relative: float | None
    focus_spread: float | None
    warnings: list[str]


@dataclasses.dataclass(frozen=True, kw_only=True)
class CaptureChecked(Event):
    event_type: ClassVar[EventType] = EventType.CAPTURE_CHECKED

    passed: bool
    code: str | None
    message: str | None
    global_rms_px: float | None
    used_clahe_fallback: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class CaptureSummary(Event):
    event_type: ClassVar[EventType] = EventType.CAPTURE_SUMMARY

    frames: int
    warning_counts: dict[str, int]
    focus_trend: list[float | None]
    exposure_mismatches: list[str]


@dataclasses.dataclass(frozen=True, kw_only=True)
class RollRefreshed(Event):
    event_type: ClassVar[EventType] = EventType.ROLL_REFRESHED

    lock_changed: bool
    previews_regenerated: bool


@dataclasses.dataclass(frozen=True, kw_only=True)
class CropSuggested(Event):
    """The result of ``edit suggest-crop``: a rect in display space, or
    a refusal. The command exits 0 either way — ``refused`` is an answer,
    not an error."""

    event_type: ClassVar[EventType] = EventType.CROP_SUGGESTED
    negative_id: str = ""
    rect: dict[str, int] | None = None
    canvas_width: int = 0
    canvas_height: int = 0
    preset: str | None = None
    refused: str | None = None


class EventWriter:
    """Writes events to a stream as one flushed JSON line each.

    `request_id` is `negative-space serve`'s addition: when set, every event
    written through this writer carries it,
    which is how one shared stdout stream is partitioned among the
    requests the resident process answers. One-shot invocations leave it
    None and emit events without the field, exactly as before.
    """

    def __init__(self, stream: IO[str], request_id: str | None = None) -> None:
        self._stream = stream
        self._request_id = request_id

    def write(self, event: Event) -> None:
        data = event.to_dict()
        if self._request_id is not None:
            data["request_id"] = self._request_id
        line = json.dumps(data, separators=(",", ":"), sort_keys=True)
        self._stream.write(line + "\n")
        self._stream.flush()
