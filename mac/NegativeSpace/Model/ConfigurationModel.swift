import Foundation
import Observation

/// Configuration state for one prospective run against a selected roll:
/// input folder and catalogue, the user's contiguous selection, the batch's
/// grid (`across` x `down`), and the roll it targets.
///
/// Add Scans is the older single-folder `ContentView` with the
/// output-folder section and the film-date field deleted, the
/// shots-per-negative stepper moved to the roll, and the
/// overwrite-confirmation replaced by the overlap sheet. There is no
/// output-folder picker any more — every run targets whichever roll is
/// selected in the sidebar (`rollURL`). The roll no longer owns
/// `shots_per_negative` at all: the grouping is each stitch batch's own
/// choice (`across` x `down`), required before a run can start, so one roll
/// can hold negatives stitched from different scan counts. A strip is the
/// `down == 1` case.
///
/// Swift never sorts files itself and never re-implements the CLI's
/// selection, grouping, or roll-invariant rules (`CONTRACT.md`'s `probe`).
/// Every rule this type enforces beyond plain
/// UI bookkeeping — contiguity, divisibility, setting consistency, roll
/// overlap — is read back from a `probe --roll` call; this type only
/// decides *when* to call `probe` and how to fold its result into the UI.
/// Selection, grid, roll, and flat-field profile are inert until Convert:
/// `validateSelection()` runs the probe once, immediately before a run.
@MainActor
@Observable
final class ConfigurationModel {
    /// One `warning` or `error` event's stable code and message.
    struct Issue: Sendable, Hashable {
        let code: CLICode
        let message: String
    }

    static let lastInputFolderKey = "com.lonniesmith.negative-space.lastInputFolder"
    static let lastRigProfileKey = "com.lonniesmith.negative-space.lastRigProfile"
    static let lastGridProfileKey = "com.lonniesmith.negative-space.lastGridProfile"
    static let lastFilmFormatKey = "com.lonniesmith.negative-space.lastFilmFormat"
    static let lastAutoCropKey = "com.lonniesmith.negative-space.lastAutoCrop"
    static let lastFilmStockKey = "com.lonniesmith.negative-space.lastFilmStock"
    static let lastFilmKindKey = "com.lonniesmith.negative-space.lastFilmKind"

    let runner: CLIRunner
    private let defaults: UserDefaults

    // MARK: - Input folder and catalogue

    var inputFolder: URL? {
        didSet {
            guard inputFolder != oldValue else { return }
            selectedFiles = []
            catalogue = []
            catalogueWarnings = []
            catalogueError = nil
            clearValidationState()
            if let inputFolder {
                Self.save(inputFolder, forKey: Self.lastInputFolderKey, in: defaults)
                startCatalogueProbe(inputFolder: inputFolder)
            } else {
                catalogueTask?.cancel()
                isCataloguing = false
            }
        }
    }

    private(set) var catalogue: [String] = []
    private(set) var catalogueWarnings: [Issue] = []
    private(set) var catalogueError: Issue?

    // MARK: - Selection and grouping

    var selectedFiles: Set<String> = [] {
        didSet {
            guard selectedFiles != oldValue else { return }
            clearValidationState()
        }
    }

    private(set) var groups: [[String]] = []
    private(set) var selectionWarnings: [Issue] = []
    private(set) var selectionError: Issue?

    // MARK: - The roll this configuration targets

    /// Set by `ContentView` from the sidebar selection. Add
    /// Scans has no folder picker of its own — every run targets whichever
    /// roll is already selected.
    var rollURL: URL? {
        didSet {
            guard rollURL != oldValue else { return }
            if setupSeedRollURL != rollURL {
                setupSeedRollURL = nil
            }
            clearValidationState()
            startRollFetch()
        }
    }

    /// Marks a newly created roll so its first `roll info` fetch applies
    /// the user's last film stock, film type, format and auto-crop choices
    /// from `UserDefaults`.
    func seedRememberedSetup(on rollURL: URL) {
        setupSeedRollURL = rollURL
    }

    /// The roll's attached film-base reference, read from `roll info` when
    /// `rollURL` changes. Required before Convert.
    private(set) var filmBase: FilmBase?
    private(set) var baseFrameError: Issue?
    private(set) var isAttachingBaseFrame = false
    /// The frame last offered as a base frame on this roll, whether or not
    /// it passed, so the user can select its area of clear rebate.
    private(set) var lastBaseFrameURL: URL?

    /// The roll's attached flat-field reference, read from `roll info` when
    /// `rollURL` changes. Required before Convert.
    private(set) var flatField: FlatFieldReference?
    private(set) var flatFieldReferenceError: Issue?
    private(set) var isAttachingFlatFieldReference = false

