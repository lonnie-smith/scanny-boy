# Mac app <-> CLI contract

The Swift app invokes the packaged `negative-space` binary as a subprocess. This
document is the source of truth for that interface; update it whenever the
CLI's args or output shape change, and update `schema.json` alongside it.

`PROTOCOL_VERSION` (`events.py`, currently **32**) is the current
event-stream version, and
`manifest_format_version` (roll record) is currently 10. `schema.json` is the
authoritative JSON Schema for one event line; `manifest.schema.json` and
`roll-manifest.schema.json` cover the work manifest and the roll record.
There is no migration path anywhere in this format family: a client that
only understands an older protocol version must reject a newer stream
rather than guess at new fields, and a roll or manifest built by an older
version is rejected outright (`ROLL_INVARIANT_MISMATCH` / `BAD_MANIFEST` /
`ROLL_MANIFEST_UNSUPPORTED`) rather than upgraded in place — the remedy is
always a new roll. The version history (what each protocol bump added and
why) is in git log and `ARCHITECTURE.md` §3, not repeated here; what
follows is current behaviour only.

**The film-base reference**: `roll set-base-frame --roll DIR --frame FILE
[--region X0,Y0,X1,Y1]` attaches one measured per-roll film-base
reference — the per-channel median log density inside the film rebate of
one dedicated reference frame, shot once per roll showing as much clear
rebate as possible, exposed about two stops darker than the roll's scans.
The measurement is exposure-invariant (only per-channel deviations from the
median are consumed), so the base frame's exposure never has to match the
roll's; it does have to be the same film, the same light source, the same
camera body, and the same flat-field profile. The block is an optional
top-level `film_base` object on the roll manifest, reported by `roll info`
verbatim and by `probe --roll` (as `film_base` on `probe_result`) so the
app can gate Convert without starting a run:
`{density (3-array), locked_at, attached_at, source_name, source_sha256,
camera_model, chosen_index, populations (array of
{density, luma, area_fraction, cells, spread}, thinnest first),
clipped_fractions, grid_cells, measure_version, exposure, region}`.
`--region` confines the measurement to a rectangle of the frame, in
fractions of its width and height (`0 <= x0 < x1 <= 1`, likewise y; a
malformed one is a usage error) — for a frame where the clear rebate is a
strip rather than most of the picture. Every gate then applies to the
region instead of the frame (the rebate must dominate it, be flat and
unclipped, and cover at least the minimum cell count), `area_fraction` and
`grid_cells` are of the region, and `region` records it as
`[x0, y0, x1, y1]` (`null` for the whole frame; absent on a block attached
before protocol 27). A roll whose
base frame was attached before protocol 22 may also carry
`flat_field_profile_id`, which nothing writes or reads any more (the gain map
is the roll's own `flat_field` block). `density` is always a
3-array, even on a monochrome roll (the block is provenance there, not
consumed). The state machine: ABSENT (`film_base` null) → ATTACHED
(`locked_at` null) → LOCKED (`locked_at` set). `set-base-frame` attaches or
replaces freely while unlocked and emits one `base_frame_set` event
(`roll_id`, `source_name`, `density`, `area_fraction`, `population_count`,
`locked` — always false); a locked roll refuses with `FILM_BASE_LOCKED`; a
gate failure emits the error and changes nothing on disk. The first
negative published against the reference sets `locked_at` in the same
manifest write; a run that fails before publishing anything leaves it null.
`run`/`stitch` on an ABSENT colour roll fail `FILM_BASE_REQUIRED` before any
pixel work; a monochrome roll needs no base frame (nothing reads its
density), so an ABSENT one stitches and its first publish has nothing to
lock. Codes: `FILM_BASE_REQUIRED`, `FILM_BASE_LOCKED`, `FILM_BASE_NOT_FOUND`,
`FILM_BASE_TOO_SMALL`, `FILM_BASE_CLIPPED`, `FILM_BASE_TOO_DARK`,
`FILM_BASE_AMBIGUOUS`, `ROLL_PREDATES_FILM_BASE` (all errors),
`FILM_BASE_CAMERA_CONFLICT`, `FLATFIELD_REFERENCE_RIG_CONFLICT` (warnings). Each
negative's `normalization` block gains an optional `base_check` object —
`{level_offset, shape_residual}` — recorded whenever the roll has a locked
anchor and the negative's own rebate detector fired unclipped, and read by
nothing. It also carries `highlight_refs` (the dense end's same-pixel
neutral reference, or `null` when the band held no trustworthy neutrals)
and `neutral_residual` (the frame's `(R-G, B-G)` offset in normalized
units, or `null` when there was no estimate) — both recorded by the stitch
stage and read only by `--auto-balance`. Rolls stitched before this feature
stay readable, editable and exportable, but cannot take new negatives or a
base frame (`ROLL_PREDATES_FILM_BASE`).

**The spotting feature**: dust, hairs, water spots and scratches are
detected, reviewed, and repaired — the published TIFF is never touched, and
no pixel anywhere changes until an explicit repair is switched on. Three
new commands join the `edit` family: `edit detect-spots` takes a
`--negative` selection (repeatable) and an optional `--sensitivity 0..1`
(default 0.5, most-conservative 0.0), runs the detector over each
negative's published TIFF, and records one `spots` op per negative — a
state op, coalesced in place like `tone` and `color`, carrying the spots'
exact RLE masks in **published-TIFF pixels**. Re-detecting preserves
rejections made near the same coordinates and preserves an already-on
repair switch; when the detector finds more than 500 spots it keeps the
highest-scoring 500 and warns `SPOT_LIMIT_REACHED` (the remedy is a lower
`--sensitivity`). `edit spots` takes **exactly one** `--negative` and
records the review: `--reject N` / `--accept N` (repeatable, combinable, by
id — an unknown id fails `INVALID_EDIT` naming it), `--repair` /
`--no-repair` (the whole-negative switch), or `--clear` (empty set, repair
off). `edit list-spots` is a pure query: nothing recorded, no pixels
touched. All three emit `spots_reported` — and here is the rule the app
must not break: **every reported spot rect is display space, already
transformed by the net rotation/flip/fine angle; the app never converts
coordinates, rejects by `id` only, and never sees an RLE mask.** A spot set
recorded against a canvas a re-stitch has replaced is *stale*: it repairs
nothing, draws no markers, reports an empty list with a `SPOTS_STALE`
warning, and needs re-detecting. `roll info` gains a per-negative `spots`
**summary** (not the list): `{detector_version, sensitivity, repair, stale,
count, rejected}`, `null` for a negative with no spot set, counts zeroed
when stale. The export applies a live repair (before any geometry) and
records it in the XMP provenance's `rendered.spots`:
`{detector_version, sensitivity, repaired}`, `null` when none.

**The scratch-removal feature**: long, thin film-length scratches on
colour negatives are detected at stitch time (or on demand) and corrected
by replaying a stored fit table — the published TIFF is never touched.
Three commands join the `edit` family: `edit detect-scratches` takes a
`--negative` selection (repeatable), runs the detector over each negative's
published TIFF, and records one `scratches` op per negative — a state op,
coalesced in place like `tone` and `color`, carrying the scratch set's
exact parameters. The detector runs only on colour rolls; monochrome rolls
never get an op. The op carries an `enabled` flag (**on by default** when
anything is found; a re-stitch preserves the previous enabled state). The
user toggles correction with `edit scratches --on` or `edit scratches --off`
(repeatable selection). `edit list-scratches` is a pure query: nothing
recorded, no pixels touched. All three emit `scratches_reported` — and the
rule the app must not break: **every reported scratch rect is display
space, already transformed by the net rotation/flip/fine angle; the app
never converts coordinates.** A scratch set recorded against a canvas a
re-stitch has replaced is *stale*: it corrects nothing, reports zero count
with a `SCRATCHES_STALE` warning, and needs re-detecting. `roll info` gains
a per-negative `scratches` **summary**
(not the list): `{detector_version, enabled, stale, count}`, `null` for a
negative with no scratch set, counts zeroed when stale. The export applies
a live correction (before any geometry) and records it in the XMP
provenance's `rendered.scratches`:
`{detector_version, corrected}`, `null` when none. v1 has no scratch overlay.

**The development-band removal feature** (`docs/DEBAND_PLAN.md`): broad,
low-contrast colour bands running along the film's length (uneven
development) are removed from regions the *user* draws over flat banded
film; nothing is detected automatically. `edit deband --roll DIR --negative
ID` takes exactly one negative (a region's position is per frame, so there
is no selection) and records one `deband` op — a state op, coalesced in
place like `scratches` — carrying every region's fitted per-line chroma
correction. One *structural* option at a time: `--add-region X,Y,W,H
[--tilt DEG]` fits and appends a region (`X,Y,W,H` is a rect in **display
space**, the image as it renders with a live crop included; `--tilt` is its
counter-clockwise tilt as displayed, within ±45); `--remove-region ID`
removes one and refits the rest in order; `--axis vertical|horizontal` sets
the direction the bands run **as displayed** and refits every region;
`--clear` removes every region (the settings stay). `--on`/`--off` and
`--strength S` (0 to 1.5, default 1.0) ride alongside any of them and never
refit. A fresh op is enabled, strength 1.0, and runs along the TIFF's
vertical axis. Region ids are small positive ints, stable across edits (a
new region takes the largest id + 1). The CLI maps the drawn rect through
the net transform to TIFF space (`display_crop_window_to_tiff`, as `edit
crop` does) — **the app never converts coordinates.** Regions are fitted on
the published TIFF with the scratch correction already applied, the order
the replay runs them in. `edit deband` fails `INVALID_EDIT` for a
monochrome roll, a region too small (under 256 px along the bands or 512
across, measured in the TIFF), a region with too little flat background
(under 20 %; the message tells the user to pick a flatter area), an unknown
region id, a malformed or out-of-range value, and more than one structural
option; `NEGATIVE_NOT_FOUND` for an unknown or unstitched negative. It
regenerates the preview and emits `edit_recorded`; the op's ops-log entry
there omits each region's `corr` table (about 100 KB a region), which never
leaves the CLI. **The net deband state is a display-space report carried
by every `edit_recorded` (its `deband` field) and by `roll info`'s
per-negative `deband` block**: `{fit_version, enabled, strength, axis,
regions: [{id, display_rect: [x, y, w, h]}], stale}`, or `null` when the
negative has no op. `axis` is as displayed (a rotation of 90 degrees swaps
it); each `display_rect` is the bounding box of the (possibly tilted)
region on the display image, already transformed by the net
rotation/flip/fine angle/crop — a rotation or flip moves it, which is why
every edit confirmation carries the report. `stale` means the op was fitted
against a canvas a re-stitch replaced and could not be refitted; it applies
nothing until the user redraws. Replay order is `scratches` then `deband`
then `spots`, all in TIFF space ahead of any geometry; the export applies a
live op and records it in the XMP provenance's `rendered.deband`:
`{fit_version, regions}` (the region count), `null` when none or disabled.
**Re-stitch refit**: when a negative being re-stitched already has a
`deband` op (live or stale), the stitch clamps each region's window to the
new canvas, refits the regions in order on the new pixels, keeps `enabled`,
`strength`, `axis` and the ids, and records the result as the new op. If
that fails for any reason (a region now too small, no flat background left,
anything else) the stitch still publishes, records nothing (the old op
stays, now stale and inert), and emits a `DEBAND_REFIT_FAILED` warning
naming the negative and the cause.

