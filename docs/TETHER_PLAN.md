# Tethered capture: shooting a roll from the copy stand

Today a roll starts as a folder of NEFs the user shot by hand and later
points Add Scans at. This plan puts the camera on a USB tether and turns
the copy stand into one continuous workflow:

1. **The Z f is driven from the app** over ImageCaptureCore's raw PTP
   passthrough. By default a frame goes into the camera's memory buffer, not
   onto a card, and lands on disk under a name the app gives it.
2. **One key press captures a whole negative.** The user sets the grid
   (Across × Down, from the same presets Add Scans uses) and a shot interval
   (a dropdown, default 4 s). Space starts the negative; the app fires
   `across × down` frames, one per interval, while the user moves the film.
   A mini-view of the grid fills in cell by cell.
3. **The roll's base frame is shot through the tether** and attached with
   the existing `roll set-base-frame` before the first negative
   (docs/REBATE_ANCHORING.md). This is the "base analysis image": it is
   already the roll's thin-end clipping reference (§6.2).
4. **Every frame is checked for clipping and focus** as it lands. The checks
   are advisory and never block a shot.
5. **A negative starts processing the moment its last frame lands**, in the
   background, while the user captures the next one. Its RAW decoding and an
   alignment check run straight away, alongside other negatives', so a
   negative that won't align is flagged while it is still on the stand. Its
   composite then runs alongside the roll's other negatives', but it
   publishes only after every earlier negative has (§0.6), and the backlog is
   allowed to build (§4.6).
6. **Whole-roll analyses** that would otherwise churn on every negative are
   deferred to the end of the session and run once (§5).

This plan follows the conventions of `docs/REBATE_ANCHORING.md` and
`docs/ROLL_HIGHLIGHT_LOCK.md`: numbered chunks, each independently green;
every constant in exactly one module; and **no threshold pinned without a
measurement the user has approved** — with one exception the user chose: the
capture warnings ship with provisional thresholds, labelled unmeasured, and
are tuned by use (§6.5).

It changes the event protocol from version 21 to **22** (§7).

**What this does not change.** The `run`/`stitch` pipeline and everything it
publishes; the grid rules (`min(across, down) <= 2`, the 12-scan cap); the
roll invariants; the base-frame state machine; and Add Scans, which keeps
working for folders shot without a tether. A capture folder is an ordinary
input folder — Add Scans can open it too.

---

## 0. Why this shape

### 0.1 What the probe measured

Every design decision below rests on runs of `mac/Tools/TetherProbe.swift`
(commit `e7affbc`) against the user's Z f, firmware V2.00, on 2026-09-11. The
probe is a throwaway; its findings are the durable part.

| Question | Measured answer |
|---|---|
| Can ImageCaptureCore see and open the camera? | Yes over USB (`ICTransportTypeUSB`). In the camera's mass storage mode it appears as `ICTransportTypeMassStorage` and cannot be driven: PTP commands go unanswered. |
| Does `ICCameraDevice.requestTakePicture()` fire? | **No.** The user confirmed nothing happened. The camera advertises `canTakePicture`, yet `tetheredCaptureEnabled` reads `false`. |
| Does the raw PTP passthrough work? | Yes. `requestSendPTPCommand(_:outData:completion:)` answered `GetDeviceInfo` with `0x2001 OK` and a 577-byte dataset listing 118 operations, 26 events, 21 properties. |
| Which releases fire? | `InitiateCapture` (`0x100E`) and Nikon `InitiateCaptureRecInMedia` (`0x9207`, media 0) write to the cards. Nikon `InitiateCaptureRecInSdram` (`0x90C0`) writes **nothing to either card**. Every release command answered in 6–17 ms. |
| When is the exposure over? | Nikon `DeviceReady` (`0x90C8`) answers busy (`0x2019`) right after the release and OK again 0.55 s later at 1/2 s (EXIF-confirmed). On two earlier shots it was 0.28 s, with the camera last read at 1/8 s. It tracks the exposure. |
| How does a card shot announce itself? | Two `ObjectAdded` (`0x4002`) events, one per slot (the second slot is set to backup), then `CaptureComplete` (`0x400D`), pushed through `ptpEventHandler` about 1.3 s after the release. |
| How does a buffer shot announce itself? | Unreliably. `ObjectAddedInSdram` (`0xC101`) is **queued** in Nikon's `CheckEvent` (`0x90C7`) queue, never pushed, and no `CaptureComplete` follows. The queue was polled after two of the three buffer shots: once the event came at 1.1 s; once it did not come within 8 s and only turned up when a later session read the queue. |
| Can a buffer frame be found without the event? | Yes. Buffer frames take handles `0x0B000001`, `0x0B000002`, … Asking `GetObjectInfo` of each handle found the third shot's frame 1.14 s after release. Buffer frames never appear in `GetObjectHandles` or in ImageCaptureCore's catalog. |
| Download | `GetObject` (`0x1009`): 25 MB NEF in 0.55 s (≈45 MB/s — the link negotiated USB 2, 480 Mb/s). exiftool reads it as a valid lossless `NIKON Z f` NEF. |
| Release → file on disk | **1.7 s** from the buffer, **2.2 s** from a card, both at a 1/2 s exposure. |
| Does a download clear the buffer? | Yes: afterwards the handle answers `0x2009 Invalid object handle`, and numbering restarts at `0x0B000001` once the buffer is empty. |
| Are undownloaded buffer frames kept? | Yes, across sessions: a frame shot at 12:25:00 was still there and downloadable at 12:31. |
| What is a buffer frame called? | Always `DSC_0000.NEF`, on storage `0x00000000`. |
| Two slots | Each card shot is written to both. The two copies have **identical sensor data**; only the Nikon `MemoryCardNumber` tag differs. |
| Nikon's event queue | Read-once, and it holds every event since the camera was switched on, including `ObjectAdded` for frames downloaded long ago. |
| Can exposure settings be read? | Yes, through `GetDevicePropValue` (`0x1015`): program, shutter, aperture, ISO, WB, focus mode. A shutter-speed change was pushed as `DevicePropChanged` (`0x4006`) for `0x500D`. |
| Recording media (`0xD10B`) | Settable; allowed values `[0, 1, 2]`; reads 0 (card). A `DevicePropChanged` for it fires around **every** buffer capture — it is not a user settings change. |
| ImageCaptureCore's `didAdd` | Fires for card shots, but every new item reads `wasAddedAfterContentCatalogCompleted == false`. Never fires for buffer frames. |
| First connection after plugging in | The content catalog took 73 s for 2,343 card files, and the first PTP reply waited 24 s behind it. Later sessions: catalog ≈0.2 s, `GetDeviceInfo` 5 ms. |

### 0.2 Swift owns the camera; Python still owns every decision

ARCHITECTURE.md §3's rule is that Python owns every decision and Swift owns
no logic. That rule survives, with one boundary stated explicitly.

The camera is reachable only through ImageCaptureCore, a macOS framework the
frozen CLI cannot load. So **device I/O is Swift's**: discovering the camera,
sending PTP, finding and downloading the frame, writing the file, and timing
the sequence. Everything that *judges* stays in the CLI: grouping and
validation (`probe`, `run`), the base frame's gates (`roll set-base-frame`),
clipping and focus verdicts (`capture analyze`, §6), stitching, and every roll
record write.

Two things Swift does decide, because it must:

- **The file name.** The camera names every buffer frame `DSC_0000.NEF`, so
  someone has to; the rule lives in exactly one Swift type (§2.6).
- **The number of shots**, `across × down`. `ConfigurationModel` already
  computes that product; its validity still comes back from the CLI
  (`grid create`, `probe`, and `run` all refuse `INVALID_GRID`).

### 0.3 ImageCaptureCore and raw PTP

libgphoto2 was the other serious route. It would put capture in the CLI, but
it `dlopen`s its camera and port drivers from build-time paths — the hardest
thing to carry through PyInstaller and ad-hoc signing — and it has to fight
macOS's `ptpcamerad` for the device. The probe removed its one advantage:
ImageCaptureCore's PTP passthrough reads and sets properties and sends Nikon's
vendor release operations, which is everything libgphoto2 offered that this
feature needs. Nikon's own SDK is registration-gated C++ for the same
capability. Both are rejected (§10).

