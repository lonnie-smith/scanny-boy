"""`edit` subcommands: the nondestructive editing entry points.

**Edits live in the ops log; the TIFF is the artefact.** `edit rotate`,
`edit flip`, `edit tone`, `edit color`, and the three spotting commands
(`detect-spots`, `spots`, `list-spots`) append ops to the negatives'
ordered log in the library database, regenerate the CLI-rendered previews
so the app can show the results, and emit per-negative confirmations —
they never touch the published TIFFs. The pixels are transformed only at
export time, when the exporter replays each negative's ops log over the
published TIFF (`tone` is baked in there through `render.render_export`;
`color` is a judgement aid the export now bakes in, same as `tone`. The
`spots` op is the exception that proves the log's replay rule: it is the
only op whose replay *synthesizes* pixel values, at export and in the
preview alike.

Every subcommand accepts a *selection* of negatives: the whole selection is
validated before anything is written, so a batch either records or fails
without partial effects. The spotting commands are the exception's
exception: `detect-spots` takes a selection, but `spots` and `list-spots`
take exactly one negative — spot ids are per-negative, so a selection
would be meaningless for `--reject`.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tifffile

from negative_space import color, deband, previews, render, scratches, spots
from negative_space import heal as heal_ops
from negative_space.events import Code, WarningEvent
from negative_space.library import repo
from negative_space.library.repo import RollNotRegisteredError
from negative_space.manifest import BadManifestError
from negative_space.roll_manifest import (
    load_roll_manifest,
    mutate_roll_manifest,
)

if TYPE_CHECKING:
    from negative_space.roll_manifest import NegativeRecord, RollManifest

EmitFn = Any

DIRECTIONS = {"cw", "ccw", "180"}


def roll_is_monochrome(roll: RollManifest) -> bool:
    """The roll's frozen film kind. Colour has no
    meaning on a single-density roll: there are no layers to balance and
    no dyes to separate."""
    film = roll.film
    if not film:
        return False
    return film.get("kind") == "monochrome"


def _as_selection(negative_ids: str | Sequence[str]) -> list[str]:
    """A single negative id is accepted for convenience — the CLI's
    `--negative` is repeatable, so internally every selection is a list."""
    return [negative_ids] if isinstance(negative_ids, str) else list(negative_ids)


class EditFailure(Exception):
    def __init__(self, code: Code, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _validated_negatives(
    roll_dir: Path, negative_ids: Sequence[str]
) -> tuple[RollManifest, list[NegativeRecord]]:
    """The roll manifest plus the named negatives, each verified to belong
    to the roll and to have been stitched. One shared check for every edit
    subcommand, so a batch never applies half a selection."""
    if not repo.roll_registered(roll_dir):
        raise EditFailure(
            Code.ROLL_NOT_FOUND,
            f"{roll_dir} is not a registered roll; create the roll first",
        )

    try:
        roll = load_roll_manifest(roll_dir)
    except (BadManifestError, RollNotRegisteredError) as exc:
        raise EditFailure(exc.code, exc.message) from exc

    negatives: list[NegativeRecord] = []
    for negative_id in negative_ids:
        try:
            negative = roll.negative(negative_id)
        except KeyError:
            raise EditFailure(
                Code.NEGATIVE_NOT_FOUND,
                f"{roll_dir} has no negative {negative_id!r}",
            ) from None

        if negative.output is None:
            raise EditFailure(
                Code.NEGATIVE_NOT_FOUND,
                f"{negative_id} has not been stitched yet; nothing to edit",
            )
        negatives.append(negative)
    return roll, negatives


def _refresh_preview(
    roll_dir: Path,
    roll: RollManifest,
    negative: NegativeRecord,
    op: str,
    *,
    what: str,
    emit: EmitFn,
) -> None:
    """Refreshes the negative's cached preview after one appended op, and
    records the path on the manifest. A preview failure must not lose the
    edit, so it downgrades to a warning (the next full regeneration from
    the net transform will catch up)."""
    try:
        preview = previews.ensure_preview(
            roll_dir, roll.roll_id, negative, op, highlight_lock=roll.highlight_lock
        )
    except Exception as exc:  # noqa: BLE001 — a preview failure must not lose the edit
        emit(
            WarningEvent(
                code=Code.PREVIEW_FAILED,
                message=f"recorded the {what} but could not refresh the preview: {exc}",
            )
        )
        return

    if negative.preview_path != str(preview):
        # The caller's copy reflects the new path (it reads it back for its
        # report); the transaction records it in the roll as it is now.
        negative.preview_path = str(preview)
        negative_id = negative.negative_id
        path = str(preview)

        def apply(fresh: RollManifest) -> None:
            # Deleted since the snapshot: nothing to record.
            for candidate in fresh.negatives:
                if candidate.negative_id == negative_id:
                    candidate.preview_path = path

        mutate_roll_manifest(roll_dir, apply)


def _crop_report_fields(roll_dir: Path, negative: NegativeRecord) -> dict | None:
    """The net crop as `edit_recorded` carries it — a full state report
    (null when there is no live crop), exactly what `roll info` reports,
    so Swift can overwrite without caring which op was recorded. A stale
    crop (a re-stitch changed the canvas) reports as none."""
    output = negative.output or {}
    width, height = output.get("width"), output.get("height")
    if width is None or height is None:
        return None
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    crop = state.crop if previews.crop_is_live(state.crop, (height, width)) else None
    return previews.crop_report(
        crop,
        (height, width),
        quarter_turns=state.quarter_turns,
        flipped_horizontally=state.flipped,
        fine_angle_deg=state.fine_angle_deg,
    )


def _deband_report_fields(roll_dir: Path, negative: NegativeRecord) -> dict | None:
    """The net deband state as `edit_recorded` carries it — a full state
    report (null when there is no op), exactly the block `roll info`
    reports, in display space. Every edit carries it because a rotation or
    a flip moves the regions' display rects and flips the displayed axis."""
    output = negative.output or {}
    width, height = output.get("width"), output.get("height")
    if width is None or height is None:
        return None
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    return previews.deband_report(
        state.deband,
        (height, width),
        quarter_turns=state.quarter_turns,
        flipped_horizontally=state.flipped,
        fine_angle_deg=state.fine_angle_deg,
        crop_params=state.crop,
    )


def _result_fields(roll_dir: Path, negative: NegativeRecord, edit: dict) -> dict:
    """The `EditRecorded` field set shared by every op that appends one:
    the ops log entry, the net transform after it, the net crop state,
    and the regenerated preview path."""
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    return {
        "negative_id": negative.negative_id,
        "edit": edit,
        "rotation_quarter_turns": state.quarter_turns,
        "flipped_horizontally": state.flipped,
        "fine_rotation_deg": state.fine_angle_deg,
        "crop": _crop_report_fields(roll_dir, negative),
        "deband": _deband_report_fields(roll_dir, negative),
        "preview_path": negative.preview_path,
    }


def _append_transform_op(
    roll_dir: Path,
    negative_ids: Sequence[str],
    op: str,
    params: dict[str, Any],
    *,
    preview_op: str,
    what: str,
    emit: EmitFn,
) -> list[dict]:
    """The shared body of `edit rotate` and `edit flip`: validate the whole
    selection, append one op per negative, refresh each preview, and return
    one `EditRecorded` field set per negative in selection order."""
    roll, negatives = _validated_negatives(roll_dir, negative_ids)

    results: list[dict] = []
    for negative in negatives:
        edit = repo.append_edit(roll_dir, negative.negative_id, op, params)
        _refresh_preview(roll_dir, roll, negative, preview_op, what=what, emit=emit)
        results.append(_result_fields(roll_dir, negative, edit))
    return results


