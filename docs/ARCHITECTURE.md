# Architecture

An orientation map for someone — human or agent — who needs to work on this
code without reading all of it first.

**Status of this file.** It describes what the code *does*, verified against
the code, organised by subsystem rather than by history. For *why* a
non-obvious design choice was made, look for a comment at the constant or
function it explains — that's more reliable than a separate doc going
stale. Where this file and the code could be read to disagree, the code
wins; git log has the history of how things got this way.

---

## 1. What the program is

Turn a strip of 35mm film negatives, scanned frame-by-frame on a Nikon Z f as
overlapping RAW captures, into one stitched 16-bit RGB TIFF per negative,
collected in a durable named folder called a **roll**. Published negatives
can then be edited **non-destructively** (rotation ops recorded in a library
database; pixels transformed only at export) and exported with their edits
applied.

Three vocabulary terms carry the whole design:

| Term | Meaning |
| --- | --- |
| **frame** | One `.NEF` capture. Several frames cover one physical negative. |
| **negative** | One physical film frame = one group of N consecutive frames = one published TIFF. |
| **roll** | A named folder holding many negatives, added to across many runs over time. |

`shots_per_negative` (1–12, typically 3) is each stitch batch's own choice —
required on `prepare`/`run`, recorded in the work manifest, and never stored
on the roll, so one roll can hold negatives stitched from different scan
counts.

---

## 2. Repository shape

```
cli/src/negative_space/     Python. ALL logic lives here.
mac/NegativeSpace/          SwiftUI app. Interface only.
shared/contract/        The interface between them (CONTRACT.md + 3 JSON Schemas).
scripts/                bootstrap.sh, build-cli.sh, measure-*.py
docs/                   This file.
tests/fixtures/nef/     Real sample NEFs — gitignored, tests skip without them.
```

Tests are **co-located** with the code they test: `pipeline.py` /
`pipeline_test.py`, in `cli/src/negative_space/`. `pytest` `testpaths = ["src"]`.
Swift tests are in `mac/NegativeSpaceTests/`.

`mac/NegativeSpace.xcodeproj` is generated from `mac/project.yml` by XcodeGen and
is **never committed**. `mac/NegativeSpace/Helpers/NegativeSpaceCLI.app` is a staged
PyInstaller build product, also never committed — and `xcodegen generate`
*fails* without it, because `project.yml` names it in a copy-files phase. So
the clean-clone order is always: `scripts/bootstrap.sh` →
`scripts/build-cli.sh` → `cd mac && xcodegen generate`.

Checks (identical to CI in `.github/workflows/ci.yml`):

```bash
cd cli && uv run ruff check . && uv run pytest
```

```bash
cd mac && xcodebuild test -scheme NegativeSpace -destination 'platform=macOS'
```

---

## 3. The central architectural rule

**Python owns every decision. Swift owns no logic at all.**

Swift never sorts files, never groups negatives, never judges an output
folder, never parses a manifest, never enumerates the library, never reads
the library database. Everything it
displays comes back from a CLI call. This is not stylistic — it is the
constraint that keeps validation from drifting between two implementations,
and it is enforced by convention in review, not by a compiler. If you find
yourself about to add a `sort`, a `filter`-that-decides, or a SQLite read in
Swift, that is the wrong place.

The two legal ways Swift learns anything:

