from __future__ import annotations

import argparse
import dataclasses
import importlib.metadata
import json
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

# Only the cheap, always-needed modules are
# imported at module scope. Each subcommand's implementation imports
# inside the function that dispatches it, so `edit list-spots` does not
# pay for scipy (via `calibration`) or the rest of the application.
# `events` stays eager: every command emits, and the parser's error paths
# reference `Code`. The two large leaves this must keep out of a bare
# `import negative_space.cli` — `scipy` and `alembic` — are pinned by
# `startup_test.py`.
from negative_space.cancellation import CancellationToken, command_cancellation
from negative_space.events import (
    BaseFrameSet,
    CaptureChecked,
    CaptureSummary,
    Code,
    CropSuggested,
    EditRecorded,
    ErrorEvent,
    Event,
    EventWriter,
    Finished,
    FlatFieldReferenceSet,
    FrameAnalyzed,
    FramelogRoll,
    FramelogRolls,
    GridCreated,
    GridDeleted,
    GridList,
    MetadataUpdated,
    MetadataValues,
    NegativeDeleted,
    PreviewRendered,
    ProbeResult,
    RegionRendered,
    RigCreated,
    RigDeleted,
    RigList,
    RollCreated,
    RollDeleted,
    RollInfo,
    RollList,
    RollListingEntry,
    RollListingReason,
    RollRefreshed,
    RollRenamed,
    ScratchesReported,
    SpotsReported,
    Started,
    WarningEvent,
)
from negative_space.manifest import BadManifestError
from negative_space.selection import (
    MAX_PER_NEGATIVE,
    MIN_PER_NEGATIVE,
    GridSpec,
    InvalidGridError,
    validate_grid,
)

MAX_SELECTION_FILES = 5000
MIN_JOBS = 1
MAX_JOBS = 12

# 128 + SIGTERM, per CONTRACT.md's exit-status table.
CANCELLED_EXIT_STATUS = 143


