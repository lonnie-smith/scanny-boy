import Foundation

/// The argument list for one CLI invocation.
///
/// `shared/contract/CONTRACT.md` is the source of truth for these flags.
/// `--files` takes filenames relative to `--input`, never absolute paths.
public struct CLICommand: Sendable, Hashable {
    public let arguments: [String]
    /// Extra variables for this one invocation, merged over the runner's
    /// own. Only a one-shot child receives them: a served request runs in
    /// the resident helper, whose environment was fixed when it started.
    public let environment: [String: String]

    public init(arguments: [String], environment: [String: String] = [:]) {
        self.arguments = arguments
        self.environment = environment
    }

    /// The same command with `extra` added to its environment; a key
    /// already present is replaced.
    public func withEnvironment(_ extra: [String: String]) -> CLICommand {
        CLICommand(
            arguments: arguments,
            environment: environment.merging(extra) { _, new in new }
        )
    }

    /// `negative-space roll init --library DIR --name NAME [--film-kind KIND]`
    ///
    /// A roll records no grouping of its own: scans-per-negative is each
    /// stitch batch's choice, chosen on the Add Scans stage. When `--film-kind`
    /// is omitted, the user chooses on Add Scans via `roll set-film-kind`.
    public static func rollInit(library: URL, name: String, filmKind: String? = nil) -> CLICommand {
        var arguments = [
            "roll", "init",
            "--library", library.path,
            "--name", name,
        ]
        if let filmKind {
            arguments.append(contentsOf: ["--film-kind", filmKind])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space roll set-film-kind --roll DIR --film-kind KIND`
    ///
    /// Sets the roll's film kind before its first run. The app calls this
    /// immediately when the user picks a film type on the Add Scans sheet.
    public static func rollSetFilmKind(roll: URL, filmKind: String) -> CLICommand {
        CLICommand(arguments: [
            "roll", "set-film-kind",
            "--roll", roll.path,
            "--film-kind", filmKind,
        ])
    }

    /// `negative-space roll set-setup --roll DIR [--grid AxD] [--interval SECONDS] [--format FORMAT]`
    ///
    /// Merge-updates the roll's convenience defaults for its next
    /// capture/stitch run. Unlike `set-film-kind`, editable at any time.
    /// Each parameter left `nil` keeps whatever the roll already has for
    /// that field.
    public static func rollSetSetup(
        roll: URL,
        grid: (across: Int, down: Int)? = nil,
        intervalSeconds: Int? = nil,
        format: String? = nil,
        autoCrop: Bool? = nil
    ) -> CLICommand {
        var arguments = ["roll", "set-setup", "--roll", roll.path]
        if let grid {
            arguments.append(contentsOf: ["--grid", "\(grid.across)x\(grid.down)"])
        }
        if let intervalSeconds {
            arguments.append(contentsOf: ["--interval", String(intervalSeconds)])
        }
        if let format {
            arguments.append(contentsOf: ["--format", format])
        }
        if let autoCrop {
            arguments.append(contentsOf: ["--auto-crop", autoCrop ? "on" : "off"])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space roll list --library DIR`
    public static func rollList(library: URL) -> CLICommand {
        CLICommand(arguments: ["roll", "list", "--library", library.path])
    }

    /// `negative-space roll info --roll DIR`
    public static func rollInfo(roll: URL) -> CLICommand {
        CLICommand(arguments: ["roll", "info", "--roll", roll.path])
    }

    /// `negative-space roll rename --roll DIR --name NAME`
    ///
    /// Section 5.5: the CLI moves the folder and writes the new `roll_name`;
    /// it does not enforce "refused while any run is active" itself, since
    /// it is stateless between invocations — the app checks that before
    /// ever building this command.
    public static func rollRename(roll: URL, name: String) -> CLICommand {
        CLICommand(arguments: ["roll", "rename", "--roll", roll.path, "--name", name])
    }

    /// `negative-space roll delete --roll DIR`
    ///
    /// Unregisters the roll from the library database — the move of the
    /// folder to the Trash is Swift's, via `NSWorkspace.recycle`, and must
    /// happen first, so a failed move leaves both the folder and the
    /// registration untouched.
    public static func rollDelete(roll: URL) -> CLICommand {
        CLICommand(arguments: ["roll", "delete", "--roll", roll.path])
    }

    /// `negative-space roll set-base-frame --roll DIR --frame FILE [--region X0,Y0,X1,Y1]`
    ///
    /// The only writer of `film_base.density`. The app calls this
    /// immediately when the user chooses a base frame on
    /// the Add Scans sheet — never deferred to Convert. `region` confines
    /// the measurement to the area the user drew over clear rebate.
    static func rollSetBaseFrame(
        roll: URL,
        frame: URL,
        region: BaseFrameRegion? = nil
    ) -> CLICommand {
        var arguments = [
            "roll", "set-base-frame",
            "--roll", roll.path,
            "--frame", frame.path,
        ]
        if let region {
            arguments += ["--region", region.argument]
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space roll set-flatfield-reference --roll DIR --frame FILE [--rig PROFILE_ID]`
    ///
    /// Attaches or replaces the roll's bare-light flat-field reference.
    /// The app calls this immediately when the user chooses a reference
    /// frame on the Add Scans sheet — never deferred to Convert.
    public static func rollSetFlatFieldReference(
        roll: URL,
        frame: URL,
        rig: String? = nil
    ) -> CLICommand {
        var arguments = [
            "roll", "set-flatfield-reference",
            "--roll", roll.path,
            "--frame", frame.path,
        ]
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        return CLICommand(arguments: arguments)
    }

    /// Appends the grouping flags for one CLI invocation (protocol 10's
    /// rule): `--grid AxD` whenever `down > 1`, `--per-negative N` when
    /// `down == 1` — so a strip run's command line is byte-identical to a
    /// pre-grid one. Exactly one of the two flags is emitted, matching the
    /// CLI's exactly-one-of rule on `prepare` and `run`.
    private static func groupingArguments(
        across: Int?, down: Int
    ) -> [String] {
        guard let across else { return [] }
        if down > 1 {
            return ["--grid", "\(across)x\(down)"]
        }
        return ["--per-negative", String(across)]
    }

    /// `negative-space probe --input DIR [--files ...] [--out DIR] [--roll DIR] [--per-negative N | --grid AxD]`
    ///
    /// With `--input` alone this returns the catalogue in canonical order.
    /// Adding `--files` also validates the selection; adding `--out` on top of
    /// that includes output-folder validation and the overwrite-conflict
    /// preview (Phase 2's rerun path). Adding `--roll` instead validates the
    /// selection against a roll's invariants and reports `roll_overlap`
    /// — the Add Scans stage's own probe call.
    public static func probe(
        input: URL,
        files: [String] = [],
        out: URL? = nil,
        roll: URL? = nil,
        across: Int? = nil,
        down: Int = 1,
        rig: String? = nil
    ) -> CLICommand {
        var arguments = ["probe", "--input", input.path]
        if !files.isEmpty {
            arguments.append("--files")
            arguments.append(contentsOf: files)
        }
        if let out {
            arguments.append(contentsOf: ["--out", out.path])
        }
        if let roll {
            arguments.append(contentsOf: ["--roll", roll.path])
        }
        arguments.append(contentsOf: groupingArguments(across: across, down: down))
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space prepare --input DIR --files ... --out DIR [--per-negative N] ...`
    ///
    /// There is no `--film-date`: Phase 3 removed it from every command, and
    /// the CLI derives `film_date` from the scans' own capture times
    /// (CONTRACT.md). `overwrite` is only ever set after the user has
    /// confirmed the replacements.
    ///
    /// `composeRoll` is the capture queue's fused path for a single-frame
    /// negative: the same process then runs the capture check and
    /// `stitch --compose-only` against that roll, composing from the decoded
    /// frame instead of reading the intermediate back.
    public static func prepare(
        input: URL,
        files: [String],
        out: URL,
        across: Int? = nil,
        down: Int = 1,
        jobs: Int? = nil,
        overwrite: Bool = false,
        rig: String? = nil,
        roll: URL? = nil,
        composeRoll: URL? = nil
    ) -> CLICommand {
        var arguments = ["prepare", "--input", input.path]
        arguments.append("--files")
        arguments.append(contentsOf: files)
        arguments.append(contentsOf: ["--out", out.path])
        arguments.append(contentsOf: groupingArguments(across: across, down: down))
        if let jobs {
            arguments.append(contentsOf: ["--jobs", String(jobs)])
        }
        if overwrite {
            arguments.append("--overwrite")
        }
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        // The roll's flat-field reference; `prepare` only reads it.
        if let roll {
            arguments.append(contentsOf: ["--roll", roll.path])
        }
        if let composeRoll {
            arguments.append(contentsOf: ["--compose-roll", composeRoll.path])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space run --input DIR --files ... --roll DIR [--skip-sources ...] [--work DIR]`
    ///
    /// One process, one event stream, one cancellation, from a selection of
    /// NEFs all the way to finished, stitched negatives, published into a
    /// roll rather than a bare output folder. This is
    /// the app's normal path — `Run` builds this, not `.convert`. `work` is
    /// left `nil` here: a chosen work directory is the re-stitch
    /// feature, not this one's. There is no `--overwrite`: replacing an
    /// existing negative is expressed by *not* skipping its sources
    /// (`skipSources`), which the overlap sheet derives.
    public static func run(
        input: URL,
        files: [String],
        roll: URL,
        across: Int? = nil,
        down: Int = 1,
        jobs: Int? = nil,
        skipSources: [String] = [],
        work: URL? = nil,
        rig: String? = nil,
        deferRollRefresh: Bool = false
    ) -> CLICommand {
        var arguments = ["run", "--input", input.path]
        arguments.append("--files")
        arguments.append(contentsOf: files)
        arguments.append(contentsOf: ["--roll", roll.path])
        arguments.append(contentsOf: groupingArguments(across: across, down: down))
        if let jobs {
            arguments.append(contentsOf: ["--jobs", String(jobs)])
        }
        if let work {
            arguments.append(contentsOf: ["--work", work.path])
        }
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        if !skipSources.isEmpty {
            arguments.append("--skip-sources")
            arguments.append(contentsOf: skipSources)
        }
        if deferRollRefresh {
            arguments.append("--defer-roll-refresh")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space apply-metadata --roll DIR`
    ///
    /// Section 3.8: writes every dirty negative's intended capture time into
    /// its published TIFF's EXIF tags. No pixel data is touched.
    public static func applyMetadata(roll: URL) -> CLICommand {
        CLICommand(arguments: ["apply-metadata", "--roll", roll.path])
    }

    /// `negative-space metadata set --roll DIR --payload JSON`
    ///
    /// Protocol version 9's extended-metadata editing: applies one payload
    /// of roll-level and/or per-negative metadata fields to the roll's
    /// record in the library database. It never touches a TIFF — metadata
    /// reaches those only at export. The whole payload is validated by the
    /// CLI before anything is written, and the `metadata_updated`
    /// confirmation carries the updated manifest.
    public static func metadataSet(roll: URL, payload: String) -> CLICommand {
        CLICommand(arguments: [
            "metadata", "set",
            "--roll", roll.path,
            "--payload", payload,
        ])
    }

    /// `negative-space metadata values --field FIELD`
    ///
    /// The catalog of previously-entered values for one canonical field
    /// (city, state, camera, lens), most-recently-used first — the list the
    /// Metadata tab's typeahead offers.
    public static func metadataValues(field: String) -> CLICommand {
        CLICommand(arguments: ["metadata", "values", "--field", field])
    }

    /// `negative-space edit rotate --roll DIR --negative ID [--negative ID ...] --direction cw|ccw|180`
    ///
    /// Protocol version 5's nondestructive edit: appends one rotation op per
    /// selected negative's ordered ops log in the library database,
    /// regenerates the CLI-rendered previews, and never touches the
    /// published TIFFs. The whole selection is validated by the CLI before
    /// anything is recorded.
    public static func editRotate(
        roll: URL, negatives: [String], direction: RotationDirection
    ) -> CLICommand {
        var arguments = [
            "edit", "rotate",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        arguments.append(contentsOf: ["--direction", direction.cliValue])
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit flip --roll DIR --negative ID [--negative ID ...]`
    ///
    /// Records a horizontal mirror of the pixels as they currently render —
    /// *after* any recorded rotations — per selected negative, appending a
    /// `flip` op to each one's ordered ops log. Never touches the published
    /// TIFFs.
    public static func editFlip(roll: URL, negatives: [String]) -> CLICommand {
        var arguments = [
            "edit", "flip",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit tone --roll DIR --negative ID [--negative ID ...] (--snap G ... | --reset)`
    ///
    /// Records the preview tone adjustment — contrast and density — per
    /// selected negative, or resets it to the default scan-start curve with
    /// `reset`. The op is a state, not a transform: the latest one wins and
    /// a trailing `tone` op is coalesced in place. Never touches the
    /// published TIFFs; the preview is regenerated with the tone curve
    /// composed into the display encode.
    public static func editTone(
        roll: URL,
        negatives: [String],
        adjustment: ToneAdjustment?,
        auto: ToneAutoFlags = []
    ) -> CLICommand {
        var arguments = [
            "edit", "tone",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        if let adjustment {
            arguments.append(contentsOf: ["--snap", String(adjustment.snapGamma)])
            if auto.contains(.density) {
                arguments.append("--auto-density")
            } else {
                arguments.append(contentsOf: ["--density", String(adjustment.density)])
            }
            arguments.append(contentsOf: ["--shadow-density", String(adjustment.shadowDensity)])
            arguments.append(
                contentsOf: ["--highlight-density", String(adjustment.highlightDensity)]
            )
        } else {
            arguments.append("--reset")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit color --roll DIR --negative ID ...`
    public static func editColor(
        roll: URL,
        negatives: [String],
        adjustment: ColorAdjustment?,
        auto: ColorAutoFlags = []
    ) -> CLICommand {
        var arguments = [
            "edit", "color",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        if let adjustment {
            if auto.contains(.balance) {
                arguments.append("--auto-balance")
            } else {
                arguments.append(contentsOf: ["--warmth", String(adjustment.warmth)])
                arguments.append(contentsOf: ["--tint", String(adjustment.tint)])
            }
            arguments.append(contentsOf: ["--red-25", String(adjustment.curveRed25)])
            arguments.append(contentsOf: ["--red-50", String(adjustment.curveRed50)])
            arguments.append(contentsOf: ["--red-75", String(adjustment.curveRed75)])
            arguments.append(contentsOf: ["--green-25", String(adjustment.curveGreen25)])
            arguments.append(contentsOf: ["--green-50", String(adjustment.curveGreen50)])
            arguments.append(contentsOf: ["--green-75", String(adjustment.curveGreen75)])
            arguments.append(contentsOf: ["--blue-25", String(adjustment.curveBlue25)])
            arguments.append(contentsOf: ["--blue-50", String(adjustment.curveBlue50)])
            arguments.append(contentsOf: ["--blue-75", String(adjustment.curveBlue75)])
            arguments.append(contentsOf: ["--cast-removal", String(adjustment.castRemoval)])
            arguments.append(
                contentsOf: [
                    "--cast-removal-highlights",
                    String(adjustment.castRemovalHighlights),
                ]
            )
            arguments.append(contentsOf: [
                "--dye-separation", String(adjustment.dyeSeparation),
            ])
            arguments.append(contentsOf: [
                "--separation-damping", String(adjustment.separationDamping),
            ])
        } else {
            arguments.append("--reset")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit delete --roll DIR --negative ID [--negative ID ...]`
    ///
    /// The one destructive edit: removes each selected negative's record
    /// (and its ops log, by cascade) from the library database, unlinks its
    /// published TIFF from the roll folder, and unlinks its rendered
    /// preview. The confirmation dialog lives in the view layer; by the
    /// time this command is built the user has already agreed.
    public static func editDelete(roll: URL, negatives: [String]) -> CLICommand {
        var arguments = [
            "edit", "delete",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit crop --roll DIR --negative ID (--x PX --y PX --width PX --height PX [--tilt DEG] [--preset NAME] | --reset)`
    ///
    /// Protocol version 19: records one negative's
    /// tilted crop window — the rect in display space (the image as it
    /// currently renders, live crop included), the tilt counter-clockwise
    /// as displayed — as a state op in the library database, and
    /// regenerates the CLI-rendered preview with the window folded in. The
    /// published TIFF is never touched; the export bakes the window in.
    /// The `preset` is a label only — the ratio constraint lives in the
    /// app's overlay.
    public static func editCrop(
        roll: URL,
        negative: String,
        rect: CGRect?,
        tiltDegrees: Double = 0,
        preset: String? = nil,
        fullFrame: Bool = false,
        source: String? = nil
    ) -> CLICommand {
        var arguments = [
            "edit", "crop",
            "--roll", roll.path,
            "--negative", negative,
        ]
        if let rect {
            arguments.append(contentsOf: [
                "--x", String(Int(rect.minX)),
                "--y", String(Int(rect.minY)),
                "--width", String(Int(rect.width)),
                "--height", String(Int(rect.height)),
            ])
            arguments.append(contentsOf: ["--tilt", String(tiltDegrees)])
            if let preset {
                arguments.append(contentsOf: ["--preset", preset])
            }
            if fullFrame { arguments.append("--full-frame") }
            if let source {
                arguments.append(contentsOf: ["--source", source])
            }
        } else {
            arguments.append("--reset")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit suggest-crop --roll DIR --negative ID [--preset NAME]`
    ///
    /// The pure query behind crop mode's Auto button: detects the
    /// picture-only window for the negative as it currently displays and
    /// answers with `crop_suggested`. Nothing is recorded. `preset` is the
    /// crop session's ratio preset (a `FilmFormat` raw value); omitted, the
    /// CLI uses the roll's format, then fits unconstrained.
    public static func editSuggestCrop(
        roll: URL,
        negative: String,
        preset: String? = nil
    ) -> CLICommand {
        var arguments = [
            "edit", "suggest-crop",
            "--roll", roll.path,
            "--negative", negative,
        ]
        if let preset {
            arguments.append(contentsOf: ["--preset", preset])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit render-region --roll DIR --negative ID --x PX --y PX --width PX --height PX --output PATH [--mode positive|negative]`
    ///
    /// Protocol version 9's 1:1 region rendering, extended by protocol
    /// version 11's `--mode`: renders one display-space region of the
    /// negative's published TIFF at 1:1 — the net rotation folded in, the
    /// display encode the mode names (`positive`: the inverted, tone-graded
    /// look of the cached preview; `negative`: the un-inverted density
    /// view, which no tone reaches) — into `output` as a lossless PNG. A
    /// pure rendering query backing the Edit tab's 100% zoom: nothing is
    /// recorded, the TIFF is never touched.
    public static func editRenderRegion(
        roll: URL,
        negative: String,
        x: Int,
        y: Int,
        width: Int,
        height: Int,
        output: URL,
        mode: String
    ) -> CLICommand {
        CLICommand(arguments: [
            "edit", "render-region",
            "--roll", roll.path,
            "--negative", negative,
            "--x", String(x),
            "--y", String(y),
            "--width", String(width),
            "--height", String(height),
            "--output", output.path,
            "--mode", mode,
        ])
    }

    /// `negative-space edit render-preview --roll DIR --negative ID --mode positive|negative --output PATH`
    ///
    /// Protocol version 11: renders a negative's whole display image — the
    /// net transform folded in, downscaled to the managed preview's own
    /// longest edge — in the display encode `mode` names into `output` as
    /// a lossless PNG. The pure-query backing of the Edit tab's
    /// positive/negative toggle: nothing is recorded, the TIFF is never
    /// touched.
    public static func editRenderPreview(
        roll: URL,
        negative: String,
        mode: String,
        output: URL,
        fullFrame: Bool = false
    ) -> CLICommand {
        var arguments = [
            "edit", "render-preview",
            "--roll", roll.path,
            "--negative", negative,
            "--mode", mode,
            "--output", output.path,
        ]
        if fullFrame { arguments.append("--full-frame") }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit detect-spots --roll DIR --negative ID [--negative ID ...] [--sensitivity S]`
    ///
    /// Runs the defect detector over
    /// each selected negative's published TIFF and records the proposals
    /// as one `spots` op per negative — proposals only; no pixel anywhere
    /// changes until an explicit repair is switched on. Re-detecting
    /// preserves rejections and an already-on repair switch.
    public static func editDetectSpots(
        roll: URL, negatives: [String], sensitivity: Double = 0.5
    ) -> CLICommand {
        var arguments = [
            "edit", "detect-spots",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        arguments.append(contentsOf: ["--sensitivity", String(sensitivity)])
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit spots --roll DIR --negative ID [--reject N ...] [--accept N ...] [--repair | --no-repair] [--clear]`
    ///
    /// Protocol version 13: records the review decision for one negative's
    /// spot set. Rejection is by `id` — spot ids are per-negative, so the
    /// command takes exactly one `--negative` — and the app converts no
    /// coordinates in either direction.
    public static func editSpots(
        roll: URL,
        negative: String,
        reject: [Int] = [],
        accept: [Int] = [],
        repair: Bool? = nil,
        clear: Bool = false
    ) -> CLICommand {
        var arguments = [
            "edit", "spots",
            "--roll", roll.path,
            "--negative", negative,
        ]
        for id in reject {
            arguments.append(contentsOf: ["--reject", String(id)])
        }
        for id in accept {
            arguments.append(contentsOf: ["--accept", String(id)])
        }
        switch repair {
        case .some(true): arguments.append("--repair")
        case .some(false): arguments.append("--no-repair")
        case .none: break
        }
        if clear {
            arguments.append("--clear")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit list-spots --roll DIR --negative ID`
    ///
    /// Protocol version 13: the pure query behind the marker overlay —
    /// nothing recorded, no pixels touched, in the same family as
    /// `render-region` and `render-preview`.
    public static func editListSpots(roll: URL, negative: String) -> CLICommand {
        CLICommand(arguments: [
            "edit", "list-spots",
            "--roll", roll.path,
            "--negative", negative,
        ])
    }

    public static func editDetectScratches(
        roll: URL, negatives: [String]
    ) -> CLICommand {
        var arguments = [
            "edit", "detect-scratches",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        return CLICommand(arguments: arguments)
    }

    public static func editScratches(
        roll: URL, negatives: [String], enabled: Bool
    ) -> CLICommand {
        var arguments = [
            "edit", "scratches",
            "--roll", roll.path,
        ]
        for negative in negatives {
            arguments.append(contentsOf: ["--negative", negative])
        }
        arguments.append(enabled ? "--on" : "--off")
        return CLICommand(arguments: arguments)
    }

    /// `negative-space edit deband --roll DIR --negative ID (--add-region X,Y,W,H
    /// [--tilt DEG] | --remove-region ID | --axis vertical|horizontal |
    /// --clear) [--on | --off] [--strength S]`
    ///
    /// Protocol version 25 (docs/DEBAND_PLAN.md): one negative's
    /// development-band removal. At most one *structural* option —
    /// `addRegion` (a rect in **display space**, the image as it renders
    /// with a live crop included; the CLI maps it to the TIFF, so Swift
    /// converts nothing), `removeRegion` (a region id), `axis` (the
    /// direction the bands run **as displayed**, `"vertical"` or
    /// `"horizontal"`) or `clear` — and any of `enabled` and `strength`
    /// (0 to 1.5), which never refit. `tiltDegrees` is the added region's
    /// own counter-clockwise tilt as displayed; it is omitted at 0 because
    /// the CLI refuses a `--tilt` without `--add-region`.
    public static func editDeband(
        roll: URL,
        negative: String,
        addRegion: CGRect? = nil,
        tiltDegrees: Double = 0,
        removeRegion: Int? = nil,
        axis: String? = nil,
        clear: Bool = false,
        enabled: Bool? = nil,
        strength: Double? = nil
    ) -> CLICommand {
        var arguments = [
            "edit", "deband",
            "--roll", roll.path,
            "--negative", negative,
        ]
        if let addRegion {
            arguments.append(contentsOf: [
                "--add-region",
                "\(Int(addRegion.minX)),\(Int(addRegion.minY)),\(Int(addRegion.width)),\(Int(addRegion.height))",
            ])
            if tiltDegrees != 0 {
                arguments.append(contentsOf: ["--tilt", String(tiltDegrees)])
            }
        }
        if let removeRegion {
            arguments.append(contentsOf: ["--remove-region", String(removeRegion)])
        }
        if let axis {
            arguments.append(contentsOf: ["--axis", axis])
        }
        if clear {
            arguments.append("--clear")
        }
        switch enabled {
        case .some(true): arguments.append("--on")
        case .some(false): arguments.append("--off")
        case .none: break
        }
        if let strength {
            arguments.append(contentsOf: ["--strength", String(strength)])
        }
        return CLICommand(arguments: arguments)
    }

    /// What `export` writes: the finished positive with every edit
    /// applied, or the stitched negative — not inverted, orange mask
    /// intact, only rotation, flip and crop applied — for inversion in
    /// another program. The raw value is the CLI's `--mode` choice.
    public enum ExportMode: String, Sendable, Hashable, CaseIterable {
        case positive
        case negative
    }

    /// The file format `export` writes. The raw value is the CLI's
    /// `--format` choice.
    public enum ExportFormat: String, Sendable, Hashable, CaseIterable {
        case jpegXL = "jxl"
        case tiff
    }

    /// `negative-space export --roll DIR --output DIR [--negatives ID ...]
    /// [--downsample N] [--mode positive|negative] [--format jxl|tiff]`
    ///
    /// Renders each negative's published pixels as a positive in Adobe
    /// RGB — the recorded tone baked in — or, in `.negative` mode, as the
    /// stitched negative with only its geometry and crop applied, and
    /// writes it as a lossless JPEG XL (or a 16-bit TIFF) into the chosen
    /// folder; the roll's own files are never modified. No selection means
    /// every negative. `downsample`, when set, is the long edge to reduce
    /// each export to (the CLI never upscales an image already smaller
    /// than it). `--mode` and `--format` are only sent when they differ
    /// from the CLI's defaults.
    public static func export(
        roll: URL,
        output: URL,
        negatives: [String] = [],
        downsample: Int? = nil,
        mode: ExportMode = .positive,
        format: ExportFormat = .jpegXL
    ) -> CLICommand {
        var arguments = ["export", "--roll", roll.path, "--output", output.path]
        if !negatives.isEmpty {
            arguments.append("--negatives")
            arguments.append(contentsOf: negatives)
        }
        if let downsample {
            arguments.append(contentsOf: ["--downsample", String(downsample)])
        }
        if mode != .positive {
            arguments.append(contentsOf: ["--mode", mode.rawValue])
        }
        if format != .jpegXL {
            arguments.append(contentsOf: ["--format", format.rawValue])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space stitch --work DIR --roll DIR [--jobs N] [--overwrite] [--allow-partial] [--rig ID]`
    ///
    /// Chunk P2-10's re-stitch path: reads the Phase 1 manifest already in
    /// `work`, verifies every intermediate, and stitches — without paying for
    /// RAW decoding again. `allowPartial` defaults to `true` because a kept
    /// work directory is exactly as likely to be `partial` (kept because one
    /// negative failed) as `complete`, and passing it is a no-op when the
    /// manifest is already `complete`. `overwrite` is only ever set after the
    /// user has explicitly agreed. `--out` became `--roll`;
    /// a re-stitch's target is a roll folder same as
    /// everything else now. `rig` names the calibration profile whose
    /// geometry reaches the stitch warp.
    public static func stitch(
        work: URL,
        roll: URL,
        jobs: Int? = nil,
        overwrite: Bool = false,
        allowPartial: Bool = true,
        rig: String? = nil,
        deferRollRefresh: Bool = false,
        replaces: String? = nil,
        sequenceAs: URL? = nil,
        composeOnly: Bool = false
    ) -> CLICommand {
        var arguments = ["stitch", "--work", work.path, "--roll", roll.path]
        if let jobs {
            arguments.append(contentsOf: ["--jobs", String(jobs)])
        }
        if overwrite {
            arguments.append("--overwrite")
        }
        if allowPartial {
            arguments.append("--allow-partial")
        }
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        if deferRollRefresh {
            arguments.append("--defer-roll-refresh")
        }
        if let replaces {
            arguments.append(contentsOf: ["--replaces", replaces])
        }
        if let sequenceAs {
            arguments.append(contentsOf: ["--sequence-as", sequenceAs.path])
        }
        if composeOnly {
            arguments.append("--compose-only")
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space capture analyze --frame FILE [--baseline FILE ...] --log FILE`
    public static func captureAnalyze(
        frame: URL,
        log: URL,
        baselines: [URL] = []
    ) -> CLICommand {
        var arguments = [
            "capture", "analyze",
            "--frame", frame.path,
            "--log", log.path,
        ]
        for baseline in baselines {
            arguments.append(contentsOf: ["--baseline", baseline.path])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space capture summary --log FILE`
    public static func captureSummary(log: URL) -> CLICommand {
        CLICommand(arguments: ["capture", "summary", "--log", log.path])
    }

    /// `negative-space capture check --work DIR [--rig PROFILE_ID]`
    public static func captureCheck(work: URL, rig: String? = nil) -> CLICommand {
        var arguments = ["capture", "check", "--work", work.path]
        if let rig {
            arguments.append(contentsOf: ["--rig", rig])
        }
        return CLICommand(arguments: arguments)
    }

    /// `negative-space roll refresh --roll DIR`
    public static func rollRefresh(roll: URL) -> CLICommand {
        CLICommand(arguments: ["roll", "refresh", "--roll", roll.path])
    }

    /// `negative-space rig create --name NAME --calibration FILE ...`
    ///
    /// Fits geometric calibration from ChArUco frames and inserts the
    /// profile. The command runs for minutes, driven by `rig_progress`
    /// events.
    public static func rigCreate(
        name: String,
        calibrationFrames: [URL]
    ) -> CLICommand {
        var arguments = [
            "rig", "create",
            "--name", name,
            "--calibration",
        ]
        arguments.append(contentsOf: calibrationFrames.map(\.path))
        return CLICommand(arguments: arguments)
    }

    /// `negative-space rig list`
    public static func rigList() -> CLICommand {
        CLICommand(arguments: ["rig", "list"])
    }

    /// `negative-space rig delete --profile ID`
    ///
    /// The CLI refuses with `RIG_PROFILE_IN_USE` when any roll's
    /// invariants name the profile; the app surfaces that as an alert.
    public static func rigDelete(profile: String) -> CLICommand {
        CLICommand(arguments: ["rig", "delete", "--profile", profile])
    }

    /// `negative-space grid create --name NAME --across N --down N`
    public static func gridCreate(name: String, across: Int, down: Int) -> CLICommand {
        CLICommand(arguments: [
            "grid", "create",
            "--name", name,
            "--across", String(across),
            "--down", String(down),
        ])
    }

    /// `negative-space grid list`
    public static func gridList() -> CLICommand {
        CLICommand(arguments: ["grid", "list"])
    }

    /// `negative-space grid delete --profile ID`
    public static func gridDelete(profile: String) -> CLICommand {
        CLICommand(arguments: ["grid", "delete", "--profile", profile])
    }

    /// `negative-space framelog rolls --status STATUS --base-url URL`
    ///
    /// The token is never an argument. Attach it with
    /// `withEnvironment([FrameLogCredentials.tokenEnvironmentKey: token])`.
    public static func framelogRolls(status: String, baseURL: String) -> CLICommand {
        CLICommand(arguments: [
            "framelog", "rolls",
            "--status", status,
            "--base-url", baseURL,
        ])
    }

    /// `negative-space framelog roll --roll DIR --ref UID|NUMBER --base-url URL`
    public static func framelogRoll(roll: URL, ref: String, baseURL: String) -> CLICommand {
        CLICommand(arguments: [
            "framelog", "roll",
            "--roll", roll.path,
            "--ref", ref,
            "--base-url", baseURL,
        ])
    }

    /// `negative-space framelog apply --roll DIR --ref UID --assignments JSON --base-url URL`
    ///
    /// `assignments` maps each negative's id to its frame number, or to nil
    /// for no frame. The token is attached as for `framelogRolls`.
    public static func framelogApply(
        roll: URL,
        ref: String,
        assignments: [String: Int?],
        baseURL: String
    ) -> CLICommand {
        CLICommand(arguments: [
            "framelog", "apply",
            "--roll", roll.path,
            "--ref", ref,
            "--assignments", framelogAssignmentsJSON(assignments),
            "--base-url", baseURL,
        ])
    }

    /// `{"negative_id": frame_number | null, ...}` with sorted keys, so the
    /// same assignments always produce the same argument.
    static func framelogAssignmentsJSON(_ assignments: [String: Int?]) -> String {
        var object: [String: Any] = [:]
        for (negativeID, frameNumber) in assignments {
            if let frameNumber {
                object[negativeID] = frameNumber
            } else {
                object[negativeID] = NSNull()
            }
        }
        guard
            let data = try? JSONSerialization.data(
                withJSONObject: object,
                options: [.sortedKeys]
            ),
            let json = String(data: data, encoding: .utf8)
        else { return "{}" }
        return json
    }
}

/// Starts CLI sessions against one resolved executable.
///
/// The executable is resolved once, when the runner is created, so a missing
/// helper is reported before any run is attempted rather than on each command.
public struct CLIRunner: Sendable {
    public let executable: URL
    /// Merged over this process's own environment for every session this
    /// runner starts; empty by default, which reproduces the old
    /// inherit-everything behaviour exactly. Tests that invoke the real
    /// bundled helper use this to point `NEGATIVE_SPACE_LIBRARY_DB` at a
    /// per-test database, so they never touch the user's real library.
    public let environmentOverrides: [String: String]
    /// Whether the interactive queries route to the resident helper
    /// actually go there. The app's runner is built with this on; tests
    /// that drive fake one-shot executables keep the default off, so the
    /// existing one-shot tests stay exactly as they are.
    public let daemonRoutingEnabled: Bool

    /// The runner's shared daemon, created on the first routed command.
    /// A reference box because `CLIRunner` is a value type: every copy
    /// shares one daemon, so one runner — and the app has exactly one —
    /// means one resident helper.
    private final class SharedDaemon: @unchecked Sendable {
        private let lock = NSLock()
        private var daemon: CLIDaemon?
        private let executable: URL
        private let environmentOverrides: [String: String]

        init(executable: URL, environmentOverrides: [String: String]) {
            self.executable = executable
            self.environmentOverrides = environmentOverrides
        }

        func get() -> CLIDaemon {
            lock.lock()
            defer { lock.unlock() }
            if let daemon {
                return daemon
            }
            let created = CLIDaemon(
                executable: executable,
                environmentOverrides: environmentOverrides
            )
            daemon = created
            return created
        }
    }

    private let sharedDaemon: SharedDaemon
    private let captureDaemon: SharedDaemon

    public init(
        executable: URL,
        environmentOverrides: [String: String] = [:],
        daemonRouting: Bool = false
    ) {
        self.executable = executable
        self.environmentOverrides = environmentOverrides
        self.daemonRoutingEnabled = daemonRouting
        self.sharedDaemon = SharedDaemon(
            executable: executable,
            environmentOverrides: environmentOverrides
        )
        self.captureDaemon = SharedDaemon(
            executable: executable,
            environmentOverrides: environmentOverrides
        )
    }

    public init(locator: CLILocator = .mainBundle()) throws {
        // The app's one runner routes the Edit tab's queries through the
        // resident helper; tests build their own runners and keep
        // the default.
        self.init(executable: try locator.locate(), daemonRouting: true)
    }

    /// The routing rule: the Edit tab's cheap queries go
    /// to the resident helper; long jobs keep their own one-shot process,
    /// with their own cancellation and progress semantics, and a crash in
    /// one cannot take the interactive session down. `probe`, `prepare`,
    /// `apply-metadata`, `export`, `run`, `stitch`, `rig
    /// create`/`delete` and every `framelog` command stay one-shot;
    /// `roll init`/`rename`/`delete`/
    /// `set-base-frame`/`set-flatfield-reference`/`set-film-kind` mutate
    /// the roll folder and stay one-shot with them.
    static func routesThroughDaemon(_ command: CLICommand) -> Bool {
        var parts = command.arguments.makeIterator()
        guard let head = parts.next() else { return false }
        switch head {
        case "edit":
            return true
        case "roll":
            let sub = parts.next()
            return sub == "info" || sub == "list"
        case "metadata":
            let sub = parts.next()
            return sub == "set" || sub == "values"
        case "grid":
            let sub = parts.next()
            return sub == "create" || sub == "list" || sub == "delete"
        case "rig":
            return parts.next() == "list"
        default:
            return false
        }
    }

    static func routesThroughCaptureDaemon(_ command: CLICommand) -> Bool {
        var parts = command.arguments.makeIterator()
        guard parts.next() == "capture" else { return false }
        return parts.next() == "analyze"
    }

    public func session(for command: CLICommand) -> CLISession {
        let served: CLISession.ServedRequest?
        if daemonRoutingEnabled && Self.routesThroughCaptureDaemon(command) {
            served = CLISession.ServedRequest(
                daemon: captureDaemon.get(),
                requestID: UUID().uuidString
            )
        } else if daemonRoutingEnabled && Self.routesThroughDaemon(command) {
            served = CLISession.ServedRequest(
                daemon: sharedDaemon.get(),
                requestID: UUID().uuidString
            )
        } else {
            served = nil
        }
        // A served request has no child of its own, so the command's
        // variables apply only to a one-shot process.
        let commandEnvironment = served == nil ? command.environment : [:]
        var environment: [String: String]?
        if !environmentOverrides.isEmpty || !commandEnvironment.isEmpty {
            environment = ProcessInfo.processInfo.environment
            environment!.merge(environmentOverrides) { _, override in override }
            environment!.merge(commandEnvironment) { _, override in override }
        }
        return CLISession(
            configuration: CLISession.Configuration(
                executable: executable,
                arguments: command.arguments,
                environment: environment,
                served: served
            )
        )
    }
}
