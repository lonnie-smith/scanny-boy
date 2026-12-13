import AppKit
import SwiftUI

/// The Tethered Capture stage, shown in `RollIntakeSheet` for the roll it
/// was opened on.
struct CaptureStageView: View {
    @Bindable var capture: CaptureSessionModel
    @Bindable var model: ConfigurationModel
    @Bindable var stitchQueue: StitchQueueModel
    let rig: RigModel
    let grid: GridModel
    let activity: AppActivity
    @FocusState private var captureFocused: Bool
    @State private var isConfirmingDiscard = false
    @State private var isConfirmingDiscardNegative = false
    @State private var isPickingRescanTarget = false

    private let intervalChoices = [2, 3, 4, 5, 6, 8, 10]

    private var isRollLocked: Bool {
        activity.isRollWriteLocked(for: capture.rollURL) && !capture.isSessionOpen
    }

    var body: some View {
        VStack(spacing: 0) {
            captureKeyFocusSink
            Form {
                // Locked per section, not on the Form: disabling the Form
                // also disables its scrolling, stranding the lower sections
                // behind the queue list while the roll is being stitched.
                setupSection.disabled(isRollLocked)
                // Connecting writes nothing to the roll, so it stays usable.
                connectionSection
                flatFieldReferenceSection.disabled(isRollLocked)
                baseFrameSection.disabled(isRollLocked)
                leftoverSection.disabled(isRollLocked)
            }
            .formStyle(.grouped)

            // Pinned below the scrolling setup form, so progress updates
            // elsewhere never scroll the captured frames out of view.
            Divider()
            Form {
                sequenceSection.disabled(isRollLocked)
            }
            .formStyle(.grouped)
            .frame(minHeight: 220, idealHeight: 340, maxHeight: .infinity)
            .layoutPriority(1)

            if !stitchQueue.negatives(for: capture.rollURL).isEmpty {
                CaptureQueueList(
                    stitchQueue: stitchQueue,
                    rollURL: capture.rollURL,
                    canRescan: canRescan,
                    onRescan: { entry in capture.beginRescan(rescanTarget(for: entry)) }
                )
                .padding(.vertical, 8)
            }

            discardButton
                .padding(.horizontal)
                .padding(.bottom, 8)
        }
        .sheet(isPresented: $isPickingRescanTarget) {
            if let rollURL = capture.rollURL {
                RescanPickerSheet(
                    runner: capture.runner,
                    rollURL: rollURL,
                    captureFolder: capture.captureFolder,
                    isPending: { negativeID in
                        stitchQueue.hasPendingReplacement(rollNegativeID: negativeID, entryID: nil)
                    },
                    onPick: { target in capture.beginRescan(target) }
                )
            }
        }
        .confirmationDialog(
            "Discard unpublished captures?",
            isPresented: $isConfirmingDiscard
        ) {
            Button("Discard", role: .destructive) {
                discardUnpublishedCaptures()
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(discardConfirmationMessage)
        }
        .confirmationDialog(
            "Discard this negative?",
            isPresented: $isConfirmingDiscardNegative
        ) {
            Button("Discard", role: .destructive) {
                capture.discardStoppedNegative()
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text(discardNegativeConfirmationMessage)
        }
        .onAppear {
            captureFocused = true
        }
        .onChange(of: capture.sequencePhase) { _, _ in
            captureFocused = true
        }
        .onChange(of: capture.focusAssist.isOpen) { _, _ in
            captureFocused = true
        }
        .onChange(of: capture.gridProfileID) { _, profileID in
            applyCaptureGridSelection(profileID: profileID)
        }
        .onChange(of: capture.rigProfileID) { _, rigProfileID in
            applyCaptureRigSelection(rigProfileID: rigProfileID)
        }
        .onChange(of: capture.intervalSeconds) { _, seconds in
            guard model.rollURL != nil else { return }
            Task { await model.setRollIntervalSeconds(seconds) }
        }
        .onChange(of: grid.profiles) { _, profiles in
            resolveCaptureGridProfile(with: profiles)
        }
        .sheet(isPresented: $capture.isSelectingBaseFrameRegion) {
            if let url = capture.lastBaseFrameURL {
                BaseFrameRegionSheet(frameURL: url) { region in
                    Task { await capture.measureBaseFrame(region: region) }
                }
            }
        }
    }

    /// Holds keyboard focus outside the scrolling `Form` so re-focusing on
    /// phase or loupe changes does not scroll the capture section off screen.
    /// Bound here, not the play/pause button: the button is removed from the
    /// hierarchy while focus assist is open and can't take focus at all while
    /// disabled — any of which used to strand F/Esc/R/C/L/G/Space with nothing
    /// able to hold `captureFocused`.
    private var captureKeyFocusSink: some View {
        Color.clear
            .frame(width: 0, height: 0)
            .accessibilityHidden(true)
            .focusable()
            .focusEffectDisabled()
            .focused($captureFocused)
            .onKeyPress("f") {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder() else { return .ignored }
                guard capture.isSessionOpen else { return .ignored }
                if capture.focusAssist.isOpen {
                    Task { await capture.focusAssist.close() }
                } else if capture.sequencePhase == .idle || capture.sequencePhase == .paused
                    || capture.sequencePhase == .stopped
                {
                    capture.focusAssist.open()
                } else {
                    return .ignored
                }
                return .handled
            }
            .onKeyPress("r") {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder(),
                      capture.focusAssist.isOpen
                else { return .ignored }
                capture.focusAssist.resetPeak()
                return .handled
            }
            .onKeyPress("c") {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder(),
                      capture.focusAssist.isOpen, !capture.focusAssist.isCheckShotBusy
                else { return .ignored }
                Task { await capture.focusAssist.takeCheckShot(captureFolder: capture.captureFolder) }
                return .handled
            }
            .onKeyPress("l") {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder(),
                      capture.focusAssist.isOpen
                else { return .ignored }
                capture.focusAssist.cycleLoupeSize()
                return .handled
            }
            .onKeyPress("g") {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder(),
                      capture.focusAssist.isOpen
                else { return .ignored }
                capture.focusAssist.toggleGrainView()
                return .handled
            }
            .onKeyPress(.delete) {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder(),
                      capture.sequencePhase == .paused || capture.sequencePhase == .stopped
                else { return .ignored }
                capture.handleDelete()
                return .handled
            }
            .onKeyPress(.escape) {
                guard captureFocused, !AppKeyboard.isTextInputFirstResponder() else { return .ignored }
                if capture.focusAssist.isOpen {
                    Task { await capture.focusAssist.close() }
                    return .handled
                }
                guard capture.sequencePhase == .running || capture.sequencePhase == .paused else {
                    return .ignored
                }
                capture.handleEscape()
                return .handled
            }
    }

    @ViewBuilder
    private var connectionSection: some View {
        Section("Camera") {
            Text(connectionMessage)
                .foregroundStyle(connectionStateColor)
            connectionButtons
            if isConnecting {
                ProgressView()
            }
            if let exposure = capture.exposure {
                LabeledContent("Program", value: exposure.programDescription)
                LabeledContent("Shutter", value: exposure.shutterDescription)
                LabeledContent("Aperture", value: PTP.decodePropertyValue(0x5007, raw: exposure.aperture))
                LabeledContent("ISO", value: PTP.decodePropertyValue(0x500F, raw: exposure.iso))
            }
            if capture.exposure?.isManualProgram == false {
                Text("Switch the camera to Manual exposure before capturing.")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }
            if capture.exposure?.isManualFocus == false {
                Text("Switch the camera to manual focus before capturing.")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }
        }
    }

    @ViewBuilder
    private var connectionButtons: some View {
        switch capture.connectionState {
        case .absent:
            Button("Connect") {
                Task { await capture.connect() }
            }
        case .massStorage, .unavailable, .unsupported, .lost:
            Button("Retry") {
                Task { await capture.connect() }
            }
        case .searching, .preparing, .ready, .busy:
            Button("Disconnect") {
                Task { await capture.disconnect() }
            }
        }
    }

    @ViewBuilder
    private var setupSection: some View {
        Section("Setup") {
            Picker("Scanning Rig Profile", selection: $capture.rigProfileID) {
                Text("None").tag(String?.none)
                ForEach(rig.profiles) { profile in
                    Text(profile.name).tag(String?.some(profile.profileID))
                }
            }
            if let warning = capture.apertureMismatchWarning {
                Text(warning)
                    .font(.caption)
                    .foregroundStyle(.orange)
            }
            // The same sheets the Add Scans stage's Manage… buttons open;
            // `RollIntakeSheet` answers these notifications.
            Button("Manage…") {
                NotificationCenter.default.post(name: .negativeSpaceRequestFlatFieldProfiles, object: nil)
            }
            Picker("Multi-shot scan configuration", selection: $capture.gridProfileID) {
                Text("Choose…").tag(String?.none)
                ForEach(grid.profiles) { profile in
                    Text(profile.name).tag(String?.some(profile.profileID))
                }
            }
            .disabled(capture.sequencePhase != .idle)
            if let across = capture.across {
                Text("\(across) × \(capture.down) — \(across * capture.down) scans per negative")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Button("Manage…") {
                NotificationCenter.default.post(name: .negativeSpaceRequestGridProfiles, object: nil)
            }
            // Editing the configurations can clear or reshape the selected
            // one, which must not happen under an open negative.
            .disabled(capture.sequencePhase != .idle)
            Picker("Interval", selection: $capture.intervalSeconds) {
                ForEach(intervalChoices, id: \.self) { seconds in
                    Text("\(seconds) s").tag(seconds)
                }
            }
            Picker("Parallel stitches", selection: $stitchQueue.parallelStitches) {
                ForEach(StitchQueueModel.parallelStitchesChoices, id: \.self) { count in
                    Text("\(count)").tag(count)
                }
            }
            .disabled(capture.sequencePhase != .idle || stitchQueue.isQueueBusy)
            .help(
                "How many negatives are stitched at the same time. "
                    + "Each one can use several GB of memory while it stitches."
            )
            if capture.perNegative == 1 {
                Toggle("Capture next negative automatically", isOn: $capture.autoAdvanceEnabled)
                    .disabled(capture.sequencePhase != .idle)
                    .help("After each shot, count down and shoot the next negative until you pause.")
            }
            FilmStockField(
                filmStock: model.filmStock,
                catalog: model.filmCatalog,
                isBusy: activity.isBusy,
                error: model.filmStockError,
                onCommit: { stock in
                    Task { await model.setFilmStock(stock) }
                },
                onAppear: { model.refreshFilmCatalog() }
            )
            FilmKindField(
                filmKind: model.filmKind,
                isLocked: model.filmKindLocked,
                isBusy: activity.isBusy,
                error: model.filmKindError,
                unsetHint: "Choose the film type before capturing.",
                onChoose: { choice in
                    Task { await model.setFilmKind(choice.rawValue) }
                }
            )
            RollFormatFields(model: model)
        }
    }

    @ViewBuilder
    private var flatFieldReferenceSection: some View {
        Section("Bare-light reference") {
            if let flatField = capture.flatField {
                Label("Captured", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                Text(flatField.sourceName)
                    .font(.body.monospaced())
                Text("\(flatField.referenceWidth) × \(flatField.referenceHeight)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if flatField.lockedAt != nil {
                    Text("Locked when this roll's first negative was converted.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    captureFlatFieldButton("Capture again")
                }
            } else {
                Text(Self.bareLightInstructions)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                captureFlatFieldButton("Capture bare-light reference")
            }
            if capture.isShootingFlatFieldReference {
                ProgressView()
            }
            if let error = capture.flatFieldReferenceError {
                IssueLabel(issue: error, style: .error)
            }
        }
    }

    @ViewBuilder
    private var baseFrameSection: some View {
        Section("Base frame") {
            if let filmBase = capture.filmBase {
                Label("Captured", systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                Text(filmBase.sourceName)
                    .font(.body.monospaced())
                Text(baseFrameDensitySummary(filmBase.density))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                if let percent = filmBase.areaFractionPercent {
                    Text("rebate: \(percent)% of \(filmBase.isRegion ? "selected area" : "frame")")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                if filmBase.lockedAt != nil {
                    Text("Locked when this roll's first negative was converted.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    captureBaseFrameButton("Capture again")
                }
            } else if !capture.requiresBaseFrame {
                Text(Self.baseFrameNotNeeded)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else {
                Text(Self.baseFrameInstructions)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                captureBaseFrameButton("Capture base frame")
            }
            if capture.isShootingBaseFrame {
                ProgressView()
            }
            if let error = capture.baseFrameError {
                IssueLabel(issue: error, style: .error)
            }
            // The alternative to a frame of leader: select the strip of
            // clear rebate on the frame just shot.
            if capture.lastBaseFrameURL != nil, capture.filmBase?.lockedAt == nil {
                Button("Select Area of Clear Base…") {
                    capture.isSelectingBaseFrameRegion = true
                }
                .disabled(isBaseFrameButtonDisabled)
            }
        }
    }

    private func captureFlatFieldButton(_ title: String) -> some View {
        Button(title) {
            Task { await capture.shootFlatFieldReference() }
        }
        .disabled(
            capture.connectionState != .ready
                || capture.isShootingFlatFieldReference
                || capture.flatField?.lockedAt != nil
                // A one-shot must never overlap the sequence, the other
                // one-shot, or a focus-assist check shot (§3.2) — all fire a
                // camera release, and two at once fire two.
                || capture.sequencePhase != .idle
                || capture.isShootingBaseFrame
                || capture.focusAssist.isCheckShotBusy
        )
    }

    private func captureBaseFrameButton(_ title: String) -> some View {
        Button(title) {
            Task { await capture.shootBaseFrame() }
        }
        .disabled(capture.connectionState != .ready || isBaseFrameButtonDisabled)
    }

    private var isBaseFrameButtonDisabled: Bool {
        capture.isShootingBaseFrame
            || capture.filmBase?.lockedAt != nil
            || capture.sequencePhase != .idle
            || capture.isShootingFlatFieldReference
            || capture.focusAssist.isCheckShotBusy
    }

    private func baseFrameDensitySummary(_ density: [Double]) -> String {
        density.map { String(format: "%.2f", $0) }.joined(separator: ", ")
    }

    private static let bareLightInstructions = """
        Remove the film and photograph the bare light source alone. Use the \
        same f-stop as your scans; shutter and ISO may differ to avoid clipping.
        """

    private static let baseFrameInstructions = """
        Frame a piece of leader (or any stretch where clear rebate dominates \
        the frame), or any frame showing a strip of clear rebate — then \
        select that strip. Keep bare light and sprocket holes out. Expose at \
        the same shutter, aperture and ISO as your scans, clear of clipping.
        """

    static let baseFrameNotNeeded = """
        Not needed for silver B&W film: a base frame anchors the colour of \
        the orange mask, and a black-and-white roll has none.
        """

    @ViewBuilder
    private var leftoverSection: some View {
        if capture.hasUnresolvedLeftovers || capture.leftoverError != nil {
            Section("Left in the camera") {
                if !capture.leftoverFrames.isEmpty {
                    Text(Self.leftoverInstructions)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                ForEach(capture.leftoverFrames) { frame in
                    leftoverRow(frame)
                }
                if capture.isClaimingLeftovers {
                    ProgressView("Saving the frame from the camera…")
                }
                if let error = capture.leftoverError {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(.orange)
                }
            }
        }
    }

    private func leftoverRow(_ frame: CaptureSessionModel.LeftoverFrame) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Group {
                if let preview = frame.preview {
                    Image(nsImage: preview.image)
                        .resizable()
                        .scaledToFit()
                } else {
                    Image(systemName: "photo")
                        .font(.largeTitle)
                        .foregroundStyle(.secondary)
                }
            }
            .frame(width: 120, height: 90)
            VStack(alignment: .leading, spacing: 6) {
                Text(
                    frame.capturedAt.map {
                        "Shot \($0.formatted(date: .abbreviated, time: .standard))"
                    } ?? "Capture time unknown"
                )
                Text("_unclaimed/\(frame.url.lastPathComponent)")
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                HStack {
                    if let cell = capture.leftoverTargetCell {
                        Button("Use for cell \(cell + 1)") {
                            capture.useLeftover(frame.id)
                        }
                    }
                    Button("Save to _unclaimed/") {
                        capture.keepLeftover(frame.id)
                    }
                    Button("Discard", role: .destructive) {
                        capture.discardLeftover(frame.id)
                    }
                }
            }
        }
    }

    private static let leftoverInstructions = """
        The camera was holding a frame that was never downloaded — usually the \
        shot a dropped connection cut off. It has been copied to _unclaimed/. \
        Choose what to do with it before capturing.
        """

    @ViewBuilder
    private var sequenceSection: some View {
        Section("Capture") {
            if capture.focusAssist.isOpen {
                FocusAssistPanel(
                    focusAssist: capture.focusAssist,
                    onClose: { Task { await capture.focusAssist.close() } },
                    onCheckShot: {
                        Task { await capture.focusAssist.takeCheckShot(captureFolder: capture.captureFolder) }
                    }
                )
            }
            rescanBanner
            Text(sequenceHint)
                .font(.caption)
                .foregroundStyle(.secondary)
            focusAssistToggleButton
            if !capture.focusAssist.isOpen {
                playPauseButton
            }
            if !capture.countdownText.isEmpty {
                Text(capture.countdownText)
                    .font(.largeTitle.monospacedDigit())
                    .frame(maxWidth: .infinity)
            }
            if let across = capture.across, capture.down > 0, !capture.cellStates.isEmpty {
                CaptureMiniView(
                    across: across,
                    down: capture.down,
                    cellStates: capture.cellStates,
                    cellWarnings: capture.cellWarnings
                )
                // §3.2: a stopped negative's two actions live with the grid
                // that shows what it kept. "Resume from cell k" is the
                // play/pause button above, already retitled for `.stopped`.
                if capture.sequencePhase == .stopped {
                    Button("Discard negative…", role: .destructive) {
                        isConfirmingDiscardNegative = true
                    }
                }
            }
        }
    }

    /// TETHER_PLAN §4.5: while a re-scan target is armed, say which negative
    /// the operator should wind back to; otherwise offer to pick one.
    @ViewBuilder
    private var rescanBanner: some View {
        if let target = capture.rescanTarget {
            HStack(spacing: 8) {
                Image(systemName: "arrow.triangle.2.circlepath")
                VStack(alignment: .leading, spacing: 2) {
                    Text("Re-scanning \(target.displayName)").font(.headline)
                    Text("Wind the film back to it, then press Space. Esc cancels.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if capture.sequencePhase == .idle {
                    Button("Cancel") { capture.cancelRescan() }
                }
            }
            .padding(8)
            .background(.yellow.opacity(0.15), in: RoundedRectangle(cornerRadius: 6))
        } else if capture.sequencePhase == .idle, capture.rollURL != nil {
            Button("Re-scan a negative…") { isPickingRescanTarget = true }
        }
    }

    private func canRescan(_ entry: StitchQueueModel.QueuedNegative) -> Bool {
        capture.sequencePhase == .idle
            && capture.rescanTarget == nil
            && entry.step.isTerminal
            && entry.step != .replaced
            && !stitchQueue.hasPendingReplacement(
                rollNegativeID: entry.negativeID, entryID: entry.id
            )
    }

    private func rescanTarget(
        for entry: StitchQueueModel.QueuedNegative
    ) -> CaptureSessionModel.RescanTarget {
        // A re-scan that failed is retried against the negative it was
        // replacing, never against its own failed record: that would take
        // over the failed record's provisional name and leave the original
        // in the roll.
        if let replacement = entry.replacement, entry.step != .published {
            return CaptureSessionModel.RescanTarget(
                displayName: replacement.displayName,
                rollNegativeID: replacement.rollNegativeID,
                queueEntryID: replacement.oldEntryID,
                oldFramePaths: replacement.oldFramePaths
            )
        }
        return CaptureSessionModel.RescanTarget(
            displayName: entry.outputFilename ?? entry.stamp,
            rollNegativeID: entry.negativeID,
            queueEntryID: entry.id,
            oldFramePaths: entry.framePaths
        )
    }

    /// A mouse-reachable way to open or close focus assist: the F key needs
    /// stage focus, and the play/pause button is unavailable while a start
    /// prerequisite is unmet, so without this there was no on-screen control
    /// for it at all.
    @ViewBuilder
    private var focusAssistToggleButton: some View {
        if capture.focusAssist.isOpen {
            Button("Close focus assist") { capture.focusAssist.toggle() }
        } else if capture.isSessionOpen,
            capture.sequencePhase == .idle || capture.sequencePhase == .paused
                || capture.sequencePhase == .stopped
        {
            Button("Focus assist") { capture.focusAssist.toggle() }
        }
    }

    private var playPauseButton: some View {
        Button {
            capture.handleSpace()
        } label: {
            Label(playPauseTitle, systemImage: playPauseSymbol)
        }
        .buttonStyle(.borderedProminent)
        // A window-level Space shortcut, so it fires whichever control holds
        // keyboard focus (Done used to take it after each press).
        .keyboardShortcut(.space, modifiers: [])
        .disabled(!capture.canToggleSequence)
        .help(capture.startBlockedReason ?? playPauseTitle)
    }

    private var playPauseTitle: String {
        switch capture.sequencePhase {
        case .idle:
            "Capture next negative"
        case .running:
            "Pause"
        case .paused:
            "Resume"
        case .stopped:
            "Resume from cell \(resumeFromCellNumber)"
        case .waitingForDownload:
            "Waiting…"
        }
    }

    /// The 1-based label for "Resume from cell k" (§3.2): the first unfilled
    /// cell of the stopped negative.
    private var resumeFromCellNumber: Int {
        (capture.cellStates.firstIndex(where: { !$0.isFilled }) ?? 0) + 1
    }

    private var playPauseSymbol: String {
        switch capture.sequencePhase {
        case .running:
            "pause.fill"
        default:
            "play.fill"
        }
    }

    private var sequenceHint: String {
        if capture.focusAssist.isOpen {
            return "F or Esc closes focus assist · R resets peak · C check shot"
        }
        if capture.hasUnresolvedLeftovers {
            return CaptureSessionModel.leftoverBlockedReason
        }
        if let reason = capture.startBlockedReason {
            return reason
        }
        // Per TETHER_PLAN §3.2's key table: only list a key here when it
        // actually does something in this phase.
        switch capture.sequencePhase {
        case .idle where capture.rescanTarget != nil:
            return "Space or click Capture next negative to re-scan · F focus assist · Esc cancels"
        case .idle:
            return "Space or click Capture next negative · F focus assist"
        case .running:
            return "Space or click Pause · Esc stops"
        case .paused:
            return "Space or click Resume · F focus assist · Delete retakes · Esc stops"
        case .stopped:
            return "Space or click Resume from cell \(resumeFromCellNumber) · "
                + "F focus assist · Delete retakes · Discard negative"
        case .waitingForDownload:
            return "Waiting for download…"
        }
    }

    private var isConnecting: Bool {
        switch capture.connectionState {
        case .searching, .preparing: true
        default: false
        }
    }

    private var connectionMessage: String {
        switch capture.connectionState {
        case .absent:
            "Plug the camera in over USB, switch it on, then click Connect."
        case .searching:
            "Waiting for the camera…"
        case .massStorage:
            "The camera is connected as a disk. Set its USB mode to PTP."
        case .unavailable:
            "Another app is using the camera. Quit Photos or Image Capture."
        case .preparing:
            "Preparing the camera — the first connection after plugging in can take a minute."
        case .unsupported:
            "This camera doesn't support tethered capture."
        case .ready:
            "Ready."
        case .busy:
            "Busy."
        case .lost:
            "The camera disconnected. Reconnect to continue."
        }
    }

    private var connectionStateColor: Color {
        switch capture.connectionState {
        case .ready: .primary
        case .busy, .preparing, .searching: .secondary
        default: .orange
        }
    }

    private var canDiscardUnpublished: Bool {
        capture.hasUnpublishedCaptureWork(
            publishedNegativeIDs: stitchQueue.publishedNegativeIDs
        ) || stitchQueue.hasUnpublishedEntries(for: capture.rollURL)
    }

    private var discardConfirmationMessage: String {
        let unpublishedCount = stitchQueue.negatives(for: capture.rollURL)
            .filter { $0.step != .published }.count
        let inProgressCount = capture.cellStates.filter(\.isFilled).count
        var parts: [String] = []
        if unpublishedCount > 0 {
            parts.append(
                "\(unpublishedCount) queued negative\(unpublishedCount == 1 ? "" : "s")"
            )
        }
        if inProgressCount > 0 {
            parts.append(
                "\(inProgressCount) in-progress frame\(inProgressCount == 1 ? "" : "s")"
            )
        }
        let summary = parts.isEmpty ? "Unpublished capture files" : parts.joined(separator: " and ")
        return "\(summary) will be moved to the Trash. Negatives already published to the roll are kept."
    }

    private var discardNegativeConfirmationMessage: String {
        let count = capture.cellStates.filter(\.isFilled).count
        return "\(count) frame\(count == 1 ? "" : "s") will be moved to the Trash."
    }

    @ViewBuilder
    private var discardButton: some View {
        Button("Discard unpublished captures…", role: .destructive) {
            isConfirmingDiscard = true
        }
        .disabled(!canDiscardUnpublished || capture.hasUnresolvedLeftovers)
    }

    private func discardUnpublishedCaptures() {
        // Esc from `.running`/`.paused` now lands on `.stopped` (with a
        // filled cell) or `.idle` (§3.2); the model's discard accepts both.
        if capture.sequencePhase == .running || capture.sequencePhase == .paused {
            capture.handleEscape()
        }
        guard capture.sequencePhase == .idle || capture.sequencePhase == .stopped,
            !capture.hasUnresolvedLeftovers
        else { return }
        let publishedIDs = stitchQueue.publishedNegativeIDs
        var urls = stitchQueue.discardUnpublished(for: capture.rollURL)
        urls.append(contentsOf: capture.discardUnpublishedCaptures(publishedNegativeIDs: publishedIDs))
        let existing = urls.filter { FileManager.default.fileExists(atPath: $0.path) }
        guard !existing.isEmpty else { return }
        NSWorkspace.shared.recycle(existing) { _, _ in }
    }

    /// Keeps the Capture sheet's rig picker in sync with `model.rigProfileID`
    /// (the single source of truth `wireCaptureToRoll` pulls from on every
    /// roll rescan) and re-stitches queued negatives with the new rig,
    /// matching the Add Scans picker's behavior.
    private func applyCaptureRigSelection(rigProfileID: String?) {
        guard model.rigProfileID != rigProfileID else { return }
        model.rigProfileID = rigProfileID
        reconfigureStitchQueue()
    }

    private func applyCaptureGridSelection(profileID: String?) {
        if let profileID,
            let profile = grid.profiles.first(where: { $0.profileID == profileID })
        {
            capture.applyGridDimensions(from: profile)
            if model.gridProfileID != profileID {
                model.gridProfileID = profileID
            }
            model.applyGridDimensions(from: profile)
            if model.rollURL != nil {
                Task { await model.setRollGrid(across: profile.across, down: profile.down) }
            }
        } else {
            capture.clearGridSelection()
            if model.gridProfileID != nil {
                model.gridProfileID = nil
            }
            model.across = nil
        }
        reconfigureStitchQueue()
    }

    private func resolveCaptureGridProfile(with profiles: [GridProfile]) {
        guard let profileID = capture.gridProfileID else { return }
        guard let profile = profiles.first(where: { $0.profileID == profileID }) else {
            capture.clearGridSelection()
            return
        }
        capture.applyGridDimensions(from: profile)
    }

    private func reconfigureStitchQueue() {
        guard let rollURL = capture.rollURL,
            let captureFolder = capture.captureFolder,
            let across = capture.across
        else { return }
        stitchQueue.configure(
            roll: rollURL,
            captureFolder: captureFolder,
            rigProfileID: capture.rigProfileID,
            across: across,
            down: capture.down
        )
    }
}