def run_edit_rotate(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    direction: str,
    *,
    emit: EmitFn,
) -> list[dict]:
    """Append a quarter-turn op to each selected negative and refresh its
    preview. Returns one `EditRecorded` event's field values per negative;
    the published TIFFs are untouched. Raises `EditFailure` when the roll,
    any negative, or the direction is no good — the selection is validated
    up front, so a failure leaves nothing recorded."""
    if direction not in DIRECTIONS:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--direction must be one of {sorted(DIRECTIONS)}, got {direction!r}",
        )
    return _append_transform_op(
        roll_dir,
        _as_selection(negative_ids),
        repo.ROTATE_OP,
        {"direction": direction},
        preview_op=direction,
        what="rotation",
        emit=emit,
    )


def run_edit_flip(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    *,
    emit: EmitFn,
) -> list[dict]:
    """Append a horizontal-mirror op to each selected negative and refresh
    its preview — the flip applies to the pixels as they currently render,
    *after* any recorded rotations, which is why the ops log is replayed in
    order rather than collapsed to a rotation count. Same contract as
    `run_edit_rotate`."""
    return _append_transform_op(
        roll_dir,
        _as_selection(negative_ids),
        repo.FLIP_OP,
        {},
        preview_op="flip",
        what="flip",
        emit=emit,
    )


def run_edit_tone(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    params: dict[str, float | None] | None,
    *,
    auto_density: bool = False,
    emit: EmitFn,
) -> list[dict]:
    """Records each selected negative's preview tone adjustment — the full
    four-key tone state, or all `None` for the reset to the default
    scan-start curve (see `tone.py`). Auto Density solves density from each
    negative's recorded normalization before validation.

    The op is a state, not a transform: the latest one wins and a trailing
    `tone` op is coalesced in place. The preview is regenerated from the
    published TIFF; the TIFFs themselves are untouched, and export ignores
    the tone op."""
    from negative_space import auto_tone

    roll, negatives = _validated_negatives(roll_dir, _as_selection(negative_ids))
    if roll.refresh_pending and auto_density:
        emit(
            WarningEvent(
                code=Code.ROLL_REFRESH_PENDING,
                message=(
                    "this roll's highlight lock has not been refreshed since "
                    "the last tethered capture; auto tone may read stale colour"
                ),
            )
        )

    results: list[dict] = []
    for negative in negatives:
        solved = dict(params or {key: None for key in repo.validated_tone_params(None)})
        if auto_density:
            record = negative.normalization
            value = auto_tone.solve_density(record, roll.highlight_lock)
            if value is None:
                emit(
                    WarningEvent(
                        code=Code.TONE_METERING_UNAVAILABLE,
                        message=(
                            f"{negative.negative_id}: normalization metering "
                            "unavailable; density left unchanged"
                        ),
                    )
                )
            else:
                solved["density"] = value
        try:
            validated = repo.validated_tone_params(solved)
        except ValueError as exc:
            raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc

        edit = repo.append_tone_edit(roll_dir, negative.negative_id, validated)
        _refresh_preview(roll_dir, roll, negative, repo.TONE_OP, what="tone", emit=emit)
        results.append(_result_fields(roll_dir, negative, edit))
    return results


def run_edit_crop(
    roll_dir: Path,
    negative_id: str,
    *,
    rect: tuple[int, int, int, int] | None = None,
    tilt_deg: float = 0.0,
    preset: str | None = None,
    reset: bool = False,
    full_frame: bool = False,
    source: str | None = None,
    emit: EmitFn,
) -> dict:
    """Records one negative's crop — a tilted window over the image as it
    currently renders (live crop included), or `--reset` for the full
    frame. With `--full-frame`, the rect is on the full uncropped display
    canvas — the space the app uses when re-entering crop mode — rather
    than on the live cropped display. The op is a state, not a transform:
    the latest one wins, and it stores the **fully-composed** window in
    published-TIFF pixels — the drawn rect and tilt are mapped backwards
    through the net state (`previews.display_crop_window_to_tiff`), so a
    re-crop composes into one window and the replay never has to. Like
    every edit, the published TIFF is untouched: the crop is baked only at
    export.

    The whole intent is validated before anything is written: the drawn
    rect must fit the display image, the tilt within ±45, the composed
    window must survive `repo.validated_crop_params` (size floor, tilt
    ceiling, canvas), and the stored rect is clamped into the canvas so
    the crop step's slice can never come back short. Returns the
    `EditRecorded` field values. Raises `EditFailure` when the roll, the
    negative, or the rect is no good."""
    _roll, negative = _validated_negative(roll_dir, negative_id)
    if not reset and rect is None:
        raise EditFailure(
            Code.INVALID_EDIT,
            "edit crop needs the rect (--x/--y/--width/--height) or --reset",
        )
    state = repo.net_edit_state(roll_dir, negative_id)
    output = negative.output
    tiff_h, tiff_w = int(output["height"]), int(output["width"])
    existing = (
        state.crop if previews.crop_is_live(state.crop, (tiff_h, tiff_w)) else None
    )

    if reset:
        params: dict[str, Any] = {"reset": True}
    else:
        assert rect is not None
        if abs(tilt_deg) > repo.CROP_TILT_MAX_DEG + 1e-9:
            raise EditFailure(
                Code.INVALID_EDIT,
                f"--tilt must be within ±{repo.CROP_TILT_MAX_DEG}, got {tilt_deg}",
            )
        x, y, w, h = rect
        display_h, display_w = previews.display_shape(
            (tiff_h, tiff_w),
            quarter_turns=state.quarter_turns,
            crop_params=None if full_frame else existing,
        )
        if w < repo.CROP_MIN_SIZE_PX or h < repo.CROP_MIN_SIZE_PX:
            raise EditFailure(
                Code.INVALID_EDIT,
                f"crop rect must be at least "
                f"{repo.CROP_MIN_SIZE_PX}x{repo.CROP_MIN_SIZE_PX}, got {w}x{h}",
            )
        if x < 0 or y < 0 or x + w > display_w or y + h > display_h:
            raise EditFailure(
                Code.INVALID_EDIT,
                f"crop rect {x}x{y}+{w}+{h} does not fit the "
                f"{display_w}x{display_h} display image",
            )
        tx, ty, tw, th, tilt = previews.display_crop_window_to_tiff(
            (x, y, w, h),
            (tiff_h, tiff_w),
            tilt_deg=tilt_deg,
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
            crop_params=existing,
            full_frame=full_frame,
        )
        # The stored window must sit inside the canvas — the crop step
        # slices the warped canvas at the rect, and a slice past the edge
        # would come back short. Rounding the mapped corners can stray a
        # pixel (and a fine rotation's fill wedge means the display can
        # legitimately show sentinel pixels at its edges), so clamp rather
        # than fail; `validated_crop_params` still rejects a window the
        # clamp has shrunk below the size floor.
        tx = min(max(tx, 0), tiff_w - 1)
        ty = min(max(ty, 0), tiff_h - 1)
        tw = min(tw, tiff_w - tx)
        th = min(th, tiff_h - ty)
        try:
            params = repo.validated_crop_params(
                {
                    "canvas": [tiff_w, tiff_h],
                    "x": tx,
                    "y": ty,
                    "w": tw,
                    "h": th,
                    "tilt_deg": tilt,
                    "preset": preset,
                    "source": source,
                }
            )
        except ValueError as exc:
            raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc

    edit = repo.append_edit(roll_dir, negative_id, repo.CROP_OP, params)
    _refresh_preview(roll_dir, _roll, negative, repo.CROP_OP, what="crop", emit=emit)
    return _result_fields(roll_dir, negative, edit)