def _fail_roll_busy(writer: EventWriter, exc, *, run_id: str | None = None) -> int:
    writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
    writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="negative-space")
    # A diagnostic, not part of the event stream: it prints one plain-text
    # line and exits 0. The app never calls it; the packaged checks
    # do, as the cheapest proof that the frozen bundle starts
    # and can read its own package metadata.
    parser.add_argument(
        "--version",
        action="version",
        version=f"negative-space {importlib.metadata.version('negative-space')}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # The resident helper. It reads
    # newline-delimited JSON requests on stdin and writes this stream's
    # events on stdout; each request re-enters `run_argv`, so there is
    # exactly one implementation of every command.
    subparsers.add_parser(
        "serve",
        help="Answer newline-delimited JSON requests on stdin until it closes.",
    )

    roll = subparsers.add_parser("roll", help="Manage rolls in the library.")
    roll_subparsers = roll.add_subparsers(dest="roll_command", required=True)

    roll_init = roll_subparsers.add_parser("init", help="Create a new roll.")
    roll_init.add_argument("--library", required=True, metavar="DIR")
    roll_init.add_argument("--name", required=True, metavar="NAME")
    roll_init.add_argument(
        "--film-kind",
        choices=("colour", "monochrome"),
        default=None,
        dest="film_kind",
        help="the roll's film kind — colour (including chromogenic B&W) or "
        "silver monochrome; omit to choose on the Add Scans stage",
    )

    roll_list = roll_subparsers.add_parser(
        "list", help="Scan the library and list its rolls."
    )
    roll_list.add_argument("--library", required=True, metavar="DIR")

    roll_info = roll_subparsers.add_parser(
        "info", help="Load and validate one roll's manifest."
    )
    roll_info.add_argument("--roll", required=True, metavar="DIR")

    roll_rename = roll_subparsers.add_parser("rename", help="Rename a roll.")
    roll_rename.add_argument("--roll", required=True, metavar="DIR")
    roll_rename.add_argument("--name", required=True, metavar="NAME")

    roll_delete = roll_subparsers.add_parser(
        "delete", help="Unregister a roll; the app trashes its folder."
    )
    roll_delete.add_argument("--roll", required=True, metavar="DIR")

    # REBATE_ANCHORING §7.1: a subcommand that mutates roll state outside a
    # run, on the `roll rename` precedent. §3.4: this is the ONLY writer of
    # `film_base.density` — `run`/`stitch` take no `--base-frame` flag.
    roll_set_base = roll_subparsers.add_parser(
        "set-base-frame",
        help="Attach or replace the roll's film-base reference frame.",
    )
    roll_set_base.add_argument("--roll", required=True, metavar="DIR")
    roll_set_base.add_argument("--frame", required=True, metavar="FILE")
    roll_set_base.add_argument(
        "--region",
        type=_film_base_region,
        metavar="X0,Y0,X1,Y1",
        help=(
            "Measure only this rectangle of the frame, in fractions of its "
            "width and height — for a frame where the clear rebate is a "
            "strip rather than most of the picture."
        ),
    )

    roll_set_flatfield = roll_subparsers.add_parser(
        "set-flatfield-reference",
        help="Attach or replace the roll's bare-light flat-field reference.",
    )
    roll_set_flatfield.add_argument("--roll", required=True, metavar="DIR")
    roll_set_flatfield.add_argument("--frame", required=True, metavar="FILE")
    roll_set_flatfield.add_argument("--rig", metavar="PROFILE_ID")

    roll_set_film_kind = roll_subparsers.add_parser(
        "set-film-kind",
        help="Set the roll's film kind before its first run.",
    )
    roll_set_film_kind.add_argument("--roll", required=True, metavar="DIR")
    roll_set_film_kind.add_argument(
        "--film-kind",
        choices=("colour", "monochrome"),
        required=True,
        dest="film_kind",
        help="colour (including chromogenic B&W) or silver monochrome",
    )

    roll_set_setup = roll_subparsers.add_parser(
        "set-setup",
        help="Set convenience defaults for the roll's next capture/stitch run.",
    )
    roll_set_setup.add_argument("--roll", required=True, metavar="DIR")
    roll_set_setup.add_argument(
        "--grid",
        metavar="AxD",
        default=None,
        help="the grid to pre-fill on the next run, e.g. 3x2",
    )
    roll_set_setup.add_argument(
        "--interval",
        type=int,
        default=None,
        dest="interval_seconds",
        metavar="SECONDS",
        help="the capture interval to pre-fill, in seconds",
    )
    roll_set_setup.add_argument(
        "--format",
        # Kept as a literal here (matching --film-kind's precedent above)
        # rather than importing `roll_folder.FORMAT_CHOICES`: cli.py must
        # not eagerly import anything that pulls in scipy at parser-build
        # time (see startup_test.py), and `roll_folder` transitively does
        # via `library.repo` -> `calibration`.
        choices=(
            "half-frame",
            "35mm",
            "6x3",
            "645",
            "6x6",
            "6x7",
            "xpan",
            "6x9",
            "6x12",
            "6x17",
        ),
        default=None,
        help="the film format to pre-fill",
    )
    roll_set_setup.add_argument(
        "--auto-crop",
        choices=("on", "off"),
        default=None,
        dest="auto_crop",
        help="enable or disable auto-crop for newly stitched negatives",
    )

    roll_refresh = roll_subparsers.add_parser(
        "refresh",
        help="Recompute the highlight lock and regenerate stale previews.",
    )
    roll_refresh.add_argument("--roll", required=True, metavar="DIR")

    probe = subparsers.add_parser(
        "probe", help="Validate a folder or selection without writing anything."
    )
    probe.add_argument("--input", required=True, metavar="DIR")
    probe.add_argument("--files", nargs="+", metavar="FILE")
    probe.add_argument("--out", metavar="DIR")
    probe.add_argument("--roll", metavar="DIR")
    probe.add_argument(
        "--per-negative",
        type=int,
        default=None,
        metavar="N",
        dest="per_negative",
        help="required with --files: the scans stitched into each negative",
    )
    probe.add_argument(
        "--grid",
        metavar="AxD",
        default=None,
        help=(
            "with --files: the grid each negative was scanned in, e.g. 3x2; "
            "mutually exclusive with --per-negative"
        ),
    )
    probe.add_argument("--rig", metavar="PROFILE_ID")

    prepare = subparsers.add_parser(
        "prepare",
        help="Prepare a selection of NEFs as linear intermediate TIFFs.",
    )
    prepare.add_argument("--input", required=True, metavar="DIR")
    prepare.add_argument("--files", nargs="+", required=True, metavar="FILE")
    prepare.add_argument("--out", required=True, metavar="DIR")
    prepare.add_argument(
        "--per-negative", type=int, default=None, metavar="N", dest="per_negative"
    )
    prepare.add_argument(
        "--grid",
        metavar="AxD",
        default=None,
        help="the grid each negative was scanned in, e.g. 3x2; exactly one "
        "of --grid / --per-negative is required",
    )
    prepare.add_argument("--jobs", type=int, metavar="N")
    prepare.add_argument("--overwrite", action="store_true")
    prepare.add_argument("--rig", metavar="PROFILE_ID")
    prepare.add_argument(
        "--roll",
        metavar="DIR",
        help="apply this roll's flat-field reference, as `run` does; read "
        "only, `prepare` never writes the roll record",
    )
    prepare.add_argument(
        "--compose-roll",
        metavar="DIR",
        dest="compose_roll",
        default=None,
        help=(
            "a single-frame negative only (one file, --grid 1x1): after "
            "preparing, run the capture check and `stitch --compose-only` "
            "against this roll in the same process, composing from the "
            "decoded frame instead of reading the intermediate back"
        ),
    )

    stitch = subparsers.add_parser(
        "stitch",
        help="Stitch a work directory's intermediates into one TIFF per negative.",
    )
    stitch.add_argument("--work", required=True, metavar="DIR")
    stitch.add_argument("--roll", required=True, metavar="DIR")
    stitch.add_argument("--jobs", type=int, metavar="N")
    stitch.add_argument("--overwrite", action="store_true")
    stitch.add_argument("--allow-partial", action="store_true", dest="allow_partial")
    stitch.add_argument("--negatives", nargs="+", metavar="ID")
    stitch.add_argument("--rig", metavar="PROFILE_ID")
    stitch.add_argument(
        "--no-auto-rotate",
        action="store_false",
        dest="auto_rotate",
        help="do not seed the rebate-squaring auto-rotation on new negatives",
    )
    stitch.add_argument(
        "--no-auto-crop",
        action="store_false",
        dest="auto_crop",
        help="do not seed an automatic crop on new negatives",
    )
    stitch.add_argument(
        "--defer-roll-refresh",
        action="store_true",
        dest="defer_roll_refresh",
        help="skip the highlight-lock recompute and defer it to roll refresh",
    )
    stitch.add_argument(
        "--compose-only",
        action="store_true",
        dest="compose_only",
        help="solve and compose each negative into <work>/.composed/ for a "
        "later stitch to reuse; writes nothing to the roll",
    )
    stitch.add_argument(
        "--replaces",
        metavar="NEGATIVE_ID",
        help="a re-scan: the work folder's one negative takes over this "
        "negative's slot and output name when it publishes",
    )
    stitch.add_argument(
        "--sequence-as",
        metavar="FILE",
        dest="sequence_as",
        help="a re-scan of a negative that never reached the roll: rank the "
        "new negative at FILE's capture time",
    )
    run = subparsers.add_parser(
        "run", help="Convert and stitch a selection of NEFs in one run."
    )
    run.add_argument("--input", required=True, metavar="DIR")
    run.add_argument("--files", nargs="+", required=True, metavar="FILE")
    run.add_argument("--roll", required=True, metavar="DIR")
    run.add_argument(
        "--per-negative", type=int, default=None, metavar="N", dest="per_negative"
    )
    run.add_argument(
        "--grid",
        metavar="AxD",
        default=None,
        help="the grid each negative was scanned in, e.g. 3x2; exactly one "
        "of --grid / --per-negative is required",
    )
    run.add_argument("--jobs", type=int, metavar="N")
    run.add_argument("--work", metavar="DIR")
    run.add_argument(
        "--skip-sources", nargs="+", metavar="FILE", dest="skip_sources", default=[]
    )
    run.add_argument("--rig", metavar="PROFILE_ID")
    run.add_argument(
        "--no-auto-rotate",
        action="store_false",
        dest="auto_rotate",
        help="do not seed the rebate-squaring auto-rotation on new negatives",
    )
    run.add_argument(
        "--no-auto-crop",
        action="store_false",
        dest="auto_crop",
        help="do not seed an automatic crop on new negatives",
    )
    run.add_argument(
        "--defer-roll-refresh",
        action="store_true",
        dest="defer_roll_refresh",
        help="skip the highlight-lock recompute and defer it to roll refresh",
    )
    capture = subparsers.add_parser(
        "capture", help="Tethered capture analysis and checks."
    )
    capture_subparsers = capture.add_subparsers(dest="capture_command", required=True)

    capture_analyze = capture_subparsers.add_parser(
        "analyze", help="Analyze one captured frame for clipping and focus."
    )
    capture_analyze.add_argument("--frame", required=True, metavar="FILE")
    capture_analyze.add_argument(
        "--baseline", nargs="*", metavar="FILE", dest="baseline_frames", default=[]
    )
    capture_analyze.add_argument("--log", required=True, metavar="FILE")

    capture_summary = capture_subparsers.add_parser(
        "summary", help="Summarize a capture session log."
    )
    capture_summary.add_argument("--log", required=True, metavar="FILE")
    capture_summary.add_argument("--base-frame", metavar="FILE", dest="base_frame")

    capture_check = capture_subparsers.add_parser(
        "check", help="Run the stitch solve phase without compositing."
    )
    capture_check.add_argument("--work", required=True, metavar="DIR")
    capture_check.add_argument("--rig", metavar="PROFILE_ID")

    rig = subparsers.add_parser("rig", help="Manage scanning-rig calibration profiles.")
    rig_subparsers = rig.add_subparsers(dest="rig_command", required=True)

    rig_create = rig_subparsers.add_parser(
        "create",
        help="Fit geometric calibration from ChArUco frames.",
    )
    rig_create.add_argument("--name", required=True, metavar="NAME")
    rig_create.add_argument(
        "--calibration",
        nargs="+",
        metavar="FILE",
        required=True,
        help="ChArUco calibration frames (absolute paths)",
    )

    rig_subparsers.add_parser("list", help="List the rig profiles.")

    rig_delete = rig_subparsers.add_parser("delete", help="Delete one rig profile.")
    rig_delete.add_argument("--profile", required=True, metavar="ID")

    grid = subparsers.add_parser(
        "grid", help="Manage named grid configuration presets."
    )
    grid_subparsers = grid.add_subparsers(dest="grid_command", required=True)

    grid_create = grid_subparsers.add_parser(
        "create",
        help="Save a labelled grid shape for the grouping picker.",
    )
    grid_create.add_argument("--name", required=True, metavar="NAME")
    grid_create.add_argument("--across", required=True, type=int, metavar="N")
    grid_create.add_argument("--down", required=True, type=int, metavar="N")

    grid_subparsers.add_parser("list", help="List the grid configuration presets.")

    grid_delete = grid_subparsers.add_parser(
        "delete", help="Delete one grid configuration preset."
    )
    grid_delete.add_argument("--profile", required=True, metavar="ID")

    apply_metadata = subparsers.add_parser(
        "apply-metadata",
        help="Write dirty negatives' intended capture times into their TIFFs.",
    )
    apply_metadata.add_argument("--roll", required=True, metavar="DIR")

    metadata = subparsers.add_parser(
        "metadata",
        help="Edit the roll-level and per-negative metadata held in the library.",
    )
    metadata_subparsers = metadata.add_subparsers(
        dest="metadata_command", required=True
    )

    metadata_set = metadata_subparsers.add_parser(
        "set",
        help="Apply one metadata payload (roll-level fields and/or per-negative fields).",
    )
    metadata_set.add_argument("--roll", required=True, metavar="DIR")
    metadata_set.add_argument(
        "--payload",
        required=True,
        metavar="JSON",
        help=(
            'JSON object: {"roll": {field: value}, "negatives": '
            "{negative_id: {field: value}}}; absent keys are untouched, "
            'null or "" clears'
        ),
    )

    metadata_values = metadata_subparsers.add_parser(
        "values",
        help="List the catalog of previously-entered values for one metadata field.",
    )
    metadata_values.add_argument(
        "--field",
        required=True,
        metavar="FIELD",
        help="one of city, state, camera, lens",
    )

    framelog = subparsers.add_parser(
        "framelog", help="Import roll and frame metadata from the Frame log API."
    )
    framelog_subparsers = framelog.add_subparsers(
        dest="framelog_command", required=True
    )
    default_base_url = "https://lonnie-smith.com"
    framelog_rolls = framelog_subparsers.add_parser(
        "rolls", help="List the Frame log rolls."
    )
    framelog_rolls.add_argument(
        "--status", choices=["all", "active", "finished"], default="all"
    )
    framelog_rolls.add_argument("--base-url", default=default_base_url, metavar="URL")
    framelog_roll = framelog_subparsers.add_parser(
        "roll",
        help="Fetch one Frame log roll and align it with a roll's negatives.",
    )
    framelog_roll.add_argument("--roll", required=True, metavar="DIR")
    framelog_roll.add_argument("--ref", required=True, metavar="UID|NUMBER")
    framelog_roll.add_argument("--base-url", default=default_base_url, metavar="URL")
    framelog_apply = framelog_subparsers.add_parser(
        "apply", help="Write a Frame log roll's metadata onto a roll's negatives."
    )
    framelog_apply.add_argument("--roll", required=True, metavar="DIR")
    framelog_apply.add_argument("--ref", required=True, metavar="UID")
    framelog_apply.add_argument(
        "--assignments",
        required=True,
        metavar="JSON",
        help="JSON object {negative_id: frame_number | null}",
    )
    framelog_apply.add_argument("--base-url", default=default_base_url, metavar="URL")

    edit = subparsers.add_parser(
        "edit", help="Record nondestructive edits against a roll's negatives."
    )
    edit_subparsers = edit.add_subparsers(dest="edit_command", required=True)

    edit_rotate = edit_subparsers.add_parser(
        "rotate", help="Record a 90-degree rotation of one or more negatives."
    )
    edit_rotate.add_argument("--roll", required=True, metavar="DIR")
    edit_rotate.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to rotate; repeat for a selection",
    )
    edit_rotate.add_argument(
        "--direction",
        required=True,
        choices=["cw", "ccw", "180"],
        help="cw rotates the image 90 degrees clockwise, ccw counter-clockwise, "
        "180 a half turn (recorded as one op)",
    )

    edit_flip = edit_subparsers.add_parser(
        "flip", help="Record a horizontal mirror of one or more negatives."
    )
    edit_flip.add_argument("--roll", required=True, metavar="DIR")
    edit_flip.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to flip; repeat for a selection",
    )

    edit_delete = edit_subparsers.add_parser(
        "delete", help="Delete negatives' records, TIFFs, and previews."
    )
    edit_delete.add_argument("--roll", required=True, metavar="DIR")
    edit_delete.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to delete; repeat for a selection",
    )

    edit_crop = edit_subparsers.add_parser(
        "crop",
        help=(
            "Record a tilted crop window for one negative — a state op "
            "the export bakes in; the published TIFF is never touched."
        ),
    )
    edit_crop.add_argument("--roll", required=True, metavar="DIR")
    edit_crop.add_argument("--negative", required=True, metavar="ID")
    edit_crop.add_argument(
        "--x", type=int, metavar="PX", help="crop rect's left edge, display space"
    )
    edit_crop.add_argument(
        "--y", type=int, metavar="PX", help="crop rect's top edge, display space"
    )
    edit_crop.add_argument(
        "--width", type=int, metavar="PX", help="crop rect's width, display space"
    )
    edit_crop.add_argument(
        "--height", type=int, metavar="PX", help="crop rect's height, display space"
    )
    edit_crop.add_argument(
        "--tilt",
        type=float,
        metavar="DEG",
        default=0.0,
        help="the window's counter-clockwise tilt as displayed, -45..45",
    )
    edit_crop.add_argument(
        "--preset",
        metavar="NAME",
        help="the ratio preset the app constrained the rect with (a label, stored verbatim)",
    )
    edit_crop.add_argument(
        "--reset",
        action="store_true",
        help="clear the crop and return to the full frame",
    )
    edit_crop.add_argument(
        "--full-frame",
        action="store_true",
        help=(
            "the rect is on the full uncropped display canvas — for "
            "re-entering crop mode on the whole frame with the saved "
            "window superimposed"
        ),
    )
    edit_crop.add_argument(
        "--source",
        metavar="SOURCE",
        help="tag the crop as auto-suggested (only 'auto' is accepted)",
    )

    edit_suggest_crop = edit_subparsers.add_parser(
        "suggest-crop",
        help=(
            "Detect the picture-only crop for one negative and report it "
            "without recording (backs the Auto button in crop mode)."
        ),
    )
    edit_suggest_crop.add_argument("--roll", required=True, metavar="DIR")
    edit_suggest_crop.add_argument("--negative", required=True, metavar="ID")
    edit_suggest_crop.add_argument(
        "--preset",
        metavar="NAME",
        help="the ratio preset to constrain the crop (a FORMAT_RATIOS key)",
    )

    edit_render_region = edit_subparsers.add_parser(
        "render-region",
        help=(
            "Render one display-space region of a negative's published TIFF "
            "at 1:1 as a lossless PNG (net transform folded in)."
        ),
    )
    edit_render_region.add_argument("--roll", required=True, metavar="DIR")
    edit_render_region.add_argument("--negative", required=True, metavar="ID")
    edit_render_region.add_argument("--x", required=True, type=int, metavar="PX")
    edit_render_region.add_argument("--y", required=True, type=int, metavar="PX")
    edit_render_region.add_argument("--width", required=True, type=int, metavar="PX")
    edit_render_region.add_argument("--height", required=True, type=int, metavar="PX")
    edit_render_region.add_argument("--output", required=True, metavar="PATH")
    edit_render_region.add_argument(
        "--mode",
        choices=("positive", "negative"),
        default="positive",
        help=(
            "display encode: positive (inverted, the cached preview's "
            "look, tone composed in) or negative (the un-inverted "
            "density view, no tone)"
        ),
    )

    edit_render_preview = edit_subparsers.add_parser(
        "render-preview",
        help=(
            "Render a negative's whole display image — net transform "
            "folded in, downscaled like the cached preview — as a "
            "lossless PNG in the chosen display mode."
        ),
    )
    edit_render_preview.add_argument("--roll", required=True, metavar="DIR")
    edit_render_preview.add_argument("--negative", required=True, metavar="ID")
    edit_render_preview.add_argument(
        "--mode",
        choices=("positive", "negative"),
        default="positive",
        help=(
            "display encode: positive (inverted, the cached preview's "
            "look, tone composed in) or negative (the un-inverted "
            "density view, no tone)"
        ),
    )
    edit_render_preview.add_argument("--output", required=True, metavar="PATH")
    edit_render_preview.add_argument(
        "--full-frame",
        action="store_true",
        help=(
            "ignore the live crop and render the whole uncropped display "
            "image — for re-entering crop mode on the full frame"
        ),
    )

    edit_tone = edit_subparsers.add_parser(
        "tone",
        help=(
            "Record a preview tone adjustment (contrast, density, zone density) "
            "for one or more negatives."
        ),
    )
    edit_tone.add_argument("--roll", required=True, metavar="DIR")
    edit_tone.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to adjust; repeat for a selection",
    )
    edit_tone.add_argument(
        "--snap",
        type=float,
        metavar="G",
        help="midtone contrast, -0.8..1.5",
    )
    density_group = edit_tone.add_mutually_exclusive_group()
    density_group.add_argument(
        "--density",
        type=float,
        metavar="D",
        help="print density, 0.0-2.0 (1.0 neutral, higher is denser)",
    )
    density_group.add_argument(
        "--auto-density",
        action="store_true",
        help="solve the density from the negative's recorded metering",
    )
    edit_tone.add_argument(
        "--shadow-density",
        type=float,
        metavar="D",
        help="shadows density, -0.9..0.9 (positive adds density)",
    )
    edit_tone.add_argument(
        "--highlight-density",
        type=float,
        metavar="D",
        help="highlights density, -0.5..0.5 (positive adds density)",
    )
    edit_tone.add_argument(
        "--reset",
        action="store_true",
        help="reset to the default scan-start curve, removing the adjustment",
    )

    edit_color = edit_subparsers.add_parser(
        "color",
        help="Record a preview colour adjustment for one or more negatives.",
    )
    edit_color.add_argument("--roll", required=True, metavar="DIR")
    edit_color.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to adjust; repeat for a selection",
    )
    for flag, help_text in (
        ("--warmth", "warmth, -1..1 (positive = yellow)"),
        ("--tint", "tint, -1..1 (positive = magenta)"),
        ("--red-25", "red channel curve at 0.25, -0.2..0.2"),
        ("--red-50", "red channel curve at 0.5, -0.2..0.2"),
        ("--red-75", "red channel curve at 0.75, -0.2..0.2"),
        ("--green-25", "green channel curve at 0.25, -0.2..0.2"),
        ("--green-50", "green channel curve at 0.5, -0.2..0.2"),
        ("--green-75", "green channel curve at 0.75, -0.2..0.2"),
        ("--blue-25", "blue channel curve at 0.25, -0.2..0.2"),
        ("--blue-50", "blue channel curve at 0.5, -0.2..0.2"),
        ("--blue-75", "blue channel curve at 0.75, -0.2..0.2"),
        (
            "--cast-removal-highlights",
            "highlight-end cast removal strength, 0..1 (0 neutral)",
        ),
    ):
        edit_color.add_argument(flag, type=float, metavar="V", help=help_text)
    edit_color.add_argument(
        "--auto-balance",
        action="store_true",
        help="solve warmth/tint from this negative's recorded neutral estimate",
    )
    edit_color.add_argument(
        "--cast-removal",
        type=float,
        metavar="V",
        help="cast removal strength, 0..1 (0 neutral)",
    )
    edit_color.add_argument(
        "--dye-separation",
        type=float,
        metavar="V",
        help="dye separation, 0.5..1.5 (1.0 neutral)",
    )
    edit_color.add_argument(
        "--separation-damping",
        type=float,
        metavar="V",
        help="separation damping, 0..1 (0 neutral)",
    )
    edit_color.add_argument(
        "--reset",
        action="store_true",
        help="remove the colour adjustment",
    )

    edit_detect_spots = edit_subparsers.add_parser(
        "detect-spots",
        help=(
            "Run the spot detector over one or more negatives' published "
            "TIFFs and record the proposals as a `spots` op per negative."
        ),
    )
    edit_detect_spots.add_argument("--roll", required=True, metavar="DIR")
    edit_detect_spots.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to detect on; repeat for a selection",
    )
    edit_detect_spots.add_argument(
        "--sensitivity",
        type=float,
        default=0.5,
        metavar="S",
        help="0.0 (most conservative) to 1.0 (most aggressive); default 0.5",
    )

    edit_spots = edit_subparsers.add_parser(
        "spots",
        help=(
            "Review one negative's spot set: reject or accept spots by id, "
            "flip the whole-negative repair switch, or clear the set."
        ),
    )
    edit_spots.add_argument("--roll", required=True, metavar="DIR")
    edit_spots.add_argument("--negative", required=True, metavar="ID")
    edit_spots.add_argument(
        "--reject",
        type=int,
        action="append",
        metavar="N",
        default=[],
        help="spot id to reject; repeatable",
    )
    edit_spots.add_argument(
        "--accept",
        type=int,
        action="append",
        metavar="N",
        default=[],
        help="spot id to accept (un-reject); repeatable",
    )
    repair_group = edit_spots.add_mutually_exclusive_group()
    repair_group.add_argument(
        "--repair",
        dest="repair",
        action="store_true",
        default=None,
        help="switch the whole-negative repair on",
    )
    repair_group.add_argument(
        "--no-repair",
        dest="repair",
        action="store_false",
        default=None,
        help="switch the whole-negative repair off",
    )
    edit_spots.add_argument(
        "--clear",
        action="store_true",
        help="remove the spot set entirely (repair off, no spots)",
    )

    edit_list_spots = edit_subparsers.add_parser(
        "list-spots",
        help="List one negative's spot set as display-space rects (pure query).",
    )
    edit_list_spots.add_argument("--roll", required=True, metavar="DIR")
    edit_list_spots.add_argument("--negative", required=True, metavar="ID")

    edit_detect_scratches = edit_subparsers.add_parser(
        "detect-scratches",
        help=(
            "Run the scratch detector over one or more negatives' published "
            "TIFFs and record the set as a `scratches` op per negative."
        ),
    )
    edit_detect_scratches.add_argument("--roll", required=True, metavar="DIR")
    edit_detect_scratches.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to detect on; repeat for a selection",
    )

    edit_scratches = edit_subparsers.add_parser(
        "scratches",
        help=("Toggle scratch correction on or off for one or more negatives."),
    )
    edit_scratches.add_argument("--roll", required=True, metavar="DIR")
    edit_scratches.add_argument(
        "--negative",
        required=True,
        action="append",
        metavar="ID",
        help="negative to toggle; repeat for a selection",
    )
    on_off_group = edit_scratches.add_mutually_exclusive_group()
    on_off_group.add_argument(
        "--on",
        action="store_true",
        help="enable scratch correction",
    )
    on_off_group.add_argument(
        "--off",
        action="store_true",
        help="disable scratch correction",
    )

    edit_list_scratches = edit_subparsers.add_parser(
        "list-scratches",
        help="List one negative's scratch set as display-space rects (pure query).",
    )
    edit_list_scratches.add_argument("--roll", required=True, metavar="DIR")
    edit_list_scratches.add_argument("--negative", required=True, metavar="ID")

    edit_deband = edit_subparsers.add_parser(
        "deband",
        help=(
            "Edit one negative's development-band removal: add or remove a "
            "region, set the band axis, switch it on or off, set its strength, "
            "or clear it (docs/DEBAND_PLAN.md). One negative only."
        ),
    )
    edit_deband.add_argument("--roll", required=True, metavar="DIR")
    edit_deband.add_argument("--negative", required=True, metavar="ID")
    deband_action = edit_deband.add_mutually_exclusive_group()
    deband_action.add_argument(
        "--add-region",
        metavar="X,Y,W,H",
        help=(
            "fit and add a region over flat banded film, display-space "
            "pixels (the image as shown, live crop included)"
        ),
    )
    deband_action.add_argument(
        "--remove-region",
        type=int,
        metavar="ID",
        help="remove a region by id; the rest are refitted",
    )
    deband_action.add_argument(
        "--axis",
        choices=("vertical", "horizontal"),
        help="the direction the bands run, as displayed; refits every region",
    )
    deband_action.add_argument(
        "--clear",
        action="store_true",
        help="remove every region (the on/off and strength settings stay)",
    )
    edit_deband.add_argument(
        "--tilt",
        type=float,
        metavar="DEG",
        default=0.0,
        help="with --add-region: the region's counter-clockwise tilt as displayed",
    )
    deband_on_off = edit_deband.add_mutually_exclusive_group()
    deband_on_off.add_argument("--on", action="store_true", help="enable band removal")
    deband_on_off.add_argument(
        "--off", action="store_true", help="disable band removal"
    )
    edit_deband.add_argument(
        "--strength",
        type=float,
        metavar="S",
        help="correction strength, 0..1.5 (1.0 full); no refit",
    )

    export = subparsers.add_parser(
        "export",
        help="Write each negative, edited positive or stitched negative, into an output folder.",
    )
    export.add_argument("--roll", required=True, metavar="DIR")
    export.add_argument("--output", required=True, metavar="DIR")
    export.add_argument("--negatives", nargs="+", metavar="ID", default=[])
    export.add_argument(
        "--downsample",
        # `exporter.DOWNSAMPLE_CHOICES` kept literal: the parser build must
        # not pay for exporter's cv2 import (module-scope lazy-import rule).
        choices=("none", "6048", "9072", "12096"),
        default="none",
        help="Reduce the export's long edge to the chosen size (no upscale).",
    )
    export.add_argument(
        "--mode",
        # `exporter.MODE_CHOICES` / `FORMAT_CHOICES`, literal for the same
        # reason as `--downsample`'s choices.
        choices=("positive", "negative"),
        default="positive",
        help=(
            "positive: the finished positive with every edit applied. "
            "negative: the stitched negative, not inverted and with the "
            "orange mask intact, with only rotation, flip and crop applied."
        ),
    )
    export.add_argument(
        "--format",
        choices=("jxl", "tiff"),
        default="jxl",
        help="Lossless 16-bit JPEG XL, or 16-bit Deflate TIFF.",
    )

    return parser