### 0.4 The camera's buffer by default

A buffer capture writes nothing to the cards. At 25 MB per frame written to
both slots, a 36-negative roll shot 3×2 puts about 10.8 GB on the cards for
nothing; the buffer route avoids that and lands the file 0.5 s sooner.

The cost is the card as a safety net: if USB drops between a release and its
download, that frame exists only in the camera's memory. The design absorbs
it rather than hides it — **a cell fills only when its file is on disk**, a
leftover buffer frame is offered back on reconnect (§2.5), and retaking a cell
is an ordinary action (§3.2). Card recording stays available as a setting
(§2.3) for anyone who wants the second copy.

### 0.5 A timed sequence per negative

The user presses Space once per negative; the app fires every cell. The
operator's only job is positioning the film, so the app has to say two things
clearly: **when it is safe to move** (the exposure is over) and **when to hold
still** (a release is coming). §3.2 and §3.3 define both.

The interval is measured **from the end of the exposure**, not from the
release. The operator's time to move starts when the shutter closes; measuring
from the release would let a long exposure eat into it (at 1/2 s, a "4 s"
interval would leave 3.5 s). The exposure's end is observable: `DeviceReady`
returning OK (§0.1).

### 0.6 Decode and compose in parallel, publish one at a time

`run` is two stages, and they differ in the one way that matters here.
`prepare` decodes a negative's RAWs, applies the flat field and writes
intermediates into its own work folder; it never reads or writes the roll
record. `stitch --work` registers, composites and publishes into the roll, and
writes the record. So the queue splits the same way (§4.1): a negative's
`prepare` starts the moment its last frame lands, alongside any others still
preparing.

The stitch itself splits again, along the line the roll draws
([`PARALLEL_STITCH_PLAN.md`](PARALLEL_STITCH_PLAN.md)). Registration, warp,
blend and metering (about 16 s of a 25 s stitch) read only the work folder and
the roll's film base. They run as **compose** (`stitch --compose-only`), several
at once, and leave a compose artifact beside the work folder. The clamp, the
normalize, the encode, the TIFF write and the record (about 6 s) are the
**commit**. They depend on which negatives are already published, so commits
of one roll run one at a time, in capture order, each against a roll loaded
inside the publish lock (§4.3). The published result is what serial stitches
would have produced.

Those four things were why stitches used to be strictly serial. Each is now
handled, not avoided:

- **The record is not one of them.** Every roll write is a short transaction
  against fresh state
  ([`TRANSACTIONAL_WRITES_PLAN.md`](TRANSACTIONAL_WRITES_PLAN.md)): it takes
  the database write lock, reloads the roll, and applies only its own change.
  `_persist` copies in only this run's own records, run and roll fields, so
  one stitch cannot delete what another published or cascade away those
  negatives' edits.
- **Cleanup assumes a single live publisher.** Recovery cleanup treats every
  staging directory under the roll as stale, whichever run made it. That is
  safe only while no other publish section runs, which the publish lock (or the
  exclusive roll lock) guarantees; a commit removes its own staging directory
  before it releases the lock.
- **Names, negative ids and the clamp's reference negatives** are order
  dependent. The commit loads the roll inside the publish lock, so they come
  from exactly the negatives published before it, as in a serial run.
- **Memory is budgeted per process**: each sizes itself to half of physical
  RAM without knowing about the others. Compose peaks about 9 GiB for a
  3-frame negative, so the concurrency is the user's setting, 1–4, default 2
  (§4.1), not something the app derives.

What stays serial is the publish section (§4.3), and nothing else writes the
roll while any stitch runs (§4.2); the CLI enforces that with locks instead of
trusting the app. A commit stage can still fall behind capture, and that is
accepted: the user does not mind stitching finishing after scanning does. What
the user does mind is finding out late that a negative cannot be stitched, so
the alignment gates run early instead, outside the queue (§4.1).

### 0.7 Whole-roll analyses

Most of the roll-level state already behaves well when negatives arrive one
at a time: the film kind is fixed at `roll init`, the base frame locks at the
first publish, the camera colour matrix is seeded once, and the sequence is
recomputed on every record write. One does not: the **highlight lock** is
recomputed after every stitch and, whenever it changes, forces a re-render of
**every** completed negative's preview. Stitching per negative would turn one
render pass into roughly n²/2 renders over a session, with earlier negatives
visibly changing colour mid-session. §5 has the full inventory; §4.4 defers
that one refresh to the end of the session.

### 0.8 Ordering

- **T-2 (the roll lock) and T-3 (deferred refresh) land before T-5 (the
  queue)**, because the queue is only safe with both.
- **T-1 (camera layer) lands before T-4 (the Capture tab).**

### 0.9 Live view, measured

Runs of `TetherProbe.swift --liveview` against the same Z f on 2026-09-13,
for `docs/FOCUS_ASSIST_PLAN.md`. Nothing above depends on them.

| Question | Measured answer |
|---|---|
| Does `StartLiveView` (`0x9201`) work? | Yes: OK in under 0.1 s, `DeviceReady` OK at once, `LiveViewStatus` (`0xD1A2`) 0 → 1, `LiveViewProhibitCondition` (`0xD1A4`) 0. One attempt answered `0xA004` (Invalid status) after waiting 25 s behind the first connection's card catalog; it did not recur in three later runs. |
| Can the zoom be set? | **No.** `LiveViewImageZoomRatio` (`0xD1A3`) answers `0x200A` (property not supported) to get, set and describe. No property in `0xD1A0`–`0xD1FF` is advertised in DeviceInfo, though `0xD1A2` and `0xD1A4` read fine. |
| Do the body's controls work while PTP runs live view? | Yes: the magnify button stepped the zoom during a run, and the frames followed. |
| What does `GetLiveViewImage` (`0x9203`) return? | A 384-byte header, then a **640×424 JPEG at every zoom step**, 49–72 KB. Median fetch 4.8 ms; no failed fetch in about 13,700. |
| What is in the header? | Big-endian: bytes 4–7 JPEG length, 8–11 frame size (640, 424), 12–15 sensor size (6048, 4032), 16–19 the **sensor area shown**, 20–23 its centre (3024, 2016 unmoved). Bytes 24–31 are non-zero only unmagnified; not decoded. |
| What does each magnify step show? | 6048, 2048, 1024, 512 and 256 sensor px across: 0.11, 0.31, 0.63, **1.25** and 2.5 frame px per sensor px. Grain is visible at 512 and 256; 256 only enlarges it, and its JPEG shrinks to 49 KB. |
| How fast does the camera refresh? | **30 fps**: 1,200 distinct frames in 40 s out of 6,631 fetches; the rest were repeats. |
| Does `GetLiveViewImageEx` (`0x9428`) give more? | No: the same 640×424 JPEG behind a 1024-byte header, with the same fields at other offsets (12–15 JPEG length, 16–19 sensor, 20–23 area, 24–27 centre, 28–31 frame size). |
| Does a sharpness score find focus? | Yes, at the 512 px step: mean squared Laplacian over the centre half of the grey frame read about 2.4 clearly out of focus, and peaked at 15.5 and 16.1 on two passes through focus. It stays above half its peak for about 1 s of normal turning. The operator's final by-eye setting scored 84% of the peak. |

---

## 1. A session, end to end

```
Capture tab, roll selected
  │
  ├─ setup: film kind (from roll) · rig profile (optional) · grid preset
  │         · interval (default 4 s) · destination (buffer | card, Settings)
  │
  ├─ connect ── TetherCamera: find → open → GetDeviceInfo → required ops present?
  │             → drain CheckEvent → scan the buffer (leftovers? §2.5)
  │             → snapshot exposure (program, shutter, aperture, ISO, WB, focus)
  │
  ├─ bare-light reference (only if the roll has none attached)
  │     film out, light only → "Shoot bare-light reference"
  │     → release → download → roll set-flatfield-reference --frame FILE [--rig ID]
  │     → same f-stop as the scans; shutter/ISO may differ
  │
  ├─ base frame (only if the roll has none attached)
  │     user frames a piece of leader → "Shoot base frame"
  │     → release → download → roll set-base-frame --frame FILE
  │     → gates pass: attached   |   gates fail: message, shoot again
  │
  ├─ negative loop ──────────────────────────────────────────────────────────┐
  │     Space → sequence of across×down cells (§3.2)                         │
  │       each cell: countdown → release → exposure over → move cue           │
  │                 → frame found → downloaded → file on disk → cell fills   │
  │                 → capture analyze (async, §6) → badges                   │
  │     last cell lands → negative complete → prepare → check (§4.1)         │
  │     user advances the film ──────────────────────────────────────────────┘
  │
  │   meanwhile, StitchQueueModel: prepares and checks in parallel,
  │   composes in parallel, then one commit per roll at a time, in capture
  │   order
  │
  └─ End session → wait for the queue → roll refresh (§4.4) → session summary
```

