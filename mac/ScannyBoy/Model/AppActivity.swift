import Foundation
import Observation

/// Section 3.10's "one helper at a time" is an app-wide invariant, but
/// `RunModel`, `EditModel`, `ExportModel`, `RigModel`, and
/// `ConfigurationModel` each drive their own `CLISession` and track their
/// own busy flag. This is the single derived source of truth every view
/// gates on instead of reading `run.isActive` alone, which only ever
/// covered `RunModel`'s own helper.
///
/// Tethered capture relaxes the rule: the Capture sheet stays live while a
/// roll's stitch queue drains (docs/TETHER_PLAN.md §4.2).
@MainActor
@Observable
final class AppActivity {
    private let run: RunModel
    private let edit: EditModel
    private let export: ExportModel
    private let rig: RigModel
    private let configuration: ConfigurationModel
    private let capture: CaptureSessionModel
    private let stitchQueue: StitchQueueModel

    init(
        run: RunModel,
        edit: EditModel,
        export: ExportModel,
        rig: RigModel,
        configuration: ConfigurationModel,
        capture: CaptureSessionModel,
        stitchQueue: StitchQueueModel
    ) {
        self.run = run
        self.edit = edit
        self.export = export
        self.rig = rig
        self.configuration = configuration
        self.capture = capture
        self.stitchQueue = stitchQueue
    }

    /// Global busy: blocks most workspace chrome, but not the Capture sheet.
    var isBusy: Bool {
        isBusyIgnoringSliderCommits || edit.isSettingTone || edit.isSettingColor
    }

    /// `isBusy` without a tone or colour commit in flight. The Edit stage
    /// gates on this: the sliders stay live while their own commit runs (a
    /// newer commit supersedes it) and the filmstrip stays selectable.
    var isBusyIgnoringSliderCommits: Bool {
        run.isActive
            || edit.isWritingExceptSliderCommits
            || edit.isSuggestingCrop
            || export.isExporting
            || rig.isCreating
            || configuration.isAttachingBaseFrame
            || configuration.isAttachingFlatFieldReference
            || configuration.isSettingFilmKind
            || configuration.isSettingFilmStock
            || configuration.isValidating
    }

    /// What the status bar says about the work in flight, or nil when idle.
    /// Edit progress first, since it is the most specific; the rest are
    /// generic because those models do not report per-item progress here.
    var statusText: String? {
        if let progress = edit.progress, !progress.isSliderCommit { return progress.title }
        if run.isActive { return "Converting…" }
        if export.isExporting { return "Exporting…" }
        if rig.isCreating { return "Creating rig…" }
        if configuration.isAttachingBaseFrame
            || configuration.isAttachingFlatFieldReference
            || configuration.isSettingFilmKind
            || configuration.isSettingFilmStock
            || configuration.isValidating
        {
            return "Saving roll settings…"
        }
        if edit.isSuggestingCrop { return "Suggesting crop…" }
        if edit.isWritingExceptSliderCommits { return "Applying edit…" }
        return nil
    }

    /// Per-negative progress for the status bar, when the work reports it.
    var statusProgress: (completed: Int, total: Int)? {
        guard let progress = edit.progress, !progress.isSliderCommit else { return nil }
        return (progress.completed, progress.total)
    }

    /// Whether roll-writing controls should be disabled for this roll.
    func isRollWriteLocked(for rollURL: URL?) -> Bool {
        guard let rollURL else { return isBusy }
        if capture.isSessionOpen, capture.rollURL == rollURL { return true }
        if stitchQueue.hasWork(on: rollURL) { return true }
        return isBusy
    }

    /// Whether the sidebar should refuse roll selection changes.
    /// §4.2: only capture work in progress pins the sidebar — an open
    /// negative (including one left open by a dropped connection, §2.5,
    /// which would otherwise resume into another roll's folder), a one-shot,
    /// or an unresolved leftover. A camera that is merely connected between
    /// negatives does not, and a background stitch queue disables
    /// roll-writing controls per roll, not roll switching.
    var isSidebarSelectionLocked: Bool {
        if capture.holdsRoll { return true }
        return isBusy
    }
}