    /// The roll's film kind, read from `roll info` when `rollURL` changes
    /// and set via `roll set-film-kind` from the Add Scans sheet. Required
    /// before Convert.
    private(set) var filmKind: String?
    private(set) var filmKindLocked = false
    private(set) var filmKindError: Issue?
    private(set) var isSettingFilmKind = false

    /// The roll's film stock (roll-level `film` metadata), read from `roll
    /// info` when `rollURL` changes and written through `metadata set`. Free
    /// text: any value commits, and a new one is saved to the catalog by the
    /// CLI. Committing a stock the catalog knows the kind of also sets
    /// `filmKind` unless that is locked (`applyFilmKind(forStock:)`).
    private(set) var filmStock: String?
    private(set) var filmStockError: Issue?
    private(set) var isSettingFilmStock = false
    /// The film catalog behind the Film field's suggestions and dropdown,
    /// from `metadata values --field film`: most-recently-used first, with
    /// the kind of every stock that has one.
    private(set) var filmCatalog = FilmCatalog()

    /// Called after the roll's film stock or format changed on disk, so the
    /// sidebar (`roll list`) and the Edit/Metadata roll copy do not go
    /// stale. Wired by `ContentView`.
    @ObservationIgnored var onRollDetailsChanged: (() -> Void)?

    /// The roll's saved setup defaults — grid, interval, and film format —
    /// read from `roll info` when `rollURL` changes and set via
    /// `roll set-setup`. Pre-fill hints only, editable at any time (unlike
    /// `filmKind`).
    private(set) var rollGrid: RollCaptureSetup.Grid?
    private(set) var rollIntervalSeconds: Int?
    private(set) var rollFormat: FilmFormat?
    private(set) var rollAutoCrop = false
    private(set) var rollSetupError: Issue?
    private(set) var isSettingRollSetup = false

    @ObservationIgnored private var rollTask: Task<Void, Never>?
    /// When set, the next `roll info` fetch for this URL seeds remembered
    /// format and auto-crop onto a freshly created roll.
    @ObservationIgnored private var setupSeedRollURL: URL?

    // MARK: - The batch's grouping

    /// The grid the batch was scanned in (protocol 10's `--grid AxD`):
    /// `across` runs left-to-right in capture space, `down` top-to-bottom.
    /// `across` is `nil` until the user picks one on the Add Scans stage —
    /// that is the "not chosen yet" state, and it gates `runEnabled`.
    var across: Int? {
        didSet {
            guard across != oldValue else { return }
            clearValidationState()
        }
    }

    /// Defaults to 1 and is not optional: a plain strip run needs one
    /// selection (Across), not two. `down == 1` keeps the CLI command a
    /// `--per-negative` run, byte-identical to a pre-grid command line.
    var down: Int = 1 {
        didSet {
            guard down != oldValue else { return }
            // The product must stay within MAX_PER_NEGATIVE (12) and
            // min(across, down) <= 2; with down capped at 2 that reduces
            // to clamping Across to 12 / down.
            if let across, across * down > Self.maxPerNegative {
                self.across = Self.maxPerNegative / down
            }
            clearValidationState()
        }
    }

    /// The saved grid configuration preset chosen for this batch. When set,
    /// `applyGridDimensions(from:)` fills `across` and `down` from the preset.
    /// Persisted as the user's last choice, the same as the flat-field profile.
    var gridProfileID: String? {
        didSet {
            guard gridProfileID != oldValue else { return }
            if let gridProfileID {
                defaults.set(gridProfileID, forKey: Self.lastGridProfileKey)
            } else {
                defaults.removeObject(forKey: Self.lastGridProfileKey)
            }
            clearValidationState()
        }
    }

    /// Scans stitched into each negative — the product the grouping
    /// preview uses. Computed from the stored grid dimensions; `nil` until
    /// Across is chosen.
    var perNegative: Int? {
        across.map { $0 * down }
    }

    static let maxPerNegative = 12

    // MARK: - Rig profile

    /// The rig profile this run applies. Optional — a run may proceed
    /// without geometric calibration. Defaulted from and persisted as the
    /// user's last choice, the same as the input folder.
    var rigProfileID: String? {
        didSet {
            guard rigProfileID != oldValue else { return }
            if let rigProfileID {
                defaults.set(rigProfileID, forKey: Self.lastRigProfileKey)
            } else {
                defaults.removeObject(forKey: Self.lastRigProfileKey)
            }
            clearValidationState()
        }
    }