def run_edit_suggest_crop(
    roll_dir: Path,
    negative_id: str,
    *,
    preset: str | None = None,
    emit: EmitFn,
) -> dict:
    """Pure query, backing crop mode's **Auto** button: detect the
    picture-only crop for the negative as it currently displays and report
    it. Records nothing; the ops log is untouched.

    `preset` is the crop session's current ratio preset (a
    `auto_crop.FORMAT_RATIOS` key). Omitted, the roll's `setup.format`
    applies; with neither, the fit is unconstrained (the largest
    picture-only rect of any shape). An unknown preset fails
    `INVALID_EDIT`.

    The analysis copy is the published TIFF under the negative's full net
    state — quarter turns, mirror, fine rotation — with the crop ignored;
    scratch and spot repair are skipped (they are small in-picture
    corrections that do not move the picture's edges). The rect is reported
    in full-frame display space, the space `CropSession` works in. A
    refusal is not an error: `rect` is null, `refused` names why, and the
    command exits 0."""
    from negative_space import auto_crop

    roll, negative = _validated_negative(roll_dir, negative_id)
    if preset is not None and preset not in auto_crop.FORMAT_RATIOS:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--preset must be one of {', '.join(auto_crop.FORMAT_RATIOS)}, "
            f"got {preset!r}",
        )
    if preset is None:
        roll_format = (roll.setup or {}).get("format")
        if roll_format in auto_crop.FORMAT_RATIOS:
            preset = roll_format
    ratio = None if preset is None else auto_crop.FORMAT_RATIOS[preset]

    state = repo.net_edit_state(roll_dir, negative_id)
    tiff_path = roll_dir / negative.output["name"]
    if not tiff_path.exists():
        raise EditFailure(
            Code.NEGATIVE_NOT_FOUND,
            f"{negative_id}'s published file {tiff_path.name} is missing",
        )
    image = previews._promote_to_rgb(tifffile.imread(tiff_path))
    tiff_size = (int(image.shape[0]), int(image.shape[1]))
    display_h, display_w = previews.display_shape(
        tiff_size, quarter_turns=state.quarter_turns, crop_params=None
    )
    analysis, _scale = auto_crop.analysis_display(
        image,
        quarter_turns=state.quarter_turns,
        flipped=state.flipped,
        fine_angle_deg=state.fine_angle_deg,
    )
    del image
    outcome = auto_crop.estimate_crop(
        analysis,
        full_size=(display_h, display_w),
        ratio=ratio,
        exclude=auto_crop.exclusion_hint(
            negative.normalization,
            tiff_size,
            quarter_turns=state.quarter_turns,
            flipped=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
            analysis_size=analysis.shape[:2],
        ),
    )
    fields: dict[str, Any] = {
        "negative_id": negative_id,
        "canvas_width": display_w,
        "canvas_height": display_h,
        "preset": preset,
    }
    if isinstance(outcome, auto_crop.Refusal):
        return {**fields, "rect": None, "refused": outcome.reason}
    x, y, width, height = outcome.rect
    return {
        **fields,
        "rect": {"x": x, "y": y, "width": width, "height": height},
        "refused": None,
    }


def _merge_color_params(
    recorded: dict[str, float] | None,
    updates: dict[str, float | None],
) -> dict[str, float | None]:
    import dataclasses

    from negative_space import color
    from negative_space.library.repo import _color_neutral_defaults

    # Build the base from the neutral defaults and overlay the recorded
    # dict, instead of indexing the recorded dict directly: a twelve-key
    # recorded state — an op written before the thirteenth key existed —
    # must not raise, and a missing newer key keeps its neutral default.
    base = _color_neutral_defaults()
    if recorded is not None:
        for key, value in recorded.items():
            if key in base:
                base[key] = value
    else:
        base = dataclasses.asdict(color.NEUTRAL_COLOR)
    merged = {key: base[key] for key in color.COLOR_PARAM_KEYS}
    for key, value in updates.items():
        if value is not None:
            merged[key] = value
    return merged


def run_edit_color(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    params: dict[str, float | None] | None,
    *,
    reset: bool = False,
    auto_balance: bool = False,
    emit: EmitFn,
) -> list[dict]:
    """Records each selected negative's preview colour adjustment — the full
    colour state, or all
    `None` for the reset.

    `auto_balance` solves the warmth/tint balance
    from the negative's recorded neutral estimate and writes the two
    values over whatever the merge produced — composing with explicit
    flags exactly as `--auto-density` does: the auto result wins over a
    recorded value and loses to nothing, because a caller that wants both
    would be contradicting itself. Without an estimate the filtration is
    left unchanged and the metering warning fires once."""
    from negative_space import auto_color, color, tone

    roll, negatives = _validated_negatives(roll_dir, _as_selection(negative_ids))
    if auto_balance and roll.refresh_pending:
        emit(
            WarningEvent(
                code=Code.ROLL_REFRESH_PENDING,
                message=(
                    "this roll's highlight lock has not been refreshed since "
                    "the last tethered capture; auto balance may read stale colour"
                ),
            )
        )
    if not reset and roll_is_monochrome(roll):
        raise EditFailure(
            Code.INVALID_EDIT,
            "this roll is monochrome — colour adjustment has no meaning on a "
            "single-density roll",
        )

    results: list[dict] = []
    for negative in negatives:
        if reset:
            solved = {key: None for key in color.COLOR_PARAM_KEYS}
        else:
            state = repo.net_edit_state(roll_dir, negative.negative_id)
            solved = _merge_color_params(state.color, dict(params or {}))
            # The metering warning: fire when EITHER tie strength is
            # non-zero and the metering it needs is missing — one warning
            # per negative, not two.
            cast_shadow = float(solved.get("cast_removal", 0.0) or 0.0) != 0.0
            cast_highlights = (
                float(solved.get("cast_removal_highlights", 0.0) or 0.0) != 0.0
            )
            if cast_shadow or cast_highlights:
                meter = color.read_metering(
                    negative.normalization, highlight_lock=roll.highlight_lock
                )
                missing = (cast_shadow and meter.shadow_refs_norm is None) or (
                    cast_highlights and meter.highlight_refs_norm is None
                )
                if missing:
                    emit(
                        WarningEvent(
                            code=Code.TONE_METERING_UNAVAILABLE,
                            message=(
                                f"{negative.negative_id}: normalization metering "
                                "unavailable; cast removal recorded anyway"
                            ),
                        )
                    )
            if auto_balance:
                tone_state = state.tone
                tone_params = (
                    tone.ToneParams(**tone_state) if tone_state else tone.NEUTRAL
                )
                slope, pivot_in = tone.base_slope_and_pivot(tone_params)
                balance = auto_color.solve_balance(
                    negative.normalization,
                    color.ColorParams(**solved),
                    slope,
                    pivot_in,
                    highlight_lock=roll.highlight_lock,
                )
                if balance is None:
                    emit(
                        WarningEvent(
                            code=Code.TONE_METERING_UNAVAILABLE,
                            message=(
                                f"{negative.negative_id}: no neutral estimate "
                                "recorded; filtration left unchanged"
                            ),
                        )
                    )
                else:
                    solved["warmth"] = balance[0]
                    solved["tint"] = balance[1]
        try:
            validated = repo.validated_color_params(solved)
        except ValueError as exc:
            raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc

        edit = repo.append_color_edit(roll_dir, negative.negative_id, validated)
        _refresh_preview(
            roll_dir, roll, negative, repo.COLOR_OP, what="color", emit=emit
        )
        results.append(_result_fields(roll_dir, negative, edit))
    return results