**Monochrome film support**: `roll init` requires `--film-kind
{colour,monochrome}` — the user chooses once at roll creation. `"colour"` is
the path for colour negatives and chromogenic B&W (XP2, BW400CN, stained
pyro); `"monochrome"` is silver B&W only. `run` and `stitch` read the frozen
`film.kind` from the roll manifest; an unseeded roll with no `film` block
fails `FILM_KIND_REQUIRED`. Legacy rolls that already have runs but no
`film` block are treated as frozen colour. A monochrome roll's published
TIFFs are single-channel (`photometric=minisblack`), tagged with
`ScannyBoy-Density-Grey-v1.icc` instead of the colour density profile; every
per-channel roll-manifest field (`floors`, `ceils`, `shadow_refs`,
`observed_min`/`_max`, the headroom-clip fractions,
`unclamped_floors`/`_ceils`) carries one entry instead of three, and
`rebate.base_density` is `null`, a 1-array, or a 3-array. The per-frame
`gain` array is unaffected and stays 3-wide even on a monochrome roll's
negatives, since the photometric solve that produces it still runs in
linear light on three channels. `roll info` reports `film_kind` (the `kind`
field only).

Each negative's roll-manifest record may carry an optional `rectification`
field — the fitted rig-tilt rectification (ARCHITECTURE.md §8): `l` (two
numbers, 1/px, acting on coordinates centred at `centre`), `centre`,
`frame_size`, the fit's `rms_before_px`/`rms_after_px`/`relative_improvement`
diagnostics, and `pair_count`. It is `null` when the fit was rejected or the
negative failed before it ran. See `roll-manifest.schema.json` for the full
shape.

## Invocation

```text
negative-space roll init   --library DIR --name NAME --film-kind {colour,monochrome}
negative-space roll list   --library DIR
negative-space roll info   --roll DIR
negative-space roll rename --roll DIR --name NAME
negative-space roll delete --roll DIR
negative-space roll set-base-frame --roll DIR --frame FILE [--region X0,Y0,X1,Y1]
negative-space roll set-flatfield-reference --roll DIR --frame FILE [--rig PROFILE_ID]
negative-space roll set-setup --roll DIR [--grid AxD] [--interval SECONDS] [--format FORMAT]
                          [--auto-crop {on,off}]

negative-space probe      --input DIR [--files FILE [FILE ...]] [--per-negative N | --grid AxD] [--roll DIR]
                      [--rig ID]

negative-space prepare    --input DIR --files FILE [FILE ...] --out DIR
                      [--per-negative N | --grid AxD]
                      [--jobs N] [--overwrite] [--rig ID] [--compose-roll DIR]

negative-space stitch     --work DIR --roll DIR [--jobs N] [--overwrite] [--allow-partial]
                      [--negatives ID ... | --compose-only
                       | --replaces ID | --sequence-as FILE] [--rig ID]
                      [--no-auto-rotate] [--no-auto-crop] [--defer-roll-refresh]

negative-space run        --input DIR --files FILE [FILE ...] --roll DIR
                      [--per-negative N | --grid AxD]
                      [--jobs N] [--skip-sources FILE ...] [--work DIR] [--rig ID]
                      [--no-auto-rotate] [--no-auto-crop] [--defer-roll-refresh]

negative-space apply-metadata --roll DIR

negative-space metadata set    --roll DIR --payload JSON
negative-space metadata values --field FIELD

negative-space framelog rolls [--status all|active|finished] [--base-url URL]
negative-space framelog roll  --roll DIR --ref UID|NUMBER [--base-url URL]
negative-space framelog apply --roll DIR --ref UID --assignments JSON [--base-url URL]

negative-space edit rotate --roll DIR --negative ID [ID ...] --direction cw|ccw|180
negative-space edit flip   --roll DIR --negative ID [ID ...]
negative-space edit crop   --roll DIR --negative ID (--x PX --y PX --width PX --height PX
                       [--tilt DEG] [--preset FORMAT] [--full-frame] [--source auto] | --reset)
negative-space edit suggest-crop --roll DIR --negative ID [--preset FORMAT]
negative-space edit tone   --roll DIR --negative ID [ID ...] [--snap G] [--density D | --auto-density] [--shadow-density D] [--highlight-density D] | --reset
negative-space edit color  --roll DIR --negative ID [ID ...] [--warmth V] [--tint V] [--red-25 V] [--red-50 V] [--red-75 V] [--green-25 V] [--green-50 V] [--green-75 V] [--blue-25 V] [--blue-50 V] [--blue-75 V] [--cast-removal V] [--cast-removal-highlights V] [--auto-balance] [--dye-separation V] [--separation-damping V] | --reset
negative-space edit delete --roll DIR --negative ID [ID ...]
negative-space edit render-region --roll DIR --negative ID --x PX --y PX --width PX --height PX --output PATH
                              [--mode positive|negative]
negative-space edit render-preview --roll DIR --negative ID --output PATH
                               [--mode positive|negative]
negative-space edit detect-spots   --roll DIR --negative ID [ID ...]
                               [--sensitivity S]
negative-space edit spots          --roll DIR --negative ID [--reject N ...]
                               [--accept N ...] [--repair | --no-repair] [--clear]
negative-space edit list-spots     --roll DIR --negative ID

negative-space edit detect-scratches --roll DIR --negative ID [ID ...]
negative-space edit scratches        --roll DIR --negative ID [ID ...] [--on | --off]
negative-space edit list-scratches   --roll DIR --negative ID

negative-space edit deband --roll DIR --negative ID
                       (--add-region X,Y,W,H [--tilt DEG] | --remove-region ID
                        | --axis vertical|horizontal | --clear)
                       [--on | --off] [--strength S]

negative-space export      --roll DIR --output DIR [--negatives ID ...]
                       [--downsample {none,6048,9072,12096}]
                       [--mode {positive,negative}] [--format {jxl,tiff}]

negative-space rig create --name NAME --calibration FILE [FILE ...]
negative-space rig list
negative-space rig delete --profile ID

negative-space grid create --name NAME --across N --down N
negative-space grid list
negative-space grid delete --profile ID
```

`--roll` replaces `--out` on `stitch` and `run`. `prepare` keeps `--out`,
because it still writes a work directory rather than a roll.

`--film-date` is removed from every command. Synthetic capture times are
assigned in the metadata stage, not at prepare time.

`--overwrite` is removed from `run`. Re-running over sources already in the
roll adopts the covered negative in place: its `negative_id` and output name
are kept, its record is updated with the new run's data, and its TIFF is
replaced atomically. `--skip-sources` remains the way to redo a scan without
touching an existing negative.

`probe` is read-only and works at two levels of detail:

- **`--input` alone** returns the catalogue in canonical order, plus any
  sorting warnings. Swift calls this first, because it cannot name a
  selection before it knows the order. Swift never sorts files itself.
- **`--input` with `--files`** additionally validates the selection: the
  uninterrupted-range check, grouping, metadata consistency, and whether
  conversion may start.

`--out` may be given to `probe` alongside `--files` to include output-folder
validation and the overwrite-conflict preview (Phase 1/2 convert path).

`--roll` may be given to `probe` alongside `--files` to include roll-aware
validation: roll-invariant checks and an overlap preview for sources already
present in the roll.

`prepare` repeats all important validation. It does not trust an earlier
probe result.

`--files` takes filenames relative to `--input`, not absolute paths. Reject a
selection above 5000 files with a usage error rather than letting the
operating system truncate the argument list.

`--skip-sources` names filenames, relative to `--input`, to exclude from a
`run`. Excluded files are removed from the selection **before** grouping, so
a skip must remove a whole group's worth or the run fails
`NON_CONTIGUOUS_SELECTION`.

`--negatives` on `stitch` restricts a re-stitch to named `negative_id`s.

**Compose-only stitch**: `stitch --compose-only` runs the roll-independent
half of a stitch ahead of time and writes nothing to the roll. For every
completed group in the work manifest it validates the work folder exactly as
a stitch does, solves the layout, warps and blends the negative, and saves
the result as a *compose artifact* in `<work>/.composed/<group_id>/`:
`log.npy`, `covered.npy`, `grid.npy` and `keep.npy` (the composed canvas and
the arrays its metering needs), `composed.pkl` (the meters, the solve
products, and the record fields the solve sets) and `inputs.json` (the
fingerprint: the artifact format version, the program version, the work
manifest's SHA-256, the group's members, the rig profile id and content hash,
the roll's film kind, the film-base `source_sha256` and `density`, the
flat-field `gain_map_sha256`, and a hash of the stitch parameters in force).
The artifact is built in a hidden temporary folder and renamed into place, so
a reader never sees a partial one. A group that fails to solve or compose
gets a `failure.json` (plus the fingerprint) instead, and an `error` event
carrying the failure's code; the command then ends `failed` with exit
status 1, like a stitch with a failed negative. Before composing a group the
CLI checks the work folder's volume for the artifact's size and fails
`INSUFFICIENT_DISK` if it will not fit. `--compose-only` is mutually
exclusive with `--negatives` (a usage error, exit 2) and takes the roll lock
*shared*: it reads the roll as a snapshot (film kind, film-base density,
fingerprint fields), so it cannot overlap a command that holds the roll
exclusively but does not exclude another compose or an export. It emits
`progress` events (stage `stitch`; steps `load`, `detect`, `match`, `solve`,
`warp`, `blend`) and one `negative_composed` event per artifact written.