    /// A `probe --roll` failure specific to the roll itself — missing,
    /// unreadable, unsupported, or invariant-mismatched — as opposed to one
    /// the selection alone caused.
    private(set) var rollError: Issue?

    // MARK: - Status

    /// The catalogue probe and the Convert-time validation probe are
    /// independent round trips; each clears only its own flag when it
    /// finishes.
    private(set) var isCataloguing = false
    private(set) var isValidating = false
    var isProbing: Bool { isCataloguing || isValidating }

    @ObservationIgnored private var catalogueTask: Task<Void, Never>?
    @ObservationIgnored private var validationTask: Task<Void, Never>?

    init(runner: CLIRunner, defaults: UserDefaults = AppEnvironment.defaults) {
        self.runner = runner
        self.defaults = defaults
        inputFolder = Self.loadURL(forKey: Self.lastInputFolderKey, in: defaults)
        rigProfileID = defaults.string(forKey: Self.lastRigProfileKey)
        gridProfileID = defaults.string(forKey: Self.lastGridProfileKey)
        if let inputFolder {
            startCatalogueProbe(inputFolder: inputFolder)
        }
    }

    // MARK: - Derived state

    /// Section 3.4/3.5's roll-invariant and roll-folder codes — the ones
    /// only the roll itself can cause, as opposed to the selection.
    private static let rollRelatedCodes: Set<CLICode> = [
        .rollNotFound,
        .badManifest,
        .rollManifestUnsupported,
        .rollInvariantMismatch,
        .outputNotWritable,
    ]

    /// Form completeness for Convert — not validation success. Invalid
    /// selections are discovered by clicking Convert, which calls
    /// `validateSelection()`.
    var runEnabled: Bool {
        perNegative != nil
            && !selectedFiles.isEmpty
            && rollURL != nil
            && filmKind != nil
            && (filmBase != nil || !requiresBaseFrame)
            && flatField != nil
    }

    /// A silver black-and-white roll needs no base frame: the CLI collapses
    /// it to one channel, which never reads the base frame's 3-channel
    /// colour anchor (`stitch` accepts such a roll without one).
    var requiresBaseFrame: Bool {
        filmKind != FilmKindChoice.monochrome.rawValue
    }

    /// Where one catalogue entry lives on disk, for display only.
    ///
    /// `name` must be a catalogue entry: the CLI found it, the CLI named it,
    /// and this only rejoins it to the folder the CLI was pointed at.
    /// Nothing here discovers, filters, or orders files.
    func fileURL(for name: String) -> URL? {
        inputFolder?.appending(path: name, directoryHint: .notDirectory)
    }

    /// The selection in canonical order. Filters the catalogue rather than
    /// iterating `selectedFiles`, whose `Set` has no meaningful order at all
    /// (Swift never sorts files itself).
    var selectedFilesInCanonicalOrder: [String] {
        catalogue.filter { selectedFiles.contains($0) }
    }

    /// Cmd-A: every catalogue entry joins the selection.
    func selectAll() {
        selectedFiles = Set(catalogue)
    }

    /// Cmd-D: the selection empties out.
    func deselectAll() {
        selectedFiles = []
    }

    /// Applies one saved grid preset's dimensions without clearing
    /// `gridProfileID`.
    func applyGridDimensions(from profile: GridProfile) {
        down = profile.down
        across = profile.across
    }

    /// The `run` invocation this configuration describes from its current
    /// form fields, or `nil` when the form is incomplete. Does not require
    /// prior validation — `ContentView` validates before starting a run.
    func buildRunCommand() -> CLICommand? {
        guard runEnabled, let inputFolder, let rollURL, let across else {
            return nil
        }
        return .run(
            input: inputFolder,
            files: selectedFilesInCanonicalOrder,
            roll: rollURL,
            across: across,
            down: down,
            skipSources: [],
            rig: rigProfileID
        )
    }

    /// Backward-compatible alias for tests and call sites that expect the
    /// old name.
    func runCommand() -> CLICommand? {
        buildRunCommand()
    }

    // MARK: - Probing

    /// Clears grouping preview and validation results from a prior Convert
    /// attempt. Called when any inert-until-Convert setting changes.
    func clearValidationState() {
        validationTask?.cancel()
        validationTask = nil
        groups = []
        selectionWarnings = []
        selectionError = nil
        rollError = nil
        baseFrameError = nil
        flatFieldReferenceError = nil
        filmKindError = nil
        filmStockError = nil
        isValidating = false
    }

    /// The film catalog (`metadata values --field film`): stock names,
    /// most-recently-used first, and the kind of each one that has a kind.
    struct FilmCatalog: Sendable, Equatable {
        var stocks: [String] = []
        var kinds: [String: String] = [:]