def _validated_negative(
    roll_dir: Path, negative_id: str
) -> tuple[RollManifest, NegativeRecord]:
    """The roll manifest plus the one named negative, verified to belong to
    the roll and to have been stitched — the single-negative form of
    `_validated_negatives`, shared by the pure-query rendering subcommands
    (which take exactly one negative, not a selection)."""
    if not repo.roll_registered(roll_dir):
        raise EditFailure(
            Code.ROLL_NOT_FOUND,
            f"{roll_dir} is not a registered roll; create the roll first",
        )

    try:
        roll = load_roll_manifest(roll_dir)
    except (BadManifestError, RollNotRegisteredError) as exc:
        raise EditFailure(exc.code, exc.message) from exc

    try:
        negative = roll.negative(negative_id)
    except KeyError:
        raise EditFailure(
            Code.NEGATIVE_NOT_FOUND,
            f"{roll_dir} has no negative {negative_id!r}",
        ) from None

    if negative.output is None:
        raise EditFailure(
            Code.NEGATIVE_NOT_FOUND,
            f"{negative_id} has not been stitched yet; nothing to render",
        )
    return roll, negative


def _validated_display_mode(mode: str) -> str:
    """The display encode `render-region`/`render-preview` should use."""
    if mode not in previews.DISPLAY_MODES:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--mode must be one of {list(previews.DISPLAY_MODES)}, got {mode!r}",
        )
    return mode


def run_edit_render_region(
    roll_dir: Path,
    negative_id: str,
    x: int,
    y: int,
    width: int,
    height: int,
    output_path: Path,
    *,
    mode: str = "positive",
    emit: EmitFn,
) -> dict:
    """Render one display-space region of a negative's published TIFF at
    1:1 — the ops log's net rotation and flip folded in, the display encode
    `mode` names (`"positive"`: the same inverted encode as
    `generate_preview`, with the net tone composed in; `"negative"`: the
    un-inverted density view, which no tone reaches) — into `output_path`
    as a lossless PNG. A pure rendering query: nothing is recorded, the
    published TIFF and the ops log are untouched. Returns the
    `RegionRendered` event's field values (the rect actually rendered,
    post-clamp). Raises `EditFailure` when the roll, negative, mode, or
    region is no good."""
    _validated_display_mode(mode)
    if width <= 0 or height <= 0:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--width and --height must be positive, got {width}x{height}",
        )

    _roll, negative = _validated_negative(roll_dir, negative_id)

    tiff_path = roll_dir / negative.output["name"]
    state = repo.net_edit_state(roll_dir, negative_id)
    meter = color.read_metering(
        negative.normalization, highlight_lock=_roll.highlight_lock
    )
    matrix = render.camera_matrix_from_roll(_roll)
    try:
        rendered = previews.render_region(
            tiff_path,
            x,
            y,
            width,
            height,
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
            tone_params=state.tone,
            color_params=state.color,
            metering=meter,
            destination=output_path,
            mode=mode,
            heal=heal_ops.HealParams.from_state(state),
            crop_params=state.crop,
            matrix=matrix,
        )
    except ValueError as exc:
        raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc
    return {
        "negative_id": negative_id,
        "path": str(output_path),
        "x": rendered[0],
        "y": rendered[1],
        "width": rendered[2],
        "height": rendered[3],
    }


def run_edit_render_preview(
    roll_dir: Path,
    negative_id: str,
    output_path: Path,
    *,
    mode: str = "positive",
    full_frame: bool = False,
    emit: EmitFn,
) -> dict:
    """Render the whole display image — the ops log's net transform folded
    in, downscaled to the managed preview's own `PREVIEW_MAX_EDGE` — in the
    display encode `mode` names into `output_path` as a lossless PNG. The
    pure-query backing of the app's positive/negative toggle: like
    `run_edit_render_region` it is a pure rendering query — nothing is
    recorded, the published TIFF and the ops log are untouched — and the
    `"negative"` mode is the un-inverted density view, which no tone
    reaches. Returns the `PreviewRendered` event's field values (the
    written PNG's pixel dimensions). Raises `EditFailure` when the roll,
    negative, or mode is no good."""
    _validated_display_mode(mode)

    _roll, negative = _validated_negative(roll_dir, negative_id)

    tiff_path = roll_dir / negative.output["name"]
    state = repo.net_edit_state(roll_dir, negative_id)
    meter = color.read_metering(
        negative.normalization, highlight_lock=_roll.highlight_lock
    )
    matrix = render.camera_matrix_from_roll(_roll)
    try:
        live_crop = (
            None
            if full_frame
            else (
                state.crop
                if previews.crop_is_live(
                    state.crop,
                    (negative.output["height"], negative.output["width"]),
                )
                else None
            )
        )
        width, height = previews.render_preview(
            tiff_path,
            output_path,
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
            mode=mode,
            tone_params=state.tone,
            heal=heal_ops.HealParams.from_state(state),
            crop_params=live_crop,
            color_params=state.color,
            metering=meter,
            matrix=matrix,
        )
    except ValueError as exc:
        raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc
    return {
        "negative_id": negative_id,
        "path": str(output_path),
        "width": width,
        "height": height,
    }


def _measure_auto_neutral(roll: RollManifest, roll_dir: Path) -> dict[str, dict | None]:
    """Measure `auto_neutral` for every completed colour negative of `roll`
    (the committed roll — it is updated in place) and return the blocks that
    changed, by `negative_id`. Reads TIFFs, so it never runs inside a roll
    transaction."""
    from negative_space import auto_neutral

    measured: dict[str, dict | None] = {}
    for negative in roll.negatives:
        if negative.status != "completed" or negative.output is None:
            continue
        if auto_neutral.recompute_negative_auto_neutral(
            negative, roll_dir, highlight_lock=roll.highlight_lock
        ):
            measured[negative.negative_id] = negative.normalization["auto_neutral"]
    return measured