def _film_base_region(text: str):
    """argparse `type` for `roll set-base-frame --region`."""
    from negative_space.film_base import Region

    try:
        return Region.parse(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _exit_code(exc: SystemExit) -> int:
    return exc.code if isinstance(exc.code, int) else 2


def _usage_error(parser: argparse.ArgumentParser, message: str) -> int:
    try:
        parser.error(message)
    except SystemExit as exc:
        return _exit_code(exc)
    raise AssertionError("argparse.ArgumentParser.error() always raises SystemExit")


def _tone_params_from_args(args) -> dict[str, float | None] | None:
    from negative_space import tone

    if args.reset:
        return {key: None for key in tone.TONE_PARAM_KEYS}
    neutral = dataclasses.asdict(tone.NEUTRAL)
    return {
        "snap_gamma": args.snap if args.snap is not None else neutral["snap_gamma"],
        "density": args.density if args.density is not None else neutral["density"],
        "shadow_density": (
            args.shadow_density
            if args.shadow_density is not None
            else neutral["shadow_density"]
        ),
        "highlight_density": (
            args.highlight_density
            if args.highlight_density is not None
            else neutral["highlight_density"]
        ),
    }


def _tone_args_provided(args) -> bool:
    return (
        any(
            getattr(args, name) is not None
            for name in ("snap", "density", "shadow_density", "highlight_density")
        )
        or args.auto_density
    )


def _color_flag_updates(args) -> dict[str, float | None]:
    """Non-reset colour flag values explicitly passed on the command line."""

    updates: dict[str, float | None] = {}
    mapping = {
        "warmth": "warmth",
        "tint": "tint",
        "red_25": "curve_red_25",
        "red_50": "curve_red_50",
        "red_75": "curve_red_75",
        "green_25": "curve_green_25",
        "green_50": "curve_green_50",
        "green_75": "curve_green_75",
        "blue_25": "curve_blue_25",
        "blue_50": "curve_blue_50",
        "blue_75": "curve_blue_75",
        "cast_removal": "cast_removal",
        "cast_removal_highlights": "cast_removal_highlights",
        "dye_separation": "dye_separation",
        "separation_damping": "separation_damping",
    }
    for arg_name, key in mapping.items():
        value = getattr(args, arg_name, None)
        if value is not None:
            updates[key] = value
    return updates


def _validate_color_args(args) -> None:
    """`--auto-balance` owns warmth and tint — it is a usage error with
    `--reset` (which contradicts it) and with explicit `--warmth`/`--tint`
    (which it would overwrite)."""
    if args.auto_balance:
        if args.reset:
            raise ValueError("--auto-balance is mutually exclusive with --reset")
        if args.warmth is not None or args.tint is not None:
            raise ValueError(
                "--auto-balance is mutually exclusive with --warmth and "
                "--tint; the auto owns both"
            )


def _run_stitch_command(
    args,
    writer: EventWriter,
    jobs: int | None,
    cancel: CancellationToken | None = None,
) -> int:
    """The `stitch` subcommand: mirrors `convert`'s event and exit-status
    shape exactly, over `run_stitch` instead of `run_convert`.

    The work manifest is read before the roll lock is taken, because the
    lock resolves `--roll` to a library id: a folder that never held a
    manifest must fail `BAD_MANIFEST` before `stitch` ever looks at whether
    `--roll` itself is real."""
    from negative_space.library import repo
    from negative_space.manifest import load_manifest
    from negative_space.registration import StitchError
    from negative_space.roll_lock import (
        RollBusyError,
        exclusive_publish_lock,
        exclusive_roll_lock,
        shared_roll_lock,
    )
    from negative_space.stitch_pipeline import run_compose, run_stitch

    run_id = str(uuid.uuid4())
    writer.write(Started(command="stitch", run_id=run_id))

    try:
        load_manifest(Path(args.work))
    except BadManifestError as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1

    # `--compose-only` writes only into the work folder and reads the roll
    # as a snapshot, so it holds the roll lock shared; it still cannot
    # overlap a stitch that holds it exclusively.
    #
    # A deferred stitch of whole work folders (the capture queue's commit)
    # is a *parallel commit*: it too holds the roll lock shared for its
    # lifetime, so several of one roll's stitches can run at once while
    # every exclusive writer is still kept out, and it takes the per-roll
    # publish lock exclusively for its publish section only
    # (docs/PARALLEL_STITCH_PLAN.md §3.4). A stitch that recomputes the
    # roll-wide highlight lock (no `--defer-roll-refresh`) or re-stitches
    # named negatives keeps the exclusive roll lock and needs no publish
    # lock (`publish_lock=None`: the whole run is its publish section).
    parallel_commit = (
        args.defer_roll_refresh and not args.negatives and not args.compose_only
    )
    roll_lock = (
        shared_roll_lock
        if args.compose_only or parallel_commit
        else exclusive_roll_lock
    )
    try:
        with (
            command_cancellation(cancel) as scope,
            roll_lock(Path(args.roll)),
        ):
            if args.compose_only:
                outcome = run_compose(
                    Path(args.work),
                    Path(args.roll),
                    run_id=run_id,
                    allow_partial=args.allow_partial,
                    jobs=jobs,
                    cancel=scope,
                    emit=writer.write,
                    rig_profile_id=args.rig,
                )
            else:
                outcome = run_stitch(
                    Path(args.work),
                    Path(args.roll),
                    run_id=run_id,
                    overwrite=args.overwrite,
                    allow_partial=args.allow_partial,
                    jobs=jobs,
                    cancel=scope,
                    emit=writer.write,
                    negatives=args.negatives,
                    rig_profile_id=args.rig,
                    auto_rotate=args.auto_rotate,
                    auto_crop=args.auto_crop,
                    defer_roll_refresh=args.defer_roll_refresh,
                    replaces=args.replaces,
                    sequence_as=(Path(args.sequence_as) if args.sequence_as else None),
                    publish_lock=(
                        (lambda: exclusive_publish_lock(Path(args.roll)))
                        if parallel_commit
                        else None
                    ),
                )
    except StitchError as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1
    except RollBusyError as exc:
        # Raised before the roll is touched: the publish lock is taken ahead
        # of the run's first write, so a busy publish lock mid-run (after
        # `started` and some progress) still records nothing in the roll.
        return _fail_roll_busy(writer, exc, run_id=run_id)
    except repo.RollNotRegisteredError as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1

    if outcome.status == "cancelled":
        writer.write(
            ErrorEvent(
                run_id=run_id,
                code=Code.CANCELLED,
                message=(
                    "cancelled at the user's request; the negative in progress "
                    "was discarded"
                    if args.compose_only
                    else "cancelled at the user's request; completed negatives were "
                    "kept and the negative in progress was discarded"
                ),
            )
        )
        writer.write(
            Finished(
                run_id=run_id, status="cancelled", exit_status=CANCELLED_EXIT_STATUS
            )
        )
        return CANCELLED_EXIT_STATUS

    exit_status = 0 if outcome.status == "complete" else 1
    writer.write(
        Finished(
            run_id=run_id,
            status="success" if exit_status == 0 else "failed",
            exit_status=exit_status,
        )
    )
    return exit_status


def _roll_listing_entry(listing) -> RollListingEntry:
    reason = (
        RollListingReason(code=listing.reason[0], message=listing.reason[1])
        if listing.reason is not None
        else None
    )
    return RollListingEntry(
        path=str(listing.path),
        status=listing.status,
        reason=reason,
        roll_id=listing.roll_id,
        roll_name=listing.roll_name,
        negative_count=listing.negative_count,
        film=listing.film,
        format=listing.format,
    )


def _run_roll_command(args, writer: EventWriter) -> int:
    """The `roll init` / `roll list` / `roll info` / `roll rename`
    subcommands. Each mirrors
    the other commands' started/finished bracketing; none carries a
    `run_id`, since none is a pipeline run."""
    from negative_space import previews
    from negative_space.library import repo
    from negative_space.roll_folder import (
        RollFolderError,
        create_roll,
        delete_roll,
        rename_roll,
        scan_library,
    )
    from negative_space.roll_manifest import load_roll_manifest

    if args.roll_command == "init":
        writer.write(Started(command="roll init"))
        try:
            roll_dir = create_roll(
                Path(args.library), args.name, film_kind=args.film_kind
            )
        except RollFolderError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        manifest = load_roll_manifest(roll_dir)
        writer.write(
            RollCreated(
                roll_id=manifest.roll_id,
                roll_name=manifest.roll_name,
                path=str(roll_dir),
            )
        )
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.roll_command == "list":
        writer.write(Started(command="roll list"))
        listings = scan_library(Path(args.library))
        writer.write(
            RollList(rolls=[_roll_listing_entry(listing) for listing in listings])
        )
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.roll_command == "rename":
        from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

        writer.write(Started(command="roll rename"))
        roll_dir = Path(args.roll)
        if not repo.roll_registered(roll_dir):
            writer.write(
                ErrorEvent(
                    code=Code.ROLL_NOT_FOUND,
                    message=f"{roll_dir} is not a registered roll",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            with exclusive_roll_lock(roll_dir):
                new_dir = rename_roll(roll_dir, args.name)
                manifest = load_roll_manifest(new_dir)
        except RollBusyError as exc:
            return _fail_roll_busy(writer, exc)
        except RollFolderError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(
            RollRenamed(
                roll_id=manifest.roll_id,
                roll_name=manifest.roll_name,
                path=str(new_dir),
            )
        )
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.roll_command == "delete":
        from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

        writer.write(Started(command="roll delete"))
        roll_dir = Path(args.roll)
        if not repo.roll_registered(roll_dir):
            writer.write(
                ErrorEvent(
                    code=Code.ROLL_NOT_FOUND,
                    message=f"{roll_dir} is not a registered roll",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            with exclusive_roll_lock(roll_dir):
                fields = delete_roll(roll_dir, emit=writer.write)
        except RollBusyError as exc:
            return _fail_roll_busy(writer, exc)
        except RollFolderError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(RollDeleted(**fields))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.roll_command == "refresh":
        from negative_space.roll_lock import RollBusyError, exclusive_roll_lock
        from negative_space.roll_refresh import RollRefreshFailure, run_roll_refresh

        writer.write(Started(command="roll refresh"))
        roll_dir = Path(args.roll)
        if not repo.roll_registered(roll_dir):
            writer.write(
                ErrorEvent(
                    code=Code.ROLL_NOT_FOUND,
                    message=f"{roll_dir} is not a registered roll",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            with exclusive_roll_lock(roll_dir):
                outcome = run_roll_refresh(roll_dir, emit=writer.write)
        except RollBusyError as exc:
            return _fail_roll_busy(writer, exc)
        except RollRefreshFailure as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(
            RollRefreshed(
                lock_changed=outcome.lock_changed,
                previews_regenerated=outcome.previews_regenerated,
            )
        )
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.roll_command == "set-base-frame":
        return _run_roll_set_base_frame(args, writer)

    if args.roll_command == "set-flatfield-reference":
        return _run_roll_set_flatfield_reference(args, writer)

    if args.roll_command == "set-film-kind":
        return _run_roll_set_film_kind(args, writer)

    if args.roll_command == "set-setup":
        return _run_roll_set_setup(args, writer)

    # info
    writer.write(Started(command="roll info"))
    roll_dir = Path(args.roll)
    if not repo.roll_registered(roll_dir):
        writer.write(
            ErrorEvent(
                code=Code.ROLL_NOT_FOUND,
                message=f"{roll_dir} is not a registered roll",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    try:
        manifest = load_roll_manifest(roll_dir)
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    info = manifest.to_dict()
    # Net state is derived state — the ops log's replay — so it is
    # augmented here rather than stored in the negatives' own shape.
    for negative in info["negatives"]:
        state = repo.net_edit_state(roll_dir, negative["negative_id"])
        negative["rotation_quarter_turns"] = state.quarter_turns
        negative["flipped_horizontally"] = state.flipped
        negative["fine_rotation_deg"] = state.fine_angle_deg
        # The net crop, reported only when live against the published
        # TIFF's own dimensions — a re-stitch invalidates the window, and
        # the report degrades to none rather than describing pixels the
        # display no longer shows.
        # A failed negative carries `output: None` (the key is present), so
        # `.get("output", {})` would hand back None and crash the whole
        # `roll info` — hiding every other negative in the roll.
        published_output = negative.get("output") or {}
        output_width = published_output.get("width")
        output_height = published_output.get("height")
        live_crop = (
            state.crop
            if previews.crop_is_live(state.crop, (output_height, output_width))
            else None
        )
        negative["crop"] = previews.crop_report(
            live_crop,
            (output_height, output_width),
            quarter_turns=state.quarter_turns,
            flipped_horizontally=state.flipped,
            fine_angle_deg=state.fine_angle_deg,
        )
        tone_params = state.tone
        negative["tone_snap_gamma"] = (
            None if tone_params is None else tone_params["snap_gamma"]
        )
        negative["tone_density"] = (
            None if tone_params is None else tone_params["density"]
        )
        negative["tone_shadow_density"] = (
            None if tone_params is None else tone_params["shadow_density"]
        )
        negative["tone_highlight_density"] = (
            None if tone_params is None else tone_params["highlight_density"]
        )
        color_params = state.color
        from negative_space import color as color_mod

        for key in color_mod.COLOR_PARAM_KEYS:
            negative[f"color_{key}"] = (
                None if color_params is None else color_params[key]
            )
        # The spots summary, not the list: a 36-negative roll with 500
        # spots each would otherwise put megabytes of JSON through every
        # `roll info`. The full list is
        # `edit list-spots`' job.
        spots_state = state.spots
        if spots_state is None:
            negative["spots"] = None
        else:
            output = negative.get("output") or {}
            stale = tuple(spots_state.get("canvas") or (None, None)) != (
                output.get("width"),
                output.get("height"),
            )
            spot_list = spots_state.get("spots") or []
            negative["spots"] = {
                "detector_version": spots_state.get("detector_version"),
                "sensitivity": spots_state.get("sensitivity"),
                "repair": spots_state.get("repair"),
                "stale": stale,
                "count": 0 if stale else len(spot_list),
                "rejected": (
                    0 if stale else sum(1 for s in spot_list if s.get("rejected"))
                ),
            }
        # The scratches summary: enabled state and count, not the full list.
        scratches_state = state.scratches
        if scratches_state is None:
            negative["scratches"] = None
        else:
            output = negative.get("output") or {}
            stale = tuple(scratches_state.get("canvas") or (None, None)) != (
                output.get("width"),
                output.get("height"),
            )
            scratch_list = scratches_state.get("scratches") or []
            negative["scratches"] = {
                "detector_version": scratches_state.get("detector_version"),
                "enabled": scratches_state.get("enabled"),
                "stale": stale,
                "count": 0 if stale else len(scratch_list),
            }
        # The deband block: display-space region rects and the settings,
        # never the correction tables.
        negative["deband"] = (
            None
            if output_width is None or output_height is None
            else previews.deband_report(
                state.deband,
                (output_height, output_width),
                quarter_turns=state.quarter_turns,
                flipped_horizontally=state.flipped,
                fine_angle_deg=state.fine_angle_deg,
                crop_params=state.crop,
            )
        )
    if manifest.film is not None:
        info["film_kind"] = manifest.film.get("kind")
    else:
        info["film_kind"] = None
    info["refresh_pending"] = manifest.refresh_pending
    writer.write(RollInfo(manifest=info))
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _camera_model_from_source(frame: Path) -> str | None:
    """The base frame's EXIF camera model, joined the way
    `pipeline.build_curated_metadata` joins a scan's recorded
    `camera_model`. The comparison is a warning, so a
    frame whose EXIF cannot be read measures and attaches regardless."""
    from negative_space.metadata import (
        UnreadableRawError,
        UnsupportedRawError,
        read_source_settings,
    )

    try:
        settings = read_source_settings(frame)
    except (UnsupportedRawError, UnreadableRawError):
        return None
    return " ".join(part for part in (settings.make, settings.model) if part) or None


def _exposure_from_source(frame: Path) -> dict:
    """The base frame's own EXIF shutter/aperture/ISO
    (docs/ROLL_HIGHLIGHT_LOCK.md §3), `str`/`int`-encoded like
    `CuratedMetadata`. An unreadable EXIF (or file) leaves every field
    `None` — the exposure-match check then treats every scan as
    unmatched, not as a crash."""
    from negative_space.metadata import (
        UnreadableRawError,
        UnsupportedRawError,
        read_source_settings,
    )

    try:
        settings = read_source_settings(frame)
    except (UnsupportedRawError, UnreadableRawError):
        return {"exposure_time": None, "f_number": None, "iso": None}
    return {
        "exposure_time": None
        if settings.exposure_time is None
        else str(settings.exposure_time),
        "f_number": None if settings.f_number is None else str(settings.f_number),
        "iso": settings.iso,
    }


def _film_base_locked_error(film_base_block: dict):
    """The `FILM_BASE_LOCKED` refusal, for both the early check and the
    re-check inside the write transaction."""
    from negative_space import film_base

    return film_base.FilmBaseError(
        Code.FILM_BASE_LOCKED,
        "this roll's film-base reference was locked on "
        f"{str(film_base_block['locked_at'])[:10]} when its "
        "first negative was converted and cannot be changed; "
        "create a new roll to use a different base frame",
    )


def _flatfield_reference_locked_error(flat_field_block: dict):
    """The `FLATFIELD_REFERENCE_LOCKED` refusal, for both the early check
    and the re-check inside the write transaction."""
    from negative_space import flatfield

    return flatfield.FlatFieldError(
        Code.FLATFIELD_REFERENCE_LOCKED,
        "this roll's flat-field reference was locked on "
        f"{str(flat_field_block['locked_at'])[:10]} when its "
        "first negative was published and cannot be changed; "
        "create a new roll to use a different reference",
    )


def _run_roll_set_base_frame(args, writer: EventWriter) -> int:
    """The `roll set-base-frame` subcommand: decode, measure, gate, and attach (or replace)
    the roll's film-base reference. A gate failure emits the error and
    changes nothing on disk; a locked roll refuses outright. Emits one
    `base_frame_set` event on success."""
    from negative_space import film_base, flatfield
    from negative_space.hashing import sha256_file
    from negative_space.library import repo
    from negative_space.metadata import UnreadableRawError, UnsupportedRawError
    from negative_space.roll_lock import RollBusyError, exclusive_roll_lock
    from negative_space.roll_manifest import (
        ROLL_MANIFEST_FORMAT_VERSION,
        _now_iso,
        load_roll_manifest,
        mutate_roll_manifest,
    )

    writer.write(Started(command="roll set-base-frame"))
    roll_dir = Path(args.roll)
    if not repo.roll_registered(roll_dir):
        writer.write(
            ErrorEvent(
                code=Code.ROLL_NOT_FOUND,
                message=f"{roll_dir} is not a registered roll",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    try:
        manifest = load_roll_manifest(roll_dir)
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # §9: check the version once, before anything else. A roll whose
    # manifest predates film-base anchoring cannot be given one —
    # retrofitting an anchor onto a roll whose negatives were normalized
    # without one would make the roll internally inconsistent.
    if manifest.manifest_format_version < ROLL_MANIFEST_FORMAT_VERSION:
        writer.write(
            ErrorEvent(
                code=Code.ROLL_PREDATES_FILM_BASE,
                message=(
                    "this roll was stitched before film-base anchoring; "
                    "create a new roll and re-stitch its scans to add more "
                    "negatives"
                ),
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # §3.2 rule 3: the lock is the only state — `locked_at` set means the
    # reference is frozen for the life of the roll.
    if manifest.film_base is not None and manifest.film_base.get("locked_at"):
        locked = _film_base_locked_error(manifest.film_base)
        writer.write(ErrorEvent(code=locked.code, message=locked.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    frame = Path(args.frame)
    gain_map = None
    if manifest.flat_field is not None:
        try:
            gain_map = flatfield.load_gain_map_from_block(manifest.flat_field)
        except flatfield.FlatFieldError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1

    # Measure, then gate. The measurement is recorded nowhere on a gate
    # failure: §3.2 rule 1 changes nothing on disk unless the frame passed.
    try:
        measurement = film_base.load(frame, gain_map, region=args.region)
        film_base.gate(measurement)
    except film_base.FilmBaseError as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    except UnsupportedRawError:
        writer.write(
            ErrorEvent(
                code=Code.UNSUPPORTED_RAW,
                message=f"{frame.name} cannot be read by LibRaw; a base frame "
                "must be a NEF",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    except UnreadableRawError:
        writer.write(
            ErrorEvent(
                code=Code.UNREADABLE_RAW,
                message=f"{frame.name} could not be decoded",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # docs/ROLL_HIGHLIGHT_LOCK.md §3: the base frame's own EXIF exposure —
    # recorded so `run_stitch` can compare each scan's exposure against it
    # without re-reading this file.
    base_exposure = _exposure_from_source(frame)

    # §3.3: the camera comparison lives here when the roll already has a
    # `camera_color` block (a fresh roll has none until its first run seeds
    # one — `run_stitch` compares then, §3.3).
    camera_model = _camera_model_from_source(frame)
    if (
        manifest.camera_color is not None
        and manifest.camera_color.camera_model
        and camera_model
        and manifest.camera_color.camera_model != camera_model
    ):
        writer.write(
            WarningEvent(
                code=Code.FILM_BASE_CAMERA_CONFLICT,
                message=(
                    "the base frame was shot on a "
                    f"{camera_model}, but this roll's scans were made on a "
                    f"{manifest.camera_color.camera_model}; the measurement "
                    "may still be fine"
                ),
            )
        )

    new_film_base = {
        "density": list(measurement.density),
        "locked_at": None,
        "attached_at": _now_iso(),
        "source_name": frame.name,
        "source_sha256": sha256_file(frame),
        "camera_model": camera_model,
        "chosen_index": measurement.chosen_index,
        "populations": [
            dataclasses.asdict(population) for population in measurement.populations
        ],
        "clipped_fractions": list(measurement.clipped_fractions),
        "grid_cells": measurement.grid_cells,
        "measure_version": measurement.measure_version,
        # The rectangle the measurement was confined to (`--region`), in
        # fractions of the frame, or None for the whole frame.
        "region": None if args.region is None else args.region.as_list(),
        # docs/ROLL_HIGHLIGHT_LOCK.md §3: the base frame's own EXIF
        # exposure, or None per field when unreadable — compared against
        # each scan's at stitch time.
        "exposure": base_exposure,
    }

    def apply_film_base(fresh) -> None:
        # The reference may have been locked since the early check above
        # (a first publish landing during the measurement).
        if fresh.film_base is not None and fresh.film_base.get("locked_at"):
            raise _film_base_locked_error(fresh.film_base)
        fresh.film_base = new_film_base

    try:
        with exclusive_roll_lock(roll_dir):
            manifest, _ = mutate_roll_manifest(roll_dir, apply_film_base)
    except RollBusyError as exc:
        return _fail_roll_busy(writer, exc)
    except film_base.FilmBaseError as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    chosen = measurement.populations[measurement.chosen_index]
    writer.write(
        BaseFrameSet(
            roll_id=manifest.roll_id,
            source_name=frame.name,
            density=list(measurement.density),
            area_fraction=chosen.area_fraction,
            population_count=len(measurement.populations),
            locked=False,
        )
    )
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_roll_set_setup(args, writer: EventWriter) -> int:
    """The `roll set-setup` subcommand: merge-update the roll's grid,
    interval, and film format pre-fill defaults. Unlike `set-film-kind`,
    never frozen — editable for the life of the roll."""
    from negative_space.library import repo
    from negative_space.roll_folder import set_setup

    writer.write(Started(command="roll set-setup"))
    roll_dir = Path(args.roll)
    if not repo.roll_registered(roll_dir):
        writer.write(
            ErrorEvent(
                code=Code.ROLL_NOT_FOUND,
                message=f"{roll_dir} is not a registered roll",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # `args.grid` is already validated (well-formed "AxD", within
    # `MAX_PER_NEGATIVE`) by `run_argv`'s shared preprocessing, which every
    # command with a `--grid` option goes through before dispatch.
    grid: dict[str, int] | None = None
    if args.grid is not None:
        across_text, down_text = str(args.grid).lower().split("x")
        grid = {"across": int(across_text), "down": int(down_text)}

    try:
        set_setup(
            roll_dir,
            grid=grid,
            interval_seconds=args.interval_seconds,
            format=args.format,
            auto_crop=(args.auto_crop == "on" if args.auto_crop is not None else None),
        )
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_roll_set_film_kind(args, writer: EventWriter) -> int:
    """The `roll set-film-kind` subcommand: attach the roll's film kind
    before its first run. Refuses once the roll has been stitched."""
    from negative_space.library import repo
    from negative_space.roll_folder import RollFolderError, set_film_kind

    writer.write(Started(command="roll set-film-kind"))
    roll_dir = Path(args.roll)
    if not repo.roll_registered(roll_dir):
        writer.write(
            ErrorEvent(
                code=Code.ROLL_NOT_FOUND,
                message=f"{roll_dir} is not a registered roll",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    try:
        set_film_kind(roll_dir, args.film_kind)
    except RollFolderError as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_edit_command(args, writer: EventWriter) -> int:
    """The `edit rotate` / `edit flip` / `edit delete` subcommands: record
    or remove per selected negative and refresh the previews; bracket like
    every other subcommand. Each event the run produced is written before
    the `finished` line."""
    from negative_space.edits import (
        EditFailure,
        parse_region_arg,
        run_edit_color,
        run_edit_crop,
        run_edit_deband,
        run_edit_delete,
        run_edit_detect_scratches,
        run_edit_detect_spots,
        run_edit_flip,
        run_edit_list_scratches,
        run_edit_list_spots,
        run_edit_render_preview,
        run_edit_render_region,
        run_edit_rotate,
        run_edit_scratches,
        run_edit_spots,
        run_edit_suggest_crop,
        run_edit_tone,
    )

    writer.write(Started(command=f"edit {args.edit_command}"))
    confirmation: type[Event]
    try:
        if args.edit_command == "rotate":
            results = run_edit_rotate(
                Path(args.roll),
                args.negative,
                args.direction,
                emit=writer.write,
            )
            confirmation = EditRecorded
        elif args.edit_command == "flip":
            results = run_edit_flip(
                Path(args.roll),
                args.negative,
                emit=writer.write,
            )
            confirmation = EditRecorded
        elif args.edit_command == "tone":
            if not args.reset and not _tone_args_provided(args):
                writer.write(
                    ErrorEvent(
                        code=Code.INVALID_EDIT,
                        message=(
                            "edit tone needs at least one tone flag "
                            "(--snap, --density, --shadow-density, "
                            "--highlight-density, --auto-density) or --reset"
                        ),
                    )
                )
                writer.write(Finished(status="failed", exit_status=1))
                return 1
            results = run_edit_tone(
                Path(args.roll),
                args.negative,
                _tone_params_from_args(args),
                auto_density=args.auto_density,
                emit=writer.write,
            )
            confirmation = EditRecorded
        elif args.edit_command == "color":
            try:
                _validate_color_args(args)
            except ValueError as exc:
                writer.write(ErrorEvent(code=Code.INVALID_EDIT, message=str(exc)))
                writer.write(Finished(status="failed", exit_status=1))
                return 1
            results = run_edit_color(
                Path(args.roll),
                args.negative,
                _color_flag_updates(args) if not args.reset else None,
                reset=args.reset,
                auto_balance=args.auto_balance,
                emit=writer.write,
            )
            confirmation = EditRecorded
        elif args.edit_command == "crop":
            source = getattr(args, "source", None)
            if source is not None and source != "auto":
                writer.write(
                    ErrorEvent(
                        code=Code.INVALID_EDIT,
                        message=f"--source must be 'auto' or omitted, got {source!r}",
                    )
                )
                writer.write(Finished(status="failed", exit_status=1))
                return 1
            if args.reset:
                results = [
                    run_edit_crop(
                        Path(args.roll),
                        args.negative,
                        reset=True,
                        emit=writer.write,
                    )
                ]
            else:
                if (
                    args.x is None
                    or args.y is None
                    or args.width is None
                    or args.height is None
                ):
                    writer.write(
                        ErrorEvent(
                            code=Code.INVALID_EDIT,
                            message=(
                                "edit crop needs --x/--y/--width/--height "
                                "together, or --reset"
                            ),
                        )
                    )
                    writer.write(Finished(status="failed", exit_status=1))
                    return 1
                results = [
                    run_edit_crop(
                        Path(args.roll),
                        args.negative,
                        rect=(args.x, args.y, args.width, args.height),
                        tilt_deg=args.tilt,
                        preset=args.preset,
                        full_frame=args.full_frame,
                        source=source,
                        emit=writer.write,
                    )
                ]
            confirmation = EditRecorded
        elif args.edit_command == "deband":
            results = [
                run_edit_deband(
                    Path(args.roll),
                    args.negative,
                    add_region=(
                        parse_region_arg(args.add_region)
                        if args.add_region is not None
                        else None
                    ),
                    tilt_deg=args.tilt,
                    remove_region=args.remove_region,
                    axis=args.axis,
                    enabled=True if args.on else (False if args.off else None),
                    strength=args.strength,
                    clear=args.clear,
                    emit=writer.write,
                )
            ]
            confirmation = EditRecorded
        elif args.edit_command == "suggest-crop":
            try:
                results = [
                    run_edit_suggest_crop(
                        Path(args.roll),
                        args.negative,
                        preset=args.preset,
                        emit=writer.write,
                    )
                ]
            except EditFailure as exc:
                writer.write(ErrorEvent(code=exc.code, message=exc.message))
                writer.write(Finished(status="failed", exit_status=1))
                return 1
            confirmation = CropSuggested
        elif args.edit_command == "delete":
            results = run_edit_delete(
                Path(args.roll),
                args.negative,
                emit=writer.write,
            )
            confirmation = NegativeDeleted
        elif args.edit_command == "render-region":
            results = [
                run_edit_render_region(
                    Path(args.roll),
                    args.negative,
                    args.x,
                    args.y,
                    args.width,
                    args.height,
                    Path(args.output),
                    mode=args.mode,
                    emit=writer.write,
                )
            ]
            confirmation = RegionRendered
        elif args.edit_command == "render-preview":
            results = [
                run_edit_render_preview(
                    Path(args.roll),
                    args.negative,
                    Path(args.output),
                    mode=args.mode,
                    full_frame=args.full_frame,
                    emit=writer.write,
                )
            ]
            confirmation = PreviewRendered
        elif args.edit_command == "detect-spots":
            results = run_edit_detect_spots(
                Path(args.roll),
                args.negative,
                args.sensitivity,
                emit=writer.write,
            )
            confirmation = SpotsReported
        elif args.edit_command == "spots":
            results = [
                run_edit_spots(
                    Path(args.roll),
                    args.negative,
                    reject=args.reject,
                    accept=args.accept,
                    repair=args.repair,
                    clear=args.clear,
                    emit=writer.write,
                )
            ]
            confirmation = SpotsReported
        elif args.edit_command == "list-spots":
            results = [
                run_edit_list_spots(
                    Path(args.roll),
                    args.negative,
                    emit=writer.write,
                )
            ]
            confirmation = SpotsReported
        elif args.edit_command == "detect-scratches":
            results = run_edit_detect_scratches(
                Path(args.roll),
                args.negative,
                emit=writer.write,
            )
            confirmation = ScratchesReported
        elif args.edit_command == "scratches":
            results = run_edit_scratches(
                Path(args.roll),
                args.negative,
                enabled=True if args.on else (False if args.off else None),
                emit=writer.write,
            )
            confirmation = ScratchesReported
        elif args.edit_command == "list-scratches":
            results = [
                run_edit_list_scratches(
                    Path(args.roll),
                    args.negative,
                    emit=writer.write,
                )
            ]
            confirmation = ScratchesReported
        else:
            raise AssertionError(f"unhandled edit command {args.edit_command!r}")
    except EditFailure as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    for fields in results:
        writer.write(confirmation(**fields))
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_capture_command(args, writer: EventWriter) -> int:
    from negative_space.capture_analysis import (
        CaptureAnalysisError,
        analyze_frame,
        append_log_entry,
        summarize_log,
    )
    from negative_space.capture_check import CaptureCheckFailure, run_capture_check

    if args.capture_command == "analyze":
        writer.write(Started(command="capture analyze"))
        frame = Path(args.frame)
        log_path = Path(args.log)
        baseline_ratios: list[float | None] | None = None
        if args.baseline_frames:
            baseline_entries = []
            for baseline_frame in args.baseline_frames:
                baseline_entries.append(
                    analyze_frame(Path(baseline_frame), baseline_ratios=None)
                )
            region_lists = [entry["focus_regions"] for entry in baseline_entries]
            baseline_ratios = [
                float(value)
                for regions in region_lists
                for value in regions
                if value is not None
            ] or None
        try:
            result = analyze_frame(frame, baseline_ratios=baseline_ratios)
        except CaptureAnalysisError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        append_log_entry(log_path, result)
        writer.write(FrameAnalyzed(**result))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.capture_command == "summary":
        writer.write(Started(command="capture summary"))
        summary = summarize_log(
            Path(args.log),
            base_frame=Path(args.base_frame) if args.base_frame else None,
        )
        writer.write(CaptureSummary(**summary))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    run_id = str(uuid.uuid4())
    writer.write(Started(command="capture check", run_id=run_id))
    try:
        outcome = run_capture_check(
            Path(args.work),
            rig_profile_id=args.rig,
            emit=writer.write,
            run_id=run_id,
        )
    except CaptureCheckFailure as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1
    writer.write(
        CaptureChecked(
            run_id=run_id,
            passed=outcome.passed,
            code=outcome.code,
            message=outcome.message,
            global_rms_px=outcome.global_rms_px,
            used_clahe_fallback=outcome.used_clahe_fallback,
        )
    )
    writer.write(
        Finished(
            run_id=run_id,
            status="success" if outcome.passed else "failed",
            exit_status=0 if outcome.passed else 1,
        )
    )
    return 0 if outcome.passed else 1


def _check_and_compose(
    args, writer: EventWriter, run_id: str, cancel, frames: dict
) -> int:
    """`prepare --compose-roll`'s second half, run in the prepare process
    once the single-frame negative has converted: `capture check` and then
    `stitch --compose-only`, emitting exactly the events those two commands
    do (`capture_checked`, then the compose's progress, `negative_composed`
    or its error) under the prepare's one `started`/`finished` pair.

    The intermediate was hashed as it was written, moments ago and in this
    process, so neither step re-hashes it, and the compose takes the decoded
    frame from `frames` rather than reading the TIFF back. The commit
    (`stitch`), a separate process, still verifies it. Exits 0 only when the
    check passed and the compose succeeded; a failed check exits 1 without
    composing, like `capture check`."""
    from negative_space.capture_check import CaptureCheckFailure, run_capture_check
    from negative_space.library import repo
    from negative_space.registration import StitchError
    from negative_space.roll_lock import RollBusyError, shared_roll_lock
    from negative_space.stitch_pipeline import run_compose

    work = Path(args.out)
    try:
        check = run_capture_check(
            work,
            rig_profile_id=args.rig,
            emit=writer.write,
            run_id=run_id,
            verify_intermediates=False,
        )
    except CaptureCheckFailure as exc:
        # Reported as the check's own failure, so the queue files it as a
        # failed check exactly as it would a separate `capture check`'s.
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(
            CaptureChecked(
                run_id=run_id,
                passed=False,
                code=exc.code.value,
                message=exc.message,
                global_rms_px=None,
                used_clahe_fallback=False,
            )
        )
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1
    writer.write(
        CaptureChecked(
            run_id=run_id,
            passed=check.passed,
            code=check.code,
            message=check.message,
            global_rms_px=check.global_rms_px,
            used_clahe_fallback=check.used_clahe_fallback,
        )
    )
    if not check.passed:
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1

    # The roll lock is taken only now, shared, as `stitch --compose-only`
    # takes it: the prepare and check never touch the roll.
    roll = Path(args.compose_roll)
    try:
        with shared_roll_lock(roll):
            outcome = run_compose(
                work,
                roll,
                run_id=run_id,
                jobs=1,
                cancel=cancel,
                emit=writer.write,
                rig_profile_id=args.rig,
                frames=frames,
                verify_intermediates=False,
            )
    except (StitchError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1
    except RollBusyError as exc:
        return _fail_roll_busy(writer, exc, run_id=run_id)
    finally:
        frames.clear()

    if outcome.status == "cancelled":
        writer.write(
            ErrorEvent(
                run_id=run_id,
                code=Code.CANCELLED,
                message=(
                    "cancelled at the user's request; the negative was prepared "
                    "and checked, and its compose was discarded"
                ),
            )
        )
        writer.write(
            Finished(
                run_id=run_id, status="cancelled", exit_status=CANCELLED_EXIT_STATUS
            )
        )
        return CANCELLED_EXIT_STATUS

    exit_status = 0 if outcome.status == "complete" else 1
    writer.write(
        Finished(
            run_id=run_id,
            status="success" if exit_status == 0 else "failed",
            exit_status=exit_status,
        )
    )
    return exit_status


def _run_roll_set_flatfield_reference(args, writer: EventWriter) -> int:
    """The `roll set-flatfield-reference` subcommand."""
    from negative_space import calibration, flatfield
    from negative_space.hashing import sha256_file
    from negative_space.library import repo
    from negative_space.metadata import UnreadableRawError, UnsupportedRawError
    from negative_space.roll_lock import RollBusyError, exclusive_roll_lock
    from negative_space.roll_manifest import (
        ROLL_MANIFEST_FORMAT_VERSION,
        _now_iso,
        load_roll_manifest,
        mutate_roll_manifest,
    )

    writer.write(Started(command="roll set-flatfield-reference"))
    roll_dir = Path(args.roll)
    if not repo.roll_registered(roll_dir):
        writer.write(
            ErrorEvent(
                code=Code.ROLL_NOT_FOUND,
                message=f"{roll_dir} is not a registered roll",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    try:
        manifest = load_roll_manifest(roll_dir)
    except (BadManifestError, repo.RollNotRegisteredError) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    if manifest.manifest_format_version < ROLL_MANIFEST_FORMAT_VERSION:
        writer.write(
            ErrorEvent(
                code=Code.ROLL_PREDATES_FILM_BASE,
                message=(
                    "this roll was stitched before film-base anchoring; "
                    "create a new roll and re-stitch its scans to add more "
                    "negatives"
                ),
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    if manifest.flat_field is not None and manifest.flat_field.get("locked_at"):
        locked = _flatfield_reference_locked_error(manifest.flat_field)
        writer.write(ErrorEvent(code=locked.code, message=locked.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    rig_profile = None
    ca_scales = None
    if args.rig is not None:
        try:
            rig_profile = repo.load_rig_profile(args.rig)
            ca_scales = calibration.chromatic_aberration_scales(rig_profile)
        except calibration.RigError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1

    frame = Path(args.frame)
    try:
        gain_map, ref_width, ref_height = flatfield.build_gain_map(
            frame, chromatic_aberration=ca_scales
        )
    except UnsupportedRawError:
        writer.write(
            ErrorEvent(
                code=Code.UNSUPPORTED_RAW,
                message=f"{frame.name} cannot be read by LibRaw; a flat-field "
                "reference must be a NEF",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    except UnreadableRawError:
        writer.write(
            ErrorEvent(
                code=Code.UNREADABLE_RAW,
                message=f"{frame.name} could not be decoded",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # A new file, never the one the current block names: that block may be
    # locked by a publish before the transaction below re-checks it.
    path, sha256 = flatfield.save_roll_gain_map(manifest.roll_id, gain_map)

    new_flat_field = {
        "gain_map_path": str(path),
        "gain_map_sha256": sha256,
        "source_name": frame.name,
        "source_sha256": sha256_file(frame),
        "reference_width": ref_width,
        "reference_height": ref_height,
        "rig_profile_id": args.rig,
        "params": flatfield.build_params(chromatic_aberration_scales=ca_scales),
        "locked_at": None,
        "attached_at": _now_iso(),
    }

    def apply_flat_field(fresh) -> str | None:
        """Returns the gain map the new block replaces, if any."""
        # Locked since the early check above (a first publish landing
        # while the reference was being built).
        if fresh.flat_field is not None and fresh.flat_field.get("locked_at"):
            raise _flatfield_reference_locked_error(fresh.flat_field)
        replaced = (
            None if fresh.flat_field is None else fresh.flat_field["gain_map_path"]
        )
        fresh.flat_field = new_flat_field
        return replaced

    try:
        with exclusive_roll_lock(roll_dir):
            manifest, replaced = mutate_roll_manifest(roll_dir, apply_flat_field)
    except RollBusyError as exc:
        path.unlink(missing_ok=True)
        return _fail_roll_busy(writer, exc)
    except (
        flatfield.FlatFieldError,
        BadManifestError,
        repo.RollNotRegisteredError,
    ) as exc:
        # Refused, or the roll is gone: nothing names the file just written.
        path.unlink(missing_ok=True)
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    # The replaced reference was unlocked (the transaction refuses a locked
    # one), so no published negative depends on its gain map.
    if replaced is not None:
        try:
            Path(replaced).unlink(missing_ok=True)
        except OSError as exc:
            writer.write(
                WarningEvent(
                    code=Code.ORPHAN_FILE_NOT_REMOVED,
                    message=f"{replaced} could not be removed: {exc}",
                )
            )

    writer.write(
        FlatFieldReferenceSet(
            roll_id=manifest.roll_id,
            source_name=frame.name,
            reference_width=ref_width,
            reference_height=ref_height,
            rig_profile_id=args.rig,
            locked=False,
        )
    )
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_rig_command(args, writer: EventWriter) -> int:
    """The `rig create` / `rig list` / `rig delete` subcommands."""
    from negative_space.calibration import RigError, create_profile, rig_profile_summary
    from negative_space.library import repo

    if args.rig_command == "create":
        writer.write(Started(command="rig create"))
        try:
            profile = create_profile(
                args.name,
                [Path(p) for p in args.calibration],
                emit=writer.write,
            )
        except RigError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(RigCreated(profile=rig_profile_summary(profile)))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.rig_command == "list":
        writer.write(Started(command="rig list"))
        profiles = repo.list_rig_profiles()
        writer.write(RigList(profiles=[rig_profile_summary(p) for p in profiles]))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    writer.write(Started(command="rig delete"))
    try:
        profile = repo.load_rig_profile(args.profile)
    except RigError as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    users = repo.rolls_using_rig_profile(args.profile)
    if users:
        writer.write(
            ErrorEvent(
                code=Code.RIG_PROFILE_IN_USE,
                message=(
                    f"profile {profile.name!r} is locked into "
                    f"{len(users)} roll(s) by their stitch invariants "
                    "and cannot be deleted"
                ),
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1

    repo.delete_rig_profile(args.profile)
    writer.write(RigDeleted(profile_id=args.profile))
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_grid_command(args, writer: EventWriter) -> int:
    """The `grid create` / `grid list` / `grid delete` subcommands."""
    from negative_space.grid_profile import (
        GridProfileError,
        grid_profile_summary,
        new_grid_profile,
    )
    from negative_space.library import repo

    if args.grid_command == "create":
        writer.write(Started(command="grid create"))
        name = args.name.strip()
        if not name:
            writer.write(
                ErrorEvent(
                    code=Code.INVALID_GRID, message="profile name must not be empty"
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            repo.load_grid_profile_by_name(name)
        except GridProfileError:
            pass
        else:
            writer.write(
                ErrorEvent(
                    code=Code.GRID_PROFILE_EXISTS,
                    message=f"a grid configuration named {name!r} already exists",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            profile = new_grid_profile(name=name, across=args.across, down=args.down)
        except GridProfileError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        repo.save_grid_profile(profile)
        writer.write(GridCreated(profile=grid_profile_summary(profile)))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.grid_command == "list":
        writer.write(Started(command="grid list"))
        profiles = repo.list_grid_profiles()
        writer.write(GridList(profiles=[grid_profile_summary(p) for p in profiles]))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    writer.write(Started(command="grid delete"))
    try:
        repo.load_grid_profile(args.profile)
    except GridProfileError as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    repo.delete_grid_profile(args.profile)
    writer.write(GridDeleted(profile_id=args.profile))
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_metadata_command(args, writer: EventWriter) -> int:
    """The `metadata set` / `metadata values` subcommands: bracket like
    every other subcommand and carry no `run_id` — metadata edits are
    database writes, not pipeline runs."""
    from negative_space.metadata_edit import (
        MetadataEditFailure,
        run_metadata_set,
        run_metadata_values,
    )

    if args.metadata_command == "set":
        writer.write(Started(command="metadata set"))
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            writer.write(
                ErrorEvent(
                    code=Code.INVALID_METADATA,
                    message=f"--payload is not valid JSON: {exc}",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            manifest = run_metadata_set(Path(args.roll), payload, emit=writer.write)
        except MetadataEditFailure as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(MetadataUpdated(manifest=manifest))
        writer.write(Finished(status="success", exit_status=0))
        return 0

    # values
    writer.write(Started(command="metadata values"))
    try:
        values, film_kinds = run_metadata_values(args.field)
    except MetadataEditFailure as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    writer.write(MetadataValues(field=args.field, values=values, film_kinds=film_kinds))
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_framelog_command(args, writer: EventWriter) -> int:
    """The `framelog rolls|roll|apply` subcommands: one-shot, no `run_id`.
    The bearer token comes from the environment, never argv."""
    from negative_space.framelog_client import FrameLogError
    from negative_space.framelog_import import (
        run_framelog_apply,
        run_framelog_roll,
        run_framelog_rolls,
    )
    from negative_space.metadata_edit import MetadataEditFailure

    command = args.framelog_command
    writer.write(Started(command=f"framelog {command}"))
    try:
        if command == "rolls":
            event: Event = FramelogRolls(
                rolls=run_framelog_rolls(args.status, args.base_url)
            )
        elif command == "roll":
            event = FramelogRoll(
                **run_framelog_roll(Path(args.roll), args.ref, args.base_url)
            )
        else:
            manifest = run_framelog_apply(
                Path(args.roll),
                args.ref,
                args.assignments,
                args.base_url,
                emit=writer.write,
            )
            event = MetadataUpdated(manifest=manifest)
    except (FrameLogError, MetadataEditFailure) as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    writer.write(event)
    writer.write(Finished(status="success", exit_status=0))
    return 0


def _run_export_command(args, writer: EventWriter) -> int:
    from negative_space.exporter import ExportFailure, parse_downsample, run_export
    from negative_space.roll_lock import (
        RollBusyError,
        shared_publish_lock,
        shared_roll_lock,
    )

    writer.write(Started(command="export"))
    try:
        # The publish lock too, shared: a parallel commit's publish section
        # replaces and adopts TIFFs while it holds the roll lock only
        # shared, so the roll lock alone would not keep it off an export.
        with shared_roll_lock(Path(args.roll)), shared_publish_lock(Path(args.roll)):
            outcome = run_export(
                Path(args.roll),
                Path(args.output),
                args.negatives,
                downsample=parse_downsample(args.downsample),
                mode=args.mode,
                fmt=args.format,
                emit=writer.write,
            )
    except RollBusyError as exc:
        return _fail_roll_busy(writer, exc)
    except ExportFailure as exc:
        writer.write(ErrorEvent(code=exc.code, message=exc.message))
        writer.write(Finished(status="failed", exit_status=1))
        return 1
    exit_status = 0 if not outcome.failed else 1
    writer.write(
        Finished(
            status="success" if exit_status == 0 else "failed",
            exit_status=exit_status,
        )
    )
    return exit_status


def _run_run_command(
    args,
    writer: EventWriter,
    files: list[str] | None,
    jobs: int | None,
    spec: GridSpec | None,
    cancel: CancellationToken | None = None,
) -> int:
    """The `run` subcommand: mirrors `convert`'s and `stitch`'s event and
    exit-status shape exactly, over `run_full` instead of `run_convert` or
    `run_stitch`."""
    from negative_space.roll_lock import RollBusyError, exclusive_roll_lock
    from negative_space.run_pipeline import RunFailure, run_full

    run_id = str(uuid.uuid4())
    writer.write(Started(command="run", run_id=run_id))

    try:
        with (
            command_cancellation(cancel) as scope,
            exclusive_roll_lock(Path(args.roll)),
        ):
            outcome = run_full(
                Path(args.input),
                files,
                Path(args.roll),
                spec.count,
                run_id=run_id,
                work_dir=Path(args.work) if args.work else None,
                skip_sources=args.skip_sources,
                jobs=jobs,
                cancel=scope,
                emit=writer.write,
                rig_profile_id=args.rig,
                auto_rotate=args.auto_rotate,
                auto_crop=args.auto_crop,
                grid=spec,
                defer_roll_refresh=args.defer_roll_refresh,
            )
    except RunFailure as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1
    except RollBusyError as exc:
        return _fail_roll_busy(writer, exc, run_id=run_id)

    if outcome.status == "cancelled":
        writer.write(
            ErrorEvent(
                run_id=run_id,
                code=Code.CANCELLED,
                message=(
                    "cancelled at the user's request; completed negatives were "
                    "kept and the negative in progress was discarded"
                ),
            )
        )
        writer.write(
            Finished(
                run_id=run_id, status="cancelled", exit_status=CANCELLED_EXIT_STATUS
            )
        )
        return CANCELLED_EXIT_STATUS

    exit_status = 0 if outcome.status == "complete" else 1
    writer.write(
        Finished(
            run_id=run_id,
            status="success" if exit_status == 0 else "failed",
            exit_status=exit_status,
        )
    )
    return exit_status


def main(argv: Sequence[str] | None = None) -> int:
    """The one-shot entry point: parse and run one command line, events on
    stdout.

    `run_argv` is the body; `negative-space serve` calls it per request with a
    writer carrying the request's `request_id` and the request's own
    cancellation token, so one implementation serves both paths."""
    return run_argv(argv, EventWriter(sys.stdout))


def run_argv(
    argv: Sequence[str] | None,
    writer: EventWriter,
    cancel: CancellationToken | None = None,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return _exit_code(exc)

    files = getattr(args, "files", None)
    if files is not None and len(files) > MAX_SELECTION_FILES:
        return _usage_error(
            parser,
            f"selection of {len(files)} files exceeds the maximum of "
            f"{MAX_SELECTION_FILES}",
        )

    # `stitch` takes neither --grid nor --per-negative: it reads the
    # grouping from the work manifest, which already recorded it. `probe`
    # needs one only when it has a selection to group — a catalogue-only
    # probe has no negatives. `prepare` and `run` require exactly one of
    # the two flags.
    per_negative = getattr(args, "per_negative", None)
    grid_text = getattr(args, "grid", None)

    if grid_text is not None and per_negative is not None:
        return _usage_error(
            parser,
            "--grid and --per-negative are mutually exclusive; use one",
        )
    if args.command == "stitch" and args.compose_only and args.negatives:
        return _usage_error(
            parser,
            "--compose-only and --negatives are mutually exclusive; a compose "
            "covers every completed negative in the work folder",
        )
    if args.command == "stitch":
        rescan_flags = [
            flag
            for flag, value in (
                ("--replaces", args.replaces),
                ("--sequence-as", args.sequence_as),
                ("--negatives", args.negatives),
                ("--compose-only", args.compose_only),
            )
            if value
        ]
        if len(rescan_flags) > 1 and (args.replaces or args.sequence_as):
            return _usage_error(
                parser,
                f"{' and '.join(rescan_flags)} are mutually exclusive; a "
                "re-scan names one target",
            )
    if (
        args.command in ("prepare", "run")
        and grid_text is None
        and per_negative is None
    ):
        return _usage_error(
            parser,
            "one of the following arguments is required: --grid, --per-negative",
        )
    if (
        args.command == "probe"
        and files is not None
        and per_negative is None
        and grid_text is None
    ):
        return _usage_error(parser, "probe --files requires --per-negative or --grid")

    # `spec` is the single source of the scans-per-negative count from
    # here down: `--per-negative N` becomes `GridSpec(across=N, down=1)`,
    # so every downstream call reads `spec.count` rather than
    # `args.per_negative`, which is None whenever `--grid` was used. It
    # stays None only for a catalogue-only `probe`, which has no
    # negatives to group.
    spec: GridSpec | None = None
    if grid_text is not None:
        parts = str(grid_text).lower().split("x")
        malformed = len(parts) != 2 or not all(part.isdigit() for part in parts)
        if malformed:
            return _usage_error(
                parser, f"--grid must be of the form AxD (e.g. 3x2), got {grid_text!r}"
            )
        spec = GridSpec(across=int(parts[0]), down=int(parts[1]))
        try:
            validate_grid(spec)
        except InvalidGridError as exc:
            writer.write(ErrorEvent(code=Code.INVALID_GRID, message=str(exc)))
            writer.write(Finished(status="failed", exit_status=2))
            return 2
        per_negative = spec.count
    elif per_negative is not None:
        if not (MIN_PER_NEGATIVE <= per_negative <= MAX_PER_NEGATIVE):
            writer.write(
                ErrorEvent(
                    code=Code.INVALID_PER_NEGATIVE,
                    message=(
                        f"--per-negative must be between {MIN_PER_NEGATIVE} and "
                        f"{MAX_PER_NEGATIVE}, got {per_negative}"
                    ),
                )
            )
            return 2
        spec = GridSpec(across=per_negative, down=1)

    # `prepare --compose-roll` holds the decoded frame in memory until it is
    # composed, so it is for exactly one single-frame negative: the tether
    # queue's 1x1.
    if getattr(args, "compose_roll", None) is not None and (
        len(files or []) != 1 or spec is None or spec.count != 1
    ):
        return _usage_error(
            parser,
            "--compose-roll takes one single-frame negative: exactly one "
            "--files entry with --grid 1x1",
        )

    jobs = getattr(args, "jobs", None)
    if jobs is not None and not (MIN_JOBS <= jobs <= MAX_JOBS):
        return _usage_error(
            parser, f"--jobs must be between {MIN_JOBS} and {MAX_JOBS}, got {jobs}"
        )

    try:
        return _dispatch_command(args, writer, files, jobs, spec, cancel)
    except Exception as exc:  # noqa: BLE001 — a crash must still be legible
        # Last resort: an unexpected exception reached the top of the
        # command. Without this, stdout stops after `started` and the app
        # can only say "produced no result"; with it, the user sees the
        # exception itself and the exit is an ordinary failed one.
        #
        # `library.db` (and its SQLAlchemy leaf)
        # is not imported eagerly, so the one failure that can
        # strike every command alike is identified here, inside the
        # handler, at the moment one actually arrives.
        from negative_space.library.db import LibraryDBError

        if isinstance(exc, LibraryDBError):
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(
            ErrorEvent(
                code=Code.INTERNAL_ERROR,
                message=f"unexpected {type(exc).__name__}: {exc}",
            )
        )
        writer.write(Finished(status="failed", exit_status=1))
        return 1


def _dispatch_command(
    args,
    writer: EventWriter,
    files: list[str] | None,
    jobs: int | None,
    spec: GridSpec | None,
    cancel: CancellationToken | None = None,
) -> int:
    if args.command == "serve":
        from negative_space.serve import run_serve

        return run_serve()

    if args.command == "roll":
        return _run_roll_command(args, writer)

    if args.command == "edit":
        from negative_space.library import repo
        from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

        read_only_edits = frozenset(
            {"list-spots", "list-scratches", "render-preview", "render-region"}
        )
        if args.edit_command in read_only_edits or not repo.roll_registered(
            Path(args.roll)
        ):
            return _run_edit_command(args, writer)
        try:
            with exclusive_roll_lock(Path(args.roll)):
                return _run_edit_command(args, writer)
        except RollBusyError as exc:
            return _fail_roll_busy(writer, exc)

    if args.command == "metadata":
        if args.metadata_command == "set":
            from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

            try:
                with exclusive_roll_lock(Path(args.roll)):
                    return _run_metadata_command(args, writer)
            except RollBusyError as exc:
                return _fail_roll_busy(writer, exc)
        return _run_metadata_command(args, writer)

    if args.command == "framelog":
        if args.framelog_command == "apply":
            from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

            try:
                with exclusive_roll_lock(Path(args.roll)):
                    return _run_framelog_command(args, writer)
            except RollBusyError as exc:
                return _fail_roll_busy(writer, exc)
        return _run_framelog_command(args, writer)

    if args.command == "rig":
        return _run_rig_command(args, writer)

    if args.command == "grid":
        return _run_grid_command(args, writer)

    if args.command == "export":
        return _run_export_command(args, writer)

    if args.command == "capture":
        return _run_capture_command(args, writer)

    if args.command == "apply-metadata":
        from negative_space.apply_metadata import (
            ApplyMetadataFailure,
            run_apply_metadata,
        )
        from negative_space.library import repo
        from negative_space.roll_lock import RollBusyError, exclusive_roll_lock

        writer.write(Started(command="apply-metadata"))
        roll_dir = Path(args.roll)
        if not repo.roll_registered(roll_dir):
            writer.write(
                ErrorEvent(
                    code=Code.ROLL_NOT_FOUND,
                    message=f"{roll_dir} is not a registered roll",
                )
            )
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        try:
            with exclusive_roll_lock(roll_dir):
                outcome = run_apply_metadata(roll_dir, emit=writer.write)
        except RollBusyError as exc:
            return _fail_roll_busy(writer, exc)
        except ApplyMetadataFailure as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        exit_status = 0 if not outcome.skipped else 1
        writer.write(
            Finished(
                status="success" if exit_status == 0 else "failed",
                exit_status=exit_status,
            )
        )
        return exit_status

    if args.command == "probe":
        from negative_space.probe import ProbeFailure, run_probe

        writer.write(Started(command="probe"))
        emitted_warnings: list[str] = []

        def on_warning(code: Code, message: str) -> None:
            writer.write(WarningEvent(code=code, message=message))
            emitted_warnings.append(code.value)

        try:
            outcome = run_probe(
                Path(args.input),
                files,
                spec.count if spec is not None else None,
                out_dir=Path(args.out) if args.out else None,
                roll_dir=Path(args.roll) if args.roll else None,
                rig_profile_id=args.rig,
                on_warning=on_warning,
                grid=spec,
            )
        except ProbeFailure as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        writer.write(
            ProbeResult(
                catalogue=outcome.catalogue,
                warnings=emitted_warnings,
                groups=outcome.groups,
                output_conflicts=outcome.output_conflicts,
                estimated_required_bytes=outcome.estimated_required_bytes,
                available_bytes=outcome.available_bytes,
                roll_overlap=outcome.roll_overlap,
                film_base=outcome.film_base,
            )
        )
        writer.write(Finished(status="success", exit_status=0))
        return 0

    if args.command == "stitch":
        return _run_stitch_command(args, writer, jobs, cancel)

    if args.command == "run":
        return _run_run_command(args, writer, files, jobs, spec, cancel)

    # prepare — stage 1 of the pipeline. "Convert" is reserved,
    # unambiguously, for the whole `run`.
    from negative_space import calibration
    from negative_space.library import repo
    from negative_space.pipeline import ConvertFailure, run_convert

    rig_profile = None
    if args.rig is not None:
        try:
            rig_profile = repo.load_rig_profile(args.rig)
        except calibration.RigError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1

    from negative_space import flatfield
    from negative_space.roll_manifest import load_roll_manifest

    # The roll's bare-light reference, exactly as `run` loads it
    # (run_pipeline.py): `commit` later checks the roll's gain-map hash, so
    # a negative prepared without it would publish uncorrected pixels
    # under a roll that claims correction.
    flat_field_block = None
    gain_map = None
    if args.roll is not None:
        try:
            flat_field_block = load_roll_manifest(Path(args.roll)).flat_field
            if flat_field_block is not None:
                gain_map = flatfield.load_gain_map_from_block(flat_field_block)
        except flatfield.FlatFieldError as exc:
            writer.write(ErrorEvent(code=exc.code, message=exc.message))
            writer.write(Finished(status="failed", exit_status=1))
            return 1
        except repo.RollNotRegisteredError:
            pass

    run_id = str(uuid.uuid4())
    writer.write(Started(command="prepare", run_id=run_id))

    # The SIGTERM handler is installed for the whole conversion and
    # removed afterwards; it only sets the token's flag, and every
    # deletion, manifest update, and final event below happens on this
    # thread through ordinary control flow.
    # `--compose-roll` keeps the decoded frame for the compose below.
    retained: dict | None = {} if args.compose_roll is not None else None
    try:
        with command_cancellation(cancel) as scope:
            outcome = run_convert(
                Path(args.input),
                files,
                Path(args.out),
                spec.count,
                run_id=run_id,
                overwrite=args.overwrite,
                jobs=jobs,
                cancel=scope,
                emit=writer.write,
                gain_map=gain_map,
                rig_profile=rig_profile,
                flat_field_block=flat_field_block,
                grid=spec,
                retain_frames=retained,
            )
            if retained is not None and outcome.status == "complete":
                return _check_and_compose(args, writer, run_id, scope, retained)
    except ConvertFailure as exc:
        writer.write(ErrorEvent(run_id=run_id, code=exc.code, message=exc.message))
        writer.write(Finished(run_id=run_id, status="failed", exit_status=1))
        return 1

    if outcome.status == "cancelled":
        writer.write(
            ErrorEvent(
                run_id=run_id,
                code=Code.CANCELLED,
                message=(
                    "cancelled at the user's request; completed negatives were "
                    "kept and the negative in progress was discarded"
                ),
            )
        )
        writer.write(
            Finished(
                run_id=run_id, status="cancelled", exit_status=CANCELLED_EXIT_STATUS
            )
        )
        return CANCELLED_EXIT_STATUS

    exit_status = 0 if outcome.status == "complete" else 1
    writer.write(
        Finished(
            run_id=run_id,
            status="success" if exit_status == 0 else "failed",
            exit_status=exit_status,
        )
    )
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