        /// The kind (`colour` / `monochrome`) the catalog records for
        /// `stock`, matched ignoring case and surrounding whitespace.
        func kind(forStock stock: String) -> String? {
            let wanted = stock.trimmingCharacters(in: .whitespacesAndNewlines)
            if let exact = kinds[wanted] { return exact }
            return kinds.first {
                $0.key.localizedCaseInsensitiveCompare(wanted) == .orderedSame
            }?.value
        }
    }

    /// The film kind choosing `stock` should set, or `nil` when the kind
    /// must be left alone: it is locked (never even attempted), the stock is
    /// unknown to the catalog (a user-typed stock), or the roll already has
    /// that kind. The one place the rule lives, so Add Scans, Capture and
    /// the Metadata stage cannot drift apart.
    static func filmKindToApply(
        forStock stock: String?,
        catalog: FilmCatalog,
        currentKind: String?,
        isLocked: Bool
    ) -> String? {
        guard !isLocked, let stock, let kind = catalog.kind(forStock: stock),
            FilmKindChoice(rawValue: kind) != nil, kind != currentKind
        else { return nil }
        return kind
    }

    /// Sets (or clears, with `nil` or empty text) the roll's film stock
    /// immediately — a failure surfaces inline. On success the catalog is
    /// re-read (the CLI saves a new stock to it) and the film kind follows
    /// the stock where the catalog knows it.
    func setFilmStock(_ stock: String?) async {
        guard let rollURL else { return }
        let stock = Self.normalizedFilmStock(stock)
        filmStockError = nil
        isSettingFilmStock = true
        defer { isSettingFilmStock = false }

        if let error = await Self.runSetFilmStock(runner: runner, roll: rollURL, stock: stock) {
            filmStockError = error
            return
        }
        guard self.rollURL == rollURL else { return }
        filmStock = stock
        if let stock {
            defaults.set(stock, forKey: Self.lastFilmStockKey)
        } else {
            defaults.removeObject(forKey: Self.lastFilmStockKey)
        }
        await reloadFilmCatalog()
        await applyFilmKind(forStock: stock)
        onRollDetailsChanged?()
    }

    /// Takes in a film stock committed somewhere other than this model (the
    /// Metadata stage's Film field, written through `EditModel`): mirrors
    /// the value and routes it through the same film-kind rule. The caller
    /// refreshes whatever else shows the roll.
    func filmStockCommittedElsewhere(_ stock: String?) async {
        filmStock = Self.normalizedFilmStock(stock)
        await reloadFilmCatalog()
        await applyFilmKind(forStock: filmStock)
    }

    /// Sets the film kind a just-committed `stock` implies, if the rule in
    /// `filmKindToApply` says to.
    func applyFilmKind(forStock stock: String?) async {
        guard
            let kind = Self.filmKindToApply(
                forStock: stock,
                catalog: filmCatalog,
                currentKind: filmKind,
                isLocked: filmKindLocked
            )
        else { return }
        await setFilmKind(kind)
    }

    /// Re-reads the film catalog without waiting for it.
    func refreshFilmCatalog() {
        Task { await reloadFilmCatalog() }
    }

    func reloadFilmCatalog() async {
        if let catalog = await Self.fetchFilmCatalog(runner: runner) {
            filmCatalog = catalog
        }
    }

    private static func normalizedFilmStock(_ stock: String?) -> String? {
        let trimmed = stock?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return trimmed.isEmpty ? nil : trimmed
    }

    /// Sets the roll's film kind immediately — gate failures surface inline,
    /// not at Convert.
    func setFilmKind(_ filmKind: String) async {
        guard let rollURL else { return }
        filmKindError = nil
        isSettingFilmKind = true
        defer { isSettingFilmKind = false }

        let result = await Self.runSetFilmKind(
            runner: runner,
            roll: rollURL,
            filmKind: filmKind
        )
        if let error = result.error {
            filmKindError = error
            return
        }
        self.filmKind = result.filmKind
        filmKindLocked = result.filmKindLocked
        if let kind = result.filmKind {
            defaults.set(kind, forKey: Self.lastFilmKindKey)
        }
    }

    /// Attaches or replaces the roll's film-base reference immediately —
    /// gate failures surface inline, not at Convert.
    func attachBaseFrame(at frameURL: URL, region: BaseFrameRegion? = nil) async {
        guard let rollURL else { return }
        baseFrameError = nil
        lastBaseFrameURL = frameURL
        isAttachingBaseFrame = true
        defer { isAttachingBaseFrame = false }

        let result = await Self.runSetBaseFrame(
            runner: runner,
            roll: rollURL,
            frame: frameURL,
            region: region
        )
        for warning in result.warnings {
            selectionWarnings.append(warning)
        }
        if let error = result.error {
            baseFrameError = error
            return
        }
        filmBase = result.filmBase
    }