def run_edit_delete(
    roll_dir: Path, negative_ids: str | Sequence[str], *, emit: EmitFn
) -> list[dict]:
    """Remove each selected negative outright: its record (and its edits
    ops log, by cascade) from the library database, its published TIFF from
    the roll folder, and its rendered preview from Application Support. Any
    negative is deletable, whatever its status — a pending or failed one
    simply has no file to unlink.

    The whole selection is validated first, then every record goes, exactly
    as `_remove_covered_negatives` does: a crash then leaves an orphan file,
    never a dangling record. A failed unlink is a warning
    (`ORPHAN_FILE_NOT_REMOVED`), not a failure — the record is already gone,
    so re-deleting cannot help and the user should not be stuck. Raises
    `EditFailure` when the roll or any negative is no good. Returns one
    `NegativeDeleted` event's field values per negative."""
    if not repo.roll_registered(roll_dir):
        raise EditFailure(
            Code.ROLL_NOT_FOUND,
            f"{roll_dir} is not a registered roll; create the roll first",
        )

    try:
        roll = load_roll_manifest(roll_dir)
    except (BadManifestError, RollNotRegisteredError) as exc:
        raise EditFailure(exc.code, exc.message) from exc

    negative_ids = _as_selection(negative_ids)
    removals: list[tuple[NegativeRecord, str | None]] = []
    for negative_id in negative_ids:
        try:
            negative = roll.negative(negative_id)
        except KeyError:
            raise EditFailure(
                Code.NEGATIVE_NOT_FOUND,
                f"{roll_dir} has no negative {negative_id!r}",
            ) from None
        output_name = negative.output["name"] if negative.output is not None else None
        removals.append((negative, output_name))

    # docs/ROLL_HIGHLIGHT_LOCK.md §4: a deletion changes the roll's
    # qualifying-negative set exactly as a stitch run does, so the estimate
    # is recomputed here too — the stitch stage is not the only place the
    # roll's negative set changes. The removal and the lock (pure
    # computation over the manifest) share one transaction against the roll
    # as it is now; the removed negatives' rows (and their edits) go with
    # the save, and the survivors' sequences are renumbered.
    from negative_space import highlight_lock as highlight_lock_module

    doomed = {negative.negative_id for negative, _ in removals}

    def apply_delete(fresh: RollManifest) -> tuple[bool, dict[str, NegativeRecord]]:
        removed = {n.negative_id: n for n in fresh.negatives if n.negative_id in doomed}
        fresh.negatives = [n for n in fresh.negatives if n.negative_id not in doomed]
        previous_lock = fresh.highlight_lock
        new_lock = highlight_lock_module.compute_roll_highlight_lock(fresh)
        fresh.highlight_lock = None if new_lock is None else new_lock.to_dict()
        return fresh.highlight_lock != previous_lock, removed

    roll, (lock_changed, removed_records) = mutate_roll_manifest(roll_dir, apply_delete)

    # Auto-neutral reads the survivors' TIFFs, so it is measured outside the
    # transaction, on the committed roll, and only its own keys are written
    # back in a second, small one.
    measured = _measure_auto_neutral(roll, roll_dir)
    auto_neutral_changed = bool(measured)
    if measured:

        def apply_auto_neutral(fresh: RollManifest) -> None:
            by_id = {n.negative_id: n for n in fresh.negatives}
            for negative_id, block in measured.items():
                negative = by_id.get(negative_id)
                if negative is None or negative.normalization is None:
                    continue
                negative.normalization["auto_neutral"] = block

        roll, _ = mutate_roll_manifest(roll_dir, apply_auto_neutral)

    if lock_changed or auto_neutral_changed:
        # §5: the surviving negatives' displayed colour may have moved even
        # though none of them were touched by this deletion — force every
        # completed negative's cached preview to regenerate, same as a
        # stitch run whose highlight lock or auto-neutral estimate changed.
        try:
            previews.sync_previews(roll_dir, roll, force=True)
        except Exception as exc:  # noqa: BLE001 — a preview failure must not lose the delete
            emit(
                WarningEvent(
                    code=Code.PREVIEW_FAILED,
                    message=f"deleted the selection but could not refresh previews: {exc}",
                )
            )

    results: list[dict] = []
    for snapshot_negative, snapshot_output_name in removals:
        # The record as it was when it was removed, which is the freshest
        # view of its files; the snapshot's if another delete got there first.
        negative = removed_records.get(snapshot_negative.negative_id, snapshot_negative)
        output_name = (
            negative.output["name"]
            if negative.output is not None
            else snapshot_output_name
        )
        targets = [Path(negative.preview_path)] if negative.preview_path else []
        if output_name is not None:
            targets.insert(0, roll_dir / output_name)
        for path in targets:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                emit(
                    WarningEvent(
                        code=Code.ORPHAN_FILE_NOT_REMOVED,
                        message=f"{path} could not be removed: {exc}",
                    )
                )
        results.append({"negative_id": negative.negative_id, "output": output_name})
    return results


# --- spotting --------------------------------------


def _spots_for_report(
    roll_dir: Path, negative: NegativeRecord, params: dict | None
) -> list[dict]:
    """The op's TIFF-space spots as the app draws them: display-space
    rects, ids unchanged. Swift converts nothing. The `rle` is never
    reported — it is an implementation detail of the repair and would
    multiply the payload for nothing — and a stale set (a canvas a
    re-stitch has replaced, §1.5) reports an empty list, so no markers are
    drawn over pixels they do not describe."""
    if not params:
        return []
    output = negative.output or {}
    width = output.get("width")
    height = output.get("height")
    canvas = params.get("canvas") or [None, None]
    if (canvas[0], canvas[1]) != (width, height):
        return []
    state = repo.net_edit_state(roll_dir, negative.negative_id)
    # A live crop hides the markers: over a cropped-and-tilted display the
    # axis-aligned marker rects have no faithful drawing, and the repair
    # they stand for is replayed before the crop anyway, so nothing is
    # lost but the overlay (the Heal panel's counts still read from the
    # manifest summary).
    if previews.crop_is_live(state.crop, (height, width)):
        return []
    report: list[dict] = []
    for spot in params.get("spots") or []:
        x, y, w, h = spot["bbox"]
        rect = previews.tiff_rect_to_display(
            (x, y, w, h),
            (height, width),
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
        )
        report.append(
            {
                "id": spot["id"],
                "kind": spot["kind"],
                "polarity": spot["polarity"],
                "rect": list(rect),
                "score": spot.get("score"),
                "rejected": bool(spot.get("rejected")),
            }
        )
    return report


def _spots_stale(negative: NegativeRecord, params: dict | None) -> bool:
    """True when a spot set was detected against a canvas the negative's
    published TIFF no longer has (§1.5) — the one way this feature could
    damage a scan without the user doing anything wrong, closed
    structurally."""
    if not params:
        return False
    output = negative.output or {}
    canvas = params.get("canvas") or [None, None]
    return (canvas[0], canvas[1]) != (
        output.get("width"),
        output.get("height"),
    )


def _carry_rejections_forward(
    previous_params: dict | None, spots_list: list[dict]
) -> list[dict]:
    """§2.6: re-detection preserves rejections. A newly proposed spot whose
    bbox centre lies within `REJECTION_MATCH_PX` of any *previously
    rejected* spot's is born `rejected: true` — without this, changing the
    sensitivity slider throws away every judgement the user has made."""
    previous = (previous_params or {}).get("spots") or []
    centres = [
        (
            spot["bbox"][0] + spot["bbox"][2] / 2,
            spot["bbox"][1] + spot["bbox"][3] / 2,
        )
        for spot in previous
        if spot.get("rejected")
    ]
    if not centres:
        return spots_list
    carried: list[dict] = []
    for spot in spots_list:
        x, y, w, h = spot["bbox"]
        cx, cy = x + w / 2, y + h / 2
        if any(
            (cx - rx) ** 2 + (cy - ry) ** 2 <= spots.REJECTION_MATCH_PX**2
            for rx, ry in centres
        ):
            spot = {**spot, "rejected": True}
        carried.append(spot)
    return carried


