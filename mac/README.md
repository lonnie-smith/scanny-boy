# Negative Space (macOS app)

SwiftUI macOS app that runs the bundled `negative-space` command-line program as a
subprocess and reads its JSON event stream. The interface between them is
[`../shared/contract/CONTRACT.md`](../shared/contract/CONTRACT.md); the Swift
side of it lives in [`NegativeSpace/CLIBridge/`](NegativeSpace/CLIBridge).

Local-only Apple-silicon build: ad-hoc signing, no sandboxing, no
notarisation, no Intel support — this is a single-user, single-machine
release with no distribution story.

## Building

Requires Xcode 16.2 and [XcodeGen](https://github.com/yonaskolb/XcodeGen)
2.46 or newer (`brew install xcodegen`), plus a working Python setup in
`../cli` (see the root README's "Building the app from a clean clone").

`NegativeSpace.xcodeproj` is generated from `project.yml` and is not committed.
Generating it requires the CLI helper to exist first, because `project.yml`
names `NegativeSpace/Helpers/NegativeSpaceCLI.app` in a copy-files phase and that
bundle is build output, ignored by Git and absent from a clean checkout:

```bash
./scripts/build-cli.sh
```

```bash
cd mac && xcodegen generate
```

Then open `NegativeSpace.xcodeproj`, or build and test from the command line:

```bash
./scripts/test-mac.sh
```

The script regenerates the project first (so a newly added Swift file is
never silently missing from it) and passes `-quiet`, which keeps compile
errors and the failure summary but drops the ~1700-line build transcript.
Arguments are forwarded, so `./scripts/test-mac.sh
-only-testing:NegativeSpaceTests/EditModelTests` works.

Rerun `build-cli.sh` whenever the Python program changes: the app copies the
staged helper into `NegativeSpace.app/Contents/Helpers` with Code Sign On Copy, so
the helper is signed before the outer app.

## Finding the helper at run time

`CLILocator` resolves the executable at
`Contents/Helpers/NegativeSpaceCLI.app/Contents/MacOS/negative-space`. A Debug build
also honours an **absolute** `NEGATIVE_SPACE_CLI` path, which is useful for
pointing the app at a freshly built `cli/dist/` helper:

```bash
NEGATIVE_SPACE_CLI=/absolute/path/to/negative-space open -a NegativeSpace
```

A relative override is rejected rather than resolved, and a Release build
ignores the variable entirely — nothing is ever found relative to the
process's current directory.

## Layout

- `NegativeSpace/App/` — `NegativeSpaceApp`, including the Re-stitch menu command.
  `NegativeSpace/Views/` — the SwiftUI app: folder selection, the grouping
  preview, Run's progress and results, and `RestitchSheet` for re-stitching a
  kept work directory.
- `NegativeSpace/Model/` — `ConfigurationModel` (what a `run` may do) and
  `RunModel` (one `convert`/`run`/`stitch` invocation: progress,
  cancellation, and the manifest it left behind), plus `RunManifest` (the
  read-back half of `../shared/contract/manifest.schema.json`, for a plain
  `convert`'s work directory) and `RollManifest` (the read-back half of
  `../shared/contract/roll-manifest.schema.json`, for a `run`/`stitch`'s
  output folder), and `ThumbnailLoader`, which renders the catalogue's
  previews.
- `NegativeSpace/CLIBridge/` — event decoding (`CLIEvent`), line reassembly
  (`LineAssembler`), the owned streaming session (`CLISession`), helper
  resolution (`CLILocator`), and argument construction (`CLIRunner`), which
  builds every command invocation the app drives.
- `NegativeSpaceTests/` — Swift Testing unit tests, plus end-to-end tests that
  drive the real helper and skip with a reason when the helper or the sample
  NEFs are absent.
- `NegativeSpaceUITests/` — an XCTest launch smoke test, excluded from the test
  scheme: it has proven intermittently flaky at actually launching the app
  under `xcodebuild test` on this machine, independent of app changes.
  Everything the run UI decides is instead tested directly against
  `RunModel` and `ConfigurationModel`.
- `Scripts/check-staged-helper.sh` — pre-build check that fails legibly when
  the staged helper has been cleaned away.

See [`../docs/ARCHITECTURE.md`](../docs/ARCHITECTURE.md) §14 for known gaps
between what the app does and what the README or CLI might suggest it does.