    /// Attaches or replaces the roll's flat-field reference immediately —
    /// gate failures surface inline, not at Convert.
    func attachFlatFieldReference(at frameURL: URL) async {
        guard let rollURL else { return }
        flatFieldReferenceError = nil
        isAttachingFlatFieldReference = true
        defer { isAttachingFlatFieldReference = false }

        let result = await Self.runSetFlatFieldReference(
            runner: runner,
            roll: rollURL,
            frame: frameURL,
            rig: rigProfileID
        )
        for warning in result.warnings {
            selectionWarnings.append(warning)
        }
        if let error = result.error {
            flatFieldReferenceError = error
            return
        }
        flatField = result.flatField
    }

    /// Called when the Capture sheet attaches a bare-light reference so Add
    /// Scans stays in sync without a second CLI round trip.
    func receiveFlatFieldReference(_ reference: FlatFieldReference) {
        flatField = reference
        flatFieldReferenceError = nil
    }

    /// Called when the Capture sheet attaches a base frame, for the same
    /// reason as `receiveFlatFieldReference`: otherwise this model's stale
    /// (nil) `filmBase` is copied back over Capture's on the next roll sync.
    func receiveFilmBase(_ filmBase: FilmBase) {
        self.filmBase = filmBase
        baseFrameError = nil
    }

    /// Re-reads the lock state after a stitch publishes: the roll's first
    /// published negative locks the base frame, bare-light reference and
    /// film kind on disk, and none of this model's copies would otherwise
    /// learn of it until the roll is reselected. Unlike `startRollFetch`
    /// this keeps the current values on screen while it reads, and it leaves
    /// the editable setup (grid, interval, format) alone.
    func refreshRollLocks() {
        Task { await reloadRollLocks() }
    }

    func reloadRollLocks() async {
        guard let rollURL else { return }
        let setup = await Self.fetchRollSetup(runner: runner, roll: rollURL)
        guard self.rollURL == rollURL else { return }
        if let filmBase = setup.filmBase { self.filmBase = filmBase }
        if let flatField = setup.flatField { self.flatField = flatField }
        if setup.filmKindLocked { filmKindLocked = true }
    }

    private func startRollFetch() {
        rollTask?.cancel()
        filmBase = nil
        baseFrameError = nil
        lastBaseFrameURL = nil
        flatField = nil
        flatFieldReferenceError = nil
        filmKind = nil
        filmKindLocked = false
        filmKindError = nil
        filmStock = nil
        filmStockError = nil
        rollGrid = nil
        rollIntervalSeconds = nil
        rollFormat = nil
        rollSetupError = nil
        guard let rollURL else { return }
        rollTask = Task { [weak self, runner] in
            let setup = await Self.fetchRollSetup(runner: runner, roll: rollURL)
            guard let self, !Task.isCancelled else { return }
            self.filmBase = setup.filmBase
            self.flatField = setup.flatField
            self.filmKind = setup.filmKind
            self.filmKindLocked = setup.filmKindLocked
            self.filmStock = setup.filmStock
            self.rollGrid = setup.captureSetup?.grid
            self.rollIntervalSeconds = setup.captureSetup?.intervalSeconds
            self.rollFormat = setup.captureSetup?.format
            self.rollAutoCrop = setup.captureSetup?.autoCrop ?? false
            await self.applyRememberedSetupIfSeeded(
                rollURL: rollURL,
                loadedFormat: setup.captureSetup?.format
            )
        }
    }

    private func applyRememberedSetupIfSeeded(rollURL: URL, loadedFormat: FilmFormat?) async {
        guard setupSeedRollURL == rollURL else { return }
        setupSeedRollURL = nil
        guard self.rollURL == rollURL else { return }
        if loadedFormat == nil,
            let raw = defaults.string(forKey: Self.lastFilmFormatKey),
            let format = FilmFormat(rawValue: raw)
        {
            await setRollFormat(format)
        }
        guard self.rollURL == rollURL else { return }
        if defaults.object(forKey: Self.lastAutoCropKey) != nil {
            let remembered = defaults.bool(forKey: Self.lastAutoCropKey)
            if rollAutoCrop != remembered {
                await setRollAutoCrop(remembered)
            }
        }
        guard self.rollURL == rollURL else { return }
        // The stock first: committing one the catalog knows also sets the
        // film type, so the remembered type only fills what is still unset.
        if filmStock == nil, let stock = defaults.string(forKey: Self.lastFilmStockKey) {
            await setFilmStock(stock)
        }
        guard self.rollURL == rollURL else { return }
        if filmKind == nil, !filmKindLocked,
            let kind = defaults.string(forKey: Self.lastFilmKindKey),
            FilmKindChoice(rawValue: kind) != nil
        {
            await setFilmKind(kind)
        }
    }