---

## 2. The camera layer (Swift)

### 2.1 Connection states

`TetherCamera` is an actor wrapping `ICDeviceBrowser` and one
`ICCameraDevice`. Its state is what the Capture tab shows:

| State | Meaning | Shown to the user |
|---|---|---|
| `absent` | Browsing not started | "Plug the camera in over USB, switch it on, then click Connect." |
| `searching` | User clicked Connect; browser running, no device yet | "Waiting for the camera…" |
| `massStorage` | Found as `ICTransportTypeMassStorage` | "The camera is connected as a disk. Set its USB mode to PTP." |
| `unavailable` | The session would not open | "Another app is using the camera. Quit Photos or Image Capture." |
| `preparing` | Session open, waiting on the first PTP reply | "Preparing the camera — the first connection after plugging in can take a minute." |
| `unsupported` | `GetDeviceInfo` lacks an operation this plan needs | "This camera doesn't support tethered capture." (v1 is tested on the Z f only) |
| `ready` | Idle, able to release | "Ready." |
| `busy` | A release or download is in flight | "Busy." |
| `lost` | The device disappeared mid-session | §2.5 |

Connection is **manual**: the user plugs in and powers on the camera, then
clicks **Connect** in the Camera section. `ICDeviceBrowser` does not start at
launch. After Connect, the browser stays running so unplug/replug can recover
without another click; **Retry** appears on error states, **Disconnect** while
a session is open.

`CaptureSessionModel` installs a handler on `TetherCamera` so state and exposure
updates reach the UI as the async connect completes — a one-shot snapshot at
tab appear is not enough.

`preparing` exists because of §0.1's first-connection figure: the first PTP
reply waited 24 s behind the card catalog. Space is disabled until
`GetDeviceInfo` has answered.

The required operations are `0x1008`, `0x1009`, `0x1015`, `0x90C7`, `0x90C8`,
and the destination's release (`0x90C0` for the buffer, `0x9207` for card).

### 2.2 PTP primitives

`PTP.swift` holds the container framing and dataset decoders the probe proved
out. Everything goes through `requestSendPTPCommand(_:outData:completion:)`,
one transaction at a time.

| Opcode | Name | Used for |
|---|---|---|
| `0x1001` | GetDeviceInfo | Required-operation check at connect |
| `0x1004` / `0x1005` | GetStorageIDs / GetStorageInfo | Card mode: which storage is slot 1 |
| `0x1008` | GetObjectInfo | Buffer handle scan; file size and capture date before download |
| `0x1009` | GetObject | Download |
| `0x1015` | GetDevicePropValue | Exposure snapshot |
| `0x90C7` | Nikon CheckEvent | Draining the queue; a hint that a buffer frame exists |
| `0x90C8` | Nikon DeviceReady | End of exposure |
| `0x90C0` | Nikon InitiateCaptureRecInSdram | Buffer release, param `0xFFFFFFFF` (no autofocus) |
| `0x9207` | Nikon InitiateCaptureRecInMedia | Card release, params `0xFFFFFFFF, 0` |
| `0x90C3` | Nikon DelImageSDRAM | Discarding a leftover buffer frame the user rejected (§2.5) |

`0x90C3` is the only opcode here the probe did not exercise; T-1 verifies it
before anything calls it.

### 2.3 Releasing and finding one frame

**Buffer mode** (the default), in order:

1. **Before the first release of a negative**, drain `CheckEvent` until it
   returns no events. The queue is read-once and holds history (§0.1).
2. **Scan the buffer**: `GetObjectInfo` on `0x0B000001` through
   `BUFFER_SCAN_LAST` (`0x0B000010`). Before a release the buffer must be
   empty; a leftover is handled by §2.5, never assigned to a cell silently.
3. **Release** with `0x90C0`.
4. **Poll `DeviceReady`** every `READY_POLL_INTERVAL` (50 ms) until it has
   answered busy and then OK. That moment is the end of the exposure: play the
   move cue (§3.3) and start the interval clock (§3.2). If it never returns OK
   within `EXPOSURE_TIMEOUT` (exposure + 10 s), the cell fails.
5. **Poll for the frame** every `FRAME_POLL_INTERVAL` (100 ms): drain
   `CheckEvent` and rescan the buffer. A handle that was not there before the
   release is the frame; `ObjectAddedInSdram` is only a hint that the scan is
   worth doing. If nothing appears within `FRAME_ARRIVAL_TIMEOUT` (10 s), the
   cell fails.
6. **Download**: `GetObjectInfo` for the size, `GetObject`, and check the byte
   count against it. Write to `<name>.NEF.partial`, `fsync`, rename into place.
7. **Confirm the buffer let go**: `GetObjectInfo` on the handle must now fail.
   If it still answers, the cell's file is kept but the sequence pauses — the
   camera is not behaving as measured.
8. The cell fills.

**Card mode**: release with `0x9207` (media 0). Collect `ObjectAdded` pushed
through `ptpEventHandler`, ignoring any handle seen in step 1's drain; wait
for `CaptureComplete`; fetch only the object on the lowest storage ID (slot 1)
— the other slot's copy has identical sensor data (§0.1). Steps 4, 6 and 8
are unchanged.

All the constants above live in `TetherTiming.swift`.

### 2.4 Exposure watch

At connect, `TetherCamera` reads program, shutter, aperture, ISO, WB and focus
mode. The Capture tab shows them, and flags two conditions before Space is
enabled: an exposure program other than Manual, and a focus mode other than
manual focus. The release itself never autofocuses (param `0xFFFFFFFF`), but
an AF body setting can still refocus between shots when touched.

During a session, a `DevicePropChanged` for shutter, aperture, ISO or WB
**pauses the sequence** after the in-flight shot and shows old → new. Resuming
is an explicit choice. `0xD10B` (recording media) and every other vendor
property are ignored — `0xD10B` changes around every buffer capture.

This is a guard for the operator, not the authority. The authority remains the
CLI's: `consistency.py` refuses mixed exposure within a negative's run, and
`FILM_BASE_EXPOSURE_MISMATCH` flags a negative whose exposure differs from the
base frame's. Per-negative runs lose the cross-negative consistency a whole
folder used to get from one `run` (§5); this watch is what gives it back at
capture time.

### 2.5 A dropped connection, and leftovers

If the device disappears mid-sequence, the sequence stops. Cells whose files
are on disk stay filled; the in-flight cell is empty.

On reconnect, and at every connect, the buffer scan (§2.3 step 2) may find
leftovers. Buffer frames survive across sessions (§0.1), so a leftover is
usually the frame a drop cut off, but that cannot be proven. The app shows
each leftover's embedded preview and capture time and offers:

- **Use for cell *k*** — only when exactly one cell of an open negative is
  empty;
- **Save to `_unclaimed/`** — downloaded, kept, attached to nothing;
- **Discard** — `0x90C3`, removing it from the camera's memory. The user
  chooses this; the app never discards on its own.

As built: the app downloads each leftover into `_unclaimed/` as soon as it
finds one, at connect or before a release. Downloading is the only proven way
to read the embedded preview, and it clears the frame from the camera, so the
frame is safe on disk before the user chooses. **Save** leaves that file
where it is, **Use for cell *k*** moves it to the cell's name, and **Discard**
deletes it. Start and Resume stay disabled until every leftover is resolved.

### 2.6 Files on disk

**Where.** A capture base folder, set in Settings, default
`~/Pictures/Negative Space Captures/`, holding one folder per roll named after
the roll's folder. Not inside the roll folder, which holds only published
TIFFs (ARCHITECTURE.md §9). The roll record stores sources by absolute path
and SHA-256, so renaming a roll later does not orphan anything.