def run_edit_detect_spots(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    sensitivity: float,
    *,
    emit: EmitFn,
) -> list[dict]:
    """Run the spot detector over each selected negative's published TIFF
    and record one `spots` op per negative — proposals only, `repair`
    preserved from the previous op (re-detecting a repaired negative keeps
    it repaired, with the new masks). Rejections carry forward (§2.6). The
    selection is validated up front, so a batch either records or fails
    whole. Returns one `SpotsReported` field set per negative."""
    if not 0.0 <= sensitivity <= 1.0:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--sensitivity must be within [0, 1], got {sensitivity}",
        )
    roll, negatives = _validated_negatives(roll_dir, _as_selection(negative_ids))

    import tifffile

    results: list[dict] = []
    for negative in negatives:
        tiff_path = roll_dir / negative.output["name"]
        image = tifffile.imread(tiff_path)
        meter = color.read_metering(negative.normalization)
        result = spots.detect(
            image,
            valid_rect=negative.valid_rect,
            channel_ranges=meter.ranges,
            sensitivity=sensitivity,
        )
        previous = repo.net_edit_state(roll_dir, negative.negative_id).spots
        carried = _carry_rejections_forward(previous, result.spots)
        repair = bool(previous["repair"]) if previous else False
        # The canvas comes from the decoded image's own shape — the
        # pixels actually detected on — not from the record (§7.2).
        params = spots.spots_params(
            canvas=(image.shape[1], image.shape[0]),
            spots=carried,
            sensitivity=sensitivity,
            repair=repair,
        )
        repo.append_spots_edit(roll_dir, negative.negative_id, params)
        _refresh_preview(
            roll_dir, roll, negative, repo.SPOTS_OP, what="spot detection", emit=emit
        )
        if result.found > spots.MAX_SPOTS:
            emit(
                WarningEvent(
                    code=Code.SPOT_LIMIT_REACHED,
                    message=(
                        f"{negative.negative_id}: the detector found "
                        f"{result.found} spots and kept the highest-scoring "
                        f"{spots.MAX_SPOTS}; lower --sensitivity to see fewer "
                        "proposals"
                    ),
                )
            )
        results.append(
            {
                "negative_id": negative.negative_id,
                "detector_version": params["detector_version"],
                "sensitivity": params["sensitivity"],
                "repair": params["repair"],
                "spots": _spots_for_report(roll_dir, negative, params),
                "found": result.found,
                "preview_path": negative.preview_path,
            }
        )
    return results


def run_edit_spots(
    roll_dir: Path,
    negative_id: str,
    *,
    reject: Sequence[int] = (),
    accept: Sequence[int] = (),
    repair: bool | None = None,
    clear: bool = False,
    emit: EmitFn,
) -> dict:
    """Record the review decision for one negative's spot set: reject
    and/or accept ids by id (never by coordinate — the app converts
    nothing), flip the whole-negative repair switch, or clear the set. The
    op is a state, so a trailing `spots` op is updated in place. Returns
    the `SpotsReported` field values."""
    _roll, negative = _validated_negative(roll_dir, negative_id)
    state = repo.net_edit_state(roll_dir, negative_id)
    current = state.spots

    if clear:
        params = {
            "detector_version": spots.DETECTOR_VERSION,
            "sensitivity": (
                current["sensitivity"] if current else spots.DEFAULT_SENSITIVITY
            ),
            "repair": False,
            "canvas": list(current["canvas"]) if current else [],
            "spots": [],
        }
    else:
        if current is None:
            raise EditFailure(
                Code.INVALID_EDIT,
                f"{negative_id} has no spot set; run edit detect-spots first",
            )
        if not reject and not accept and repair is None:
            raise EditFailure(
                Code.INVALID_EDIT,
                "edit spots needs one of --reject, --accept, --repair, "
                "--no-repair, or --clear",
            )
        by_id = {spot["id"]: spot for spot in current["spots"]}
        for spot_id in list(reject) + list(accept):
            if spot_id not in by_id:
                raise EditFailure(
                    Code.INVALID_EDIT,
                    f"{negative_id} has no spot {spot_id} to review",
                )
        spot_list = [dict(spot) for spot in current["spots"]]
        for spot in spot_list:
            if spot["id"] in set(reject):
                spot["rejected"] = True
            elif spot["id"] in set(accept):
                spot.pop("rejected", None)  # absent means accepted
        params = dict(current)
        params["spots"] = spot_list
        if repair is not None:
            params["repair"] = repair

    repo.append_spots_edit(roll_dir, negative_id, params)
    _refresh_preview(
        roll_dir, _roll, negative, repo.SPOTS_OP, what="spot review", emit=emit
    )
    if _spots_stale(negative, params):
        emit(
            WarningEvent(
                code=Code.SPOTS_STALE,
                message=(
                    f"{negative_id}: its spot set was detected against a "
                    "different canvas — the negative was re-stitched and "
                    "needs re-detecting"
                ),
            )
        )
    return {
        "negative_id": negative_id,
        "detector_version": params["detector_version"],
        "sensitivity": params["sensitivity"],
        "repair": params["repair"],
        "spots": _spots_for_report(roll_dir, negative, params),
        "found": len(params["spots"]),
        "preview_path": negative.preview_path,
    }


def run_edit_list_spots(roll_dir: Path, negative_id: str, *, emit: EmitFn) -> dict:
    """The pure query behind the app's marker overlay: the negative's spot
    set as display-space rects, nothing recorded, no pixels touched — in
    the same family as `render-region` and `render-preview`. A stale set
    (§1.5) reports an empty list plus a `SPOTS_STALE` warning."""
    _roll, negative = _validated_negative(roll_dir, negative_id)
    state = repo.net_edit_state(roll_dir, negative_id)
    params = state.spots
    reported = _spots_for_report(roll_dir, negative, params)
    if _spots_stale(negative, params):
        emit(
            WarningEvent(
                code=Code.SPOTS_STALE,
                message=(
                    f"{negative_id}: its spot set was detected against a "
                    "different canvas — the negative was re-stitched and "
                    "needs re-detecting"
                ),
            )
        )
    return {
        "negative_id": negative_id,
        "detector_version": (
            params["detector_version"] if params else spots.DETECTOR_VERSION
        ),
        "sensitivity": (params["sensitivity"] if params else spots.DEFAULT_SENSITIVITY),
        "repair": bool(params["repair"]) if params else False,
        "spots": reported,
        "found": len(params["spots"]) if params else 0,
        "preview_path": None,
    }


def _scratches_stale(negative: NegativeRecord, params: dict | None) -> bool:
    """The scratch set was recorded against a canvas that a re-stitch
    replaced — it corrects nothing and needs re-detecting."""
    if params is None or not params.get("scratches"):
        return False
    canvas = params.get("canvas")
    if canvas is None:
        return False
    return canvas != (negative.output["width"], negative.output["height"])


def _scratch_spans(negative: NegativeRecord) -> tuple[float, float, float]:
    norm = negative.normalization
    return tuple(norm["ceils"][ch] - norm["floors"][ch] for ch in range(3))