    /// Sets the roll's saved grid immediately — a pre-fill default for the
    /// next capture/stitch run, editable at any time.
    func setRollGrid(across: Int, down: Int) async {
        guard let rollURL else { return }
        rollSetupError = nil
        isSettingRollSetup = true
        defer { isSettingRollSetup = false }

        let result = await Self.runSetRollSetup(
            runner: runner,
            roll: rollURL,
            grid: (across, down)
        )
        if let error = result.error {
            rollSetupError = error
            return
        }
        rollGrid = RollCaptureSetup.Grid(across: across, down: down)
    }

    /// Sets the roll's saved capture interval immediately.
    func setRollIntervalSeconds(_ seconds: Int) async {
        guard let rollURL else { return }
        rollSetupError = nil
        isSettingRollSetup = true
        defer { isSettingRollSetup = false }

        let result = await Self.runSetRollSetup(
            runner: runner,
            roll: rollURL,
            intervalSeconds: seconds
        )
        if let error = result.error {
            rollSetupError = error
            return
        }
        rollIntervalSeconds = seconds
    }

    /// Sets the roll's saved film format immediately.
    func setRollFormat(_ format: FilmFormat) async {
        guard let rollURL else { return }
        rollSetupError = nil
        isSettingRollSetup = true
        defer { isSettingRollSetup = false }

        let result = await Self.runSetRollSetup(
            runner: runner,
            roll: rollURL,
            format: format.rawValue
        )
        if let error = result.error {
            rollSetupError = error
            return
        }
        rollFormat = format
        defaults.set(format.rawValue, forKey: Self.lastFilmFormatKey)
        onRollDetailsChanged?()
    }

    /// Sets the roll's auto-crop flag immediately.
    func setRollAutoCrop(_ enabled: Bool) async {
        guard let rollURL else { return }
        rollSetupError = nil
        isSettingRollSetup = true
        defer { isSettingRollSetup = false }

        let result = await Self.runSetRollSetup(
            runner: runner,
            roll: rollURL,
            autoCrop: enabled
        )
        if let error = result.error {
            rollSetupError = error
            return
        }
        rollAutoCrop = enabled
        defaults.set(enabled, forKey: Self.lastAutoCropKey)
    }

    /// Runs `probe --files` with the current selection, grid, roll, and
    /// flat-field profile. Returns `true` when the selection is runnable.
    /// Populates `groups`, warnings, and errors for the UI.
    @discardableResult
    func validateSelection() async -> Bool {
        validationTask?.cancel()
        guard let inputFolder, !selectedFiles.isEmpty, let across else {
            clearValidationState()
            return false
        }

        let rollURL = rollURL
        let files = selectedFilesInCanonicalOrder
        let rigProfileID = rigProfileID
        let down = down

        isValidating = true
        let task = Task { [runner] () -> ProbeCallResult in
            await Self.runProbe(
                runner: runner,
                command: .probe(
                    input: inputFolder,
                    files: files,
                    roll: rollURL,
                    across: across,
                    down: down,
                    rig: rigProfileID
                )
            )
        }
        validationTask = Task {
            _ = await task.value
        }
        let result = await task.value
        guard !Task.isCancelled else { return false }
        apply(result)
        isValidating = false
        return selectionError == nil && rollError == nil
    }

    private func startCatalogueProbe(inputFolder: URL) {
        catalogueTask?.cancel()
        isCataloguing = true
        catalogueTask = Task { [weak self, runner] in
            let result = await Self.runProbe(runner: runner, command: .probe(input: inputFolder))
            guard let self, !Task.isCancelled else { return }
            self.catalogue = result.catalogue ?? []
            self.catalogueWarnings = result.warnings
            self.catalogueError = result.error
            self.isCataloguing = false
        }
    }

    /// `probe`'s single-outcome design (`CONTRACT.md`) means one call either
    /// produces a `probe_result` or an `error`, never a partial mix — so on
    /// failure every derived field here is cleared, not just the ones the
    /// failing step would have touched.
    private func apply(_ result: ProbeCallResult) {
        selectionWarnings = result.warnings

        if let error = result.error {
            groups = []
            if Self.rollRelatedCodes.contains(error.code) {
                selectionError = nil
                rollError = error
            } else {
                selectionError = error
                rollError = nil
            }
            return
        }

        selectionError = nil
        rollError = nil
        groups = result.groups ?? []
    }