- `probe` (catalogue, selection validation, grouping, roll overlap)
- `roll list` / `roll info` (the library and one roll's manifest)

The CLI is a **subprocess** emitting one JSON object per line on stdout.
stderr is human logs and is never parsed. See
[`shared/contract/CONTRACT.md`](../shared/contract/CONTRACT.md) — it is the
source of truth for args and event shape, with
`shared/contract/schema.json` as the authoritative JSON Schema for one event
line.

`PROTOCOL_VERSION` is **32** ([`events.py`](../cli/src/negative_space/events.py)).
The recent versions, newest first: 32 adds `edit rotate --direction 180` (a half
turn, recorded as one op). No new events. 31 adds `--mode positive|negative` and
`--format jxl|tiff` to `export` (the stitched-negative export and TIFF
output; §14); 30 adds `stitch --replaces` / `--sequence-as` (an in-place
re-scan); 26–29 are listed in `CLIEvent.swift`'s version history; 25 adds user-guided development-band
removal — `edit deband`, the per-negative `deband` block in `roll info` and
`edit_recorded`, and the `DEBAND_REFIT_FAILED` warning (see
`docs/DEBAND_PLAN.md`); 24 replaces the CMY sliders and
temperature layer with balance (warmth/tint) and channel curves; 23 adds
auto-crop detection and seeding — a `crop` op seeded after rotation when
`setup.auto_crop` is enabled and a film format is set (see
`docs/AUTO_CROP_PLAN.md`); 22 splits
the scanning-rig profile from
the per-roll flat-field reference (`flatfield_*` events → `rig_*`,
`FLATFIELD_PROFILE_*` → `RIG_PROFILE_*`, new `flat_field_reference_set` and
`rolls.flat_field`; see `docs/FLATFIELD_REFERENCE.md` and
`docs/DECISIONS.md` §"Rig profile vs flat-field reference"); 21 adds the
layout solve's joint nonlinear refinement (§8 — the linear solution refined
against the `global_rms` residual itself; `stitch_params` gains
`layout_refinement` and `layout_refinement_loss`, and
`manifest_format_version` bumps 9 → 10 because every placement, and so
every output pixel, moves — rolls stitched earlier refuse new runs with
`ROLL_INVARIANT_MISMATCH`, no migration; no event shape or code changes); 20
narrows the feather to a band around
the overlap midline (the separable ramp product raised to `FEATHER_EXPONENT`
before flooring, §8); 19 adds the `crop` op (`edit crop`); 18 adds `serve`,
the resident one-process request/response mode the app's Edit tab drives,
and the film-extent pass (§7.1); 17 retires
`STITCH_GRID_ORDER_UNEXPECTED` (capture order is not checked); 16 adds named
grid presets (`grid create`/`list`/`delete`); 15 makes the film kind
explicit at `roll init`. Version 14 added cast removal's second tie and auto
solve; 13 the film-base reference (`roll set-base-frame`) and spotting; 12
the preview colour adjustment; 11 the colour-managed export, monochrome
rolls, and the extended preview tone; 10 2D grid stitching (`--grid AxD` on
`probe`/`prepare`/`run`, mutually exclusive with `--per-negative`; a strip is
the down=1 case, and `min(across, down) <= 2` because every cell must show
film rebate — the rule's home is CONTRACT.md) and the `INVALID_GRID` error
code; 9 the extended metadata editing and 1:1 region rendering; 8
normalization and the per-frame scale; 7 geometric calibration and
auto-rotation; 6 flat-field profiles (a
`flatfield` command family (`create`/`list`/`delete`), gain maps stored
beside the library database, and `--flatfield` on
`prepare`/`run`/`probe`/`stitch`, folded into `processing_params` as the
profile token); 5 the roll's durable record moving from the roll folder's
`negative-space-roll.json` into a library SQLite database, plus `edit rotate` /
`export`. The flat-field profile is not a roll invariant: a roll does not
lock to one, and different runs into the same roll may each choose a
different profile (or none). A client that only understands an earlier
version must reject the stream rather than guess.

---

## 4. The CLI's command surface

```
roll init   --library DIR --name NAME [--film-kind colour|monochrome]
roll list   --library DIR
roll info   --roll DIR
roll rename --roll DIR --name NAME
roll delete --roll DIR
roll set-base-frame --roll DIR --frame FILE [--flatfield ID]
roll set-film-kind  --roll DIR --film-kind colour|monochrome

framelog rolls [--status all|active|finished] [--base-url URL]
framelog roll  --roll DIR --ref UID|NUMBER [--base-url URL]
framelog apply --roll DIR --ref UID --assignments JSON [--base-url URL]

probe   --input DIR [--files ...] [--per-negative N | --grid AxD] [--out DIR] [--roll DIR] [--flatfield ID]
prepare --input DIR --files ... --out DIR [--per-negative N | --grid AxD] [--jobs N] [--overwrite] [--flatfield ID]
        [--compose-roll DIR]   # one 1x1 negative: + capture check + compose-only, one process
stitch  --work DIR --roll DIR [--jobs N] [--overwrite] [--allow-partial]
        [--negatives ID ... | --compose-only] [--defer-roll-refresh]
        [--flatfield ID] [--no-auto-rotate]
run     --input DIR --files ... --roll DIR [--per-negative N | --grid AxD] [--jobs N]
        [--work DIR] [--skip-sources FILE ...] [--flatfield ID] [--no-auto-rotate]
apply-metadata --roll DIR
metadata set    --roll DIR --payload JSON
metadata values --field FIELD
edit rotate --roll DIR --negative ID [...] --direction cw|ccw
edit flip   --roll DIR --negative ID [...]
edit delete --roll DIR --negative ID [...]
edit crop   --roll DIR --negative ID ([--x PX --y PX --width PX --height PX] [--tilt DEG]
            [--preset NAME] | --reset)
edit tone   --roll DIR --negative ID [...] [--grade R | --auto-grade] [--snap G]
            [--density D | --auto-density] [--shadow-density D] [--highlight-density D]
            [--toe T] [--toe-width W] [--shoulder S] [--shoulder-width W] [--reset]
edit color  --roll DIR --negative ID [...] [--warmth V] [--tint V]
            [--red-25 V] [--red-50 V] [--red-75 V]
            [--green-25 V] [--green-50 V] [--green-75 V]
            [--blue-25 V] [--blue-50 V] [--blue-75 V]
            [--cast-removal V] [--cast-removal-highlights V] [--dye-separation V]
            [--separation-damping V] [--auto-balance] [--reset]
edit detect-spots --roll DIR --negative ID [...] [--sensitivity S]
edit spots  --roll DIR --negative ID [--accept ID ...] [--reject ID ...]
            [--repair | --no-repair] [--clear]
edit list-spots --roll DIR --negative ID
edit detect-scratches --roll DIR --negative ID [...]
edit scratches --roll DIR --negative ID [...] [--on | --off]
edit list-scratches --roll DIR --negative ID
edit deband --roll DIR --negative ID (--add-region X,Y,W,H [--tilt DEG] | --remove-region ID
            | --axis vertical|horizontal | --clear) [--on | --off] [--strength S]
edit render-region  --roll DIR --negative ID --x PX --y PX --width PX --height PX
                    --output PATH [--mode positive|negative]
edit render-preview --roll DIR --negative ID --output PATH [--mode positive|negative]
export      --roll DIR --output DIR [--negatives ID ...] [--downsample none|6048|9072|12096]
            [--mode positive|negative] [--format jxl|tiff]
flatfield create --reference FILE --name NAME [--calibration FILE ...]
flatfield list
flatfield delete --profile ID
grid create --name NAME --across N --down N
grid list
grid delete --profile ID
serve
```

[`cli.py`](../cli/src/negative_space/cli.py) is pure argparse plumbing plus
event bracketing (`Started` … `Finished`). Every subcommand has the same
shape: emit `started`, call one pipeline function, translate its exception
type into an `error` event and an exit status, emit `finished`. Exit codes:
`0` success, `1` validation/partial failure, `2` usage, `143` cancellation
(128 + SIGTERM).

`run` is what the app's Run button drives: it calls `run_convert`
**in-process** and then `run_stitch`, one process, one event stream, one
cancellation. It never spawns a subprocess of itself.

`prepare` (stage 1, renamed from `convert` — "Convert" is reserved for the
whole `run`) and `stitch` remain
independently usable; `prepare` is the only command that still writes to a
plain `--out` work directory rather than a roll. `stitch --overwrite` is accepted and **deliberately ignored** — a
stitch replaces a published file only by adopting the covered negative in
place, which needs no flag
([`stitch_pipeline.py`](../cli/src/negative_space/stitch_pipeline.py),
`run_stitch` docstring).

`edit rotate` and `edit flip` append a rotation or horizontal-mirror op to
the negative's ordered ops log in the
library database and regenerate the CLI-rendered preview — they **never
touch the published TIFF**, and each accepts a selection of negatives
validated up front. A flip does not commute with rotation and the log also
carries the stitch stage's auto-seeded fine rotation, so a replay reduces to
a `repo.EditState` — `(quarter_turns, flipped, fine_angle_deg)` plus the
coalesced state ops `tone`, `color`, `spots` and `crop` — the one shape
every pixel consumer (preview regeneration, export) drives from. `edit
delete` is the one destructive edit: it
drops the negatives' records (their edits logs cascade away), unlinks their
published TIFFs and previews, and renumbers the survivors. `export` is the
moment edits become pixels: it
replays each negative's ops log over the published TIFF, renders a positive
in Adobe RGB, and writes a 16-bit lossless JPEG XL (or TIFF) with Exif/XMP
metadata into a separate output folder, never opening the roll's own files
for writing (§14). `--mode negative` writes the stitched negative instead:
the normalization undone, not inverted, only geometry and crop applied.

---

## 5. Module map (Python)

Read in this order if you are new; the dependency direction runs roughly top
to bottom.

**Foundation**
| Module | Role |
| --- | --- |
| `events.py` | The whole protocol: `EventType`, `Code`, `PipelineStep`, `Stage`, typed dataclass events, `EventWriter`. Every stable error/warning code is an enum member here. |
| `cancellation.py` | `CancellationToken` (a `threading.Event`) + the SIGTERM handler. The handler does exactly one thing: set the flag. |
| `hashing.py`, `disk_check.py`, `concurrency.py` | SHA-256 streaming; the free-space formula; worker-count and memory-budget policy. |
| `icc_profile.py` | Loads and SHA-256-verifies the bundled ICC profile before **every** use. |
| `linear.py` | The linear transfer: plain fixed-point decode/encode between uint16 codes and [0, 1]. |

**Input side**
| Module | Role |
| --- | --- |
| `catalogue.py` | Discover `.nef` (case-insensitive, no recursion), read capture timestamps, compute canonical order. |
| `selection.py` | Pure functions: order a selection, check contiguity, chunk into groups. |
| `metadata.py` | Read EXIF settings, white balance, and the "digitized" source fields from a NEF. |
| `consistency.py` | Validate that a selection shares aperture/ISO/focal length/orientation/WB/lens, and that every file carries an exposure time (values are not compared — exposure may differ across a roll). Operates on `SourceSettings`, so it is testable without real NEFs. |
| `raw_decode.py` | `RAW_PARAMS` and the rawpy calls. |

**Flat field**
| Module | Role |
| --- | --- |
| `flatfield.py` | The gain-map maths (`compute_gain`, ported from NegPy), the `.npz` store beside the library database, banded in-place application, and the profile token. Every constant of the feature is defined here and nowhere else. `create_profile` moved to `calibration.py`; this module owns only the gain map. |
| `calibration.py` | `create_profile`'s calibrated path: board-format detection, full-res and half-size per-channel detection, the fit ordering, the deterministic held-out split, the report assembly, and the `flatfield_progress` events (protocol version 7). |

**Output side**
| Module | Role |
| --- | --- |
| `tiff_writer.py` | Pass 1: base TIFF via `tifffile`. |
| `tiff_exif.py` | Pass 2: nested EXIF directory via `tifftools`, addressed by numeric tag code. |
| `stitched_tiff.py` | The stitched variant of the same two-pass write. |
| `manifest.py` | `negative-space-manifest.json` (work directory, format version 1). |
| `roll_manifest.py` | One roll's durable record (format version 9) — the dataclasses, invariants, and naming rules; persisted in the library database, not a file. |
| `roll_folder.py` | The library folder: slugging, collision suffixes, create, rename, `roll list` from the database. |
| `roll_sequence.py` | A roll's display order and rank-based applied timestamps. Pure functions. |
| `output_folder.py` | Folder validation, rerun planning, recovery cleanup — parameterised over which manifest kind it reads. |

**The library database**
| Module | Role |
| --- | --- |
| `library/db.py` | The one SQLite store (`~/Library/Application Support/NegativeSpace/library.db` for the packaged helper, `.../NegativeSpace-Dev/library.db` when run from source; `NEGATIVE_SPACE_LIBRARY_DB` relocates it): engine cache, WAL/busy-timeout PRAGMAs, Alembic migrations applied programmatically on every open. |
| `library/models.py` | The SQLAlchemy rows: roll, run, source, negative, edit. |
| `library/repo.py` | `RollManifest` dataclasses to and from rows. Writers use `mutate_roll` (one `BEGIN IMMEDIATE` transaction: reload the roll, apply the caller's change, recompute `updated_at` and `sequence`, commit) or `insert_roll` for a new roll; `load_roll` reads. `save_roll`, which upserts a whole manifest keyed by `roll_id` and diffs children by key (deleting rows the copy lacks), is the snapshot save underneath and is for test fixtures only (§9.2). |

**Editing and export**
| Module | Role |
| --- | --- |
| `edits.py` | The `edit` command family: geometric ops (`rotate`, `flip`, `crop`), the coalesced state ops (`tone`, `color`, `spots`), the destructive `delete`, and the pure-query `render-region` / `render-preview` / `list-spots`. Appends ops and regenerates the preview; never touches a surviving negative's published TIFF. |
| `metadata_edit.py` | `metadata set` / `metadata values`: the roll- and negative-level extended-metadata editing entry, and the only writer of a capture date (which re-runs `roll_sequence.apply_intended_times`). |
| `tone.py` | The preview/export paper-grade tone curve (grade, snap, density, zone density, toe/shoulder), a simplified port of NegPy's H&D curve. |
| `color.py` | The preview/export colour adjustment (balance warmth/tint, channel curves, cast removal, dye separation) and the metering the auto solves read. |
| `spots.py` | The dust/scratch spot detector and the `spots` op's mask arithmetic. |
| `scratches.py` | Film-length scratch detection, level-binned correction tables, and the `scratches` op (see [SCRATCH_REMOVAL_PLAN.md](SCRATCH_REMOVAL_PLAN.md)). |
| `deband.py` | User-guided development-band removal: per-region fit of a chroma-only per-line correction, its replay, and the `deband` op's params (see [DEBAND_PLAN.md](DEBAND_PLAN.md)). |
| `heal.py` | `HealParams`: the three heal ops (`scratches`, `deband`, `spots`) bundled as one value, their canonical replay order, and their pixel-cache key; previews and the exporter both replay through it. |
| `auto_rotate.py` | The rebate-squaring angle estimator (stitch-time seeding) and the fine-rotation warp both preview and export replay. |
| `render.py` | The shared positive render: decode normalized density, invert, tone/colour, camera-matrix + Adobe RGB encode; preview and export both drive it. Also `render_negative_export`, the stitched-negative export's un-normalize + matrix + encode (no inversion). |
| `resample.py` | The export's long-edge downscale. |
| `previews.py` | Small lossless PNG previews of published TIFFs, under Application Support beside the database; rewritten whenever an edit changes the rendering. |
| `exporter.py` | `export`: replay a negative's ops log over its published TIFF, render a positive in Adobe RGB (`render.py`) — or, in negative mode, only the geometry and crop over the un-normalized scan — and write a 16-bit lossless JPEG XL or a 16-bit Deflate TIFF with the export profile, Exif and XMP (`export_metadata.py`, `jxl_writer.py`, `tiff_writer.py`). |

**Stitching**
| Module | Role |
| --- | --- |
| `detection.py` | Build the small 8-bit greyscale detection image (downscale, percentile-normalise, optional CLAHE). |
| `charuco.py` | The ChArUco calibration board and everything corner-shaped around it: detection (with the measured `CHARUCO_PERSPECTIVE_MARGIN` ArUco detector parameter), sub-pixel refinement, the board presence check, and the id-driven collinear-set grouping. |
| `geometry_fit.py` | The staged plumb-line distortion fit, its held-out evaluation, and the acceptance/magnitude gates. |
| `ca_fit.py` | The half-size per-channel chromatic-aberration fit, the `scale`/`maps` mode decision, and its acceptance gates. |
| `registration.py` | Feature detect, match, RANSAC, the rigid fit, the per-pair gates, and the rig-tilt `Rectification` dataclass. |
| `rectification_fit.py` | The two-parameter shared rig-tilt homography fit (`scipy.optimize.least_squares`), its acceptance gates, and the per-negative `rectification` record. |
| `layout.py` | The global layout solve (in rectified coordinates: three linear least-squares stages, then the joint `scipy.optimize.least_squares` refinement with its linear fallback), connectivity check, canvas size, valid rect — and the photometric counterpart `solve_gains`. |
| `normalization.py` | The published TIFF's normalized-log-density bake: log transfer, block-median grid, rebate/dense-border/opaque-holder detectors, film-extent pass, bounds analysis, and the encode's headroom. |
| `composite.py` | Warp (undoing rectification and distortion), solve and apply per-frame photometric gains, the separable feather blend raised to `FEATHER_EXPONENT`, overlap MAD, and the fused normalization encode. `composite()` is `finish_negative(compose_negative(...))`: compose is everything before the clamp and needs no roll; finish is the clamp, normalize and encode. |

**Orchestration**
| Module | Role |
| --- | --- |
| `probe.py` | `probe`'s three levels of detail. |
| `pipeline.py` | `run_convert`: the group-by-group conversion pipeline. |
| `stitch_pipeline.py` | `run_stitch`: solve everything, then composite and publish per negative; with a publish lock it runs as a *parallel commit* (§6.1). `run_compose`: the compose-only half. |
| `compose_artifact.py` | The compose artifact in `<work>/.composed/<group_id>/`: write, fingerprint check, load, and the failure artifact. |
| `run_pipeline.py` | `run_full`: convert then stitch, with combined progress and supersession. |
| `apply_metadata.py` | `apply-metadata`: rewrite EXIF dates in published TIFFs. |
| `film_base.py` | The roll's film-base reference: its detector, gates, and the thin-end colour anchor the meters read. |
| `grid_profile.py` | Named grid-shape presets (`grid create`/`list`/`delete`). |
| `serve.py` | `serve`: the resident process answering newline-delimited requests on stdin, behind the app's Edit tab (§13). |

---

## 6. Data flow, end to end

### 6.1 `run` (the app's normal path)

```
run --input IN --files ... --roll ROLL [--flatfield ID]
  │
  ├─ run_full (run_pipeline.py)
  │    ├─ work dir = ROLL/.work/<run_id>/   (created here; ALWAYS removed at the end)
  │    ├─ files -= skip_sources             (BEFORE grouping)
  │    │
  │    ├─ run_convert (pipeline.py) ────────────────── stage "prepare"
  │    │    load profile + gain map → validate selection → consistency → hash
  │    │    sources → disk check → write `running` work manifest
  │    │    → for each group: stage every frame, then publish the group atomically
  │    │        per frame: decode → CLIP FRACTIONS → FLAT FIELD → base TIFF
  │    │                   → nested EXIF   (3 progress steps)
  │    │    → work dir now holds one intermediate TIFF per frame + manifest
  │    │
  │    ├─ run_stitch (stitch_pipeline.py) ──────────── stage "stitch"
  │    │    verify every intermediate's size + SHA-256
  │    │    → check roll invariants, append this run to the roll record
  │    │    → SOLVE every negative first (fit rig-tilt rectification, then
  │    │       layout; canvas sizes needed for disk check)
  │    │    → disk check on the roll's volume
  │    │    → for each negative: composite (warp → solve gains → blend
  │    │       → NORMALIZE: log conversion, the rebate / dense-border /
  │    │         opaque-holder / film-extent guards, bounds analysis,
  │    │         headroom encode — fused into composite()'s final encode)
  │    │       → gate on the post-gain overlap MAD → stage → publish
  │    │       (covered negatives are adopted in place or removed here —
  │    │        stitch_pipeline's replacement rule; nothing after the fact)
  │    └─ rmtree(work dir)
  │
  └─ finished
```

**Parallel stitching (the capture queue).** The queue does not run the stitch
above as one process. It runs `stitch --compose-only` (verify, solve,
`compose_negative`; writes `<work>/.composed/<group_id>/`, nothing to the roll)
for several negatives at once, then one `stitch --defer-roll-refresh` *commit*
per roll at a time, in capture order (docs/PARALLEL_STITCH_PLAN.md). A commit
uses the artifact when its fingerprint matches, composing in full otherwise,
and runs *before the publish lock* (compose anything missing), *inside it*
(load the roll fresh, plan, name, clamp against the negatives already
published, write the TIFF, record, remove the staging directory) and *after it*
(scratch detection, deband refit, edit seeds, end-of-run write, previews).
`run` and Re-stitch keep the single-process path under the exclusive roll
lock. The lock model is in §9.2.

**Why flat-field correction sits inside the convert stage, before the
stitch's gain solve:** the stitch stage's per-frame per-channel gains
(`layout.solve_gains`, §8.3) are a global scalar per frame per channel and
cannot represent a spatial gradient. Correcting vignetting before they run
means the residual they are asked to explain is real exposure mismatch, not
lens falloff — which also makes `overlap_mad` a cleaner measurement, since
overlapping regions sit at different distances from each frame's own optical
centre and disagree *spatially* before correction. The stitch stage needs no
change at all: it reads `processing_params` off the work manifest already,
and the flat-field token rides inside it.

**Why layouts are all solved before compositing:** the section-3.8 free-space
formula needs `canvas_width × canvas_height`, and a canvas does not exist
until its layout is solved. Solving is cheap and allocates nothing
canvas-sized, so the disk guard still runs before anything large happens.
This is a deliberate deviation from the plan's step ordering, documented in
`stitch_pipeline.py`'s module docstring.

### 6.2 Progress accounting

One `progress` event stream spans both stages of a `run`. Conversion counts
real steps (3 per frame). The stitch stage's own step count is **rescaled**
into a time-weighted share (`STITCH_UNITS_PER_FRAME = 2`,
`STITCH_UNITS_PER_NEGATIVE = 10` — the flat-field-era 9 plus the
normalization pass, which is a downscale plus a handful of percentile sorts
on a 1024-grid and is expected to be nearly free; re-measure, don't assert)
by `_wrap_emit_for_stitch` in `run_pipeline.py`, so `completed`
advances monotonically across one combined `total`. The UI derives progress
from `completed`/`total` **only** — never from `source_index`, which with
`--jobs > 1` names "one frame in flight", not a queue position.

---

## 7. Colour: the one thing most likely to be got wrong

RAW decode uses `rawpy` with **`gamma=(1, 1)`, `output_color=raw` and unity
white balance** (`user_wb=[1, 1, 1, 1]`): linear sensor channels straight
from the demosaic, with no colour-matrix conversion into a colourimetric
space and no per-channel white-balance gain. This matches NegPy's decode
exactly — its pipeline treats the scan as a radiometric measurement of the
sensor's own channels and handles channel balance in film terms. This
supersedes an earlier `gamma=(1.8, 16)` / ProPhoto decode, whose LibRaw
curve and colour conversion violated NegPy's assumption on three counts.

Consequences, all live in the code today:

- [`linear.py`](../cli/src/negative_space/linear.py) (formerly `romm.py`)
  holds plain fixed-point scaling: `decode_to_linear` is `code / 65535`,
  `encode_from_linear` is clip-and-round. The round trip is exact for every
  code — proved by a test, not assumed.
- The prepare stage's intermediates carry `ScannyBoy-Linear-v1.icc`:
  a **linear** TRC (parametric type 0, g = 1.0) — the truth about
  those pixels — over wide-container colorants byte-identical to the
  upstream ProPhoto-v4 source. The colorants are **not** a claim about this
  camera's primaries (`RAW_PARAMS` decodes the camera's own filter
  responses, never converted into any colorimetric space, so no primaries
  could be true of them) — ICC has no "unknown primaries" encoding and an
  untagged file reads as sRGB, a different false claim, so the profile is
  labelled a deliberately wide container instead of asserting a
  measurement. All three profiles are generated deterministically by
  `cli/tools/generate_icc_profile.py`.
- `icc_profile.py` verifies each profile's SHA-256 on every load, and
  `tiff_writer.write_base_tiff` refuses to write a TIFF with an empty
  profile. An untagged file is never produced.
- All geometric and photometric work happens in **linear light**: decode to
  linear `float32`, warp, blend — then, once, convert to normalized log
  density (§7.1).
- Flat-field correction multiplies in the same linear light:
  `flatfield.apply_in_place` does `decode_to_linear → multiply →
  encode_from_linear` per band, a lossless fixed-point round trip (proved
  by a test — a gain map of exactly 1.0 round-trips a real decoded frame
  to byte-identical pixels). Where the correction would boost an
  already-bright pixel past full scale, `encode_from_linear`'s clip at 1.0
  loses the highlight — the pipeline emits `FLATFIELD_HIGHLIGHT_CLIPPED`
  when more than 0.1% of a frame's pixels clip rather than losing them
  silently. The intermediates **are** linear.

`RAW_PARAMS` ([`raw_decode.py`](../cli/src/negative_space/raw_decode.py)) is
locked and every value was independently verified to matter — in particular
`no_auto_bright=True` and `adjust_maximum_thr=0.0`, which are what keep pixel
scaling identical across a negative's frames. Changing it invalidates every
roll's `processing_params` invariant.

### 7.1 Normalization: the published TIFF is a baked, normalized working intermediate

The stitch stage's `composite()` no longer encodes linear `uint16`. Its
final encode fuses the whole normalization pass (NegPy §2, ported in
[`normalization.py`](../cli/src/negative_space/normalization.py)) on the
float32 accumulator that already exists — blending, warping and the gain
solve stay in linear light, which is where they are physically correct:

1. `to_log_density`: `D = log10(clamp(I, 1e-6, 1))` — where a negative's
   picture information lives (a linear uint16 spends ~11.3 effective bits
   at the dense end; log-encoding is uniform 16 at the same file size).
2. `block_median_grid`: a b×b block-median prefilter with b pinned at
   `ANALYSIS_BLOCK_PX` (6) source pixels — isolated extremes vanish, and
   the statistics are shape-invariant. The cell is fixed and the grid's
   dimensions grow with the canvas, so one frame, a strip and an R×C grid
   all meter on the same piece of film. (Until protocol v4 the rule
   bounded the grid's *long side* at 1024 instead, which tied the cell to
   the canvas's aspect ratio: 6 px on one frame, 22 px on a 5×2's canvas,
   and a floor that drifted 0.049 log10 D between them on identical
   content.)
3. The **rebate detector** (`detect_rebate`) excludes film rebate / clear
   base from the analysis region; the region itself is the caller's
   `largest_valid_rect` — see §12 for why it is applied now.
4. `analyze_bounds`: the two-axis meters (luma at `BASE_LUMA_CLIP`,
   colour at `BASE_COLOR_CLIP`, recombined with a **mean** on the luma axis
   and a **median** on the colour axis; the dense end reads one shared
   chroma-gated pixel set so a saturated highlight is never mistaken for
   film cast).
5. `normalize_log_image` + `encode_normalized`: per-channel affine stretch
   into `[0, 1]` — `floor → 0.0` (scene highlight, still dark), `ceil →
   1.0` (film base / scene shadow, still light) — **unclamped**, then
   encoded to `uint16` with asymmetric headroom
   (`NORMALIZED_HEADROOM_LOW = 0.15`, `HIGH = 0.10`) so the excursion the
   block median never saw stays representable for the edit stage's tone
   curve.

Three properties to hold onto:

- **The published TIFF is a working intermediate** — the creative-edit
  stage reads it, and the export renders the positive from it. The bake is
  arithmetically reversible: the per-channel floors and
  ceils are recorded, and `10 ** (floor + val * (ceil - floor))` recovers
  the linear composite to within quantization.
- **It stays a negative in appearance.** The published file's border is now
  **white** (`NORMALIZED_FILL` = 1.0 + `NORMALIZED_HEADROOM_HIGH` = code
  65535), and the file you open in Photoshop looks like a negative while
  the preview beside it looks positive. Both are correct.
- **The meters read an analysis region, not the canvas.** Uncovered canvas
  pixels sit at `log10(1e-6) = -6.0` — a colossal outlier at exactly the
  dense end the floor percentile reads — so `largest_valid_rect`, computed
  before compositing, restricts the meters only. It never crops the output.

The published TIFF carries a **second** ICC profile,
`ScannyBoy-Density-v1.icc` (the grey companion `ScannyBoy-Density-Grey-v1.icc`
on a mono roll): parametric type 0 at g = 2.2 over the same
wide-container colorants — a *viewing convention*, explicitly not a
colorimetric claim (a correct profile would decode the file back to
un-normalized linear, undoing the one thing this stage does). Every
internal consumer —
previews and the edit stage — decodes through
`normalization.decode_normalized`, never through an ICC transform; a
grep-shaped guard test keeps the loader out of everything but the write
path. The export is the deliberate exception: its pixels *are* colour
managed, through `render.py`'s matrix conversion and the export profiles'
pinned gamma.

- **Previews are display-rendered.** The published TIFF is normalized log
  density, so `previews.py` downscales in code space (averaging density,
  not light) and runs the shared positive render
   (`render.encode_positive_uint8`): decode through `decode_normalized`,
   balance offset, `1 − val`, the Adobe RGB gamma sandwich, the roll's recorded
   camera matrix when it has one, the user's tone and colour ops, and dye
   separation — to 8-bit. A colour op alone stays on the identity ramp;
  the tone op is what turns the paper grade on. A second, un-inverted
  **negative** display mode
  serves the app's positive/negative toggle, scaling the normalized density
  with no tone or colour. Display encoding lives here and only here.
- **Metering is recorded, then read by the auto solves.** The per-channel
  shadow refs (P98), the exposure anchor (P50) and the textural range
  (P10–P90) are measured on the same prefiltered grid and stored in the roll
  record's `normalization` block; the edit stage's Auto Grade / Auto Density
  / Auto Cast buttons solve from that block. A future print stage is
  expected to read the rest.
- **`normalize` params are a roll invariant.** Every constant of the
  feature rides in `processing_params.normalize`, so a roll can
  never mix normalized and un-normalized negatives — and retuning any
  constant invalidates existing rolls. Know that before you tune.

**TIFF format**, identical for frames and stitched output: three-channel
`uint16` with an embedded profile, `Orientation` always `1` (pixels
are already upright — never copy the source value), Deflate with horizontal
prediction (compression code `32946`, not `8`), written in two passes
(`tifffile` for the base, `tifftools` for the nested EXIF, base removed only
after the final file verifies). The four non-obvious `tifffile` rules
(`metadata=None`, `description=`/`software=` as keywords, `iccprofile=` as a
keyword, the Adobe Deflate code) are each documented in place and each
matters. *Transfer by stage:* intermediates are linear (§7), published
TIFFs are normalized log density (§7.1).

---

## 8. Registration and stitching

**The model.** A negative's frames form a one-dimensional strip, but **capture
order is never assumed to be spatial order.** Every pair of a negative's
frames is matched (O(n²), trivial at n≤12), and a global layout is solved from
whichever pairs actually overlap. Neighbour-chaining and order detection are
both rejected — the global solve makes order irrelevant for free.

**The pairwise geometry is rigid: rotation + translation, scale fixed at
exactly 1.** `cv2.estimateAffinePartial2D` is used only for the RANSAC
inlier mask and to *measure* scale drift; the transform actually used
against the acceptance gates is always re-fitted with closed-form Umeyama
with scale forced to 1 (`registration.rigid_from_correspondences`). Never
an affine, never a homography. The same inliers also get a closed-form
Umeyama fit *with* scale (`registration.similarity_from_correspondences`),
which the global layout solve reads — the pairwise gates are unaffected.

**The rig-tilt rectification is a re-parameterisation, not a placement.**
Before the layout solves, each negative fits one shared homography
`W = [[1,0,0],[0,1,0],[l1,l2,1]]` (`rectification_fit.py`,
`scipy.optimize.least_squares`, two parameters) from the accepted pairs'
own inliers; if it passes its support/plausibility/improvement gates, every
pair is re-registered with `W` composed in and the layout and composite work
in `W`-rectified coordinates (`registration.Rectification`). This is the
same slot as the radial undistortion — a re-parameterisation under which the
inter-frame maps really are the similarities the layout solves — so **no
pair and no frame is ever *placed* by a homography**. It is a measured
property of the rig (film plane not fronto-parallel, measured at −0.10° to
−0.38° across a strip), and the residual a single global tilt does not
explain is recorded per negative, not corrected.

**The solve** ([`layout.py`](../cli/src/negative_space/layout.py)) is three
linear least-squares problems followed by one joint nonlinear refinement of
the same model. Frame *i* maps
`p → sᵢR(θᵢ)p + tᵢ`; a pair gives `log sᵦ - log sₐ = log σ_ab`,
`θ_b = θ_a + φ_ab`, and `t_b = t_a + sₐR(θ_a)·u_ab`. Scales solve first
(log-space, `solve_gains`'s geometric-mean-1-anchor idiom), then rotations
(linear in the scalar θs), then translations (linear once s and θ are
known). Each of those stages minimises its own relation between pairwise
similarity *summaries*, one variable at a time — none minimises the
number the gate and the manifest report, `global_rms` (canvas distance
between each inlier's two placed predictions). On a measured 4×2 grid roll
(10 negatives, pair RMS median 1.0–1.4 px) the linear solve left
`global_rms` at 2.1–4.5 px. **Stage 3** (`_refine_placements`) therefore
refines every frame's `(s, θ, t)` jointly against exactly that residual,
over every accepted pair's every inlier, with `scipy.optimize.least_squares`
(TRF, analytic sparse Jacobian — each residual touches two frames), starting
from the linear solution: on that roll `global_rms` fell to 1.3–2.1 px
(1.2–1.7× the pair median) in 11–105 ms per negative. It adds no degree of
freedom and keeps the same gauge — frame 0 pinned at θ = 0, t = 0 and its
linear scale while it runs, then one exact uniform canvas scaling restores
the scales' geometric mean of 1. The loss is plain L2, not a robust loss:
the cost is then exactly `global_rms²`, the inliers already passed RANSAC
against their own pair, and what remains between pairs is systematic model
error toward frame edges that a robust loss would down-weight exactly where
seams sit (measured: `soft_l1` finished 0.03–0.16 px worse on the reported
metric, 6–13× slower). **The linear stages are the initial guess and the
fallback, not something the refinement replaces:** unless the refined
placements strictly lower `global_rms`, the linear ones are kept
(`Layout.refinement_applied`), so the refinement can never make a layout
worse. Canvas bounds, the strip/grid geometry and cell assignment all read
the placements that were kept. The
model is a similarity — never an affine, never a homography — because film
does not sit at a constant height above the stage from frame to frame; with
scale forced to 1 that mismatch used to be absorbed into rotation and
translation instead.

**Blending** is a linear feather in linear light, ramped along the axis (or
axes) the layout's feather participates on: each frame's per-axis weight is
the distance from the nearer end of its own extent along that axis
(`layout.Layout.feather_axes()` — the strip's long axis for a strip, both
grid axes for a grid), normalised to `[0, 1]`; the per-axis ramps multiply
into one separable product, a floor is applied so a covered pixel always
contributes, and the result is raised to `FEATHER_EXPONENT` (starting value
4, bounded to `[1, 8]`) to narrow the crossfade to a band around the overlap
midline without moving the seam. An isotropic
distance transform of the eroded validity mask is kept only as the fallback
for a layout with no trustworthy axis. The isotropic version made a pixel's
crossfade identical near the
strip's long borders and down its middle, but near those borders the
nearest mask edge is the border, not the seam, so both frames' weights
collapsed toward 50/50 there and residual misregistration smeared into a
curved band that widened toward the edges. Before the blend, per-frame
per-channel **photometric gains** (§8.3) reconcile lamp drift between
frames, so the feather only ever has to tolerate misregistration. A hard
midline seam (preserves grain, shows misregistration as a line), a band
around the overlap midline, and a multi-band Laplacian blend (hides
misalignment, softens grain, much heavier) were all considered and set
aside as named, deliberately deferred next steps.

Warp details that are load-bearing: `INTER_LANCZOS4` on `float32`, clamped to
`>= 0` immediately after (measured −0.088 undershoot); each frame warps into
its **own bounding box**, not the full canvas; the mask warps
`INTER_NEAREST` and erodes by `MASK_ERODE_PX = 5` with an **elliptical**
kernel (a repeated square kernel erodes by Chebyshev distance and
under-erodes exactly the diagonal edges a rotated frame has); `cv2.erode`
uses `BORDER_CONSTANT/0` so a frame's own corners actually erode.

Uncovered pixels are filled with `NORMALIZED_FILL` (the thin rail, code
65535 — §7.1), and `FILL_COLOR` survives in the roll record as the
linear-era constant so a file is interpretable without knowing which build
wrote it.

### 8.1 Quality gates — where the numbers live

Every threshold is defined in **exactly one module** and read from nowhere
else. Production code must never re-declare one.

| Constant | Module | Value |
| --- | --- | --- |
| `DETECTION_LONG_EDGE`, `USE_CLAHE` | `detection.py` | `2000`, `False` |
| `DETECTOR`, `RATIO_TEST`, `RANSAC_REPROJ_PX` | `registration.py` | `AKAZE`, `0.75`, `3.0` |
| `MIN_PAIR_INLIERS`, `MIN_PAIR_INLIER_RATIO`, `MAX_PAIR_RMS_PX` | `registration.py` | `40`, `0.25`, `6.0` |
| `SCALE_DRIFT_WARN`, `SCALE_DRIFT_FAIL` | `registration.py` | `0.005`, `0.01` |
| `MAX_GLOBAL_RMS_PX`, `STRIP_SPREAD_RATIO` | `layout.py` | `12.0`, `0.15` |
| `MAX_OVERLAP_MAD`, `MASK_ERODE_PX`, `MEMORY_SAFETY_FACTOR` | `composite.py` | `0.20` (post-gain residual — see §8.3), `5`, `3.5` |
| `MIN_GAIN_OVERLAP_PX`, `GAIN_DRIFT_WARN` | `composite.py` | `1000`, `0.05` — **both provisional and unmeasured** (§8.3) |
| `FEATHER_EXPONENT`, `_FEATHER_FLOOR_FRACTION` | `composite.py` | `4`, `1e-3` — **provisional and unmeasured** |
| `GRID_PITCH_RATIO_MIN`, `GRID_ALIGNMENT_RATIO_MAX` | `layout.py` | `0.6`, `0.25` — **provisional and unmeasured** |
| `MAX_CANVAS_DIMENSION`, `MAX_STITCHED_BYTES` | `composite.py` | `30_000` (warn), `3.5 GiB` (fail) |

Most were measured from real scans and approved at "user gate C"; the two
gain constants, the feather constants and the grid-geometry constants are
the unmeasured exceptions (§8.3). Pixel
thresholds are **full-resolution** pixels — points are converted out of
detection space with `detection.to_full_resolution` before RANSAC.

`stitch_pipeline._stitch_params()` serialises this whole table into the roll
record, so a roll records every threshold that was in force when it was
built — and because `stitch_params` is a roll invariant, changing any
constant here will make existing rolls reject new runs with
`ROLL_INVARIANT_MISMATCH`. That is intended, but know it before you tune.

**Overlap MAD is the honest gate.** Inlier counts and reprojection residuals
measure whether the solver was pleased with itself; overlap MAD measures
whether the pixels actually line up. Since gain compensation now runs
before the measurement, the gate value is the **post-gain residual** — a
registration check, not a lamp-drift check — and it is computed *after*
compositing, in `_composite_and_publish`, so a negative can still fail
late, having done all the expensive work. The pre-gain MAD is recorded
beside it in the roll record as the diagnostic that explains why a gain
was applied.

**`rebate_deviation_px` is specified, recorded, and still always `null`.**
Chunk P2-1 found a generic straight-edge finder cannot reliably find the
same physical rebate edge across frames. Normalization's density-based
**rebate detector** (`normalization.detect_rebate`, §7.1) now finds and
excludes rebate for the meters' benefit; deriving the edge's deviation from
the solved strip axis from that mask — retiring the always-`null` field —
is not implemented.

### 8.2 The CLAHE fallback

`USE_CLAHE` is `False`, so the first registration pass runs on the plain
detection image. If that pass fails a negative with
`STITCH_UNDERCONSTRAINED` or `STITCH_RESIDUAL_TOO_HIGH`
(`_CLAHE_RETRY_CODES`), `_solve_negative` retries with
`clahe=True` (`clipLimit=2.0`, `tileGridSize=(8,8)`), emitting the warning
`STITCH_CLAHE_FALLBACK_USED`. If that retry fails the same way, it retries
**once more** with CLAHE on a **log-encoded** detection image
(`build_detection_image(..., log_encode=True)`), emitting the warning again.

Why the log pass exists: the detection image is the *uninverted* negative in
linear light. The clear rebate is far brighter than any picture content, so
the 0.5/99.5-percentile stretch pins its top to the rebate and crushes a
dense negative's picture into the bottom few percent of the 8-bit range.
AKAZE's detector threshold is absolute, so smooth, low-texture frames (long
curved edges, sky, walls) then yield almost no keypoints and drop out of the
pair graph; CLAHE on that crushed image amplifies grain as much as
structure. Stretching log2 luminance instead spreads the picture's stops
across the range (capped at `LOG_MAX_STOPS` so clipped-black pixels cannot
swamp it). It is the last pass rather than the default because it flattens
content that sits in the top stop or two, which the measured gate-C
constants were not taken against; running only after both other passes
failed, it cannot change a negative they already stitch.

Two details that matter if you touch this:

- The retry spends **no** progress budget (`progress=None` on the second
  `_attempt_solve`), so a negative needing the retry cannot overrun the run's
  declared step total.
- `STITCH_OUTPUT_TOO_LARGE` and `INSUFFICIENT_MEMORY` are deliberately **not**
  retryable: a sharper detection image does not shrink a canvas.

Recorded per negative as `used_clahe_fallback` (true for either fallback
pass); the roll-level policy is recorded as `clahe_fallback_enabled` and
`clahe_fallback_passes` (`["linear", "log"]`) in `stitch_params`. The latter
is a non-invariant key (`ROLL_PROFILE_STITCH_PARAMS_KEYS`), refreshed by
every run, so rolls stitched before the log pass existed still accept new
scans.

### 8.3 Photometric gain compensation (the newest feature)

Lamp drift between a negative's frames is reconciled by per-frame,
per-channel **gains**, solved before the blend and before the MAD gate.

**The solve** ([`layout.py`](../cli/src/negative_space/layout.py),
`solve_gains`) is the geometric twin of the layout solve: per channel, one
linear least-squares in log space — one row per usable pair
(`g_b − g_a = log(mean_a/mean_b)` over the pair's shared valid area,
weighted by `sqrt(shared_count)`, since a mean over N pixels has variance
∝ 1/N) plus one all-ones anchor row with rhs 0, so the solved gains have
**geometric mean 1**: no frame's lamp level is privileged, and the
worst-case gain excursion into the encode clamp is minimized. Names are
sorted internally, so compositing a layout forward or reversed produces
bitwise-identical gains. Rows whose channel means are degenerate are
dropped, not errored; a frame surviving in no row keeps gain 1.0. Like the
layout solve's first three stages, this is `np.linalg.lstsq` on a
deliberately linear system — and unlike the layout solve it has no
nonlinear refinement stage: its log-space system *is* the objective, so
there is no gap between what it solves and what it reports.

**The application** ([`composite.py`](../cli/src/negative_space/composite.py))
restructures compositing into two passes. Nothing is accumulated during the
warp pass: the photometric stats need any pair's two frames side by side,
so **every warped frame stays resident** (bounding-box sized, cheap next to
the two canvas-sized accumulators — `estimate_peak_bytes` takes the frame
count for exactly this reason). Then: gather pairwise per-channel means and
the pre-gain overlap MAD, solve the gains, apply them in place to the
warped **linear float32** buffers — never to encoded uint16, never to the
canvas — measure the post-gain residual, and only then accumulate and free
each frame.

Consequences to know about:

- **`MAX_OVERLAP_MAD = 0.20` now gates the post-gain residual**, but the
  value was measured against *uncorrected* overlaps, so applied to the new
  semantics it is looser than a healthy capture's residual. `MIN_GAIN_OVERLAP_PX`
  and `GAIN_DRIFT_WARN` are the only unmeasured thresholds in the pipeline;
  `MIN_GAIN_OVERLAP_PX` borrows NegPy's measured 1000 px floor, and
  `GAIN_DRIFT_WARN` was chosen as the smallest bound that never fires on
  healthy synthetic fixtures.
- A solved gain deviating more than `GAIN_DRIFT_WARN` from unity warns
  `STITCH_GAIN_DRIFT`, by the same pattern as scale drift: it means
  something is wrong with the *capture*, not the solver.
- All three values are serialised into `stitch_params` (with
  `max_overlap_mad_semantics: "post-gain-residual"` naming the change), so
  they are roll invariants — changing them makes existing rolls reject new
  runs with `ROLL_INVARIANT_MISMATCH`.

### 8.4 Geometric calibration (protocol version 7)

A flat-field profile can carry the rig's full optical description:
radial lens distortion and lateral chromatic aberration, fitted from ChArUco
board frames and applied inside the existing stitch warp.

**The modules**: `charuco.py` owns the board (transcribed from
`calibration/lens_calibration_targets.pdf`, which stays the authoritative
artefact and is drawn by `cli/tools/generate_charuco_board.py`), its
full-resolution corner detection, and the collinear-set grouping. One
ArUco detector parameter departs from cv2's defaults:
`CHARUCO_PERSPECTIVE_MARGIN` (`perspectiveRemoveIgnoredMarginPerCell`,
0.30 against cv2's 0.13), measured on real 2 mm board frames, where the
default reads a photographed print's soft cell borders as marker bits and
detects a median 36 of ~160 corners; the half-size CA seeding goes through
the same detector. The grouping is what turns
`charucoId`s into straight-line families — rows, columns, and
both diagonals, the diagonals being what constrains the principal point.
`geometry_fit.py` is the staged plumb-line fit (`scipy.optimize.least_squares`,
one of the project's three nonlinear solvers — the others are the
rig-tilt rectification and the layout solve's refinement stage, §8): `k1` alone, then `k1 k2`, then
`k1 k2 cx cy`, each stage kept only if the next does not beat it on
held-out residual. `ca_fit.py` fits each colour channel's radial scale
about its own centre on half-size decodes (`RAW_PARAMS_HALF_SIZE`, where
each pixel comes from one Bayer quad with no demosaic smear), and decides
between `"scale"` mode (rawpy decode scales, when the radial terms
contribute under `CA_SCALE_ONLY_PX`) and `"maps"` mode (per-channel maps at
composite). `calibration.py` orchestrates, and owns the load-bearing
ordering: in `"scale"` mode the flat-field reference itself is decoded with
the same CA scales production will use, or the gain map and the frames
disagree about geometry.

**Where the corrections apply**:

- *Distortion* lives entirely on the stitch side. `register_pair` pushes
  matched points through `cv2.undistortPoints` before RANSAC (so every
  existing pixel threshold keeps its units and its meaning), and
  `composite._warp_bands` folds the forward model into the warp: a banded
  `cv2.remap` whose map is the *closed-form forward* distortion — undistorted
  output pixel → distorted source pixel — generated
  `GEOMETRY_BAND_ROWS` rows at a time, so no frame-sized base map ever
  exists. Exactly one interpolation pass per output pixel; the validity
  mask is remapped with the green map at `INTER_NEAREST`.
- *CA in `"scale"` mode* lives on the convert side: `decode_raw` merges the
  profile's `chromatic_aberration` scales into `RAW_PARAMS` for the call,
  and `jsonable_raw_params` reports the merged params so
  `processing_params` describes the decode that actually happened.
- *CA in `"maps"` mode* lives at composite: the red and blue channels'
  band maps add the per-channel radial scale about each channel's own
  fitted centre; green is untouched.

**The gauge convention** (`K_new = K`, output frame the same size as the
source frame) means `frame_size` never changes: `layout.solve_layout`,
`largest_valid_rect`, `estimate_peak_bytes`, `disk_check.required_free_bytes`
and `_frame_bbox` are untouched. The cost — a 1–7 px border of unsampled
pixels at the frame edge under pincushion — is inside what
`MASK_ERODE_PX` already discards.

**The invariant buckets** split along the convert/stitch boundary:
`processing_params.flat_field` (unchanged) and
`processing_params.chromatic_aberration` (the decode scales, `"scale"`
mode only) on one side; `stitch_params.geometry` (profile id, geometry
object, and the CA object in `"maps"` mode only) on the other. Both are
absent, not null, when the profile carries nothing for that bucket, so a
geometry-free profile compares equal to a pre-geometry roll. A profile
whose geometry a roll depends on is undeletable exactly like one whose
gain map it depends on (`rolls_using_profile_geometry` unions into the
delete check). A profile's geometry is valid only for the frame dimensions
it was fitted at — `flatfield.check_geometry_frame_size` fails
`GEOMETRY_FRAME_SIZE_MISMATCH` at convert, probe, and stitch before
anything is written.

A fit that fails its acceptance gates is dropped, not carried: the profile
is still created (a perfectly good flat-field profile), `geometry` stays
null, and the reason is recorded in `calibration_report` — the profile
record is the one place a human decides whether the numbers are worth
keeping.

---

## 9. The roll: durable, additive, with replacement in place

This is the design most likely to surprise you if you assume a rerun
publishes a new file alongside the old one: **each roll's durable record
lives in one SQLite library database, not in a file inside the roll
folder**, and a rerun replaces a covered negative by taking over its
identity in place, not by publishing a rival.

- One library folder (`~/Pictures/Negative Space` by default, relocatable in
  Settings) holds every roll as a **direct child**. The folder holds only
  the published TIFFs (plus `.work/` during a run); the record — roll,
  runs, sources, negatives, edits — lives in the library database at
  `~/Library/Application Support/NegativeSpace/library.db` (§5's `library/`
  package; `NEGATIVE_SPACE_LIBRARY_DB` relocates it). Debug builds and tests never
  use these locations: `AppEnvironment` gives development its own
  `NegativeSpace-Dev` support/cache folders, `Negative Space Dev` Pictures folders and
  preferences suite, and tests temp directories. A roll "exists" exactly
  when it is registered there. `roll list` reports registered rolls from
  the database, and a registered roll whose folder has vanished (unmounted
  drive, manual delete) is reported `unreadable` with `ROLL_NOT_FOUND`
  rather than silently disappearing.
- `roll_id` is a UUID and never appears in a path. `roll_name` is free text;
  the folder name is a slug of it (NFC, `[A-Za-z0-9._-]`, whitespace runs →
  single `-`, 60 chars, case-insensitive collision suffixes). Rename moves
  the folder **first**, then writes the new name and location to the
  database in one mutation — so a failed move leaves both untouched. Delete is two steps,
  in this order: the app moves the folder to the Trash with
  `NSWorkspace.recycle`, then `roll delete` removes the database
  registration (runs, sources, negatives, and edits cascade away with it)
  and unlinks the negatives' rendered previews. A crash between the steps
  leaves an orphan registration that `roll list` reports as `unreadable`,
  never a lost folder; a deleted roll disappears from the next `roll list`.
- **Roll invariants** (`RollInvariants`): `processing_params`, the
  intermediates' ICC profile hash, the **published** ICC profile hash (the
  density/grey profile, §7.1), and `stitch_params`. Everything else — input
  folder, source
  list, order, grouping, the batch's `shots_per_negative`, and the
  flat-field profile — is *expected* to differ between runs and is **never
  compared**. A roll with no runs yet is unseeded: these are
  established by the first run. `processing_params` carries the
  **flat-field profile token** under the key `flat_field` when a profile
  was given, and `stitch_params` carries its optional geometric calibration
  under `geometry`; both keys are excluded from the invariant comparison
  (`ROLL_PROFILE_PROCESSING_PARAMS_KEYS`/`ROLL_PROFILE_STITCH_PARAMS_KEYS`
  in `roll_manifest.py`), so a roll does not lock to one profile — each run
  may choose a different one, or none. The key is absent, not null, when no
  profile is given, so a no-profile run still compares equal to a
  pre-flat-field roll. `name` is deliberately not in the token: renaming a
  profile must not invalidate a roll. This needs no new comparison code —
  the token rides in `processing_params`. Existing rolls (pre-flat-field)
  have no `flat_field` key and therefore refuse profile-carrying runs; same
  breakage the gain-normalization merge (#59) caused through
  `stitch_params`, same remedy: start a new roll.
- **Replacement happens in place, at publish.** A group whose members cover
  existing negatives **adopts** one of them (deterministically: the one whose
  first member matches the group's first member, else the first) — it keeps
  its `negative_id` and output name, and this run's identity, members,
  frames, output, and status replace the record's as the group publishes.
  Any other covered negative is **removed outright** at publish: record
  first, manifest write after, TIFF unlink best-effort (a failed delete
  warns `ORPHAN_FILE_NOT_REMOVED` and never fails the run) — so a crash
  leaves an orphan file, never a dangling record. A group covering nothing
  gets a fresh id and name exactly as before.
  (`stitch_pipeline._append_this_run` + `_remove_covered_negatives`;
  `allocate_output_name`'s `adoptable` set keeps the removed names free.)
  The subset test means an exact rescan adopts its predecessor's identity
  and a merge-regrouping adopts one part and removes the rest; a *split*
  regrouping adopts nothing.
- `negative_id` is `<run.short_id>-negative-NN`, where `short_id` is the
  first 6 hex chars of the run UUID, lengthening to 8, 10, then the whole
  UUID on collision within the roll. Assigned once by `append_run` and never
  recomputed, so ids are stable for the life of the roll — which is also
  what keeps a negative's edit history attached across a re-stitch.
- Output names: the stem of the group's first member in canonical order, plus
  `.tif`, with `-2`, `-3`, … on collision across runs.
  `roll_manifest.allocate_output_name` is the **only** place a published name
  is chosen.
- `sources` are keyed by **SHA-256**, so a renamed rescan of the same bytes is
  recognised as the same source and keeps the `run_id` that first contributed
  it.

There is **no migration** from the JSON-manifest era — neither from the
Phase 2 (`manifest_format_version: 1`) file nor from any later one, because
the app never shipped. `load_roll_manifest` reads the database only; a
folder holding a `negative-space-roll.json` is not a roll unless it is
registered.

### 9.1 Sequence and metadata

- A roll's negatives are ordered by the **real capture time** of each
  negative's first member, across every run, ascending. Ties break by run
  index then first filename. Only negatives that are actually published —
  `completed` with a real capture time — can hold a position
  (`roll_sequence._sequenceable`); `pending` and `failed` negatives are
  unsequenced. Since replacement is in place (§9), a re-scan of the same
  frames keeps the position its capture time dictates.
- A **sequence anchor** (`capture_time.sequence_datetime_original`) ranks a
  negative at another time than its own first frame's — the only exception
  to capture-time order. Only a tethered re-scan sets it: `stitch --replaces
  ID` publishes a new negative (new frames, so new sources the subset test
  never matches) that takes over the old one's slot in the same publish
  transaction — the old record (and its ops log) is removed, the new TIFF is
  published under the old output name, and the old negative-level metadata,
  place, Frame log link, date override and logged time carry over; `stitch
  --sequence-as FILE` only anchors, for a target that never reached the roll.
  The re-scan stays pending under a provisional name of its own until it
  publishes, so a failed re-scan leaves the old negative untouched and never
  claims a name recovery cleanup could delete; a rolled-back publish restores
  the old TIFF from a hard link kept in the staging directory. The anchor
  survives a later re-stitch. `stitch_pipeline._carry_over_target` and the
  `takes_over_name` path of `_publish_negative` are the whole mechanism.
- `sequence` is recomputed on **every** roll write, inside the transaction,
  from the fresh roll (`roll_manifest.stamp_derived_state`, shared by
  `repo.mutate_roll` and `repo.insert_roll`); the committed manifest is the
  one to read it from. `roll_sequence.py` is the only computation of it.
- The applied timestamp is **rank-based**: `12:00:00 + (rank − 1)` seconds on
  the roll's capture date, or a negative's own date override, ranked within
  that date's negatives. A negative with a **logged time** (imported from the
  Frame log, `capture_time.logged_datetime_original`) uses that instead and
  takes no rank.
- **Intent lives in the record; the TIFF is the artefact.** A negative is
  *dirty* when `intended_datetime_original ≠ applied_datetime_original`.
  `apply-metadata` handles every dirty, completed, published negative:
  verify the published TIFF against the record's recorded size and hash
  (skip with `OUTPUT_MODIFIED_EXTERNALLY` rather than rewrite a file the roll
  no longer recognises), rewrite only the nested EXIF
  `DateTimeOriginal`/`SubSecTimeOriginal` via `tifftools` into a sibling temp
  file, verify the temp reads back correctly, rename over the original,
  re-hash, update the record. **No pixel data is ever read or written.**
- A re-stitch of a negative that already had metadata applied re-applies it
  automatically, without asking (`_maybe_reapply_metadata`), as the last step
  before the record write. A failed re-apply leaves the negative `completed`
  but dirty — recoverable with Apply — and never fails the stitch.
- **Extended metadata (live fallback).** `city`, `state`, `lens` and
  `caption` live on both the roll (the fallback) and each negative (an
  explicit override); `film`, `iso` and `camera` are roll-only — a roll is
  shot on one body on one stock, so no negative carries them (migration
  0021 dropped the per-negative camera). `roll_manifest.effective_metadata`
  resolves a negative: its own value when non-blank, else the roll's, and
  always the roll's for the roll-only fields. Nothing is copied between
  rows, and `export` reads the roll fresh from the database on every run.
- **Frame log import** (`docs/METADATA_IMPORT_PLAN.md`). The `framelog`
  commands (`framelog_client.py`, `framelog_mapping.py`, `framelog_align.py`,
  `framelog_import.py`) are the program's only network access: they read the
  external Frame log export API with a bearer token passed in the
  environment, and `framelog apply` writes the mapped frames through the
  ordinary `metadata set` path, one atomic payload. Imported values
  overwrite; absent ones leave fields alone. Negative-only fields with no
  roll fallback (`place`: GPS, location name, address; `framelog_frame_uid`)
  live outside `NegativeMetadata`. An alignment is always monotonic: the app
  shifts later rows together, and `apply` rejects anything else.

### 9.2 Writing the roll

A writer does its slow work (decode, composite, TIFF rewrite, preview
render) outside the database, then changes the roll in one short
transaction: `roll_manifest.mutate_roll_manifest(dir, apply)` runs
`BEGIN IMMEDIATE`, reloads the roll, calls `apply(fresh)`, recomputes
`updated_at` and `sequence`, and commits. `apply` sets only what that writer
owns, re-checks its preconditions (no runs yet, the film base not locked, the
negative still there) against the fresh roll, finds negatives by
`negative_id`, and does no I/O, because it holds the database-wide write
lock. So a writer holding an older copy cannot delete or revert another
writer's runs, negatives or edits. The stitch keeps a working copy of the
roll for planning and naming, and `_persist` copies only its own records,
run and roll fields into the fresh roll. A new roll is `repo.insert_roll`.

`write_roll_manifest` and `repo.save_roll` (the snapshot save: make the
database equal this copy) remain for building test fixtures;
`transactional_writes_test.py` fails if production code calls them. The
per-roll lock (`roll_lock.py`, TETHER_PLAN §4.3) stays: it also guards
staging directories, published TIFFs and the normalization clamp, none of
which a transaction covers. See `docs/TRANSACTIONAL_WRITES_PLAN.md`.

Parallel stitching narrowed it without removing it
(`docs/PARALLEL_STITCH_PLAN.md`). `compose-only` and a deferred `stitch`
without `--negatives` hold the roll lock *shared*, so several run at once while
every exclusive writer is still refused; a second lock,
`<roll_id>.publish.lock`, is held exclusively by a commit for its publish
section only and shared by `export` for its whole run. Everything
order-dependent (planning, names, the clamp's reference bounds, the TIFF write,
the record) happens inside the publish lock against a working copy loaded
there, so the copy is exact and the result equals a serial stitch's. Recovery
cleanup under the roll's rules treats any run's staging directory as stale,
which is safe only because planning runs under that lock (or the exclusive roll
lock).

---

## 10. Failure, cancellation, cleanup

The same rule at both stages: **the unit fails alone.**

- A group that fails conversion has its whole staging directory deleted; the
  next group continues; the run ends `partial`. Nothing is ever published
  half a group.
- A negative that cannot be stitched is recorded `failed` in the roll
  record, reported via `negative_failed`, and the run continues.
- A **cancelled** unit is *abandoned, not failed* — no `group_failed` /
  `negative_failed` event. A rerun will simply do it again.

Cancellation is cooperative via SIGTERM. The signal handler sets a flag and
does nothing else; every deletion, manifest update, and final event happens
later on the main thread through ordinary control flow. Workers check the flag
only at step boundaries, never mid-decode. `_stage_group`'s `finally` shuts
the pool down with `wait=True, cancel_futures=True` — queued frames dropped,
running frames allowed to finish, and only once every worker has stopped is
the staging directory deleted. ("Never delete a directory while a worker may
still write to it.") A forced kill after the grace period can leave a
`running` manifest and an orphaned staging directory; the next run detects and
cleans that up (`output_folder.plan_rerun` + `apply_recovery_cleanup`).

**Work directories.** A work directory the run created itself
(`<roll>/.work/<run_id>/`) is removed on **every** outcome — success, failure,
and cancellation — because a rerun regenerates it. A directory the caller
named with `--work` is *never* deleted by cleanup, because deleting a folder
the user pointed at is not this program's decision. A compose artifact
(`<work>/.composed/`, a dot-folder so `prepare`'s relatedness check ignores
it) is removed by the commit that publishes or records the group; a missing or
stale one only costs time.

**Errors are typed exceptions carrying a stable `Code`**, translated at the
`cli.py` boundary: `ConvertFailure` (convert), `StitchError` (stitch/
registration/layout/composite), `RunFailure` (run, unifying both),
`ProbeFailure`, `EditFailure` (edit), `ExportFailure` (export),
`MetadataEditFailure` (metadata set/values), `ApplyMetadataFailure`,
`FlatFieldError` / `GridProfileError` (profile management),
`RollFolderError`, `OutputFolderError`, `BadManifestError`,
`RollInvariantMismatchError`, `MemoryBudgetError`, `DiskCheckError`,
`IccProfileError`, `CancelledError`. A few codes are written straight to the
stream without a dedicated class — notably `ROLL_PREDATES_FILM_BASE`
(`cli.py`/`stitch_pipeline.py`) and the unused-so-far
`ROLL_MANIFEST_UNSUPPORTED`. **The `code` is the machine interface;
message text is not.** `stitch_pipeline._friendly_failure_message` deliberately
rewrites technical messages into user-facing sentences precisely because
nothing keys off them.

---

## 11. Concurrency, memory, disk

- `ThreadPoolExecutor` for RAW work — rawpy's LibRaw build releases the GIL.
  Default workers `min(len(files), os.process_cpu_count() or 1, 4)`, where
  `len(files)` is the run's total frame count, not one group's; the cap of 4
  exists because neither CPU-count API distinguishes P-cores from E-cores on
  Apple silicon. `--jobs 1` uses a fully serial path that never constructs an
  executor. (The stitch stage's detection pool applies the same policy but
  passes `work_manifest.shots_per_negative` as the first term rather than a
  flat file count — it groups by the recorded scan count — so the two call
  sites in `pipeline.py` and `stitch_pipeline.py` differ there.)
- Concurrency spans the whole run, not just one group: `pipeline.py`'s
  `run_convert` opens one pool for the entire run and submits every group's
  frames to it up front, in canonical order (`_submit_all_groups`). The
  pool's FIFO queue means `workers` frames run at a time and the run works
  through groups roughly in order, so a run of many single-shot negatives
  (`--per-negative 1`) — previously capped at one frame at a time no matter
  what `--jobs` was, because each group only ever had one frame to give a
  per-group pool — now actually uses the worker count. Publishing still
  walks one group at a time, in canonical order, on the main thread; a
  cancellation discards the group the loop is blocked on *and* any later
  group the pool had already raced ahead and finished staging in the
  background (`_discard_from`).
- **640 MiB per worker**, and the total must not exceed half of physical RAM.
  The computed default is silently *reduced* to fit; an explicit `--jobs` that
  exceeds it is *rejected* with `INSUFFICIENT_MEMORY`, because the user asked
  for a specific number. The measurement table justifying 640 MiB is in
  `concurrency.py`; re-measure with `scripts/measure-concurrency.py`.
- **Flat-field memory** stays inside that budget without re-measuring it: the
  full-resolution gain map is materialised **once per run** and shared
  read-only across workers (~294 MB for a 24.5MP frame, one allocation, not
  per worker), and the multiply is applied in horizontal bands of
  `FLATFIELD_BAND_ROWS = 512` rows — decode, multiply, re-encode each band
  back into the same `uint16` array in place — so the peak transient per
  worker is band-sized (~37 MB), not frame-sized.
- Parallelism **never spans negatives within a process** — a negative is
  published all at once or not at all. In the stitch stage `--jobs` bounds
  feature detection only; compositing is one negative at a time,
  single-threaded through the accumulator. The capture queue gets parallel
  stitching by running *several processes*: up to `parallelStitches` (the
  user's setting, 1–4, default 2) `stitch --compose-only` processes at once,
  then ordered commits (§6.1, §9.2). Each is its own process, so memory goes
  back to the OS when it exits, and each sizes its own worker budget to half of
  RAM without knowing about the others. A compose peaks near 9 GiB on a
  3-frame negative, so the setting is the user's to lower if the Mac swaps.
- **Composite peak memory** is estimated before any allocation and multiplied
  by `MEMORY_SAFETY_FACTOR = 3.5`. That factor is measured, not padding:
  NumPy does not return freed arenas to the OS, so resident memory tracks the
  *sum* of successive allocation phases rather than their peak, and real
  three-frame stitches measured 2.5–3.4× a naive estimate. The estimate
  formula itself changed with gain compensation — every warped frame now
  stays resident until the gain solve is done (§8.3), and
  `estimate_peak_bytes` takes the frame count for exactly that — so the
  factor is overdue for re-measurement with `scripts/measure-registration.py`.
- **Disk** is estimated conservatively (compression assumed to save nothing,
  20% margin) and checked per volume. For `run`, the work directory and the
  roll may be on different volumes; each is checked separately against its own
  formula, never summed.

---

## 12. Manifests

The **work manifest** (`negative-space-manifest.json`, format version 1) keeps
the original discipline: write to a temp file, `fsync`, rename into place,
then `fsync` the directory — so a reader never sees a half-written manifest
— and it validates **structurally by hand**, not against the JSON Schema
file, because *the packaged CLI must never load a file outside
`cli/src/negative_space/` at runtime.*

The **roll record** no longer exists as a file at all: it is rows in the
library database (§9), written only by this program. The hand-written
structural validator that guarded against corrupt or foreign JSON is gone
with the file; what survives on load is the output-path containment check,
which is cheap and protects the pipelines from a tampered row.

The schema files in `shared/contract/` are authoritative for the shape and
are read **only by tests** (`manifest_schema_test_support.py`,
`roll_manifest_schema_test_support.py`, `schema_test_support.py`). If you
add a field to the roll record, you must update the dataclass, `to_dict`,
`library/models.py` + `library/repo.py` (rows to dataclasses and back), and
the schema file.

| | `negative-space-manifest.json` | the library database |
| --- | --- | --- |
| Lives in | the work directory | `~/Library/Application Support/NegativeSpace/library.db` |
| Format version | 1 | 9 |
| Scope | one `prepare` run | many runs, forever |
| Records | sources + hashes, canonical order, groups, expected/completed outputs + hashes, `processing_params` | roll identity, invariants, every run, every source by hash, every negative's members / layout / per-frame gains / all quality metrics (pre- and post-gain MAD) / canvas / valid rect / fill colour / capture times / output hash, and each negative's ordered **edits ops log** |

The work manifest still carries a `film_date` field, now filled with the
calendar date of the selection's first *real* capture time. It is vestigial —
kept only because the schema has it and a rerun comparison still checks it.
`--film-date` is gone from every command.

The **valid rectangle** is computed, recorded, and — since normalization —
**applied once**: it is the analysis region the meters read (§7.1), moved
above the `composite()` call so the meters can be told where the fill is
not. It restricts the analysis only; the canvas is still the full union
bounding box and nothing captured is discarded. The rect still exists for a
future crop tool, which supersedes the rebate detector's region decision.

`output_folder.py` is parameterised over which manifest kind it reads via
`FolderRules` (`PREPARE_RULES` / `ROLL_RULES`) rather than being duplicated.
Under `ROLL_RULES` registration — a database check, not a filename check —
decides whether the folder holds a record, and a registered roll folder may
be genuinely empty, since its record lives in the database. A published
negative is neither a conflict nor a stale output; only recovery cleanup of
never-finished negatives still applies.

---

## 13. The Swift app

One window, `NavigationSplitView`:

```
RootView                    resolves the CLI helper once; shows why not if it can't
└─ ContentView              sidebar + workspace (Add Scans / Edit / Metadata / Export tabs)
   ├─ RollSidebar           every roll from one `roll list` call
   └─ workspace (per roll)
      ├─ Add Scans          input folder → contiguous selection → Run
      ├─ EditStageView      filmstrip + preview; sidebar panels Geometry (rotate/flip/crop),
      │                     Tone, Color, Heal (spotting)
      ├─ MetadataStageView  roll + negative metadata (via `metadata set`), Apply
      └─ ExportStageView    output folder, image (positive / stitched negative),
                            format (JPEG XL / TIFF), size → one `export` invocation

sheets: NewRollSheet, RestitchSheet, FlatFieldProfilesSheet, GridProfilesSheet,
        FrameLogImportSheet (File > Import from Frame log… or the Metadata stage's
        button; presented by the `FrameLogImportPresentation` modifier), SettingsView
```

One active run **app-wide** disables the sidebar, the tab picker, and every
stage's controls (`AppActivity`); the Export button additionally waits for
any in-flight export — one helper invocation at a time.

**Models** (all `@MainActor @Observable`):

| Type | Role |
| --- | --- |
| `RollLibrary` | The library. Its only direct filesystem touch is `NSWorkspace.recycle` for the delete's Trash move; create/rename/list/delete all go through the CLI. |
| `RigModel` / `RigProfile` | The scanning-rig calibration profile list. Every call is a CLI call: `rig list` to read, `rig create` / `rig delete` to change. |
| `GridModel` / `GridProfile` | The named grid-shape presets (`grid create`/`list`/`delete`) offered by the Add Scans grouping picker. |
| `ConfigurationModel` | Add Scans state. Every rule beyond UI bookkeeping is read back from `probe --roll` (film kind, base frame, flat-field reference, overlap). `perNegative`/`across`/`down` is each stitch batch's own choice, required before a run can start. A per-roll bare-light flat-field reference is required (`flatField != nil` gates `runEnabled`); an optional rig profile (`rigProfileID`) supplies geometry/CA and defaults from `UserDefaults` to whichever profile was used last. |
| `EditModel` | Edit + Metadata tab state, from `roll info`. Drives every `edit` op round trip (rotate, flip, delete, tone, color, crop, detect/accept/reject spots) and `metadata set`; derives `visibleNegatives`, `dirtyNegatives`, `applyCommand`. |
| `CropState` | The crop overlay's editing session (rect, tilt, ratio preset). |
| `ToneAdjustment`, `ColorAdjustment`, `NegativeSpots` | The Tone / Color / Heal panels' state and their op payloads. |
| `PreviewCache`, `PreviewZoomModel` | Preview file layout under Application Support, and the 1:1 region fetch through `edit render-region`. |
| `RunModel` | **One shared model** drives Run, re-stitch, *and* Apply — not three parallel mechanisms. |
| `ExportModel` | Export tab state. Drives its own CLI session rather than `RunModel`'s — `export` emits no `progress`, so the run-log machinery would be dead weight — collecting `export_done` per negative. Persists the downsample, mode and format choices. |
| `FrameLogConnectionModel` | The Settings pane's Frame log section: base URL, token (Keychain; shown by prefix only) and a test connection through `framelog rolls`. The token reaches the CLI in `NEGATIVE_SPACE_FRAMELOG_TOKEN`, never argv. |
| `FrameLogImportModel` / `FrameLogAlignment` | The import sheet's state: `framelog rolls` → `framelog roll` → editable alignment → `framelog apply`, all one-shot. `FrameLogAlignment` is the pure pairing of negatives with frame numbers (strictly increasing, within `1...lastFrame`). The `metadata_updated` manifest from apply goes to `EditModel.adoptImportedManifest`, which lands it in memory like a `metadata set` result. See `docs/METADATA_IMPORT_PLAN.md` §6. |
| `AppActivity` | The app-wide "one helper invocation at a time" busy flag every stage observes. |
| `ThumbnailLoader` | Catalogue thumbnails (QuickLook / embedded JPEG); see below. |

Flat-field profiles are managed through a menu command ("Flat-Field
Profiles…", the same notification pattern `Re-stitch…` uses) opening the
`FlatFieldProfilesSheet`: the profile list with per-row delete (through the
CLI, which refuses `FLATFIELD_PROFILE_IN_USE` when a roll's invariants name
the profile — shown as an alert), plus New Profile… — an `NSOpenPanel`
limited to NEF, a name field, and Create with a spinner, since building a
profile decodes a RAW and takes seconds. A gain map is app-private data with
a database row, not a user document, so unlike a roll's folder — which the
app itself trashes with `NSWorkspace.recycle` before `roll delete`
unregisters it — this goes through the CLI alone. Named grid presets get the
same treatment through `GridProfilesSheet` (`grid list`/`create`/`delete`).

**CLI bridge** (`CLIBridge/`): `CLILocator` finds the helper
(`Contents/Helpers/NegativeSpaceCLI.app`; a Debug build additionally honours an
**absolute** `NEGATIVE_SPACE_CLI` override; a Release build never falls back to
the repo). `CLICommand` builds argument arrays. `CLISession` is an actor
owning one invocation; `CLIDaemon` owns the long-lived `negative-space serve`
child the Edit tab's many small commands ride, avoiding a fresh process
launch per small edit. `LineAssembler` + `CLIEvent` turn bytes into typed
events.

Two hard-won details in `CLISession` worth not undoing:

- It uses `read(2)` directly rather than `FileHandle.read(upToCount:)`, which
  is not a streaming read — it blocks until it has the full count or EOF, so a
  long conversion would deliver nothing until 64 KiB piled up.
- It signals by **pid** and tracks termination itself rather than consulting
  `Process.isRunning`, which was observed reporting `false` for a child that
  was still running, silently turning cancellation into a no-op.

Cancellation: SIGTERM, then a 5-second grace period, then a forced kill. A
user-requested cancellation is treated as cancelled whether the helper exits
143 or is reported as terminated by signal 15.

`ThumbnailLoader` (an actor, app-wide singleton) renders catalogue previews:
QuickLook first (same machinery as the Finder, with a system-wide on-disk
cache), ImageIO reading the NEF's embedded JPEG preview as fallback. Neither
path demosaics, which is why a folder of 40MP negatives fills in quickly.
The Edit tab displays neither of those: with edits in the picture, "what the
negative looks like" is **derived state** and only the CLI may derive it, so
the filmstrip loads the CLI-rendered PNG named by each negative's
`preview_path` (`previews.py`), re-fetching whenever an edit changes the
rendering.

`NegativeSpaceUITests` is **excluded from the test scheme**. Under CI's XCUITest
session the window opens but the `NavigationSplitView`'s content never
populates the accessibility tree. See the long comment in `project.yml`.

---

## 14. Known gaps — read this before you "fix" something

These are all real and verified in the current code — places where the
README describes intent that is not implemented, or where a limitation is
deliberate but still worth knowing before you go looking for the code that
handles it.

1. **The overlap sheet does not exist.** `probe --roll` correctly computes and
   emits `roll_overlap`, but nothing in Swift decodes it — the only
   occurrence of the string under `mac/NegativeSpace/` is a comment in
   `CLIRunner.swift`.
   `ConfigurationModel.runCommand()` passes `skipSources: []`
   unconditionally, so **every run adopts whatever it overlaps in place**,
   with no Skip/Replace choice offered. The README describes the sheet as
   shipped; it is not. The CLI side is ready for it.

2. **`rebate_deviation_px` is always `null`.** See §8.1. The rebate
   *detector* exists (§7.1) and excludes rebate from the meters; deriving
   the deviation field from that mask is a known, not-yet-done follow-up.

3. **The app can never keep a work directory.** `CLICommand.run` accepts a
   `work:` parameter, but `ConfigurationModel.runCommand()` never supplies one,
   so `run_full` always creates and then deletes `<roll>/.work/<run_id>/`. The
   README's re-stitch instructions ("a run started with `--work`") therefore
   describe a CLI-only workflow: to re-stitch from the app you must have
   produced a work directory by invoking the CLI yourself.

4. **`stitch --overwrite` is accepted and ignored** — intentionally, but it is
   still dead surface area.

5. **`export` is a rendered positive.** It replays the ops log, renders a
   positive in Adobe RGB (the recorded camera matrix converting the colour,
   the recorded tone op baked in), and writes a 16-bit lossless JPEG XL with
   the export ICC profile embedded and Exif/XMP boxes at encode time; the
   `negativespace:provenance` XMP record makes the file interpretable without
   the database. `--format tiff` writes the same pixels and metadata as a
   16-bit Deflate TIFF. `--mode negative` is the escape hatch for
   inverting elsewhere: it undoes the published TIFF's per-channel
   normalization with the recorded bounds and writes the stitched scan
   un-inverted, orange mask intact, with only geometry and crop applied.
   Tones the publish encode's headroom clipped cannot be recovered.

---

## 15. Scope this project does not cover

No App Store, no Developer ID signing, no notarisation, no sandboxing, no
Intel build. Ad-hoc signing ("Sign to Run Locally") is enough for this local,
single-user, single-machine release (its one network use is the optional
Frame log import, §9.1). macOS 14+, Apple silicon, Xcode 16.2,
Swift 6, Python 3.13 pinned.

Deferred, none scheduled: auto-crop from the recorded `valid_rect`, white
balance / base neutralisation, a contrasting fill colour, manual negative
reordering, and the rebate-deviation detector (§14.2). The published TIFF
is still a stitched **negative** — the positive is the **export's**,
rendered at export time; a *print* stage (a print curve distinct from
grade/snap, soft-proofing, paper simulation, and printing itself) is not
built.

---

## 16. Practical notes for changing things

- **Tests are co-located** (`foo.py` / `foo_test.py`). Add tests next to the
  code.
- Tests needing real NEFs **skip loudly** when `tests/fixtures/nef/` is empty,
  printing what they did not test. The rest of the suite still proves
  something. Real scans are gitignored (hundreds of MB, public repo).
- `synthetic_scene_support.py`, `fake_nef_support.py`,
  `tiff_fingerprint_support.py`, `sample_nef_support.py`,
  `work_dir_support.py`, `packaged_app_support.py`, and the `*_schema_test_support.py`
  modules are the shared test-fixture helpers.
- After changing anything in `cli/`, re-run `scripts/build-cli.sh` before the
  Swift tests will see it — `mac/NegativeSpace/Helpers/NegativeSpaceCLI.app` is a
  staged copy, not a live reference.
- Changing a measured threshold in `detection.py` / `registration.py` /
  `layout.py` / `composite.py` changes `stitch_params`, which is a roll
  invariant — existing rolls will refuse new runs with
  `ROLL_INVARIANT_MISMATCH`. Same for `RAW_PARAMS` (`processing_params`)
  and the ICC profiles (their hashes, both intermediates and published).
- Adding an event or code means touching, together: `events.py`,
  `shared/contract/CONTRACT.md`, `shared/contract/schema.json`, and
  `mac/NegativeSpace/CLIBridge/CLIEvent.swift` (which has an exhaustive
  string↔case mapping, tested for completeness in `CLIEventTests.swift`).
- The library database migrates itself to head on every engine open
  (`library/db.py`), so schema changes are a new Alembic revision under
  `library/migrations/versions/`. Tests point `NEGATIVE_SPACE_LIBRARY_DB` at a
  per-test file.
- Work is planned chunk-by-chunk; each chunk is one branch and one PR merged
  in order, `main` is protected, and CI must pass.