A plain `stitch` of the same work folder looks for each group's artifact. A
valid one — `inputs.json` equal to the fingerprint recomputed against the
roll and work folder as the stitch starts, and every file readable — stands
in for that group's solve and compose, and the stitch continues from the
clamp onward, publishing the same pixels, names, ids and record a stitch
without the artifact would; a failure artifact is recorded as that group's
failure. A missing artifact is the ordinary stitch. A **stale or unreadable**
artifact emits a `COMPOSE_ARTIFACT_STALE` warning and the stitch recomputes
that group in full: an artifact only ever saves time, never changes a
result. A stitch removes a group's artifact once the group is published or
its failure recorded.

**Re-scanning a negative in place** (`--replaces ID`, `--sequence-as FILE`).
A tethered re-scan is a work folder holding exactly one negative (more is
`REPLACE_REQUIRES_SINGLE_NEGATIVE`). With `--replaces ID` the new negative
takes over the named negative's slot when it publishes: in the same publish
transaction the old record is removed (its edits ops log with it), the new
TIFF is published under the old record's output filename (its published name,
or its expected one when it never published), and the new record carries the
old one's negative-level metadata, place, Frame log link, date override and
logged time. Its `capture_time.sequence_datetime_original` is set to the old
negative's rank time, so it holds the old position in the roll's sequence,
and when the old negative's capture time had been applied the new TIFF gets
the same applied time. The new negative has a new `negative_id`, and like any
new negative it is seeded with auto-rotation and auto-crop. Until it
publishes it is pending under a provisional name of its own and the old
negative is untouched, so a failed re-scan (`negative_failed`) leaves the old
negative exactly as it was. An unknown `ID` is `REPLACE_TARGET_NOT_FOUND`.
`--sequence-as FILE` is for a target that never reached the roll: the new
negative ranks at FILE's `DateTimeOriginal` instead of its own; a FILE with no
readable capture time is a `MISSING_CAPTURE_TIME` warning, and the new
negative then ranks at its own. Both flags
are mutually exclusive with each other and with `--negatives` and
`--compose-only`, and both run as a parallel commit under
`--defer-roll-refresh`.