    // MARK: - Folder memory

    private static func loadURL(forKey key: String, in defaults: UserDefaults) -> URL? {
        defaults.url(forKey: key)
    }

    private static func save(_ url: URL, forKey key: String, in defaults: UserDefaults) {
        defaults.set(url, forKey: key)
    }

    // MARK: - Running one probe call and reading its result

    struct ProbeCallResult: Sendable {
        var catalogue: [String]?
        var groups: [[String]]?
        var warnings: [Issue] = []
        var error: Issue?
    }

    private static func runProbe(runner: CLIRunner, command: CLICommand) async -> ProbeCallResult {
        var result = ProbeCallResult()
        do {
            let session = runner.session(for: command)
            for await output in try await session.start() {
                switch output {
                case .event(let event):
                    switch event.kind {
                    case .probeResult:
                        result.catalogue = event.catalogue
                        result.groups = event.groups
                    case .warning:
                        if let code = event.code, let message = event.message {
                            result.warnings.append(Issue(code: code, message: message))
                        }
                    case .error:
                        if let code = event.code, let message = event.message {
                            result.error = Issue(code: code, message: message)
                        }
                    default:
                        break
                    }
                case .log, .failure, .completed:
                    break
                }
            }
        } catch {
            // Launch failure: nothing more to report than "no result"; the
            // relevant state (catalogue/groups/etc.) simply stays empty.
        }
        return result
    }

    private struct SetBaseFrameResult: Sendable {
        var filmBase: FilmBase?
        var warnings: [Issue] = []
        var error: Issue?
    }

    private struct RollSetup: Sendable {
        var filmBase: FilmBase?
        var flatField: FlatFieldReference?
        var filmKind: String?
        var filmKindLocked: Bool
        var captureSetup: RollCaptureSetup?
        var filmStock: String?
    }

    private static func fetchRollSetup(runner: CLIRunner, roll: URL) async -> RollSetup {
        var manifest: RollManifest?
        do {
            for await output in try await runner.session(for: .rollInfo(roll: roll)).start() {
                guard case .event(let event) = output, event.kind == .rollInfo,
                    let fields = event.manifest
                else { continue }
                manifest = RollManifest(fields: fields)
            }
        } catch {
            return RollSetup(filmBase: nil, flatField: nil, filmKind: nil, filmKindLocked: false)
        }
        return RollSetup(
            filmBase: manifest?.filmBase,
            flatField: manifest?.flatField,
            filmKind: manifest?.filmKind,
            filmKindLocked: !(manifest?.runs.isEmpty ?? true),
            captureSetup: manifest?.captureSetup,
            filmStock: manifest?.metadata.film
        )
    }

    private struct SetRollSetupResult: Sendable {
        var error: Issue?
    }

    private static func runSetRollSetup(
        runner: CLIRunner,
        roll: URL,
        grid: (across: Int, down: Int)? = nil,
        intervalSeconds: Int? = nil,
        format: String? = nil,
        autoCrop: Bool? = nil
    ) async -> SetRollSetupResult {
        var result = SetRollSetupResult()
        do {
            let session = runner.session(
                for: .rollSetSetup(
                    roll: roll, grid: grid, intervalSeconds: intervalSeconds, format: format, autoCrop: autoCrop
                )
            )
            for await output in try await session.start() {
                switch output {
                case .event(let event):
                    if event.kind == .error, let code = event.code, let message = event.message {
                        result.error = Issue(code: code, message: message)
                    }
                case .log, .failure, .completed:
                    break
                }
            }
        } catch {
            return result
        }
        return result
    }

    private static func fetchFilmBase(runner: CLIRunner, roll: URL) async -> FilmBase? {
        await fetchRollSetup(runner: runner, roll: roll).filmBase
    }

    private static func fetchFlatField(runner: CLIRunner, roll: URL) async -> FlatFieldReference? {
        await fetchRollSetup(runner: runner, roll: roll).flatField
    }

    private static func runSetBaseFrame(
        runner: CLIRunner,
        roll: URL,
        frame: URL,
        region: BaseFrameRegion?
    ) async -> SetBaseFrameResult {
        var result = SetBaseFrameResult()
        var succeeded = false
        do {
            let session = runner.session(
                for: .rollSetBaseFrame(roll: roll, frame: frame, region: region)
            )
            for await output in try await session.start() {
                switch output {
                case .event(let event):
                    switch event.kind {
                    case .baseFrameSet:
                        succeeded = true
                    case .warning:
                        if let code = event.code, let message = event.message {
                            result.warnings.append(Issue(code: code, message: message))
                        }
                    case .error:
                        if let code = event.code, let message = event.message {
                            result.error = Issue(code: code, message: message)
                        }
                    default:
                        break
                    }
                case .log, .failure, .completed:
                    break
                }
            }
        } catch {
            return result
        }
        if succeeded, result.error == nil {
            result.filmBase = await fetchFilmBase(runner: runner, roll: roll)
        }
        return result
    }