def run_edit_detect_scratches(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    *,
    emit: EmitFn,
) -> list[dict]:
    """Run the scratch detector over each selected negative's published
    TIFF and record one `scratches` op per negative.  The selection is
    validated up front, so a batch either records or fails whole.  Returns
    one `ScratchesReported` field set per negative."""
    from negative_space.events import ScratchesReported

    roll, negatives = _validated_negatives(roll_dir, _as_selection(negative_ids))
    if roll_is_monochrome(roll):
        raise EditFailure(
            Code.INVALID_EDIT,
            "this roll is monochrome — scratch removal applies to colour film only",
        )

    import tifffile

    results: list[dict] = []
    for negative in negatives:
        tiff_path = roll_dir / negative.output["name"]
        image = tifffile.imread(tiff_path)
        previous = repo.net_edit_state(roll_dir, negative.negative_id).scratches
        enabled = bool(previous["enabled"]) if previous else True
        spans = _scratch_spans(negative)
        norm = negative.normalization or {}
        film_extent = norm.get("film_extent")
        analysis_rect = norm.get("analysis_rect")
        candidates = scratches.detect(image, spans, film_extent, analysis_rect)
        fits = [scratches.fit(image, c) for c in candidates]
        params = scratches.scratches_params(
            canvas=(image.shape[1], image.shape[0]),
            fits=fits,
            enabled=enabled,
        )
        repo.append_scratches_edit(roll_dir, negative.negative_id, params)
        _refresh_preview(
            roll_dir,
            roll,
            negative,
            repo.SCRATCHES_OP,
            what="scratch detection",
            emit=emit,
        )
        results.append(
            ScratchesReported(
                negative_id=negative.negative_id,
                detector_version=params["detector_version"],
                enabled=params["enabled"],
                count=len(params.get("scratches") or []),
                stale=_scratches_stale(negative, params),
                preview_path=negative.preview_path,
            ).to_dict()
        )
    return results


def run_edit_scratches(
    roll_dir: Path,
    negative_ids: str | Sequence[str],
    *,
    enabled: bool | None = None,
    emit: EmitFn,
) -> list[dict]:
    """Toggle scratch correction on or off for each selected negative.
    The op is a state, so a trailing `scratches` op is updated in place.
    Returns one `ScratchesReported` field set per negative."""
    from negative_space.events import ScratchesReported

    roll, negatives = _validated_negatives(roll_dir, _as_selection(negative_ids))
    if roll_is_monochrome(roll):
        raise EditFailure(
            Code.INVALID_EDIT,
            "this roll is monochrome — scratch removal applies to colour film only",
        )

    results: list[dict] = []
    for negative in negatives:
        state = repo.net_edit_state(roll_dir, negative.negative_id)
        current = state.scratches
        if current is None:
            raise EditFailure(
                Code.INVALID_EDIT,
                f"{negative.negative_id}: no scratch set has been detected "
                "for this negative; run detect-scratches first",
            )
        if enabled is not None:
            current["enabled"] = enabled
        repo.append_scratches_edit(roll_dir, negative.negative_id, current)
        _refresh_preview(
            roll_dir,
            roll,
            negative,
            repo.SCRATCHES_OP,
            what="scratch edit",
            emit=emit,
        )
        results.append(
            ScratchesReported(
                negative_id=negative.negative_id,
                detector_version=current["detector_version"],
                enabled=current["enabled"],
                count=len(current.get("scratches") or []),
                stale=_scratches_stale(negative, current),
                preview_path=negative.preview_path,
            ).to_dict()
        )
    return results


def run_edit_list_scratches(roll_dir: Path, negative_id: str, *, emit: EmitFn) -> dict:
    """The pure query behind the app's scratch overlay: the negative's
    scratch set as display-space rects, nothing recorded, no pixels touched.
    A stale set reports an empty list plus a `SCRATCHES_STALE` warning."""
    from negative_space.events import ScratchesReported

    _roll, negative = _validated_negative(roll_dir, negative_id)
    state = repo.net_edit_state(roll_dir, negative_id)
    params = state.scratches
    stale = _scratches_stale(negative, params)
    if stale:
        emit(
            WarningEvent(
                code=Code.SCRATCHES_STALE,
                message=(
                    f"{negative_id}: its scratch set was detected against a "
                    "different canvas — the negative was re-stitched and "
                    "needs re-detecting"
                ),
            )
        )
    return ScratchesReported(
        negative_id=negative_id,
        detector_version=params["detector_version"]
        if params
        else scratches.DETECTOR_VERSION,
        enabled=bool(params["enabled"]) if params else False,
        count=len(params.get("scratches") or []) if params else 0,
        stale=stale,
        preview_path=None,
    ).to_dict()


# --- deband ------------------------------------------------------------------


def parse_region_arg(text: str) -> tuple[int, int, int, int]:
    """`--add-region`'s `X,Y,W,H` (display pixels) as ints. Raises
    `EditFailure(INVALID_EDIT)` for anything else."""
    parts = text.split(",")
    try:
        if len(parts) != 4:
            raise ValueError
        x, y, w, h = (int(part) for part in parts)
    except ValueError:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--add-region needs X,Y,W,H as four integers, got {text!r}",
        ) from None
    return x, y, w, h


def _slim_deband_edit(edit: dict) -> dict:
    """The ops-log entry as `edit_recorded` reports it: a deband op's
    correction tables run to ~100 KB per region and mean nothing to the
    app, so each region's `corr` is dropped from the event (never from the
    log)."""
    params = dict(edit["params"])
    params["regions"] = [
        {key: value for key, value in region.items() if key != "corr"}
        for region in params["regions"]
    ]
    return {**edit, "params": params}


def _fit_regions(
    image: Any,
    spans: tuple[float, ...],
    windows: Sequence[tuple[float, float, float, float, float]],
    axis: str,
    ids: Sequence[int],
    *,
    prior: list[deband.RegionFit] | None = None,
) -> list[deband.RegionFit]:
    """Fit `windows` in order, each on top of every earlier fit (`prior`
    first). A region `fit_region` rejects (too small, too little
    background) fails the whole edit, naming the region."""
    fits = list(prior or [])
    for region_id, window in zip(ids, windows, strict=True):
        try:
            fits.append(
                deband.fit_region(image, spans, window, axis, prior_regions=list(fits))
            )
        except ValueError as exc:
            raise EditFailure(Code.INVALID_EDIT, f"region {region_id}: {exc}") from exc
    return fits