**Parallel commits and the locks.** Every command that writes a roll takes
the roll lock exclusively, so only one runs at a time; `ROLL_BUSY` is the
immediate, non-blocking refusal. Two forms of `stitch` are the exception.
A `stitch --defer-roll-refresh` without `--negatives` (a *parallel commit*;
the capture queue's form) holds the roll lock *shared* for the whole
command, as `--compose-only` and `export` do, so several of one roll's
stitches can run at once while every exclusive writer (edits, delete,
metadata, `roll refresh`, base frame, rename, `run`, a `stitch` without
`--defer-roll-refresh` or with `--negatives`) is still refused. A second,
per-roll **publish lock** keeps the commits ordered: a parallel commit takes
it exclusively for its *publish section* only, and `export` holds it shared
for its whole run, so an export and a publish section refuse each other and
an export never reads a TIFF a commit is replacing.

A parallel commit works in three stages. **Before the publish lock** it
validates the work folder and reads the roll as a snapshot, then makes sure
every group has a valid compose artifact, composing the missing or stale
ones to disk itself (the `progress` events of that work come first, and a
stale artifact emits `COMPOSE_ARTIFACT_STALE`); it writes nothing to the
roll. **Inside the publish lock** it loads the roll fresh, plans (run id,
negative ids, output names, first-run seeding, recovery cleanup), records the
`running` run, and then, group by group, applies the clamp against the
negatives already published, writes the TIFF, moves it into place, commits
the record and removes the group's staging directory. **After the lock** it
runs what does not depend on commit order: scratch detection, the deband
refit, the rotate and crop seeds, the end-of-run write (which only sets
`refresh_pending`), previews and `negative_done`. For a work folder with
several groups, every group's tail except the last runs inside the lock, to
bound memory. The result — pixels, names, ids, records — is what the same
stitches would have produced serially in commit order. If the publish lock is
held when the commit reaches it (another commit's publish section, or an
export), the command fails `ROLL_BUSY` after its `started` and `progress`
events; nothing was written to the roll, the compose artifacts are kept, and
a retry shortly after publishes from them.

`negative_published` is emitted for each negative published, in publish
order, **after the publish lock is released** and before that negative's
tail work (`negative_done` follows it); a caller may start the roll's next
commit on receiving it. A stitch that holds the roll lock exclusively emits it
too, right after the publish. The first publish locks the film-base and
flat-field references (`locked_at`) by checking, inside the publish
transaction, that the roll's `film_base.source_sha256` and `density` and
`flat_field.gain_map_sha256` are still the ones the negative was normalized
against; if not, nothing of the publish is committed, the negative is
recorded as failed with `FILM_BASE_CHANGED`, and no TIFF is left behind.

`--downsample` on `export` reduces each export to the chosen long edge
(`none` is the default and keeps full resolution). The resize happens
inside the render, on the *linear-light* values after the gamut clip and
before the display re-encode — a true Lanczos3 resample
(`negative_space.resample`), not a resample of the finished gamma-encoded
pixels, which would darken midtones along high-contrast edges. It never
upscales: an image already at or below the target is skipped silently,
and what was applied is recorded in the XMP's `negativespace:provenance`
`rendered.downsample` block. An image smaller than the target exports
at full resolution; no warning, no error.

`--mode` on `export` picks what is written. `positive` (the default) is
the rendered positive described under `export` below. `negative` is the
**stitched negative**: the published TIFF's per-channel normalization is
undone with the negative's own recorded `normalization.floors`/`ceils`
(`linear = 10 ** (floor + decode_normalized(code) * (ceil - floor))`),
giving back the stitched, flat-fielded linear scan — **not inverted, the
orange mask intact**. Only the geometric ops (flip, fine rotation, quarter
turns) and a live crop are replayed; tone, colour, auto-neutral, the
roll's highlight lock and the spot/scratch/deband repairs are not. The
linear values are matrixed into Adobe RGB (colour) or left single-channel
(mono), clipped to [0, 1], optionally downsampled, and gamma-encoded with
the same export profile as a positive, so another program can invert the
file. Exposure is not changed. Values the publish encode's headroom
clipped stay clipped. The file is named `<stem>-negative.<ext>` so it
never overwrites a positive export, and its provenance has `mode:
"negative"`, `rendered.inverted: false` and a `rendered.denormalized`
block with the bounds used. A negative whose record has no bounds fails
with `EXPORT_FAILED`.

`--format` on `export` picks the encoding: `jxl` (the default, 16-bit
lossless JPEG XL) or `tiff` (16-bit, Adobe Deflate with horizontal
prediction, `.tif`). A TIFF carries the same export ICC profile, the same
`Model` tag and nested Exif and GPS IFDs as the JPEG XL's Exif box, and
the same XMP packet (tag 700). Both modes take either format.

`--rig` on `run`, `stitch`, `probe`, and `prepare` names a scanning-rig
calibration profile built by `rig create` — geometry and chromatic
aberration only. A profile whose CA mode is `"scale"` decodes every frame
with rawpy's `chromatic_aberration` scales. An unknown profile id fails with
`RIG_PROFILE_NOT_FOUND` before anything is written; a profile whose geometry
was fitted at other frame dimensions fails with `GEOMETRY_FRAME_SIZE_MISMATCH`.

The bare-light gain map is **not** on the rig profile. It is attached per
roll via `roll set-flatfield-reference` (see `docs/FLATFIELD_REFERENCE.md`).
A roll with no attached reference converts with zero flat-field correction.
When attached, the gain-map correction is multiplicative gain only, applied
per frame immediately after RAW decode. A frame whose correction pushes more
than 0.1% of its pixels past full scale warns with `FLATFIELD_HIGHLIGHT_CLIPPED`;
a reference whose aspect ratio differs from the frames' by more than 1% warns
with `FLATFIELD_ASPECT_MISMATCH` but proceeds. When `run`/`probe --roll` and
the roll's attached reference was decoded with a different rig than this
run's `--rig`, warn with `FLATFIELD_REFERENCE_RIG_CONFLICT`.

`--rig` is optional on `stitch`. A roll whose `stitch_params` carry a
`geometry` bucket refuses a `stitch` without the same profile:
`ROLL_INVARIANT_MISMATCH`, through the existing check.

`rig create --name NAME --calibration FILE [FILE ...]` fits distortion and
CA from at least 12 ChArUco board frames and inserts the profile; it emits
`rig_created` carrying the profile (`profile_id`, `name`, `created_at`,
`board_key`, `has_geometry`, `chromatic_aberration_mode`,
`calibration_report`). A fit that fails its acceptance gates is recorded as
rejected in the report and left out of the profile, with a `warning`. Fewer
than 12 usable frames fails `GEOMETRY_INSUFFICIENT_FRAMES`; fewer than 16
warns `GEOMETRY_FEW_FRAMES`. The command runs for minutes and reports
`rig_progress` events carrying `phase` (`detect`, `fit`, or `chromatic`),
`completed`, and `total`. A duplicate name fails with `RIG_PROFILE_EXISTS`.
`rig list` emits `rig_list`. `rig delete --profile ID` refuses with
`RIG_PROFILE_IN_USE` when any roll's `stitch_params.geometry` names the
profile. Each command brackets like `roll init`/`roll list` and carries no
`run_id`.

`roll set-flatfield-reference` decodes a bare-light `.NEF`, builds the gain
map, writes the roll's `flat_field` block, and emits `flat_field_reference_set`.
A locked roll refuses with `FLATFIELD_REFERENCE_LOCKED`, and a roll another
command is writing refuses with `ROLL_BUSY`. The gain map always goes to a new
file; the one it replaces is removed once the block is written.

`grid create --name NAME --across N --down N` validates the shape with the
same rules as `--grid AxD` (`INVALID_GRID` when refused), refuses duplicate
names with `GRID_PROFILE_EXISTS`, inserts the preset, and emits
`grid_created` carrying the profile (`profile_id`, `name`, `across`, `down`,
`created_at`). `grid list` emits `grid_list` carrying `profiles`, an array
of the same shape. `grid delete --profile ID` refuses unknown ids with
`GRID_PROFILE_NOT_FOUND`, removes the row, and emits `grid_deleted` carrying
`profile_id`. Each command brackets like `flatfield list` and carries no
`run_id`.

`roll init` creates a folder under `--library` (slug + collision rule) and
registers an empty v5 roll in the library database. It emits `roll_created`
carrying `roll_id`, `roll_name`, and `path`. A roll records no grouping of
its own: `--per-negative`/`--grid` is each stitch batch's choice, so one roll can
hold negatives stitched from different scan counts.

`--grid AxD` names the 2D arrangement of one negative's
scans: `across` frames left-to-right in capture space, `down`
top-to-bottom, `across * down` scans per negative. It is accepted wherever
`--per-negative` is (`probe` with `--files`, `prepare`, `run`) and is
mutually exclusive with it; a strip is the `down == 1` case, so
`--per-negative N` and `--grid Nx1` declare the same batch and the strip
path is the R=1 case of the grid path, not a separate one. The shape is
constrained by `min(across, down) <= 2` — every cell must show film
rebate, which only holds when every cell touches the grid's outer boundary
— and `across * down <= 12`. A well-formed grid that breaks a rule fails
with `INVALID_GRID`; a malformed one (anything not of the `AxD` form) is a
usage error. A batch declared with `--grid` records the grid on
its work manifest alongside `shots_per_negative == across * down`, and the
roll manifest's negatives record the declared grid, the solved per-frame
cell assignment, and the solved grid's regularity measures. `stitch` takes
neither flag — it reads the grouping from the work manifest.

`roll list` reports the rolls registered under `--library` from the library
database and emits a single `roll_list` event. A registered roll whose
folder has vanished is reported as `"unreadable"` with `ROLL_NOT_FOUND`
rather than silently disappearing.

`roll info` loads one roll from the library database and emits it as a
`roll_info` event, each negative augmented with `preview_path`,
`rotation_quarter_turns`, `flipped_horizontally`, and `fine_rotation_deg`.
Swift never reads the
library database itself and
never enumerates the library itself — `roll list` and `roll info` are the
only two ways in.

`roll rename` moves the roll's folder to a slug of `--name` and, only after a
successful move, saves the new `roll_name` and folder location to the
library database. It emits
`roll_renamed` carrying `roll_id`, `roll_name`, and `path` (the roll's new
location). It does not enforce "refused while any run is active" — the CLI
is stateless between invocations, so the app checks that itself before
issuing the command.

`roll delete` unregisters the roll from the library database — its runs,
sources, negatives, and edits rows cascade away with it — and unlinks the
negatives' rendered previews, emitting `roll_deleted` carrying `roll_id` and
`path`. It never touches the roll's folder: the app moves that to the Trash
itself (`NSWorkspace.recycle`) and then calls this command, so the next
`roll list` no longer reports the roll. It fails with `ROLL_NOT_FOUND` for
an unregistered roll.

`apply-metadata` writes intended capture times from the roll's record into
published TIFFs. See Phase 3 section 3.8.

`metadata set` applies one metadata payload to the roll's record in the
library database — it never touches a TIFF. The payload is
`{"roll": {field: value}, "negatives": {negative_id: {field: value}}}`:
roll fields are `capture_date` (the roll capture date), `film`, `iso`,
`camera` (roll-only — no negative columns, no per-image override), plus
`city`, `state`, `lens`, `caption`; negative fields are the four shared
extended-metadata fields (`city`, `state`, `lens`, `caption`) plus
`capture_date` (the negative's date override). A negative payload carrying
`film`, `iso` or `camera` fails with `INVALID_METADATA` as an unknown field
(migration 0021 dropped the per-negative camera, promoting the most common
value onto a roll that had none). A key that is absent leaves the field untouched; a key present
with `null` or `""` clears it (a cleared negative field then inherits the
roll-level fallback; the extended metadata uses live-fallback semantics,
never copying roll values onto negatives). Every capture-date change
recomputes each negative's intended capture time by the rank formula (noon
+ rank − 1 seconds on the negative's effective date, ranked within that
date in roll order), so the stored intent always preserves roll order.
Non-empty `film`, `iso`, `city`, `state`, `camera`, and `lens` values are
remembered in the metadata-values catalog (`caption` never is). It emits
one `metadata_updated` event carrying the updated `manifest`, and fails with
`INVALID_METADATA` for an unknown field, a non-`YYYY-MM-DD` date, or a
malformed payload, `ROLL_NOT_FOUND` for an unregistered roll, and
`NEGATIVE_NOT_FOUND` for an unknown negative id — the whole payload is
validated before anything is written.

The Frame log import adds keys (docs/METADATA_IMPORT_PLAN.md section 4).
Roll: `framelog_roll_uid` (10 characters of `[0-9a-z]`) and
`framelog_roll_number` (an integer >= 1; a boolean is rejected). Negative:
`framelog_frame_uid` (same shape as the roll uid), `latitude` (-90..90),
`longitude` (-180..180), `gps_accuracy_m` (>= 0), `location_name` and
`address` (at most 500 characters), `logged_time` (`YYYY-MM-DDTHH:MM:SS`,
stored as `capture_time.logged_datetime_original`) and `logged_offset`
(`+HH:MM` or `-HH:MM`, stored as `capture_time.logged_offset`). They follow
the same absent/`null`/`""` rules and none feeds the metadata-values
catalog. Cross-field rules are checked on the merged result and fail the
whole payload with `INVALID_METADATA`: `latitude` and `longitude` are both
set or both null, and `logged_offset` requires `logged_time`. Setting a
negative's `capture_date` also clears its `logged_time` and `logged_offset`,
and setting `logged_time` also clears its `capture_date`, unless the same
payload sets the other side. A payload carrying `logged_time` without
`logged_offset` clears the stored offset. A negative with a logged time uses it as its
intended capture time, takes no rank on its date, and gets one even when the
roll has no capture date.

`metadata values` lists the catalog of previously-entered values for one
field (`film`, `iso`, `city`, `state`, `camera`, or `lens`), most-recently-used first, as
a `metadata_values` event. It fails with `INVALID_METADATA` for any other
field. The `film` catalog is pre-seeded (migration 0020) with ten common
stocks — Kodak Ultramax 400, Gold 200, Portra 160, Portra 400, Tri-X 400,
TMax 400, TMax P3200 and Ilford HP5+, FP4+, Delta 3200 — which sort below
every value the user has used, in that order. Each catalog row may carry a
film kind (`colour` or `monochrome`; the seeds all do, a user-typed stock
never does), and for `--field film` the event also carries `film_kinds`,
mapping each returned stock that has a kind to it, so the app can set the
roll's film kind when a stock is picked. `film_kinds` is omitted for every
other field; the catalog never overwrites a stored kind when a value is
used again.

`framelog` reads roll and frame metadata from the Frame log export API
(`<base-url>/api/framelogger/export/v1`, default base URL
`https://lonnie-smith.com`); see `docs/METADATA_IMPORT_PLAN.md`. Every
`framelog` command reads its bearer token from the `NEGATIVE_SPACE_FRAMELOG_TOKEN`
environment variable (never argv), runs one-shot (never through `serve`), and
fails with one of the `FRAMELOG_*` codes on a transport or API failure.
`framelog rolls` emits one `framelog_rolls` event. `framelog roll` fetches one
roll by uid or roll number and emits one `framelog_roll` event carrying the
roll, its frames' display fields, and a default `alignment` of the `--roll`
roll's sequenced negatives to frame numbers. `framelog apply` validates
`--assignments` (`{negative_id: frame_number | null}`; numbers in
`1..last_frame`, strictly increasing in sequence order), re-fetches the roll,
maps every assigned frame to `metadata set` keys, writes them as one atomic
`metadata set` payload (imported values overwrite; absent source values leave
fields untouched), and emits `metadata_updated`. It fails with
`NEGATIVE_NOT_FOUND` for an unknown negative and `INVALID_METADATA` for an
out-of-range or non-monotonic assignment.

`edit rotate` records a quarter- or half-turn rotation of one or more negatives —
`cw` clockwise,
`ccw` counter-clockwise, `180` a half turn (protocol 32) — by appending to each negative's ordered edits ops
log in the library database. The published TIFF is never modified. It
regenerates each CLI-rendered preview (a lossless PNG under Application
Support, path recorded on the negative) and emits `edit_recorded` per
negative carrying
`negative_id`, the `edit` row (`id`, `negative_id`, `position`, `op`,
`params`, `created_at`), `rotation_quarter_turns` (the ops log's net effect,
0–3), `flipped_horizontally` (whether the ops log's net transform includes a
horizontal mirror), `fine_rotation_deg` (the ops log's net clockwise fine
rotation in degrees, from the auto-seeded `rotate_fine` op below composed
with any user ops), `crop` (the net crop as a display-space report —
`{width, height, tilt_deg, preset}` — or `null`; carried by every
`edit_recorded`, protocol 19), and `preview_path`. It fails with
`INVALID_EDIT` for an
unknown direction, `ROLL_NOT_FOUND` for an unregistered roll, and
`NEGATIVE_NOT_FOUND` for an unknown or unstitched negative — the whole
selection is validated before any op is appended, so a batch either records
or fails without partial effects.

`edit render-region` renders one display-space region of a negative's
published TIFF at 1:1 — the ops log's net transform (rotation, flip, and
the auto-seeded fine angle, plus the live crop and any spot, scratch, or band
repair) folded in, the 8-bit display encode `--mode`
names (protocol 11): `"positive"` — the default — is the inverted look the
cached preview holds, with the tone adjustment composed in; `"negative"`
is the un-inverted density view, which no tone reaches — no
downscale — into `--output` as a lossless PNG. Display space is the
published TIFF's pixels with the net transform applied: what `roll info`'s
`preview_path` shows, and the coordinate space the app's 100% zoom works
in. The region is clamped against the image bounds, and the emitted
`region_rendered` carries `negative_id`, `path`, and the rect actually
rendered (`x`, `y`, `width`, `height`, post-clamp). A pure rendering query:
nothing is recorded, the published TIFF and the ops log are untouched. It
fails with `INVALID_EDIT` for a non-positive size or an empty region
against the bounds, `ROLL_NOT_FOUND` for an unregistered roll, and
`NEGATIVE_NOT_FOUND` for an unknown or unstitched negative.