    private struct SetFlatFieldReferenceResult: Sendable {
        var flatField: FlatFieldReference?
        var warnings: [Issue] = []
        var error: Issue?
    }

    private static func runSetFlatFieldReference(
        runner: CLIRunner,
        roll: URL,
        frame: URL,
        rig: String?
    ) async -> SetFlatFieldReferenceResult {
        var result = SetFlatFieldReferenceResult()
        var succeeded = false
        do {
            let session = runner.session(
                for: .rollSetFlatFieldReference(roll: roll, frame: frame, rig: rig)
            )
            for await output in try await session.start() {
                switch output {
                case .event(let event):
                    switch event.kind {
                    case .flatFieldReferenceSet:
                        succeeded = true
                    case .warning:
                        if let code = event.code, let message = event.message {
                            result.warnings.append(Issue(code: code, message: message))
                        }
                    case .error:
                        if let code = event.code, let message = event.message {
                            result.error = Issue(code: code, message: message)
                        }
                    default:
                        break
                    }
                case .log, .failure, .completed:
                    break
                }
            }
        } catch {
            return result
        }
        if succeeded, result.error == nil {
            result.flatField = await fetchFlatField(runner: runner, roll: roll)
        }
        return result
    }

    /// `metadata set` with a roll-level `film` (`null` clears it). The CLI
    /// saves a new value to the film catalog as part of the write.
    private static func runSetFilmStock(
        runner: CLIRunner,
        roll: URL,
        stock: String?
    ) async -> Issue? {
        let value: Any = stock ?? NSNull()
        guard
            let data = try? JSONSerialization.data(withJSONObject: ["roll": ["film": value]]),
            let payload = String(data: data, encoding: .utf8)
        else { return nil }
        var error: Issue?
        do {
            let session = runner.session(for: .metadataSet(roll: roll, payload: payload))
            for await output in try await session.start() {
                if case .event(let event) = output, event.kind == .error,
                    let code = event.code, let message = event.message
                {
                    error = Issue(code: code, message: message)
                }
            }
        } catch {
            return nil
        }
        return error
    }

    /// `metadata values --field film`: the catalog's stocks (MRU first) and
    /// their kinds. `nil` when the call produced no `metadata_values`.
    private static func fetchFilmCatalog(runner: CLIRunner) async -> FilmCatalog? {
        var catalog: FilmCatalog?
        do {
            let session = runner.session(for: .metadataValues(field: "film"))
            for await output in try await session.start() {
                guard case .event(let event) = output, event.kind == .metadataValues,
                    let values = event.metadataFieldValues
                else { continue }
                catalog = FilmCatalog(stocks: values, kinds: event.metadataFilmKinds ?? [:])
            }
        } catch {
            return nil
        }
        return catalog
    }

    private struct SetFilmKindResult: Sendable {
        var filmKind: String?
        var filmKindLocked = false
        var error: Issue?
    }

    private static func runSetFilmKind(
        runner: CLIRunner,
        roll: URL,
        filmKind: String
    ) async -> SetFilmKindResult {
        var result = SetFilmKindResult()
        var succeeded = false
        do {
            let session = runner.session(
                for: .rollSetFilmKind(roll: roll, filmKind: filmKind)
            )
            for await output in try await session.start() {
                switch output {
                case .event(let event):
                    switch event.kind {
                    case .error:
                        if let code = event.code, let message = event.message {
                            result.error = Issue(code: code, message: message)
                        }
                    default:
                        break
                    }
                case .completed(let completion):
                    if completion.outcome == .success {
                        succeeded = true
                    }
                case .log, .failure:
                    break
                }
            }
        } catch {
            return result
        }
        if succeeded, result.error == nil {
            let setup = await fetchRollSetup(runner: runner, roll: roll)
            result.filmKind = setup.filmKind
            result.filmKindLocked = setup.filmKindLocked
        }
        return result
    }

    // MARK: - Testing

    /// Waits for any probe currently in flight to finish applying its
    /// result to this model's state. Test-only: production code drives
    /// everything from `@Observable`'s change notifications instead.
    func waitForPendingProbes() async {
        await catalogueTask?.value
        await validationTask?.value
        await rollTask?.value
    }
}