def run_edit_deband(
    roll_dir: Path,
    negative_id: str,
    *,
    add_region: tuple[int, int, int, int] | None = None,
    tilt_deg: float = 0.0,
    remove_region: int | None = None,
    axis: str | None = None,
    enabled: bool | None = None,
    strength: float | None = None,
    clear: bool = False,
    emit: EmitFn,
) -> dict:
    """Edits one negative's development-band removal (`deband.py`,
    docs/DEBAND_PLAN.md) and records it as one `deband` op — a state, so a
    trailing `deband` op is updated in place. Exactly one *structural*
    option may be given, any of the settings may ride along with it:

    - `add_region` `(x, y, w, h)` and `tilt_deg`, in **display space** (the
      image as it renders, live crop included): mapped to a TIFF-space
      window by `previews.display_crop_window_to_tiff` ("the CLI converts;
      Swift never does"), fitted on top of the existing regions, appended
      under the next id;
    - `remove_region` id: the rest are refitted in order;
    - `axis` `"vertical"`/`"horizontal"` **as displayed**: converted
      through the quarter turns to the stored TIFF axis, every region
      refitted;
    - `clear`: every region removed (the settings stay).

    `enabled` and `strength` (0..1.5) change the op's switches and need no
    refit. Regions are fitted on the published TIFF with the scratch
    correction already applied, the order replay runs them in. Region ids
    are small ints, stable across edits (a new region takes the largest
    id + 1). A fresh op defaults to enabled, strength 1.0, and the TIFF's
    vertical band axis (film length on this rig).

    Raises `EditFailure(INVALID_EDIT)` for a monochrome roll, malformed or
    out-of-range values, an unknown region id, an option combination that
    makes no sense, and the `ValueError`s `deband.fit_region` raises (a
    region too small, or with too little background). Returns the
    `EditRecorded` field values."""
    roll, negative = _validated_negative(roll_dir, negative_id)
    if roll_is_monochrome(roll):
        raise EditFailure(
            Code.INVALID_EDIT,
            "this roll is monochrome — band removal applies to colour film only",
        )
    structural = [
        name
        for name, given in (
            ("--add-region", add_region is not None),
            ("--remove-region", remove_region is not None),
            ("--axis", axis is not None),
            ("--clear", clear),
        )
        if given
    ]
    if len(structural) > 1:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"edit deband takes one of {', '.join(structural)}, not several",
        )
    if not structural and enabled is None and strength is None:
        raise EditFailure(
            Code.INVALID_EDIT,
            "edit deband needs --add-region, --remove-region, --axis, --clear, "
            "--on/--off, or --strength",
        )
    if abs(tilt_deg) > 1e-12 and add_region is None:
        raise EditFailure(Code.INVALID_EDIT, "--tilt only goes with --add-region")
    if axis is not None and axis not in ("vertical", "horizontal"):
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--axis must be vertical or horizontal, got {axis!r}",
        )
    if strength is not None and not 0.0 <= strength <= repo.DEBAND_STRENGTH_MAX:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--strength must be within 0..{repo.DEBAND_STRENGTH_MAX}, got {strength}",
        )
    if abs(tilt_deg) > repo.CROP_TILT_MAX_DEG + 1e-9:
        raise EditFailure(
            Code.INVALID_EDIT,
            f"--tilt must be within ±{repo.CROP_TILT_MAX_DEG}, got {tilt_deg}",
        )

    state = repo.net_edit_state(roll_dir, negative_id)
    existing = state.deband
    tiff_h, tiff_w = int(negative.output["height"]), int(negative.output["width"])
    canvas = (tiff_w, tiff_h)
    stale = existing is not None and tuple(existing["canvas"]) != canvas
    try:
        norm = negative.normalization
        spans = tuple(
            float(norm["ceils"][ch]) - float(norm["floors"][ch]) for ch in range(3)
        )
    except (KeyError, TypeError, IndexError):
        raise EditFailure(
            Code.INVALID_EDIT,
            f"{negative_id} has no normalization record to fit against",
        ) from None
    if existing is not None and not stale:
        # Keep the spans the op was fitted with: a toggle never refits.
        spans = tuple(existing["spans"])

    new_enabled = existing["enabled"] if existing else True
    new_strength = existing["strength"] if existing else 1.0
    if enabled is not None:
        new_enabled = enabled
    if strength is not None:
        new_strength = float(strength)
    stored_axis = existing["axis"] if existing else "vertical"
    old_regions = list(existing["regions"]) if existing else []

    if not structural:
        # A switch or the strength: the stored fits are untouched.
        if existing is not None:
            params = dict(existing)
            params["enabled"] = new_enabled
            params["strength"] = new_strength
        else:
            params = deband.deband_params(
                canvas, stored_axis, [], new_enabled, new_strength, spans
            )
    else:
        ids = [region["id"] for region in old_regions]
        windows = [tuple(region["window"]) for region in old_regions]
        if clear:
            ids, windows = [], []
        if remove_region is not None:
            if remove_region not in ids:
                raise EditFailure(
                    Code.INVALID_EDIT,
                    f"{negative_id} has no deband region {remove_region}",
                )
            keep = [i for i, region_id in enumerate(ids) if region_id != remove_region]
            ids = [ids[i] for i in keep]
            windows = [windows[i] for i in keep]
        if axis is not None:
            stored_axis = previews.deband_display_axis(axis, state.quarter_turns)
        if stale:
            # The stored windows belong to a canvas a re-stitch replaced;
            # carry them onto this one, as the re-stitch refit does.
            windows = [deband.clamp_window(window, canvas) for window in windows]

        # An add on a current, same-axis op can fit on top of the stored
        # fits; everything else refits the lot in order.
        reuse = add_region is not None and existing is not None and not stale
        needs_image = add_region is not None or (windows and not clear)
        image = None
        if needs_image:
            image = tifffile.imread(roll_dir / negative.output["name"])
            # Replay applies scratches before deband, so fit on that.
            image = scratches.apply(image, state.scratches)
        if add_region is not None:
            x, y, w, h = add_region
            existing_crop = (
                state.crop
                if previews.crop_is_live(state.crop, (tiff_h, tiff_w))
                else None
            )
            display_h, display_w = previews.display_shape(
                (tiff_h, tiff_w),
                quarter_turns=state.quarter_turns,
                crop_params=existing_crop,
            )
            if w <= 0 or h <= 0:
                raise EditFailure(
                    Code.INVALID_EDIT,
                    f"--add-region must have a positive size, got {w}x{h}",
                )
            if x < 0 or y < 0 or x + w > display_w or y + h > display_h:
                raise EditFailure(
                    Code.INVALID_EDIT,
                    f"region {x},{y},{w},{h} does not fit the "
                    f"{display_w}x{display_h} display image",
                )
            tx, ty, tw, th, tilt = previews.display_crop_window_to_tiff(
                (x, y, w, h),
                (tiff_h, tiff_w),
                tilt_deg=tilt_deg,
                quarter_turns=state.quarter_turns,
                flipped_horizontally=state.flipped,
                fine_angle_deg=state.fine_angle_deg,
                crop_params=existing_crop,
            )
            new_window = deband.clamp_window((tx, ty, tw, th, tilt), canvas)
            new_id = max(ids, default=0) + 1
        if reuse:
            try:
                prior = deband.fits_from_params(existing)
            except ValueError as exc:
                raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc
            fits = _fit_regions(
                image, spans, [new_window], stored_axis, [new_id], prior=prior
            )
            ids = [*ids, new_id]
        else:
            if add_region is not None:
                ids = [*ids, new_id]
                windows = [*windows, new_window]
            fits = (
                _fit_regions(image, spans, windows, stored_axis, ids) if windows else []
            )
        del image
        params = deband.deband_params(
            canvas, stored_axis, fits, new_enabled, new_strength, spans, ids=ids
        )

    try:
        edit = repo.append_deband_edit(roll_dir, negative_id, params)
    except ValueError as exc:
        raise EditFailure(Code.INVALID_EDIT, str(exc)) from exc
    _refresh_preview(
        roll_dir, roll, negative, repo.DEBAND_OP, what="band removal", emit=emit
    )
    return _result_fields(roll_dir, negative, _slim_deband_edit(edit))