`edit render-preview` renders a negative's whole display image — the same
net transform folded in, downscaled to the cached preview's own longest
edge — in the display encode `--mode` names (protocol 11; see the
positive/negative toggle paragraph at the top) into `--output` as a
lossless PNG, emitting `preview_rendered` with `negative_id`, `path`, and
the written PNG's `width`/`height`. The pure-query backing of the app's
positive/negative toggle: nothing is recorded, the published TIFF and the
ops log are untouched. It fails with the same roll/negative codes as
`edit render-region`, and with `INVALID_EDIT` for an unknown mode.

`edit flip` records a horizontal mirror of one or more negatives — a flip of
the pixels as they currently render, *after* any recorded rotations — by
appending a `flip` op to each negative's ordered edits ops log. Like
`edit rotate` it never touches the published TIFF; it regenerates the
previews and emits `edit_recorded` per negative with the same fields. The
ops log's net transform does not collapse to a rotation alone: a flip and a
rotation do not commute, so consumers replay the log into a
`(rotation_quarter_turns, flipped_horizontally, fine_rotation_deg)` triple.
It fails with the
same codes as `edit rotate`.

`edit crop` records a tilted crop window for exactly one negative —
`--x/--y/--width/--height` name the rect in display space (the image as it
currently renders, live crop included), `--tilt` is the window's
counter-clockwise tilt as displayed (−45…45, default 0), and `--preset` is
an optional label for the ratio preset the app constrained the rect with;
`--reset` clears the crop. The op is a state, not a transform — the latest
`crop` op wins — and it stores the **fully-composed** window in
published-TIFF pixels: the drawn rect is mapped backwards through the net
state (`previews.display_crop_window_to_tiff`), so a re-crop over an
already-cropped preview composes into one window. The published TIFF is
never touched (the preview folds the window in; the export bakes it, and
the exported file holds only the window's pixels); each preview is
regenerated with the window applied first in the replay, before the mirror
and rotations. `edit_recorded` is emitted for the negative with the net
`crop` report. It fails with `INVALID_EDIT` for a rect smaller than
16×16, one that does not fit the display image, or a tilt beyond ±45, and
with the same roll/negative codes as `edit rotate`. `roll info` reports
the net crop per negative as `crop` (`{width, height, tilt_deg, preset}`,
null when none) — `width`/`height` are the cropped display image's
dimensions, the coordinate space `edit render-region` then works in, and
a crop whose canvas no longer matches the published TIFF (a re-stitch)
reports as `null`. While a live crop exists, spot sets report no markers
(the repair itself is replayed before the crop and still applies).

**Auto-crop (`crop`, `source: "auto"`).** A roll's **Auto-crop** setting
(`setup.auto_crop`, set by `roll set-setup --auto-crop on|off`; **off until
ticked**, an unset key reads as off) makes the stitch seed a `crop` op on
each negative, shaped to the roll's film format (`setup.format`) and sized to
the largest window that holds **picture only** — no canvas fill, rebate,
sprocket holes, bare light or negative holder (`negative_space/auto_crop.py`
owns every threshold; they are provisional until the measurement gate in
`docs/AUTO_CROP_PLAN.md` §9 pins them). The op is an ordinary crop —
`{"x", "y", "w", "h", "tilt_deg", "canvas", "preset", "source": "auto"}`,
`preset` being the format string — seeded after the auto-rotation it was
measured under, so a negative gets two `edit_recorded` events (`rotate_fine`
then `crop`; the second carries the net crop, `source` included). The
stitch reads the setting when each negative's `stitch` starts, so ticking or
unticking mid-roll affects only negatives not yet started.
`stitch --no-auto-crop` (and `run --no-auto-crop`) can only turn seeding
off; it never turns it on over a roll setting of off. Auto-crop with no
format set (or one this build has no ratio for) emits the `AUTO_CROP_NO_FORMAT`
warning once per run and seeds nothing.

The crop's `source` is optional and its only value is `"auto"`; `edit crop
--source auto` writes it, so an Auto-button crop the user applies unchanged
stays tagged auto, and a crop without `source` is the user's (a `--reset`
carries none either). `roll info` and every `edit_recorded` report it as
`crop.source`. **Re-stitch rule:** an adopted negative is re-seeded only when
its *latest crop op* carries `source: "auto"` — the new window replaces the
app's own guess (nothing is appended when it equals the live one; a refusal
leaves the old op alone); a user's crop, a cleared crop, and no crop at all
are never touched. Each negative the stitch evaluated carries an
`auto_crop` evidence block in the roll record — `{"result": "seeded" |
"reseeded" | "refused" | "no_format", "reason", "picture_fraction",
"fill_fraction", "version"}` — recorded and read by nothing; `reason` is a
refusal token (below) or `error` when the detector raised (which also emits
`AUTO_CROP_FAILED`). `stitch_params["auto_crop"]` records the detector's
constants as a non-invariant entry.

The format ratios (gate width : height; the stored `preset` is the format
string, and orientation follows the picture's long axis, never the table):

| format | ratio | format | ratio |
|---|---|---|---|
| `half-frame` | 18 : 24 | `6x7` | 56 : 69.5 |
| `35mm` | 36 : 24 | `xpan` | 65 : 24 |
| `6x3` | 56 : 28 | `6x9` | 56 : 84 |
| `645` | 56 : 41.5 | `6x12` | 112 : 56 |
| `6x6` | 1 : 1 | `6x17` | 168 : 56 |

`auto_crop.FORMAT_RATIOS` (Python) and `CropPreset` (Swift) each hard-code
this table and test it literally.

`edit suggest-crop` is the pure query behind crop mode's **Auto** button: it
detects the picture-only window for the negative as it currently displays
(the net quarter turns, mirror and fine rotation; the crop ignored) and emits
`crop_suggested`, recording nothing. `--preset` is the crop session's ratio
preset (a format string); omitted, the roll's `setup.format` applies, and
with neither the fit is unconstrained (the largest picture-only rect of any
shape). An unknown preset fails `INVALID_EDIT`. A refusal is an answer, not
an error: the command exits 0 with `rect: null` and `refused` set to one of
`no_coverage`, `little_picture`, `no_fit`, `ragged` (the window is too small
for the picture it was cut from: a ragged mask or the wrong format) or
`too_small` (below 16×16).

`edit tone` records a preview tone adjustment for one or more negatives:
midtone contrast (`--snap`, −0.8…1.5), density/brightness (`--density`,
0.0–2.0, neutral 1.0, higher is denser/darker, or `--auto-density`), zone
density offsets (`--shadow-density` ±0.9, `--highlight-density` ±0.5;
positive adds density/darkens), or `--reset` for the default scan-start
curve (no recorded adjustment). With no `tone` op the positive preview
still applies the same default curve. The print-curve shape (grade,
toe/shoulder knees) is fixed at the scan-start default and is not
user-adjustable. `--density` and `--auto-density` are mutually exclusive.
Auto Density solves once per negative and records the computed value — it
is not a persistent mode.
The op is a state, not a transform — the latest `tone` op wins, and a
trailing `tone` op is updated in place rather than appended behind. The
published TIFF is never touched (the export's render bakes the curve into
the exported pixels instead); each preview is regenerated from its TIFF
with the tone curve composed into the display encode, and `edit_recorded`
is emitted per negative — the `edit` row's
`params` carry all four tone keys (all `null` for a reset). Legacy tone
ops that still store the former nine keys are read successfully; curve keys
in those rows are ignored. It fails with
`INVALID_EDIT` for out-of-range or mismatched parameters, emits
`TONE_METERING_UNAVAILABLE` per negative when auto is requested but
metering is absent, and fails with the same roll/negative codes as
`edit rotate`. `roll info` reports the net tone state per negative as
`tone_snap_gamma`, `tone_density`, `tone_shadow_density`, and
`tone_highlight_density` (all `null` when no adjustment is recorded).

`edit color` records a preview colour adjustment for one or more negatives:
warmth and tint balance sliders (±1.0 each, 0 neutral), channel curves
(red, green, blue — each with three control points at display values
0.25, 0.5, 0.75, offset ±0.2, 0 neutral), cast removal (0.0–1.0, 0
neutral), dye separation (0.5–1.5, 1.0 neutral), separation damping
(0.0–1.0, 0 neutral), or `--reset` to remove the op. Unlike `edit tone`,
**unspecified flags take the negative's currently recorded value**, not the
neutral default — a single-slider change need not resend all keys.
Validation runs on the merged state. `--warmth` and `--tint` map directly to
density offsets with no range division, so equal warmth gives an equal
display shift on every frame. An op recorded before protocol 24 reads as
neutral colour.
The op is a state, not a transform — the latest `color` op wins and a
trailing one coalesces in place. The published TIFF and export are
untouched; previews are regenerated with per-channel display LUTs plus
optional per-pixel dye separation. `edit_recorded` is emitted per negative
with all colour keys in `params` (`null` for reset). Refused on a
monochrome roll (`INVALID_EDIT`) except `--reset`. Emits
`TONE_METERING_UNAVAILABLE` per negative when a cast-removal strength is
non-zero but the metering that end needs is absent, or when `--auto-balance`
found no recorded neutral estimate (the op is still recorded; the
balance is left unchanged). `--auto-balance` is exclusive with `--reset`
and with explicit `--warmth`/`--tint`. `roll info`
reports `color_warmth`, `color_tint`,
`color_curve_{red,green,blue}_{25,50,75}`,
`color_cast_removal`, `color_cast_removal_highlights`,
`color_dye_separation`, `color_separation_damping`, and `color_auto_neutral`
(all null when no op), plus `film_kind` on the roll. The auto balance solve
reads a stitch-time meter, so it is unavailable on rolls stitched by an
older build.

**Spotting (protocol 13).** `edit detect-spots` runs the defect detector
over each selected negative's published TIFF and records one `spots` op per
negative: `{"detector_version", "sensitivity", "repair", "canvas", "spots"}`.
Each spot entry carries `id` (assigned in raster order, top-left to
bottom-right, stable for a given detection), `kind` (`"blob"` or
`"streak"`), `polarity` (`"dense"` — crud blocking light, the print reads
locally white — or `"thin"` — a scratch through the emulsion, the print
reads locally black), `bbox` `[x, y, width, height]` in **published-TIFF
pixels** (TIFF space: the stored geometry survives later rotations), `rle`
(the component's exact mask, run-length encoded over its own bounding box,
alternating runs starting with a run of zeros, summing to `width * height`),
`area`, `score` (the peak response in robust sigmas), and `rejected`
(*absent means accepted* — the user rejects, never accepts). The op is a
state, not a transform: the latest `spots` op wins and a trailing one
coalesces in place. It is also the only op whose replay **synthesizes**
pixel values — the export and the previews apply a live repair (`repair:
true`) before any geometry. Re-detecting preserves rejections (a new
proposal within 8 px of a previously rejected one is born rejected) and
preserves an on repair switch. `edit spots` reviews one negative's set:
`--reject`/`--accept` by id (unknown id → `INVALID_EDIT` naming the id),
`--repair`/`--no-repair`, or `--clear` (empty set, repair off). `edit
list-spots` is the pure query. All three emit `spots_reported` with
`negative_id`, `detector_version`, `sensitivity`, `repair`, `spots`
(**display-space** rects `{id, kind, polarity, rect, score, rejected}` —
the app never converts coordinates, never rejects by position, and never
sees the `rle`), `found` (before the 500-spot cap), and `preview_path`
(null for `list-spots`). Failures: `INVALID_EDIT` (bad sensitivity,
unknown id, no set, nothing to do), `ROLL_NOT_FOUND`,
`NEGATIVE_NOT_FOUND` (including an unstitched negative). Warnings:
`SPOT_LIMIT_REACHED` (the cap bit; remedy: lower `--sensitivity`) and
`SPOTS_STALE` (a re-stitch changed the canvas; the set repairs nothing and
needs re-detecting — `roll info`'s summary reports `"stale": true` with
zeroed counts). `roll info` reports the per-negative `spots` **summary**
(`{detector_version, sensitivity, repair, stale, count, rejected}`), `null`
for a negative with no spot set — the full list is `edit list-spots`' job.

**Auto-rotation (`rotate_fine`).** At stitch time the CLI estimates the
rebate tilt of each *newly published* negative's composite — the density
discriminator (film base is the thinnest thing on the film) locates the
rebate, and one minimum-area enclosing rectangle of the picture area gives
a single clockwise angle that squares the rebate's frame boundary with the
canvas, splitting the difference across the rebate's not-quite-parallel
edges (`negative_space/auto_rotate.py` owns every threshold). When the
estimate survives the clamps, the stitch seeds one `rotate_fine` op —
params `{"angle_deg": number, "source": "auto"}` — to the negative's
ordered edits ops log, exactly like a user edit, and emits `edit_recorded`
for it (with `run_id`). The published TIFF is never rotated by the stitch:
like every edit, the rotation's pixels are transformed only at preview
generation and export, replayed through the same net-state triple. A
re-stitch adopts the existing negative and never re-seeds (no double
rotation); `stitch --no-auto-rotate` (and `run --no-auto-rotate`) turns
the seeding off. A user quarter-turn composes with the fine angle through
the ordinary ops-log replay — a flip negates the fine angle along with the
turn count, because `flip ∘ rot = rot^-1 ∘ flip` for rotations of any
angle.

`edit delete` removes one or more negatives outright, whatever their
status: each record
(and its edits ops log, by cascade) is deleted from the library database,
its published TIFF is unlinked from the roll folder, and its rendered
preview PNG is unlinked from Application Support. The records go first, so
a crash leaves an orphan file rather than a dangling record; a failed
unlink warns with `ORPHAN_FILE_NOT_REMOVED` and never fails the command. It
emits `negative_deleted` per negative carrying `negative_id` and `output`
(the deleted
TIFF's name, null when the negative had never been stitched). The
surviving negatives' `sequence` values are renumbered. Each negative's run
row and source rows are kept — a later run over the same NEFs re-creates
the negative. It fails with `ROLL_NOT_FOUND` for an unregistered roll and
`NEGATIVE_NOT_FOUND` for an unknown negative — again validating the whole
selection before removing anything.

`export` renders each negative's published TIFF into a **positive in Adobe
RGB (1998)-compatible colour — the negative's recorded tone op baked in —
written as a 16-bit lossless JPEG XL** named after the negative (`.jxl`),
into `--output` (or, with `--mode negative` / `--format tiff`, the stitched
negative and/or a TIFF; see above). The ops log's geometric ops are
replayed over the published pixels exactly as before; the render then
inverts, matrixes the colour into Adobe RGB via the roll's recorded
`camera_color` matrix, and applies the tone curve — the same curve the
preview shows, at 16 bits. A mono roll's export is single-channel, tagged
with the grey export profile and rendered without a colour matrix. Each
file carries its export ICC profile embedded, plus Exif and XMP boxes at
encode time (metadata reaches the file in the same write — there is no
second pass); the XMP carries a `negativespace:provenance` record making the
file interpretable without the database. The roll's own files are never
touched. A colour roll whose manifest predates the `camera_color` block
fails the export outright with `CAMERA_MATRIX_MISSING` — raised once,
before anything is written; a mono roll without the block exports fine.
libjxl being unreachable fails the whole export with
`JXL_ENCODER_UNAVAILABLE` (a packaging failure, not a user error). It
emits `export_done` per negative (`negative_id`, `output`, `width`,
`height`); a negative that has not been stitched is skipped with a
`warning` (`NEGATIVE_NOT_FOUND`) and fails the command's exit status,
while a per-negative failure warns with `EXPORT_FAILED` and does not stop
the rest.

### `--version`

`negative-space --version` prints one plain-text line (`negative-space 0.1.0`) and
exits 0. It is a diagnostic, not part of the event stream: the app never
calls it, and it is the packaged build's cheapest check that the frozen
program starts and can read its own package metadata. Every other
invocation emits only JSON event lines on stdout.

### `--jobs`

`--jobs` sets how many frames of one negative are converted at once;
parallelism never spans negatives, because a negative is published all at
once or not at all. Omitting it uses
`min(shots_per_negative, logical CPUs, 4)` — where `shots_per_negative` is
the batch's own count, `across * down` from `--per-negative`/`--grid` or
the work manifest — reduced
silently if this machine's memory budget is smaller. An explicit value is
accepted from 1 to 12; 1 uses the serial path. Values outside that range are
a usage error (exit 2).

Each worker is budgeted a fixed amount of memory, and the total must not
exceed half of physical RAM. An explicit `--jobs` above that limit is
rejected with `INSUFFICIENT_MEMORY` and exit 1 — not a usage error, since
the command is well formed and only this machine cannot honour it. The
computed default is never rejected this way, only lowered.

## Output transport

- stdout contains one UTF-8 JSON object per line and flushes after every
  line.
- stderr contains human-readable logs and is never parsed.
- stdout and stderr must both be drained while the process is running.
- Every event includes `protocol_version` and `event`, and includes `run_id`
  when the event belongs to a conversion run.

`schema.json` is the authoritative JSON Schema for one event line.
`manifest.schema.json` is the authoritative schema for
`negative-space-manifest.json`, the work directory's conversion record.
`roll-manifest.schema.json` is the authoritative schema for a roll's durable
record as delivered by `roll info`, persisted in the library database
rather than a JSON file in the roll folder.

### `serve`

`negative-space serve` is the resident helper behind the app's Edit tab. It
reads one JSON request object per stdin line
and writes the ordinary event stream to stdout; it emits nothing of its
own, so every line on stdout belongs to exactly one request, identified by
its `request_id`:

    {"request_id": "0f8…", "command": ["edit", "list-spots", "--roll", "…", …]}
    {"request_id": "0f8…", "cancel": true}

Requests are answered strictly one at a time, in arrival order; a `cancel`
line is answered immediately against the request it names, whether that
request is running or still queued. A request the daemon will not run —
because the helper was shut down under it, or its `command` was not a
usable argv — is still answered: a cancelled one with the one-shot SIGTERM
shape (`error` carrying `CANCELLED`, then `finished` at exit status 143),
a malformed one with `finished` at exit status 2. Closing stdin is the
ordinary stop; the daemon lets the in-flight request finish, then exits 0.
SIGTERM is the backstop: it cancels every live token, answers the queued
requests as cancelled, lets the in-flight request finish, and exits 0.

### Event types

| Event | Meaning |
| --- | --- |
| `started` | The command began. Carries which command. |
| `probe_result` | The catalogue or selection validation result of `probe`. |
| `progress` | Work in progress. Carries a stable source index, the pipeline step, a completed work count, a total, and which stage (`prepare` or `stitch`) it belongs to. |
| `item_done` | A TIFF has been published in the output folder after its whole group completed successfully. |
| `group_done` | A negative's group finished, after that group's `item_done` events. |
| `group_failed` | A negative's group failed and its staging directory was removed. |
| `negative_done` | A stitched TIFF has been published for one negative. Carries `negative_id`, `output`, `width`, `height`, `global_rms_px`, and `max_overlap_mad` (the worst post-gain overlap residual). |
| `negative_failed` | A negative could not be stitched. Carries `negative_id`, `code`, and `message`. |
| `negative_composed` | `stitch --compose-only` wrote one group's compose artifact. Carries `group_id`, the canvas `width` and `height`, and `artifact_bytes` (the artifact's size on disk). |
| `negative_published` | A negative's TIFF and record are published. Carries `negative_id` and `output`. Emitted by `stitch` once the negative is published and, for a parallel commit, after the publish lock is released (so the caller may start the roll's next commit); `negative_done` follows once the negative's post-publish work is complete. |
| `roll_created` | A new roll folder was created. Carries `roll_id`, `roll_name`, and `path`. |
| `roll_list` | The library scan result of `roll list`. Carries `rolls`. |
| `roll_info` | One roll manifest, loaded and validated. Carries `manifest`. |
| `roll_renamed` | A roll's folder was renamed. Carries `roll_id`, `roll_name`, and `path`. |
| `roll_deleted` | A roll was unregistered. Carries `roll_id` and `path`. |
| `metadata_applied` | A published TIFF's capture time was written. Carries `negative_id`. |
| `metadata_skipped` | A dirty negative was not rewritten. Carries `negative_id`, `code`, and `message`. |
| `metadata_updated` | A `metadata set` payload was applied. Carries `manifest` (the updated roll manifest). |
| `framelog_rolls` | The answer to `framelog rolls`. Carries `rolls`: `{uid, roll_number, film, camera, iso, created_at, finished_at, frame_count, last_frame, first_captured_at, last_captured_at}` each. Carries no `run_id`. |
| `framelog_roll` | The answer to `framelog roll`. Carries `roll` (`{uid, roll_number, film, camera, iso, created_at, finished_at, frame_count, last_frame, missing_frame_numbers}`), `frames` (`{uid, frame_number, captured_local, precision, offset, lens, caption, location_name, address, city, state, has_position}` each, in frame order), `alignment` (`{negative_id, frame_number}` per sequenced negative, in sequence order; `frame_number` null for no match) and `linked` (the roll is already linked to this Frame log roll). Carries no `run_id`. |
| `metadata_values` | The catalog answer to `metadata values`. Carries `field` and `values` (most-recently-used first), plus `film_kinds` (stock name to `colour`/`monochrome`) when `field` is `film`. |
| `crop_suggested` | The answer to `edit suggest-crop`. Carries `negative_id`, `rect` (`{x, y, width, height}` on the full uncropped display canvas, or `null` exactly when `refused` is set), `canvas_width`, `canvas_height`, `preset` (the ratio fitted, or `null` when unconstrained) and `refused` (a refusal token or `null`). Carries no `run_id`. |
| `edit_recorded` | A rotate or flip op was recorded for one negative. Carries `negative_id`, `edit`, `rotation_quarter_turns`, `flipped_horizontally`, `fine_rotation_deg`, the net `crop` report (`{width, height, tilt_deg, preset}` plus an optional `source: "auto"`, or `null`), and `preview_path`. |
| `negative_deleted` | A negative was deleted by `edit delete`. Carries `negative_id` and `output`. |
| `region_rendered` | A display-space region of one negative's published TIFF was rendered at 1:1 by `edit render-region`. Carries `negative_id`, `path`, `x`, `y`, `width`, and `height`. Carries no `run_id`. |
| `preview_rendered` | A negative's whole display image was rendered by `edit render-preview` in the requested display mode, downscaled like the cached preview. Carries `negative_id`, `path`, `width`, and `height`. Carries no `run_id`. |
| `export_done` | One negative's edits were applied and written to the export folder. Carries `negative_id`, `output`, `width`, and `height`. |
| `rig_created` | A rig profile was created. Carries `profile`. |
| `rig_list` | The rig profile list. Carries `profiles`. |
| `rig_deleted` | A rig profile was deleted. Carries `profile_id`. |
| `rig_progress` | A long `rig create` is progressing. Carries `phase`, `completed`, `total`. Carries no `run_id`. |
| `flat_field_reference_set` | A roll's bare-light reference was attached. Carries `roll_id`, `source_name`, `reference_width`, `reference_height`, `rig_profile_id`, `locked`. |
| `grid_created` | A grid configuration preset was created. Carries `profile`. |
| `grid_list` | The grid configuration preset list. Carries `profiles`. |
| `grid_deleted` | A grid configuration preset was deleted. Carries `profile_id`. |
| `spots_reported` | A negative's spot set was reported by `edit detect-spots`, `edit spots`, or `edit list-spots`: display-space rects (the app converts nothing), `found` before the cap, `preview_path` null for the pure query. Carries no `run_id`. |
| `warning` | A non-fatal condition, identified by a stable code. |
| `error` | A fatal condition, identified by a stable code. |
| `finished` | The command ended. Carries final status and exit status. |

The pipeline step carried by `progress` is one of `decode`, `write_tiff`,
`add_metadata` (the prepare stage) or `load`, `detect`, `match`, `solve`,
`warp`, `blend`, `normalize`, `write_stitched` (the stitch stage). `stage`
defaults to `prepare` and is `stitch` only during the stitch stage of
`stitch` or `run`.

`probe_result` carries `catalogue` (the full input folder's `.nef` filenames
in canonical order — section 3.3 — regardless of whether `--files` was
given), `warnings` (the stable codes of any `warning` events emitted during
this probe, as a convenience rollup), and `groups` (present only when
`--files` was given and validated: the selection's filenames in canonical
order, chunked into `across * down`-sized negatives; empty otherwise).

When `--out` is also given alongside a validated `--files` selection,
`probe_result` additionally carries `output_conflicts` (output filenames
that already exist and would be replaced by a matching rerun — the
confirmation list section 3.6 requires before `convert --overwrite`),
`estimated_required_bytes` (the section 3.9 disk estimate for this run), and
`available_bytes` (free space on the output volume at probe time). All three
are absent (`output_conflicts` empty, the byte fields `null`) when `--out`
was not given.

When `--roll` is also given alongside a validated `--files` selection,
`probe_result` additionally carries `roll_overlap` — an array of
`{negative_id, expected_output, run_id, overlapping_sources, group_index}`
describing which of *this* selection's prospective groups collide with
negatives already in the roll.

Parallel completion order need not match source order. The UI derives overall
progress from counts, never from the largest source index seen.

`progress` may report decoded or staged work. If a group fails or is
cancelled, it emits no `item_done` events for that group's staged files.

`roll_list` carries `rolls`, an array of `{path, status, reason, roll_id,
roll_name, negative_count, film, format}`. `status` is `"ok"` or
`"unreadable"`. `reason` is `{code, message}` for an unreadable roll and
null otherwise; the remaining fields are null when unreadable.
`negative_count` is the number of negatives in the roll. `film` is the
roll's film-stock string (the roll-level `film` metadata) and `format` its
setup format (`roll set-setup --format`); each is also null when unset.

### Cancellation

The app requests cancellation with SIGTERM. The CLI stops submitting new
frames, lets frames already running finish their current step, discards the
negative in progress along with its staging directory, and leaves every
already-published negative in place. It then records the manifest as
`cancelled` and ends the stream with an `error` carrying `CANCELLED`,
followed by `finished` with status `cancelled` and `exit_status` 143.

A cancelled negative emits no `group_failed`: it was abandoned, not failed,
and a rerun will convert it normally. Swift treats a user-requested
cancellation as cancelled whether the helper exits 143 or is reported as
terminated by signal 15. A forced termination after the grace period cannot
clean files, update the manifest, or emit a final event; the next `probe`
or `convert` detects the manifest left as `running`, removes that run's
staging directories, and reruns the incomplete negative.

### Stable error and warning codes

| Code | Meaning |
| --- | --- |
| `NO_FILES` | No `.nef` files, or none selected |
| `NON_CONTIGUOUS_SELECTION` | Selection has a gap in canonical order |
| `NOT_DIVISIBLE` | Selected count not divisible by the batch's shots per negative |
| `INVALID_PER_NEGATIVE` | Shots per negative outside 1–12 |
| `INVALID_GRID` | A well-formed `--grid AxD` whose shape breaks `min(across, down) <= 2` (every cell must show rebate) or the 12-scan cap |
| `MISSING_CAPTURE_TIME` | A catalogue file has no usable capture timestamp |
| `FILENAME_SORT_USED` | Warning: whole catalogue fell back to filename order |
| `UNSUPPORTED_RAW` | LibRaw cannot read the file, typically HE/HE\* |
| `CAPTURE_METADATA_MISSING` | A required EXIF tag is absent |
| `CAPTURE_SETTINGS_DIFFER` | Exposure, white balance, lens, or orientation varies |
| `UNREADABLE_RAW` | File exists but could not be decoded |
| `OUTPUT_SAME_AS_INPUT` | Output folder resolves to the input folder |
| `OUTPUT_NOT_WRITABLE` | Cannot write to the output folder |
| `OUTPUT_NOT_EMPTY` | Nonempty folder with no valid manifest |
| `OUTPUT_CONFLICT` | Existing outputs and no `--overwrite` |
| `INSUFFICIENT_DISK` | Free space below the section 3.9 estimate |
| `INSUFFICIENT_MEMORY` | Explicit `--jobs` exceeds the memory budget |
| `BAD_MANIFEST` | Manifest unreadable or fails its schema |
| `MANIFEST_MISMATCH` | Work manifest valid but its run parameters differ |
| `ICC_PROFILE_INVALID` | Bundled profile missing or wrong SHA-256 |
| `TIFF_WRITE_FAILED` | A TIFF or metadata write failed |
| `CANCELLED` | Cooperative user cancellation |
| `WORK_SAME_AS_OUTPUT` | `--work` resolves to `--out` or `--roll` |
| `WORK_MANIFEST_UNUSABLE` | Work manifest is `running`/`cancelled`, or `partial` without `--allow-partial` |
| `INTERMEDIATE_MISSING` | An intermediate named by the work manifest is absent |
| `INTERMEDIATE_CHANGED` | An intermediate's size or SHA-256 differs from the work manifest |
| `STITCH_INSUFFICIENT_MATCHES` | A pair fell below the inlier count or ratio gate |
| `STITCH_UNDERCONSTRAINED` | The pair graph is disconnected; a frame cannot be placed |
| `STITCH_RESIDUAL_TOO_HIGH` | A residual or overlap gate was exceeded |
| `STITCH_OUTPUT_TOO_LARGE` | Estimated stitched file exceeds 3.5 GiB |
| `STITCH_FAILED` | Any other failure while stitching one negative |
| `STITCH_SCALE_DRIFT` | Warning: similarity fit's scale left `SCALE_DRIFT_WARN` |
| `STITCH_GAIN_DRIFT` | Warning: a frame's solved photometric gain left `GAIN_DRIFT_WARN` from unity |
| `STITCH_LAYOUT_UNEXPECTED` | Warning: solved layout is not strip-shaped (strips), or does not match the declared grid / is not a regular grid (grids) |
| `STITCH_REBATE_CHECK_FAILED` | Warning: rebate edges not collinear, or not found |
| `STITCH_CLAHE_FALLBACK_USED` | Warning: retrying registration with CLAHE after `STITCH_UNDERCONSTRAINED` or `STITCH_RESIDUAL_TOO_HIGH`; emitted a second time when that retry fails too and a last pass runs CLAHE on a log-encoded detection image |
| `OUTPUT_DIMENSIONS_LARGE` | Warning: a canvas dimension exceeds 30,000 px |
| `ROLL_NOT_FOUND` | `--roll` is not a registered roll, or a listed roll's folder is gone |
| `ROLL_MANIFEST_UNSUPPORTED` | Roll record is not `manifest_format_version: 10` |
| `ROLL_EXISTS` | `roll init` or `roll rename` could not find a free folder name |
| `ROLL_RENAME_FAILED` | `roll rename`'s folder move failed; neither the folder nor the manifest changed |
| `ROLL_INVARIANT_MISMATCH` | Run parameters differ from the roll's invariants |
| `OUTPUT_MODIFIED_EXTERNALLY` | A published TIFF's hash differs from the manifest at apply time |
| `METADATA_WRITE_FAILED` | Reserved (see below) |
| `ORPHAN_FILE_NOT_REMOVED` | Warning: a removed covered negative's TIFF could not be deleted |
| `NEGATIVE_NOT_FOUND` | The named `negative_id` does not exist, or has not been stitched |
| `INVALID_EDIT` | An `edit` subcommand got a direction or argument it does not accept |
| `FRAMELOG_NO_TOKEN` | `NEGATIVE_SPACE_FRAMELOG_TOKEN` is unset or empty |
| `FRAMELOG_UNAUTHORIZED` | The Frame log API answered 401 or 403 (token missing, bad, or revoked) |
| `FRAMELOG_NOT_FOUND` | The Frame log API answered 404 (no such roll) |
| `FRAMELOG_RATE_LIMITED` | The Frame log API answered 429; the message names `Retry-After` when given |
| `FRAMELOG_UNREACHABLE` | DNS, connection, TLS, or timeout failure reaching the Frame log API |
| `REPLACE_TARGET_NOT_FOUND` | `stitch --replaces` named a `negative_id` the roll does not hold |
| `REPLACE_REQUIRES_SINGLE_NEGATIVE` | `stitch --replaces` / `--sequence-as` was given a work folder with more than one negative |
| `FRAMELOG_BAD_RESPONSE` | Any other HTTP status, a non-JSON body, a missing required field, or `apiVersion` other than 1 |
| `INVALID_METADATA` | A `metadata` subcommand got an unknown field, a non-`YYYY-MM-DD` date, or a malformed payload |
| `EXPORT_FAILED` | Writing one negative's export failed |
| `JXL_ENCODER_UNAVAILABLE` | libjxl could not be reached from the export process — a packaging failure, not a user error; the whole export stops |
| `CAMERA_MATRIX_MISSING` | A colour roll's manifest predates the `camera_color` block; the export is refused (a mono roll is not) |
| `CAMERA_MATRIX_CONFLICT` | Warning: a later stitch run's source reports a different camera colour matrix than the roll's frozen one; the frozen value is kept |
| `PREVIEW_FAILED` | Warning: a preview could not be generated or rotated; the edit itself was kept |
| `RIG_PROFILE_NOT_FOUND` | No rig profile with the given id |
| `RIG_PROFILE_EXISTS` | A rig profile with that name already exists |
| `RIG_PROFILE_IN_USE` | The profile is locked into a roll's stitch invariants and cannot be deleted |
| `FLATFIELD_REFERENCE_LOCKED` | The roll's flat-field reference is locked and cannot be replaced |
| `FLATFIELD_REFERENCE_RIG_CONFLICT` | Warning: the run's rig profile differs from the one the roll's flat-field reference was decoded with |
| `GRID_PROFILE_NOT_FOUND` | No grid configuration preset with the given id |
| `GRID_PROFILE_EXISTS` | A grid configuration preset with that name already exists |
| `FLATFIELD_GAIN_MAP_MISSING` | The roll's gain-map `.npz` is missing or corrupt |
| `FLATFIELD_ASPECT_MISMATCH` | Warning: the reference's aspect ratio differs from the frames' by more than 1% |
| `FLATFIELD_HIGHLIGHT_CLIPPED` | Warning: the correction pushed more than 0.1% of a frame's pixels past full scale |
| `GEOMETRY_INSUFFICIENT_FRAMES` | Too few usable calibration frames |
| `GEOMETRY_BOARD_NOT_DETECTED` | The calibration board was not detected in the first frame |
| `GEOMETRY_FRAME_SIZE_MISMATCH` | The profile was fitted at other frame dimensions |
| `GEOMETRY_FIT_REJECTED` | Warning: the distortion fit did not clear its acceptance gates; it is not applied |
| `GEOMETRY_MAGNITUDE_SUSPECT` | Warning: the fitted distortion is outside the expected 0.03–0.2% band; it is applied |
| `GEOMETRY_FEW_FRAMES` | Warning: under 16 calibration frames |
| `CHROMATIC_FIT_REJECTED` | Warning: the CA fit did not clear its acceptance gates; it is not applied |
| `SCAN_CLIPPED` | Warning: more than 1% of one channel's pixels decoded at or above sensor white; their highlights are clipped and no reconstruction is attempted |
| `NORMALIZE_DEGENERATE_BOUNDS` | The bounds meters produced a degenerate (non-finite or zero-span) bound; the negative fails |
| `NORMALIZE_HEADROOM_CLIPPED` | Warning: the encode's headroom clipped more than 0.1% of one channel's pixels; the headroom constants are likely too tight |
| `NORMALIZE_FILM_EXTENT_WITHHELD` | Informational: the film-extent pass withheld a non-film border band (likely the negative carrier) from the metering; the message names the four insets in canvas pixels. The published pixels are never cropped |
| `NORMALIZE_FILM_EXTENT_EXCESSIVE` | Warning: the withheld border band kept less than half of the analysis region — the frame is unusual, and the user should look at what the metering region is on |
| `AUTO_CROP_NO_FORMAT` | Warning: the roll's Auto-crop is on but no film format is set; nothing is seeded (once per run) |
| `COMPOSE_ARTIFACT_STALE` | Warning: a group's compose artifact (`stitch --compose-only`) no longer matches the stitch's inputs, or could not be read; the group is recomputed in full and the result is unaffected |
| `FILM_BASE_CHANGED` | The roll's film-base or flat-field reference changed between a negative's compose and its publish, so the composed pixels no longer match the roll. Raised inside the publish transaction of a negative's first-publish lock check: the publish is rolled back, the negative is recorded `failed` with this code and no TIFF is left behind |
| `AUTO_CROP_FAILED` | Warning: the auto-crop detector raised on one negative; the negative was published without a new automatic crop (a refusal is not a failure: it is only recorded in the evidence block) |
| `TONE_METERING_UNAVAILABLE` | Warning: `--auto-density` was requested but the negative's `normalization` record is missing or incomplete; the op still records with the explicitly-given or neutral value |
| `FILM_KIND_REQUIRED` | The roll has no `film.kind`; create a new roll with `--film-kind` |
| `FILM_BASE_REQUIRED` | The roll has no film-base reference; `run`/`stitch` refuse before any pixel work |
| `FILM_BASE_LOCKED` | The roll's film-base reference is locked (its first negative was converted) and cannot be replaced |
| `FILM_BASE_NOT_FOUND` | No flat film-base region was found in the base frame |
| `FILM_BASE_TOO_SMALL` | The chosen flat population is below the area or cell floor |
| `FILM_BASE_CLIPPED` | The base frame's rebate is sensor-clipped |
| `FILM_BASE_TOO_DARK` | A channel's median inside the rebate is below the per-channel floor |
| `FILM_BASE_AMBIGUOUS` | Two large flat populations of different density; the frame is refused rather than guessed at |
| `ROLL_PREDATES_FILM_BASE` | This roll was stitched before film-base anchoring and cannot take new negatives or a base frame |
| `FILM_BASE_CAMERA_CONFLICT` | Warning: the base frame's EXIF camera model differs from the roll's; the measurement may still be fine |
| `FILM_BASE_EXPOSURE_MISMATCH` | Warning: a negative's EXIF shutter/aperture/ISO differs from the base frame's; it gets no highlight-lock correction |
| `SPOT_LIMIT_REACHED` | Warning: the spot detector found more than 500 proposals on a negative and kept the highest-scoring 500; the remedy is a lower `--sensitivity` |
| `SPOTS_STALE` | Warning: the negative's spot set was detected against a canvas a re-stitch has replaced; it repairs nothing and needs re-detecting |
| `LIBRARY_DB_UNSUPPORTED` | The library database sits at a migration revision this helper does not know — written by a newer Negative Space |
| `INTERNAL_ERROR` | An unexpected exception reached the top of a command; the message names it. Bug-report material |

## Exit status

- `0`: complete success.
- `1`: validation, conversion, or partial-run failure.
- `2`: invalid command usage.
- `143`: cooperative user cancellation, matching 128 + SIGTERM.

The event stream, not message text, is the app's machine-readable interface.