**The name.** `<yyyyMMdd-HHmmss>_<cc>.NEF`: the local time of the negative's
first release, then the shot's number within the negative, `01` upward.

- It needs no enumeration of the folder to stay unique.
- It sorts in the order the negatives were shot, which is also the CLI's
  canonical order (capture time, then filename).
- If a name already exists (two negatives started in one second), the file is
  created with `O_EXCL` and the suffix `-2`, `-3`, … is appended to the stamp.

A tethered negative's first frame always ends `_01`, so `stitch`'s plain
first-member-stem rule would publish every negative in a session as
`..._01.tif`. `roll_manifest.allocate_output_name` special-cases this: a
tethered group publishes as `<stamp>_<NN>.tif`, where `NN` runs through the
roll's negatives in the order they are first published (`01`, `02`, …) —
`_tethered_output_stem` in `roll_manifest.py`. Any other source name (Add
Scans, camera-named files) keeps the plain stem rule.

`CaptureNaming.swift` is the only place a capture name is chosen.

---

## 3. The sequence (Swift)

### 3.1 Setup

| Field | Source | Notes |
|---|---|---|
| Roll | Sidebar selection | Locked while capture holds the roll — an open negative, a one-shot, or an unresolved leftover (§4.2) |
| Film kind | `probe --roll` | Required, as for Add Scans |
| Base frame | `probe --roll`'s `film_base` | Required before the first negative; shot here if absent (§1) |
| Bare-light reference | `roll info`'s `flat_field` | Required before the first negative; shot here if absent (§1) |
| Rig profile | `RigModel` | Optional geometry/CA; defaults to the last used, as on Add Scans |
| Grid | `GridModel` presets or Across/Down | The same controls and clamp as Add Scans |
| Interval | Dropdown: 2, 3, 4, 5, 6, 8, 10 s | Default 4 s; last used remembered in `UserDefaults` |
| Destination | Settings: camera buffer or card | Default buffer — nothing is written to the cards |
| Cues | Settings: sound on/off | Default on |

Space is enabled only when the camera is `ready` (§2.1), the exposure checks
pass (§2.4), and every required field is set — the same completeness rule as
`ConfigurationModel.runEnabled`.

### 3.2 The timeline of one negative

With a 1/2 s exposure and the default 4 s interval, from §0.1's measurements:

```
t = 0.00  user starts negative ── initial interval clock starts
t ≈ 1–3   countdown beeps (3, 2, 1)
t ≈ 4.00  release (cell 1) ── higher beep at 0
t ≈ 4.55  exposure over (DeviceReady OK) ── move cue, interval clock starts
t ≈ 5.1   frame found in the buffer
t ≈ 5.7   file on disk ─────────────────── cell 1 fills
t ≈ 5.6–7.6  countdown beeps (3, 2, 1)
t ≈ 8.55  release (cell 2) ── higher beep at 0
…
last cell's file on disk ── negative complete, enqueued for stitching
```

Rules:

- An **initial interval** of the same duration runs before cell 1's release.
- **Resuming a negative always counts down the full interval** before the
  next release — whether resuming from paused or from stopped, and whether
  or not cell 1 has already fired. The operator's decision: a resume is a
  fresh "hold still" warning, not a continuation of a clock that was running
  when they walked away.
- Inter-shot intervals start at the end of the exposure (§0.5).
- **The next release waits for the previous frame's download.** The PTP
  channel runs one transaction at a time and a 25 MB `GetObject` takes 0.55 s;
  a release must never queue behind one. If a slow download pushes past the
  interval, the countdown shows "waiting for download" rather than firing late
  without saying so.
- The last cell has no interval after it.
- **Auto-advance** (Setup toggle "Capture next negative automatically",
  shown for 1×1 grids only, off by default, remembered in `UserDefaults`):
  when a negative completes while the sequence is still running, the next
  negative starts at once — initial countdown, one shot, repeat — until the
  operator pauses (Space) or stops (Esc), or a shot fails. A pause during the
  final shot lets that frame finish and then goes idle rather than rolling on;
  a pause before the shot fires (the countdown at the end of a roll) goes idle
  at once, since the negative auto-advance opened holds nothing to resume.

Keys, active only when the Capture stage has focus and no text field does:

| Key | Idle | During a sequence | Paused | Stopped |
|---|---|---|---|---|
| Space | Start the next negative (the re-scan target's, when one is set, §4.5) | Pause after the in-flight shot | Resume (countdown first) | Resume from cell *k* (countdown first) |
| Delete | — | — | Retake the last filled cell (replaces its file in place) | Retake the last filled cell |
| Esc | Cancel a pending re-scan target | Stop the negative | Stop the negative | — |

Nothing in the app binds a plain Space today (checked: `AppKeyboard.swift` and
every view's `keyboardShortcut`).

A stopped negative keeps its files and is not enqueued. The mini-view offers
**Resume from cell *k*** and **Discard negative**, which moves the files to the
Trash with `NSWorkspace.recycle` — recoverable, like deleting a roll.

### 3.3 Cues

The operator is looking at the film, not the screen, so the cues are audible
first:

- **Move**: a short tick when the exposure ends.
- **Countdown**: a gentle beep at 3, 2 and 1 seconds before the next release,
  then a slightly higher one at 0, on the release itself. Beeps that would
  fall before the interval starts are skipped (a 2 s interval has only the 1).
- A large countdown on screen for a glance from the stand.

The move tick is a system sound (`NSSound`); the countdown beeps are short
sine tones synthesised in memory (`CaptureCues`), so nothing is bundled.

### 3.4 The mini-view

A grid of `across × down` cells. Cell states:
empty, next, exposing, downloading, filled, failed. A filled cell shows the
NEF's embedded preview through `ThumbnailLoader`'s ImageIO path (no demosaic),
and once §6's analysis answers, a clipping and a focus badge.

Below the grid, a list of this session's negatives, one row each: queued
(with a progress bar and elapsed time for the active step), stitching (with
the stitch's progress), published (the stitched TIFF thumbnail), or failed
(the CLI's message, and Re-scan, §4.5).

---

## 4. Background stitching

### 4.1 The queue: prepare, check, compose, commit

`StitchQueueModel` takes each completed negative through four steps. The
first three never write the roll and run as soon as there is a slot; the
fourth publishes into it, one negative per roll at a time.

**Prepare.** The moment a negative's last frame lands:

```
prepare --input <capture folder> --files <the negative's frames>
        --out <capture folder>/.work/<negative stamp>
        --grid AxD [--rig <profile id>]
```

**Check**, straight after its prepare, in the same slot:

```
capture check --work <capture folder>/.work/<negative stamp>
              [--rig <profile id>]
```

`capture check` runs the stitch's own solve phase — detection, pair matching,
the rig-tilt rectification fit, the layout solve, and the CLAHE retry — by
calling `stitch_pipeline._solve_negative`, the function `run_stitch` calls. It
reads the grid from the work folder's manifest, as `stitch` does, composites
nothing, writes nothing, and reports `capture_checked` (§7.2). So its verdict
is the stitch's verdict for every gate the solve decides:

- `STITCH_UNDERCONSTRAINED` — too little overlap to connect the frames;
- `STITCH_RESIDUAL_TOO_HIGH` — a layout that does not fit its pairs;
- `STITCH_LAYOUT_UNEXPECTED` — a slid, duplicated or missing cell;
- `STITCH_SCALE_DRIFT` — the film's height changed between frames.

A negative that fails is flagged on its tile at once, while it is still on the
stand, and the queue does not stitch it (§4.5).

The solve takes the work folder, the grid and the optional rig profile, and a
first read of `_solve_negative` and `_attempt_solve` found no access to the
roll. Their `_SolvedNegative` entry does carry a `NegativeRecord`, which
`run_stitch` builds from the roll; the check builds a throwaway one, and T-5
confirms nothing in the solve depends on a real record.

**What the check cannot decide** is the overlap check (`MAX_OVERLAP_MAD`),
which measures whether pixels line up after compositing and fails as
`STITCH_RESIDUAL_TOO_HIGH` inside `_composite_and_publish`. That failure can
still arrive late, from the stitch. The user accepts reshooting in that case.

Up to `MAX_PARALLEL_PREPARES` negatives prepare and check at once, each step
in its own `CLISession`: 2 on this Mac. Each `prepare` already caps itself at
4 decode workers, so two use 8 of the 10 cores and leave room for the
composes and the frame analysis. The cap only paces decoding. It does **not**
limit how many negatives are prepared ahead of the stitcher: checked
negatives wait for their compose in any number (§4.6). Work folders live in the capture folder,
never in the roll folder.

**Compose, several at once:**

```
stitch --work <capture folder>/.work/<negative stamp> --roll <roll>
       [--rig <profile id>] --compose-only
```

Compose runs the roll-independent half of a stitch (the solve, warp, blend
and metering) and writes a compose artifact to
`<work folder>/.composed/<group id>/`. It writes nothing to the roll, holds the
roll lock shared (§4.3), and reports `negative_composed`. The artifact is a
cache: the commit re-checks a fingerprint of everything it was computed from
and recomputes in full when it is missing or stale, so correctness never
depends on it.

Composes start in **capture order** per roll. An entry starts only when no
earlier entry of its roll is still short of composing; otherwise, with one
parallel stitch, a later negative could compose first and stall an earlier
one's commit. They are bounded two ways by the sticky **Parallel stitches**
setting (`parallelStitches`, 1–4, default 2; a picker in the Capture tab's
Setup section, disabled while a sequence or the queue is busy):

- at most `parallelStitches` composes run at once, in all;
- at most `parallelStitches` of one roll's entries are composing or composed
  and waiting to commit, which bounds the artifacts on disk. The earliest
  unfinished entry of a roll is exempt from this bound, so a restored queue
  full of later negatives can never starve the one they wait for.

The setting is read each time the queue schedules work, so lowering it cancels
nothing. A compose that fails for any reason still moves on to the commit,
which recomposes and reports the real error. A `ROLL_BUSY` from a compose goes
back to waiting and retries after about 500 ms.

**Commit, one per roll at a time, in capture order:**

```
stitch --work <capture folder>/.work/<negative stamp> --roll <roll>
       [--rig <profile id>] --defer-roll-refresh
```

A negative's commit waits for every earlier negative of its roll to publish or
fail, even if its own compose finished first, so the clamp's reference
negatives are exactly what one run over the whole roll would have used (§5).
Commits of different rolls run concurrently (their locks differ). A negative
that failed its prepare or its check is skipped (§4.5).

The commit uses the artifact, composing to disk first whatever lacks a valid
one, then takes the publish lock and publishes (§4.3). The CLI emits
`negative_published` once it has released that lock, and the queue starts the
roll's next commit then, not at process exit, so the next negative's publish
overlaps this one's post-publish tail (scratch detection, the deband refit,
the edit seeds, previews). The queue tracks that tail: the roll counts as busy,
and its `roll refresh` waits, until the process exits. A commit that finds the
publish lock held fails `ROLL_BUSY` before touching the roll, and the queue
retries it shortly rather than recording a failure.

Compose and commit repeat the solve rather than trusting the check's result,
so the check stays advisory; the repeat is a detection pass on 2000-pixel
images and a solve, not a composite.

This is what `run` does internally — `run_pipeline.run_full` calls
`run_convert`, then `run_stitch` — so a capture folder behaves like any other
input, including roll-overlap detection and in-place replacement if the same
frames are ever stitched again. The app removes a work folder, compose artifact included, once its
negative publishes; §4.5 covers the ones it keeps.

### 4.2 Relaxing "one helper at a time"

`AppActivity.isBusy` includes `run.isActive` today, and any run disables the
sidebar, the tab picker and every stage's controls. That would freeze the
Capture tab for the whole of every stitch. The rule becomes:

- **Roll-writing work is serial per roll**, apart from the queue's own
  composes and commits (§4.3). While a roll's queue is non-empty
  or a session on it is open, every other control that writes that roll is
  disabled: Edit's ops, negative delete, Apply, Re-stitch, the base-frame
  field, roll rename and delete, Add Scans' Convert, and Export (§4.3).
- **The Capture stage stays live**, and so do its analysis daemon (§6.1) and
  the prepares and checks (§4.1), none of which writes the roll.
- The sidebar stays on the capturing roll while capture holds it: a negative
  is open (running, paused, stopped, or left open by a drop), a one-shot or
  check shot is in flight, or a leftover awaits a decision. A camera that is
  merely connected between negatives holds nothing, so the operator can move
  to the next roll without disconnecting; the roll's own finished negatives
  stay in the stitch queue, which tracks them by roll.

DECISIONS.md gets this as an amendment to the Phase 3 app rule.

### 4.3 The CLI enforces it: two roll locks

§0.6's remaining hazards (a second stitch's recovery cleanup deleting the
first's unfinished staging, a stale clamp) are silent data loss, so the app's
discipline is not the only guard. Every command that writes a roll takes an
advisory lock (`fcntl.flock`, non-blocking) in
`~/Library/Application Support/NegativeSpace/locks/`, beside the library database.
A second writer fails immediately with the error `ROLL_BUSY`, before any work.
There are two locks per roll, both in `roll_lock.py`:

- **The roll lock**, `<roll_id>.lock`, which every roll writer takes.
- **The publish lock**, `<roll_id>.publish.lock`, which orders the parallel
  commits' publish sections.

| Command | Roll lock | Publish lock |
|---|---|---|
| `stitch --compose-only` | shared, whole process | none |
| `stitch --defer-roll-refresh` without `--negatives` (a parallel commit) | shared, whole process | exclusive, publish section only |
| `export` | shared | shared, whole process |
| `run`, `stitch` without `--defer-roll-refresh` or with `--negatives`, every `edit` command that records an op or deletes, `metadata set`, `apply-metadata`, `roll set-base-frame`, `roll set-flatfield-reference`, `roll rename`, `roll delete`, `roll refresh` (§4.4) | exclusive | none |
| `prepare`, `capture check`, `roll list`, `roll info`, `probe`, `edit list-*`, `edit render-*` | none | none |

- **Every exclusive writer excludes every stitch, and the reverse.** This is
  §4.2's app rule, still enforced by the CLI.
- **Two stitches of one roll hold the roll lock shared together.** Only one
  holds the publish lock at a time, so only one publishes at a time.
- **The publish section** is: load the roll, plan, name the outputs, apply the
  clamp against the negatives already published, write the TIFF, move it into
  place, commit the record, remove the staging directory. The lock is released
  after that and before `negative_published`. A missing or stale compose
  artifact is composed to disk before the lock is taken, so the section only
  finishes from artifacts. (A work folder with several groups runs every
  group's tail but the last inside the lock, to hold one canvas in memory.)
  Everything order-independent runs after the release, against fresh state.
- **Export holds the publish lock shared**, so a commit never replaces a TIFF
  an export is reading; the CLI does not rely on the app having disabled
  Export.
- **Only deferred stitches run in parallel.** A stitch that recomputes the
  highlight lock and force-re-renders every preview keeps the exclusive roll
  lock. In parallel mode `sync_previews` renders only the commit's own
  negatives, since the working copy also holds other commits' negatives whose
  tails may still be running.
- **The first publish verifies the film base.** The publish transaction checks
  that the film base's source hash and density and the flat field's gain-map
  hash are still the ones the negative was normalized against, then sets only
  `locked_at`. A mismatch raises `FILM_BASE_CHANGED` and rolls the publish
  back; the roll lock already excludes `set-base-frame`, so this is defence in
  depth against a stale artifact.
- `serve` takes the lock per request, not for the daemon's lifetime.

### 4.4 Deferring the roll refresh

`stitch_pipeline.run_stitch` ends by recomputing the highlight lock and, when
it changed, calling `previews.sync_previews(..., force=True)` over every
completed negative. At stitch time nothing else reads the lock — it is read
only at render and edit time (`color.read_metering` from `previews.py` and
`exporter.py`; the auto-density, auto-grade and auto-cast solves in
`edits.py`). So deferring it changes no published pixel and no seeded op.

- **`run` / `stitch --defer-roll-refresh`** skips the recompute and the forced
  preview pass, renders this run's own new previews under the roll's current
  lock, and sets the roll's new `refresh_pending` flag. The removal path
  inside the same run (`_remove_covered_negatives`) is covered by the same
  skip.
- **`roll refresh --roll DIR`** recomputes the lock with
  `highlight_lock.compute_roll_highlight_lock` (still its only writer), writes
  the record, runs `sync_previews(force=lock_changed)`, clears
  `refresh_pending`, and emits `roll_refreshed`.
- **`roll info`** reports `refresh_pending`.
- **The app runs `roll refresh`** when a session ends and its queue has
  drained, and whenever it opens the Edit or Export tab on a roll with
  `refresh_pending` set — so a crash mid-session never leaves stale colour.
  It takes the exclusive roll lock, so it runs for a roll only once that roll
  has no unfinished entry, no commit in flight and no published commit's
  process still running, and nothing composes or commits while one runs.
- **An auto solve on a refresh-pending roll** (`edit tone --auto-grade`,
  `--auto-density`, `edit color --auto-balance`) warns `ROLL_REFRESH_PENDING`: it
  would read a lock the roll's newest negatives have not contributed to yet.

`edits.run_edit_delete` keeps recomputing the lock immediately; a delete is
never part of a capture session.

### 4.5 Failures and reshoots

- **A negative whose `prepare` fails** — a frame the decoder refuses, mixed
  exposure within the negative — never reaches the roll, because `prepare`
  records nothing there. Its tile shows the CLI's message; its frames stay,
  and it can be prepared again or reshot.
- **A negative that fails its check** never reaches the roll either. Its tile
  names the failed gate while the film is still at hand, and the next step is
  Re-scan. The queue does not stitch it: that would only record the same
  failure in the roll.
- **A negative whose stitch fails** — having passed its check, that means the
  overlap check — is recorded `failed` with its reason (`stitch_pipeline` sets
  the status) and its tile says why. Its frames **and
  its work folder** stay, so once the queue has drained, File > Re-stitch… can
  run it again without decoding the RAWs a second time.
- A work folder is removed when its negative publishes, is reshot, or is
  discarded.
- **A prepare or stitch refused for disk space** (`INSUFFICIENT_DISK`) is not a
  failed negative. `prepare` checks its own volume before writing anything;
  `run_stitch` checks the roll's volume after solving and raises before its
  first record write, so the roll is untouched, and compose checks the work
  folder's volume for its artifact before writing it. A compose refused for
  space moves on to the commit, which recomposes and meets the same refusal. The queue holds the negative as
  waiting for space and stops starting prepares. If the waiting stitch still
  cannot fit, the queue deletes the work folders of the most recently prepared
  negatives, newest first — intermediates their NEFs can always rebuild —
  retrying the stitch after each, and prepares those negatives again later.
  Only if nothing is left to delete does the tile ask the user to free space,
  quoting the CLI's figure.
- **Re-scan** captures a negative again and puts it back **in its own
  slot**. Any negative can be the target: a session row (failed at prepare,
  check or stitch, or published but unsatisfactory) or, through Re-scan a
  negative…, any negative already in the roll. The operator picks the
  target, winds the film back, and presses Space; one negative is captured
  (never auto-advancing), and the capture after it is an ordinary one at the
  end of the roll. New files are new sources, so the subset test never
  matches; instead the queue's commit passes `stitch --replaces ID` (the
  target has a roll record) or `--sequence-as FIRST_OLD_FRAME` (it failed
  before reaching the roll). The new negative takes over the old one's
  sequence position and output filename, keeps its metadata, and drops its
  edits, which were fitted to the old pixels; auto-rotation and auto-crop
  re-seed. Until it publishes, the old negative is untouched, and a failed
  re-scan can itself be re-scanned. Once it publishes, the app moves the
  old frames to the Trash — only those inside the capture folder — and
  removes the old row's work folder. ARCHITECTURE.md §9.1 has the CLI side.
- A negative can also simply be run again from Add Scans against its capture
  folder; that is today's overlap-and-replace path, unchanged.

### 4.6 The backlog

Stitching may finish long after scanning does, and that is fine: nothing
waits on it, and the early check (§4.1) keeps the backlog from hiding
problems. How long a stitch takes is not a design input, so it is not
measured.

A long backlog needs three things from the app:

- **The Mac stays awake** while the queue has work. `StitchQueueModel` holds
  a `ProcessInfo` activity with `.idleSystemSleepDisabled` from the first
  queued negative until the queue drains; the display may still sleep.
- **The queue survives quitting the app.** `StitchQueueModel` records each
  negative's frames, work folder and step in a small state file in
  Application Support as it goes. On the next launch, a negative whose check
  passed goes straight back to compose (`composing`), or to its commit
  (`waitingCommit`, which was composed or publishing); the commit falls back to
  a full stitch if its artifact is gone or stale. Any other goes back to
  `prepare`, which recovers or rebuilds its work folder.
- **Disk space.** Every negative prepared ahead of the stitcher holds its
  intermediates. The CLI's conservative estimate — uncompressed 16-bit RGB,
  though they are written Deflate-compressed — is about 147 MB per frame, so
  roughly 0.9 GB per 3×2 negative, and a whole roll's backlog can reach tens
  of GB on the capture folder's volume. There is no limit on it; running short
  is handled as waiting, never as a failed negative (§4.5). Each composed but
  unpublished negative adds its artifact, about 600 MiB on a 3-frame negative,
  and `parallelStitches` bounds how many a roll holds.

Memory is the user's to manage. A compose peaks near 9 GiB for a 3-frame
negative and grows with the canvas; at 4 parallel stitches that is about
36 GiB of peaks beside a commit and two prepares. Each process sizes its
budget to half of physical RAM without knowing about the others, so a high
setting on a large grid can swap. Swapping makes the queue slow, never wrong;
the remedy is a lower setting, which is why the picker's help text names the
memory cost. The composite's own check still compares its estimate with half
of physical RAM, not free memory, so it cannot make a stitch fail
`INSUFFICIENT_MEMORY` because of its neighbours.

---

## 5. Whole-roll analyses

| Analysis | Computed today | Under per-negative background stitching | Plan |
|---|---|---|---|
| Film kind | Fixed at `roll init` | Unchanged | Nothing |
| Film base | `roll set-base-frame`; locked at first publish | Must be attached before the first negative's stitch | §1 shoots it first; Space waits for it |
| Camera colour | Seeded by the first run | Unchanged | Nothing |
| `clamp_bounds` | Per negative, against already-composited negatives on the roll (`_reference_bounds`) | Same as one big run in capture order — its first negative also clamps against nothing | Nothing; order dependence is existing behaviour (§11) |
| Highlight lock | Recomputed after every stitch; forces every preview to re-render when it changes | Recomputed after every negative: ≈n²/2 renders, earlier negatives change colour mid-session | Deferred to the end of the session (§4.4) |
| Sequence | Recomputed on every record write | Unchanged | Nothing |
| Auto tone / auto cast | At edit time, reading the lock | Would read a lock that lags the newest negatives | Warn until refreshed (§4.4) |
| Cross-negative exposure consistency | One `run` over a whole folder checked every frame together | Each run checks only its own negative | Exposure watch at capture time (§2.4); per-negative `FILM_BASE_EXPOSURE_MISMATCH`; the session summary lists mismatches (§6.4) |
| Focus drift across the roll | Not measured | New, incremental | §6.3 |
| Clipping across the roll | Per frame at prepare (`SCAN_CLIPPED`) | New per-frame check at capture time, incremental | §6.2 |

---

## 6. Per-frame analysis (CLI)

### 6.1 The command

```
negative-space capture analyze --frame FILE [--baseline FILE ...] --log FILE
```

emits one `frame_analyzed` event. The app sends it through a **dedicated
`serve` instance** as each file lands — resident, so a frame does not pay a
process launch — and never waits on the answer: a badge appears when it
arrives, and a slow analysis never delays a release. `serve` answers one
request at a time, so if analysis is slower than the interval, requests queue
and badges arrive late.

All constants live in the new module `capture_analysis.py`.

### 6.2 Clipping

**The thin end is already covered by the base frame.** Nothing on a negative
is thinner than its base (docs/REBATE_ANCHORING.md §0.4), and the base frame
is shot at the scans' exposure (§1.1 there). A base frame that clears
`FILM_BASE_CLIPPED` therefore means no picture content at that exposure clips
at the sensor's white point. The per-frame check is a guard against what the
base frame cannot see: an exposure change mid-roll, or bare light in the frame.

- **White point.** The fraction of pixels at or above
  `normalization.SCAN_CLIP_LEVEL`, per channel — the same measure the prepare
  stage records per frame (`measure_clip_fractions`) and warns on above
  `SCAN_CLIP_WARN`. At capture time it runs on a half-size decode for speed.
  Whether half-size preserves the fraction is not assumed: if LibRaw averages
  a block's two green sites, a half-clipped block reads below the clip level
  and green under-reports. T-6 compares the two fractions on real frames and
  records the agreement; if green diverges, the check reads the CFA's green
  sites directly instead. Bare light and sprocket holes clip legitimately; the
  badge says so.
- **Dense end.** The densest content of a negative (the scene's highlights)
  sits closest to the sensor's black level. The metric: each channel's 0.5th
  percentile, in stops above the black level, warned on below a provisional
  threshold (§6.5).

### 6.3 Focus

- **Measured on the green sites of the raw**, never on a demosaiced image —
  interpolation invents high-frequency detail.
- **On a regional grid** (`FOCUS_GRID`, 3×3 over the frame), so that film not
  lying flat or a camera not parallel to the film shows up as a pattern, not a
  single diluted number.
- **The metric is a ratio**: energy in a high spatial-frequency band over
  energy in a mid band. The ratio cancels local contrast, which is what makes
  grain-dominated regions comparable from frame to frame. Regions with too
  little texture (rebate, bare light) fall below `FOCUS_MIN_TEXTURE` and are
  excluded.
- **The baseline is the session's first negative**: the per-region median over
  its frames, passed as `--baseline`. Not the base frame, which is mostly
  featureless rebate.
- **Reported per frame**: the median region ratio relative to the baseline,
  and the spread across regions.

The honest limit: absolute scores do not compare across films. Drift within a
session — "has the focus wandered" — is what this measures, and it is the
question the user asked.

### 6.4 Where results go

The results shape no pixel, so they stay out of the roll record. `capture
analyze` appends each result to `--log`, `capture-log.jsonl` in the capture
folder — the CLI owns the format. At the end of a session,

```
negative-space capture summary --log FILE
```

emits `capture_summary`: frames analysed, frames over each threshold, the
focus trend across negatives, and the negatives whose EXIF exposure differs
from the base frame's.

### 6.5 Provisional thresholds

The user chose to ship the capture warnings without a measurement session and
to tune them by use. Every threshold lives in `capture_analysis.py`, marked
**provisional and unmeasured** the way ARCHITECTURE.md §8.1 marks the stitch's
unmeasured constants:

| Warning | Fires when | Constant |
|---|---|---|
| `CAPTURE_CLIPPED` | A channel's white-point fraction exceeds the prepare stage's own limit | `normalization.SCAN_CLIP_WARN`, imported, not redeclared |
| `CAPTURE_DENSE_END_LOW` | A channel's dense end sits fewer stops above black than the threshold | `DENSE_END_WARN_STOPS` |
| `CAPTURE_FOCUS_DRIFT` | The frame's median region ratio falls further below the baseline than the threshold | `FOCUS_DRIFT_WARN` |
| `CAPTURE_FOCUS_TILT` | The spread of ratios across regions exceeds the threshold | `FOCUS_TILT_WARN` |

T-6 picks the starting values and writes its reasoning beside each one. They
change only by editing that module.

**The accepted risk.** Using the app reveals a threshold that is too sensitive:
badges on frames that are fine. It cannot reveal one that is too loose. A soft
frame simply gets no badge, and the softness is found later, in the Edit tab
or on a print. This matters most for the focus thresholds, and the alignment
check (§4.1) does not stand in for them: it detects on images downsampled about
3×, where mild softness largely disappears.

---

## 7. CLI, contract, schema (protocol version 22)

### 7.1 Commands

```
negative-space capture analyze --frame FILE [--baseline FILE ...] --log FILE
negative-space capture summary --log FILE
negative-space capture check   --work DIR [--rig PROFILE_ID]
negative-space roll refresh    --roll DIR
negative-space run    ... [--defer-roll-refresh]
negative-space stitch ... [--defer-roll-refresh | --compose-only]
```

### 7.2 Events

| Event | Fields |
|---|---|
| `frame_analyzed` | `frame`; `clip_fractions` (per channel); `dense_end_stops` (per channel); `focus_regions` (the grid's ratios, `null` where excluded); `focus_relative` (`null` without a baseline); `focus_spread`; `warnings` (codes, §6.5) |
| `capture_checked` | `passed`; `code` and `message` (`null` when passed); `global_rms_px` (`null` when no layout solved); `used_clahe_fallback` |

`capture check` also emits `progress` events (stage: `stitch`) during the solve phase, the same as the standalone `stitch` command.
| `capture_summary` | `frames`; per-code counts; `focus_trend` (one value per negative); `exposure_mismatches` |
| `roll_refreshed` | `lock_changed`; `previews_regenerated` |

`roll info` gains `refresh_pending` on the roll.

### 7.3 Codes

| Code | Kind | When |
|---|---|---|
| `ROLL_BUSY` | error | A roll writer found the roll lock, or a commit or export the publish lock, held (§4.3) |
| `ROLL_REFRESH_PENDING` | warning | An auto solve on a roll whose refresh is pending (§4.4) |
| `CAPTURE_CLIPPED` | warning | A channel clips beyond `SCAN_CLIP_WARN` (§6.5) |
| `CAPTURE_DENSE_END_LOW` | warning | A channel's dense end is too close to black (§6.5) |
| `CAPTURE_FOCUS_DRIFT` | warning | Focus has fallen below the session's baseline (§6.5) |
| `CAPTURE_FOCUS_TILT` | warning | Focus varies too much across the frame (§6.5) |

A frame that cannot be decoded reports the raw decoder's existing codes.
`capture check` reports its verdict with the stitch's own codes (§4.1) and adds
none.

### 7.4 Records and documents

- A library migration adds a nullable `refresh_pending` column to the rolls
  table, following `0014_highlight_lock.py`'s pattern.
- `CONTRACT.md`, `schema.json` and `roll-manifest.schema.json` gain the above.
- ARCHITECTURE.md gets the Capture tab (§13), the camera layer, the roll lock
  (§11), and the protocol-22 line (§3). DECISIONS.md gets this feature's
  decisions and the §4.2 amendment.

---

## 8. The Mac app

### 8.1 A Capture tab

`AppWorkspaceTab` gains `.capture`, first in the picker, before Add Scans.

### 8.2 Files

| File | Role |
|---|---|
| `Capture/TetherCamera.swift` | The actor: browser, session, connection states, PTP transactions, event handling, release, buffer scan, download |
| `Capture/PTP.swift` | Container framing and dataset decoders (DeviceInfo, ObjectInfo, StorageInfo, events, CheckEvent) |
| `Capture/TetherTiming.swift` | Every timing constant in §2–§3 |
| `Capture/CaptureNaming.swift` | The only place a capture file name is chosen |
| `Model/CaptureSessionModel.swift` | Setup, the sequence state machine, the interval clock, cues, keys |
| `Model/StitchQueueModel.swift` | The queue: `prepare` then `capture check` under `MAX_PARALLEL_PREPARES`, then `stitch --compose-only` in capture order up to `parallelStitches` at once, then one `stitch --defer-roll-refresh` commit per roll at a time in capture order, waiting for disk, work folders, the sleep assertion, the state file, `roll refresh` per idle roll |
| `Views/CaptureStageView.swift` | The tab |
| `Views/CaptureMiniView.swift` | The grid |
| `Views/CaptureQueueList.swift` | The session's negatives: one row per negative with status, progress bar, elapsed time, and stitched-TIFF thumbnail |

Changes: `AppActivity` (§4.2), `SettingsView` (capture folder, destination,
cues), `CLIRunner` (the new commands and a second daemon).

### 8.3 Tests

No test touches a camera; CI has none.

- **`PTP.swift`** decodes bytes recorded from the probe runs, committed as
  fixtures: the 577-byte DeviceInfo, event containers, a CheckEvent payload,
  and ObjectInfo for a buffer frame and a card frame.
- **`TetherCamera`** sits behind a `CameraControlling` protocol. A fake
  replays §0.1's behaviours: the late `ObjectAddedInSdram`, a dropped device,
  leftovers in the buffer, a buffer that fails to clear.
- **`CaptureSessionModel`** runs against the fake with an injectable clock:
  interval timing, the download-wait rule, pause and retake, stop and resume.
- **`StitchQueueModel`** runs against fake CLI sessions: prepares never exceed
  the cap; composes never exceed `parallelStitches` and start in capture
  order; commits of a roll never overlap and run in capture order even when
  composes finish out of order, while different rolls' commits overlap; a
  failed prepare or check is never composed; an
  `INSUFFICIENT_DISK` refusal waits and frees prepared work folders newest
  first; the state file restores the queue; refresh at drain.

---

## 9. Chunks

### T-1 — the camera layer

`PTP.swift`, `TetherCamera`, `TetherTiming`, the `CameraControlling` protocol
and its fake, with fixture tests. Verifies `0x90C3` on the Z f and that
ImageCaptureCore works inside the ad-hoc-signed app bundle (the probe ran from
Terminal). No UI.

### T-2 — the roll lock

`roll_lock.py`, taken by every writer in §4.3, and `ROLL_BUSY`. Independent of
tethering and protective of existing users, so it can land first. Fast-tier
tests hold the lock in one process and assert the second writer fails before
touching anything.

### T-3 — deferred refresh

`--defer-roll-refresh`, `roll refresh`, the migration, `refresh_pending` in
`roll info`, `ROLL_REFRESH_PENDING`. The protocol bump to 22 lands here, with
the contract and schema. Tests: a deferred run leaves the lock and older
previews untouched and sets the flag; `roll refresh` produces exactly what an
undeferred run would have.

### T-4 — the Capture tab

Setup, connection states, the base-frame capture into `roll set-base-frame`,
the sequence engine, cues, keys, the mini-view, naming and the capture folder.
Files land on disk; nothing stitches yet — Add Scans can open the capture
folder, which is a usable feature on its own.

Done when a 36-release sequence on the Z f at the default interval lands every
frame without a retake.

### T-5 — the stitch queue

`capture check` in the CLI, confirming the solve needs no real roll record,
with `capture_checked` joining protocol 22's contract changes (§7).
`StitchQueueModel` with all three steps — `prepare` then `capture check` under
the cap, serial `stitch` in capture order (parallelised later, in
`PARALLEL_STITCH_PLAN.md`) — plus work-folder cleanup, waiting
for disk, the sleep assertion and the state file; the `AppActivity`
amendment; the session strip; reshoot and failed-record deletion; and
`roll refresh` at session end and on opening Edit or Export. Requires T-2 and
T-3.

### T-6 — per-frame analysis and warnings

`capture_analysis.py`, `capture analyze`, `capture summary`, the dedicated
`serve` instance, the badges, the capture log. Verifies half-size clip
fractions against `measure_clip_fractions`. Picks the provisional thresholds
(§6.5) and turns the `CAPTURE_*` warnings on.

### T-7 — resilience and card mode

The exposure watch's pause (§2.4), dropped-connection recovery and leftovers
(§2.5), and card mode with slot-1 dedup (§2.3). Split from T-4 to keep that
chunk reviewable; it must land before the feature is called done.

---

## 10. Rejected alternatives

- **`requestTakePicture()`.** It does nothing on the Z f.
- **libgphoto2.** Its runtime-loaded drivers are the hardest thing to package
  and sign, it fights `ptpcamerad` for the device, and ImageCaptureCore's PTP
  passthrough covers everything it offered here.
- **Nikon's SDK.** Registration-gated C++ with a bridging layer, for no
  capability the passthrough lacks.
- **ImageCaptureCore's `didAdd` as the arrival signal.** New items read
  `wasAddedAfterContentCatalogCompleted == false`, and buffer frames never
  arrive through it.
- **Waiting on `ObjectAddedInSdram` alone.** On one of the two shots where the
  queue was polled, it did not arrive within 8 s.
- **Overlapping whole stitches, as the code stood.** They cleaned up each
  other's staging and took names, ids and the clamp's reference negatives from
  stale start-of-stitch copies. Splitting the stitch into compose and commit,
  with the commit under a publish lock and a roll loaded inside it, is what
  made overlap safe (§0.6, §4.3).
- **Several negatives composited inside one process.** "Parallelism never
  spans negatives" is a memory decision (ARCHITECTURE.md §11): NumPy does not
  return freed memory to the OS, and the 3.5× safety factor was measured one
  negative at a time. Separate processes give their memory back when they
  exit.
- **One `run` for the whole roll at the end.** It defeats the point: a failure
  would surface after the roll is shot and the film is put away.
- **Letting commits overlap.** The clamp's reference negatives, the tethered
  names and the staging cleanup all depend on publish order, so only the
  compose runs in parallel; commits publish one at a time in capture order
  (§0.6).
- **A concurrency derived from measurement.** The app does not pick how many
  stitches run at once. Memory per compose depends on the grid, so the user
  chooses 1–4 (§4.1) and the plan records what each step costs.
- **Limiting how many negatives are prepared ahead of the stitcher.** It would
  bound the backlog's disk use; the user prefers no limit, and running short
  is handled as waiting (§4.5).
- **A low-resolution trial composite to predict the overlap check.** The user
  would rather reshoot the occasional negative that passes its check and fails
  the overlap check than add an approximate gate.
- **Measuring stitch time before building.** It mattered only while the design
  depended on the queue keeping up.
- **A measurement session before turning the capture warnings on.** The user
  chose to tune the thresholds by use instead, accepting that a too-loose
  focus threshold does not reveal itself (§6.5).
- **Recording to card by default.** Two copies of every frame on the cards,
  and 0.5 s slower. Kept as a setting.
- **The interval measured from the release.** A long exposure would eat the
  operator's time to move.
- **Sequential `NNN` file names.** Choosing the next number means enumerating
  the capture folder; the timestamp needs nothing.
- **The base frame as the focus baseline.** It is mostly featureless rebate.
- **Analysis in Swift.** It would split a judgement across two
  implementations and could not share `SCAN_CLIP_LEVEL`.

---

## 11. Risks and open questions

- **A negative can pass its check and still fail the overlap check** in its
  stitch, late. Accepted: it is reshot (§4.5). How often that happens is
  unknown until real sessions show it.
- **A whole roll's backlog can hold tens of GB of intermediates** (§4.6). A
  volume too small for it pauses the queue and frees rebuildable work folders
  rather than failing a negative (§4.5).
- **A focus threshold that is too loose goes unnoticed** (§6.5). Soft frames
  get no badge, and nothing in normal use says so.
- **Only the Z f on firmware V2.00 is tested.** `unsupported` (§2.1) refuses a
  body missing a required operation, but a body with the operations and
  different behaviour is not detected.
- **The buffer scan assumes handles restart at `0x0B000001`** once the buffer
  empties, as observed. Frames piling up past `BUFFER_SCAN_LAST` cannot happen
  while every release waits for the previous download; if it ever does, the
  sequence stops.
- **Buffer capacity, and what power-off does to an undownloaded frame**, are
  both untested. The download-wait rule keeps the first from arising; §2.5's
  leftover handling covers what survives the second.
- **The link negotiated USB 2.** Download is 0.55 s of the 1.7 s; a USB 3
  cable shortens it and changes nothing else.
- **ImageCaptureCore's privacy prompts inside the app bundle are unverified.**
  T-1 checks them.
- **`clamp_bounds` depends on order**: a roll's first negative clamps against
  nothing. That is true of every roll today and is not made worse.
- **A pending refresh after a crash** is covered by `refresh_pending` (§4.4).
- **A high `parallelStitches` can swap** on a large grid (§4.6). There is no
  silent cap; a warning under the picker is the planned remedy if it bites.
- **Focusing is left to the operator's eye.** Live view in the app, with a
  sharpness meter and a check shot for the corners, is planned separately in
  `docs/FOCUS_ASSIST_PLAN.md` on the measurements in §0.9.
