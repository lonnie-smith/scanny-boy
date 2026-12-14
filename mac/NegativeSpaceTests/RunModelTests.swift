import Foundation
import Testing

@testable import NegativeSpace

/// Drives `RunModel` against fake CLI executables, in the same style as
/// `CLISessionTests` and `ConfigurationModelTests`: a `/bin/sh` script is the
/// cheapest thing that can emit exactly the bytes, signal behaviour, and exit
/// status each case needs. The real helper and the real sample NEFs are
/// exercised by `CLIIntegrationTests` and by the CLI's own suite.
@Suite("Run model (Chunk 10)")
@MainActor
struct RunModelTests {
    // MARK: - Fixtures

    /// A flat create-and-`defer` pair rather than
    /// `TestSupport.withTemporaryDirectory`, for the reason
    /// `ConfigurationModelTests` records: handing a `@MainActor`-isolated
    /// closure to that helper's nonisolated generic parameter trips Swift 6's
    /// "sending main actor-isolated value" diagnostic.
    private static func makeTemporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    /// `rollInfoLines` answers a follow-up `roll info` invocation
    /// (`finish()`'s roll-reading path) separately from the
    /// main pipeline invocation — distinguished by `$1`, the same
    /// discriminator the real CLI's own subcommands use. Left empty, `roll
    /// info` just replays `lines` again, which is harmless for tests that
    /// never inspect `rollManifestReport`.
    private static func fakeConvertExecutable(
        emitting lines: [String],
        exitStatus: Int = 0,
        rollInfoLines: [String] = [],
        rollInfoExitStatus: Int = 0,
        in directory: URL
    ) throws -> URL {
        func echoLines(_ lines: [String]) -> String {
            lines.map { "echo '\($0.replacingOccurrences(of: "'", with: "'\\''"))'" }
                .joined(separator: "\n")
        }
        var script = ""
        if !rollInfoLines.isEmpty {
            script += """
                if [ "$1" = "roll" ]; then
                \(echoLines(rollInfoLines))
                exit \(rollInfoExitStatus)
                fi

                """
        }
        script += echoLines(lines) + "\nexit \(exitStatus)\n"
        return try TestSupport.writeTestExecutable(script, in: directory)
    }

    private static let runID = "run-0001"

    private static func rollInfoShellBlock() -> String {
        let lines = [
            TestEvents.line(#"{"event":"started","command":"roll info"}"#),
            TestEvents.line(
                #"{"event":"roll_info","manifest":{"roll_id":"roll-1","roll_name":"Roll","created_at":"2026-01-01T00:00:00Z","updated_at":"2026-01-01T00:00:00Z","runs":[],"negatives":[],"metadata":{},"film_kind":"colour","film_base":{"density":[-0.42,-0.12,-0.99],"locked_at":null,"source_name":"_DSC5012.NEF","populations":[{"density":[-0.42,-0.12,-0.99],"luma":-0.25,"area_fraction":0.44,"cells":34100,"spread":0.012}]},"flat_field":{"source_name":"bare-light.dng","reference_width":6064,"reference_height":4040,"rig_profile_id":null,"locked_at":null}}}"#
            ),
            TestEvents.line(#"{"event":"finished","status":"success","exit_status":0}"#),
        ]
        return lines.map { "echo '\($0.replacingOccurrences(of: "'", with: "'\\''"))'" }
            .joined(separator: "\n")
    }

    private static let started =
        TestEvents.line(#"{"event":"started","command":"prepare","run_id":"run-0001"}"#)

    private static func finished(status: String, exitStatus: Int) -> String {
        TestEvents.line(#"{"event":"finished","run_id":"run-0001","status":"\#(status)","exit_status":\#(exitStatus)}"#)
    }

    private static func progress(
        sourceIndex: Int, step: String, completed: Int, total: Int, stage: String? = nil
    ) -> String {
        let stageField = stage.map { #","stage":"\#($0)""# } ?? ""
        return TestEvents.line(
            #"{"event":"progress","run_id":"run-0001","source_index":\#(sourceIndex),"step":"\#(step)","completed":\#(completed),"total":\#(total)\#(stageField)}"#
        )
    }

    private static func itemDone(sourceIndex: Int, output: String) -> String {
        TestEvents.line(#"{"event":"item_done","run_id":"run-0001","source_index":\#(sourceIndex),"output":"\#(output)"}"#)
    }

    private static func groupDone(_ groupID: String) -> String {
        TestEvents.line(#"{"event":"group_done","run_id":"run-0001","group_id":"\#(groupID)"}"#)
    }

    private static func groupFailed(_ groupID: String, code: String, message: String) -> String {
        TestEvents.line(#"{"event":"group_failed","run_id":"run-0001","group_id":"\#(groupID)","code":"\#(code)","message":"\#(message)"}"#)
    }

    private static func errorEvent(code: String, message: String) -> String {
        TestEvents.line(#"{"event":"error","run_id":"run-0001","code":"\#(code)","message":"\#(message)"}"#)
    }

    private static func negativeDone(
        negativeID: String, output: String, width: Int, height: Int,
        globalRMS: Double, maxOverlapMAD: Double
    ) -> String {
        TestEvents.line(#"{"event":"negative_done","run_id":"run-0001","negative_id":"\#(negativeID)","output":"\#(output)","width":\#(width),"height":\#(height),"global_rms_px":\#(globalRMS),"max_overlap_mad":\#(maxOverlapMAD)}"#)
    }

    private static func negativeFailed(_ negativeID: String, code: String, message: String) -> String {
        TestEvents.line(#"{"event":"negative_failed","run_id":"run-0001","negative_id":"\#(negativeID)","code":"\#(code)","message":"\#(message)"}"#)
    }

    private static func warningEvent(code: String, message: String) -> String {
        TestEvents.line(#"{"event":"warning","run_id":"run-0001","code":"\#(code)","message":"\#(message)"}"#)
    }

    private static let sixFiles = [
        "a.NEF", "b.NEF", "c.NEF", "d.NEF", "e.NEF", "f.NEF",
    ]

    /// Starts a run against `executable` and waits for it to end.
    private static func runToCompletion(
        executable: URL,
        outputFolder: URL,
        files: [String] = RunModelTests.sixFiles,
        commandName: String = "prepare",
        totalNegatives: Int? = nil
    ) async -> RunModel {
        let run = RunModel(runner: CLIRunner(executable: executable))
        run.start(
            command: CLICommand(arguments: [commandName]),
            files: files,
            outputFolder: outputFolder,
            totalNegatives: totalNegatives
        )
        await run.waitForCompletion()
        return run
    }

    // MARK: - Synthetic out-of-order events produce correct progress

    @Test("Progress comes from the completed/total counts, not from source order")
    func outOfOrderProgressIsCountedCorrectly() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        // Three workers reporting in an order no single-threaded run would
        // produce: the last source index arrives first, and the counts are the
        // only monotonic thing in the stream.
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 2, step: "decode", completed: 1, total: 18),
                Self.progress(sourceIndex: 0, step: "decode", completed: 2, total: 18),
                Self.progress(sourceIndex: 1, step: "write_tiff", completed: 3, total: 18),
                Self.progress(sourceIndex: 0, step: "add_metadata", completed: 4, total: 18),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        // 4/18, not 3/3 — the largest source index seen says nothing about how
        // much work is done.
        #expect(run.completedSteps == 4)
        #expect(run.totalSteps == 18)
        #expect(run.currentStep == .addMetadata)
        #expect(run.currentFilename == "a.NEF")
        #expect(run.runID == Self.runID)
        #expect(run.streamFailures.isEmpty)
    }

    @Test("fractionComplete tracks negatives finished, not pipeline steps")
    func fractionCompleteTracksNegativesFinished() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        // Sixteen of eighteen steps are done, but only one of two negatives
        // has actually published — the bar should read 1/2, not 16/18.
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 0, step: "decode", completed: 16, total: 18),
                Self.itemDone(sourceIndex: 0, output: "a.tif"),
                Self.itemDone(sourceIndex: 1, output: "b.tif"),
                Self.itemDone(sourceIndex: 2, output: "c.tif"),
                Self.groupDone("negative-01"),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, totalNegatives: 2
        )

        #expect(run.negativesCompleted == 1)
        let fraction = try #require(run.fractionComplete)
        #expect(abs(fraction - 0.5) < 1e-9)
    }

    @Test("A source index outside the selection does not name a file or crash")
    func outOfRangeSourceIndexIsIgnored() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 99, step: "decode", completed: 1, total: 3),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: ["a.NEF"]
        )

        #expect(run.completedSteps == 1)
        #expect(run.currentFilename == nil)
    }

    // MARK: - Partial group work is not presented as published output

    @Test("Staged work in a failed group is never reported as published output")
    func partialGroupWorkIsNotPublished() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        // The first negative gets all the way through its steps and then
        // fails, so its staging directory is discarded: no `item_done`, and
        // therefore nothing published. The second negative publishes normally.
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 0, step: "decode", completed: 1, total: 18),
                Self.progress(sourceIndex: 1, step: "decode", completed: 2, total: 18),
                Self.progress(sourceIndex: 2, step: "write_tiff", completed: 3, total: 18),
                Self.groupFailed(
                    "negative-01", code: "TIFF_WRITE_FAILED", message: "synthetic write failure"
                ),
                Self.progress(sourceIndex: 3, step: "decode", completed: 4, total: 18),
                Self.itemDone(sourceIndex: 3, output: "d.tif"),
                Self.itemDone(sourceIndex: 4, output: "e.tif"),
                Self.itemDone(sourceIndex: 5, output: "f.tif"),
                Self.groupDone("negative-02"),
                Self.finished(status: "partial", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        #expect(run.publishedOutputs == ["d.tif", "e.tif", "f.tif"])
        for staged in ["a.tif", "b.tif", "c.tif"] {
            #expect(!run.publishedOutputs.contains(staged))
        }
        #expect(run.completedGroups == ["negative-02"])
        #expect(run.failedGroups.count == 1)
        #expect(run.failedGroups.first?.groupID == "negative-01")
        #expect(run.failedGroups.first?.code == .tiffWriteFailed)
        #expect(run.outcome == .failure)
    }

    @Test("A cancelled group publishes nothing and is not reported as a failure")
    func cancelledGroupIsNotAFailure() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        // CONTRACT.md: "A cancelled negative emits no `group_failed`: it was
        // abandoned, not failed."
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.itemDone(sourceIndex: 0, output: "a.tif"),
                Self.itemDone(sourceIndex: 1, output: "b.tif"),
                Self.itemDone(sourceIndex: 2, output: "c.tif"),
                Self.groupDone("negative-01"),
                Self.progress(sourceIndex: 3, step: "decode", completed: 10, total: 18),
                Self.errorEvent(code: "CANCELLED", message: "cancelled by request"),
                Self.finished(status: "cancelled", exitStatus: 143),
            ],
            exitStatus: 143,
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        #expect(run.publishedOutputs == ["a.tif", "b.tif", "c.tif"])
        #expect(run.completedGroups == ["negative-01"])
        #expect(run.failedGroups.isEmpty)
        #expect(run.outcome == .cancelled(forced: false))
        #expect(run.cliError?.code == .cancelled)
    }

    // MARK: - Repeated Cancel requests have no extra effect

    @Test("Repeated Cancel requests send exactly one SIGTERM", .timeLimit(.minutes(1)))
    func repeatedCancelSendsOneSignal() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let signalLog = directory.appending(path: "signals.log", directoryHint: .notDirectory)
        // Records every SIGTERM it receives, then behaves like the real CLI
        // does on a cooperative cancellation.
        let script = """
            trap 'echo term >> "\(signalLog.path)"; STOP=1' TERM
            echo '\(Self.started)'
            i=0
            while [ "$STOP" != 1 ] && [ $i -lt 200 ]; do
              sleep 0.05
              i=$((i + 1))
            done
            echo '\(Self.errorEvent(code: "CANCELLED", message: "cancelled by request"))'
            echo '\(Self.finished(status: "cancelled", exitStatus: 143))'
            exit 143
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)

        // A grace period longer than this test can take: what is under test is
        // the SIGTERM count, and a forced SIGKILL would end the child before
        // it could log anything more.
        let run = RunModel(
            runner: CLIRunner(executable: executable), gracePeriod: .seconds(120)
        )
        run.start(
            command: CLICommand(arguments: ["prepare"]),
            files: Self.sixFiles,
            outputFolder: directory
        )

        // Wait until the child is genuinely running and its trap is installed;
        // its own `started` event is the signal that it is.
        try await Self.waitUntil { run.runID != nil }

        #expect(run.canCancel)
        run.cancel()
        #expect(!run.canCancel)
        run.cancel()
        run.cancel()

        await run.waitForCompletion()

        let logged = (try? String(contentsOf: signalLog, encoding: .utf8)) ?? ""
        let lines = logged.split(separator: "\n")
        #expect(lines.count == 1, "the helper received \(lines.count) SIGTERMs, expected 1")
        #expect(run.outcome == .cancelled(forced: false))
        #expect(run.phase == .finished)
    }

    @Test("Cancel does nothing before a run starts or after it has ended")
    func cancelOutsideARunIsInert() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [Self.started, Self.finished(status: "success", exitStatus: 0)],
            in: directory
        )
        let run = RunModel(runner: CLIRunner(executable: executable))

        #expect(!run.canCancel)
        run.cancel()
        #expect(run.phase == .idle)

        run.start(
            command: CLICommand(arguments: ["prepare"]),
            files: Self.sixFiles,
            outputFolder: directory
        )
        await run.waitForCompletion()

        #expect(run.phase == .finished)
        #expect(!run.canCancel)
        run.cancel()
        #expect(run.phase == .finished)
    }

    // MARK: - Terminal stream errors and CLI errors are distinct

    @Test("An unreadable stdout line is a stream failure, not a CLI error")
    func malformedLineIsAStreamFailure() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                "{not json at all",
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        #expect(run.cliError == nil)
        #expect(run.streamFailures.count == 1)
        let failure = try #require(run.streamFailures.first)
        guard case .decode = failure else {
            Issue.record("expected a decode failure, got \(failure)")
            return
        }
    }

    @Test("A CLI error event is a CLI error, not a stream failure")
    func errorEventIsACLIError() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.errorEvent(code: "TIFF_WRITE_FAILED", message: "could not write a TIFF"),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        #expect(run.streamFailures.isEmpty)
        #expect(run.cliError?.code == .tiffWriteFailed)
        #expect(run.cliError?.message == "could not write a TIFF")
        #expect(run.outcome == .failure)
        #expect(run.completionSummary == "The run failed: could not write a TIFF")
    }

    @Test("A helper that cannot be launched is a stream failure with no outcome")
    func launchFailureIsAStreamFailure() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let missing = directory.appending(path: "not-installed", directoryHint: .notDirectory)
        let run = RunModel(runner: CLIRunner(executable: missing))
        run.start(
            command: CLICommand(arguments: ["prepare"]),
            files: Self.sixFiles,
            outputFolder: directory
        )
        await run.waitForCompletion()

        #expect(run.cliError == nil)
        #expect(run.outcome == nil)
        #expect(run.streamFailures.count == 1)
        let failure = try #require(run.streamFailures.first)
        guard case .launch = failure else {
            Issue.record("expected a launch failure, got \(failure)")
            return
        }
        #expect(run.phase == .finished)
        #expect(run.completionSummary == "The command-line helper could not be run.")
    }

    // MARK: - Re-entry during `.finishing`

    /// `finish()` includes a real CLI round trip (`roll info` read-back), so
    /// the model sits in `.finishing` for real seconds. Starting a run — or
    /// clearing results — during that window must not let the stale
    /// `finish()` resume and clobber the newer state.
    @Test(
        "A run started while the previous run is finishing is not clobbered by it",
        .timeLimit(.minutes(2))
    )
    func startDuringFinishingIsNotClobbered() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        // The main invocation answers immediately; the follow-up `roll info`
        // that `finish()` waits on sleeps, holding the model in `.finishing`.
        // Once the marker file exists, the same script drives the *second*
        // run: its main invocation stays alive long enough to still be
        // running when the stale `finish()` resumes.
        let marker = directory.appending(path: "second-run", directoryHint: .notDirectory)
        let rollInfo = Self.rollInfoEvent(runStatus: "complete", negativeStatus: "completed")
        let script = """
            if [ "$1" = "roll" ]; then
            sleep 1
            echo '\(rollInfo)'
            exit 0
            fi
            if [ -f "\(marker.path)" ]; then
            sleep 2.5
            fi
            echo '\(Self.started)'
            echo '\(Self.finished(status: "success", exitStatus: 0))'
            exit 0
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)

        let run = RunModel(runner: CLIRunner(executable: executable))
        run.start(
            command: CLICommand(arguments: ["run"]),
            files: ["a.NEF"],
            outputFolder: directory
        )
        // Wait until the stale finish() is suspended on its roll-info read-back.
        try await Self.waitUntil { run.phase == .finishing }

        FileManager.default.createFile(atPath: marker.path, contents: Data())
        run.start(
            command: CLICommand(arguments: ["run"]),
            files: ["b.NEF"],
            outputFolder: directory
        )

        // Wait until the stale finish() has resumed (its roll-info sleep ends
        // ~1s in) and confirm the new run is still in flight: without the
        // generation guard the stale finish() would pin phase to `.finished`.
        try await Task.sleep(for: .milliseconds(1400))
        try await Task.sleep(for: .milliseconds(600))
        #expect(run.phase == .running)

        await run.waitForCompletion()
        #expect(run.phase == .finished)
        #expect(run.outcome == .success)
        #expect(run.invocation == .run)
        #expect(run.outputFolder == directory)
    }

    @Test(
        "Clearing results while the previous run is finishing stays cleared",
        .timeLimit(.minutes(2))
    )
    func clearDuringFinishingStaysCleared() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let rollInfo = Self.rollInfoEvent(runStatus: "complete", negativeStatus: "completed")
        let script = """
            if [ "$1" = "roll" ]; then
            sleep 1
            echo '\(rollInfo)'
            exit 0
            fi
            echo '\(Self.started)'
            echo '\(Self.finished(status: "success", exitStatus: 0))'
            exit 0
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)

        let run = RunModel(runner: CLIRunner(executable: executable))
        run.start(
            command: CLICommand(arguments: ["run"]),
            files: ["a.NEF"],
            outputFolder: directory
        )
        try await Self.waitUntil { run.phase == .finishing }

        run.clearResults()
        #expect(run.phase == .idle)

        // Give the suspended finish() time to resume if it would resurrect
        // the cleared state — it used to restore `.finished` and the manifest
        // report onto the model that was just cleared.
        try await Task.sleep(for: .seconds(1.5))
        #expect(run.phase == .idle)
        #expect(run.rollManifestReport == nil)
        #expect(run.outcome == nil)
    }

    // MARK: - The manifest a run leaves behind

    @Test("A complete manifest is read back as a final one")
    func finalManifestIsRead() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        try Self.writeManifest(status: "complete", groupStatus: "completed", in: directory)
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.itemDone(sourceIndex: 0, output: "a.tif"),
                Self.groupDone("negative-01"),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        let report = try #require(run.manifestReport)
        guard case .final(let manifest) = report else {
            Issue.record("expected a final manifest, got \(report)")
            return
        }
        #expect(manifest.status == "complete")
        #expect(manifest.runID == Self.runID)
        #expect(manifest.publishedOutputs == ["a.tif"])
        #expect(manifest.groups.first?.isCompleted == true)
    }

    /// Section 3.8: a forced stop "cannot clean files, update the manifest, or
    /// emit a final event", so the manifest is still `running`. Chunk 10:
    /// accept it, say cleanup was incomplete, and say the next run recovers it.
    @Test("A manifest left as running is accepted and reported as incomplete cleanup")
    func staleRunningManifestIsAccepted() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        try Self.writeManifest(status: "running", groupStatus: "pending", in: directory)
        let executable = try Self.fakeConvertExecutable(
            emitting: [Self.started, Self.progress(
                sourceIndex: 0, step: "decode", completed: 1, total: 18
            )],
            exitStatus: 137,
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        let report = try #require(run.manifestReport)
        guard case .cleanupIncomplete(let manifest) = report else {
            Issue.record("expected an incomplete-cleanup manifest, got \(report)")
            return
        }
        #expect(manifest.isRunning)
        #expect(report.summary.contains("The next run removes it"))
        // Accepted, not treated as unreadable: the run's own state survives.
        #expect(run.completedSteps == 1)
    }

    @Test("A missing manifest is reported as unavailable, not as a final one")
    func missingManifestIsUnavailable() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [Self.started, Self.finished(status: "success", exitStatus: 0)],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        let report = try #require(run.manifestReport)
        guard case .unavailable = report else {
            Issue.record("expected an unavailable manifest, got \(report)")
            return
        }
        #expect(report.manifest == nil)
    }

    // MARK: - Chunk 10's additions to the configuration model, reworked onto
    // rolls by Chunk P3-11

    @Test("An overlapping selection still runs and never passes --skip-sources")
    func overlappingSelectionStillRuns() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let rollDir = directory.appending(path: "roll", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: rollDir, withIntermediateDirectories: true)

        let catalogue = TestEvents.line(
            #"{"event":"probe_result","catalogue":["a.NEF","b.NEF","c.NEF"],"warnings":[],"groups":[]}"#
        )
        let withOverlap = TestEvents.line(
            #"{"event":"probe_result","catalogue":["a.NEF","b.NEF","c.NEF"],"warnings":[],"groups":[["a.NEF","b.NEF","c.NEF"]],"roll_overlap":[{"negative_id":"r-negative-01","expected_output":"a.tif","run_id":"r","overlapping_sources":["a.NEF","b.NEF","c.NEF"],"group_index":0}]}"#
        )
        let script = """
            if [ "$1" = "roll" ] && [ "$2" = "info" ]; then
            \(Self.rollInfoShellBlock())
            exit 0
            fi
            case "$*" in
              *--roll*)
            echo '\(withOverlap)'
                ;;
              *)
            echo '\(catalogue)'
                ;;
            esac
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = ConfigurationModel(
            runner: CLIRunner(executable: executable),
            defaults: UserDefaults(suiteName: "negative-space-tests-\(UUID().uuidString)")!
        )

        model.inputFolder = directory
        await model.waitForPendingProbes()
        model.rollURL = rollDir
        model.across = 3
        model.selectedFiles = ["a.NEF", "b.NEF", "c.NEF"]
        await model.waitForPendingProbes()
        await model.waitForPendingProbes()

        // Overlapping a negative already in the roll is never a reason to
        // withhold the Run button.
        #expect(model.runEnabled)

        // Every group runs and supersedes whatever it overlaps — no
        // `--skip-sources` is ever passed.
        let command = try #require(model.runCommand())
        #expect(!command.arguments.contains("--skip-sources"))
        #expect(!command.arguments.contains("--film-date"))
        #expect(!command.arguments.contains("--overwrite"))
    }

    @Test("A run with nothing overlapping never passes --skip-sources")
    func noOverlapMeansNoSkipSourcesFlag() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let rollDir = directory.appending(path: "roll", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: rollDir, withIntermediateDirectories: true)

        let catalogue = TestEvents.line(
            #"{"event":"probe_result","catalogue":["a.NEF","b.NEF","c.NEF"],"warnings":[],"groups":[]}"#
        )
        let clean = TestEvents.line(
            #"{"event":"probe_result","catalogue":["a.NEF","b.NEF","c.NEF"],"warnings":[],"groups":[["a.NEF","b.NEF","c.NEF"]],"roll_overlap":[]}"#
        )
        let script = """
            if [ "$1" = "roll" ] && [ "$2" = "info" ]; then
            \(Self.rollInfoShellBlock())
            exit 0
            fi
            case "$*" in
              *--roll*)
            echo '\(clean)'
                ;;
              *)
            echo '\(catalogue)'
                ;;
            esac
            """
        let executable = try TestSupport.writeTestExecutable(script, in: directory)
        let model = ConfigurationModel(
            runner: CLIRunner(executable: executable),
            defaults: UserDefaults(suiteName: "negative-space-tests-\(UUID().uuidString)")!
        )

        model.inputFolder = directory
        await model.waitForPendingProbes()
        model.rollURL = rollDir
        model.across = 3
        model.selectedFiles = ["a.NEF", "b.NEF", "c.NEF"]
        await model.waitForPendingProbes()
        await model.waitForPendingProbes()

        let command = try #require(model.runCommand())
        #expect(!command.arguments.contains("--skip-sources"))
        // Canonical order, straight from the catalogue.
        #expect(model.selectedFilesInCanonicalOrder == ["a.NEF", "b.NEF", "c.NEF"])
    }

    // MARK: - Chunk P2-9's additions: negative_done, negative_failed, stage,
    // INTERMEDIATES_KEPT, and negative-counting summaries

    @Test("negative_done events populate stitchedNegatives with the reported numbers")
    func negativeDoneIsCollected() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeDone(
                    negativeID: "negative-01", output: "_DSC4638.tif",
                    width: 6140, height: 7917, globalRMS: 1.57, maxOverlapMAD: 0.072
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        #expect(run.stitchedNegatives.count == 1)
        let negative = try #require(run.stitchedNegatives.first)
        #expect(negative.negativeID == "negative-01")
        #expect(negative.output == "_DSC4638.tif")
        #expect(negative.width == 6140)
        #expect(negative.height == 7917)
        #expect(abs(negative.globalRMS - 1.57) < 1e-9)
        #expect(abs(negative.maxOverlapMAD - 0.072) < 1e-9)
        #expect(run.completionSummary == "Converted 1 negative.")
    }

    @Test("negative_failed events populate failedNegatives, not failedGroups")
    func negativeFailedIsCollected() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeFailed(
                    "negative-02", code: "STITCH_UNDERCONSTRAINED",
                    message: "frames not reachable from 'a.tif'"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        #expect(run.failedGroups.isEmpty)
        #expect(run.failedNegatives.count == 1)
        let negative = try #require(run.failedNegatives.first)
        #expect(negative.groupID == "negative-02")
        #expect(negative.code == .stitchUnderconstrained)
        #expect(negative.message == "frames not reachable from 'a.tif'")
        #expect(run.completionSummary == "The run finished with 1 failed negative.")
    }

    @Test("progress carries the stitch stage's name")
    func progressCarriesTheStage() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                TestEvents.line(#"{"event":"progress","run_id":"run-0001","source_index":0,"step":"decode","completed":1,"total":10,"stage":"prepare"}"#),
                TestEvents.line(#"{"event":"progress","run_id":"run-0001","source_index":0,"step":"warp","completed":8,"total":10,"stage":"stitch"}"#),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = RunModel(runner: CLIRunner(executable: executable))
        run.start(command: CLICommand(arguments: ["run"]), files: ["a.NEF"], outputFolder: directory)
        await run.waitForCompletion()

        #expect(run.stage == "stitch")
        #expect(run.currentStep == .warp)
    }

    /// The stitch stage's `source_index` is the index of the *negative*
    /// within the batch (`stitch_pipeline.py`'s `source_index_by_group`), not
    /// of a file in the selection — mapping it through `sourceNames` names a
    /// frame from the wrong half of the selection.
    @Test("A stitch-stage progress names the negative, not a selection file")
    func stitchStageProgressNamesTheNegative() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 1, step: "warp", completed: 8, total: 10, stage: "stitch"),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = RunModel(runner: CLIRunner(executable: executable))
        run.start(
            command: CLICommand(arguments: ["run"]), files: Self.sixFiles, outputFolder: directory
        )
        await run.waitForCompletion()

        #expect(run.stage == "stitch")
        #expect(run.currentFilename == "Negative 2")
    }

    @Test("A run reads the roll manifest, not the convert manifest, from the output folder")
    func runReadsTheRollManifest() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeDone(
                    negativeID: "negative-01", output: "a.tif",
                    width: 100, height: 100, globalRMS: 1.0, maxOverlapMAD: 0.05
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            rollInfoLines: [
                Self.rollInfoEvent(runStatus: "complete", negativeStatus: "completed")
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        #expect(run.manifestReport == nil)
        let report = try #require(run.rollManifestReport)
        guard case .final(let manifest) = report else {
            Issue.record("expected a final roll manifest, got \(report)")
            return
        }
        #expect(manifest.runs.first?.runID == Self.runID)
        #expect(manifest.runs.first?.status == "complete")
        #expect(manifest.publishedOutputs == ["a.tif"])
        #expect(manifest.negatives.first?.isCompleted == true)
    }

    @Test("A plain convert still reads RunManifest, unaffected by the roll-reading path")
    func convertStillReadsRunManifest() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        try Self.writeManifest(status: "complete", groupStatus: "completed", in: directory)
        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.itemDone(sourceIndex: 0, output: "a.tif"),
                Self.groupDone("negative-01"),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        #expect(run.rollManifestReport == nil)
        #expect(run.manifestReport != nil)
    }

    // MARK: - Chunk P2-10's additions

    @Test("A plain stitch also reads the roll manifest and counts negatives")
    func stitchReadsTheRollManifest() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeDone(
                    negativeID: "negative-01", output: "a.tif",
                    width: 100, height: 100, globalRMS: 1.0, maxOverlapMAD: 0.05
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            rollInfoLines: [
                Self.rollInfoEvent(runStatus: "complete", negativeStatus: "completed")
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: [], commandName: "stitch"
        )

        #expect(run.manifestReport == nil)
        #expect(run.rollManifestReport != nil)
        #expect(run.completionSummary == "Converted 1 negative.")
    }

    /// A re-stitch has no selection of files to turn a `source_index` back
    /// into a filename with (`RestitchSheet` starts it with `files: []`), so
    /// the worst it should do is leave `currentFilename` unset — never crash
    /// on an out-of-range index the way `outOfRangeSourceIndexIsIgnored`
    /// already checks for `convert`.
    @Test("A re-stitch with no file selection never names a current file")
    func restitchProgressNamesNoFile() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.progress(sourceIndex: 0, step: "load", completed: 1, total: 4),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: [], commandName: "stitch"
        )

        #expect(run.currentFilename == nil)
        #expect(run.completedSteps == 1)
    }

    /// `RunResultView`'s Reveal in Finder must point at wherever the
    /// invocation that actually ran wrote its output — not
    /// `ConfigurationModel.outputFolder`, which a re-stitch can legitimately
    /// disagree with (Chunk P2-10 lets it target its own output folder).
    @Test("The run's own output folder is exposed for Reveal in Finder, not assumed")
    func outputFolderReflectsTheInvocation() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [Self.started, Self.finished(status: "success", exitStatus: 0)],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: [], commandName: "stitch"
        )

        #expect(run.outputFolder == directory)
    }

    // MARK: - Helpers

    /// Polls `condition` until it holds. Used only where the thing being
    /// waited for is a real child process reaching a real state.
    private static func waitUntil(
        timeout: Duration = .seconds(30),
        _ condition: @MainActor () -> Bool
    ) async throws {
        let deadline = ContinuousClock.now + timeout
        while ContinuousClock.now < deadline {
            if condition() { return }
            try await Task.sleep(for: .milliseconds(20))
        }
        Issue.record("timed out waiting for the helper to reach the expected state")
    }

    /// A manifest with just enough of `manifest.schema.json` to be read back.
    private static func writeManifest(
        status: String,
        groupStatus: String,
        in folder: URL
    ) throws {
        let outputs = groupStatus == "completed"
            ? #"[{"name":"a.tif","size":123,"sha256":"\#(String(repeating: "a", count: 64))"}]"#
            : "[]"
        let json = """
            {
              "manifest_format_version": 1,
              "negative_space_version": "0.1.0",
              "run_id": "\(runID)",
              "status": "\(status)",
              "input_folder": "/tmp/in",
              "film_date": "2026-08-02",
              "shots_per_negative": 3,
              "processing_params": {},
              "icc_profile": {"name": "ProPhoto-v4.icc", "sha256": "\(String(repeating: "b", count: 64))"},
              "source_order": ["a.NEF", "b.NEF", "c.NEF"],
              "sources": [],
              "curated_metadata": {},
              "groups": [
                {
                  "group_id": "negative-01",
                  "members": ["a.NEF", "b.NEF", "c.NEF"],
                  "expected_outputs": ["a.tif", "b.tif", "c.tif"],
                  "status": "\(groupStatus)",
                  "outputs": \(outputs),
                  "error_code": null,
                  "error_message": null
                }
              ],
              "started_at": "2026-08-02T12:00:00",
              "finished_at": \(status == "running" ? "null" : "\"2026-08-02T12:05:00\"")
            }
            """
        try json.write(
            to: folder.appending(path: RunManifest.filename, directoryHint: .notDirectory),
            atomically: true,
            encoding: .utf8
        )
    }

    /// A `roll_info` event carrying just enough of `roll-manifest.schema.json`
    /// to be read back by `RollManifest` — what `finish()`'s follow-up `roll
    /// info` call now answers with, in place of a file on
    /// disk. The `writeManifest` counterpart, above, for the roll manifest.
    private static func rollInfoEvent(runStatus: String, negativeStatus: String) -> String {
        let output = negativeStatus == "completed"
            ? #"{"name":"a.tif","size":123,"sha256":"\#(String(repeating: "a", count: 64))","width":100,"height":100}"#
            : "null"
        let manifest = """
            {"manifest_format_version":5,"manifest_kind":"roll","negative_space_version":"0.3.0",\
            "roll_id":"roll-1","roll_name":"Test Roll",\
            "created_at":"2026-08-02T00:00:00Z","updated_at":"2026-08-02T00:00:00Z",\
            "processing_params":{},\
            "icc_profile":{"name":"x.icc","sha256":"\(String(repeating: "b", count: 64))"},\
            "stitch_params":{},\
            "runs":[{"run_id":"\(runID)","short_id":"run000","kind":"stitch","status":"\(runStatus)",\
            "convert_run_id":null,"input_folder":null,"source_order":["a.NEF","b.NEF","c.NEF"],\
            "work_dir":null,"started_at":"2026-08-02T12:00:00","finished_at":null}],\
            "sources":[],\
            "negatives":[{"negative_id":"negative-01","run_id":"\(runID)","sequence":null,\
            "members":["a.NEF","b.NEF","c.NEF"],"expected_output":"a.tif",\
            "status":"\(negativeStatus)","output":\(output),"frames":[],"pairs":[],\
            "global_rms_px":1.0,"canvas":null,"valid_rect":null,"fill_color":[0,0,0],\
            "rebate_deviation_px":null,"error_code":null,"error_message":null,\
            "capture_time":{"source_datetime_original":null,"intended_datetime_original":null,\
            "applied_datetime_original":null,"date_override":null}}],\
            "metadata":{"roll_capture_date":null,"last_applied_at":null,"film":null,"iso":null,"city":null,"state":null,"camera":null,"lens":null,"caption":null}}
            """
        return TestEvents.line(#"{"event":"roll_info","manifest":\#(manifest)}"#)
    }

    // MARK: - Chunk P3-12's additions: apply-metadata

    private static func metadataApplied(_ negativeID: String) -> String {
        TestEvents.line(#"{"event":"metadata_applied","run_id":"run-0001","negative_id":"\#(negativeID)"}"#)
    }

    private static func metadataSkipped(_ negativeID: String, code: String, message: String) -> String {
        TestEvents.line(#"{"event":"metadata_skipped","run_id":"run-0001","negative_id":"\#(negativeID)","code":"\#(code)","message":"\#(message)"}"#)
    }

    @Test("Skipped negatives are reported by name, separately from what was applied")
    func testSkippedNegativesAreReportedByName() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.metadataApplied("negative-01"),
                Self.metadataSkipped(
                    "negative-02", code: "OUTPUT_MODIFIED_EXTERNALLY",
                    message: "a.tif no longer matches the roll"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: [], commandName: "apply-metadata"
        )

        #expect(run.appliedNegativeIDs == ["negative-01"])
        #expect(run.skippedMetadata.count == 1)
        let skipped = try #require(run.skippedMetadata.first)
        #expect(skipped.groupID == "negative-02")
        #expect(skipped.code == .outputModifiedExternally)
        #expect(skipped.message == "a.tif no longer matches the roll")
        #expect(run.completionSummary == "Applied 1 negative; 1 skipped.")
    }

    // MARK: - Result presentation: one row per negative

    @Test("negativeResults merges the stitched negative into one succeeded row")
    func negativeResultsMergeStitchedNegatives() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeDone(
                    negativeID: "negative-01", output: "_DSC4638.tif",
                    width: 6140, height: 7917, globalRMS: 1.57, maxOverlapMAD: 0.04
                ),
                Self.negativeDone(
                    negativeID: "negative-02", output: "_DSC4641.tif",
                    width: 6140, height: 7917, globalRMS: 6.0, maxOverlapMAD: 0.15
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let results = run.negativeResults
        #expect(results.count == 2)
        let first = try #require(results.first)
        #expect(first.id == "negative-01")
        #expect(first.status == .succeeded)
        #expect(first.output == "_DSC4638.tif")
        #expect(first.dimensions == "6140×7917")
        // RMS 1.57 px and MAD 0.04 are each under a quarter of the gates the
        // CLI enforces (12 px, 0.20).
        #expect(first.quality == .good)
        #expect(first.qualityDetail == "RMS 1.57 px, overlap MAD 0.040")
        #expect(first.failure == nil)
        // The second negative is well within the gates but not within a
        // quarter of them.
        #expect(try #require(results.last).quality == .fair)
    }

    @Test("A negative_failed event becomes one failed row with its stable code")
    func negativeResultsMergeFailedNegatives() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeFailed(
                    "negative-02", code: "STITCH_UNDERCONSTRAINED",
                    message: "frames not reachable from 'a.tif'"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let results = run.negativeResults
        #expect(results.count == 1)
        let failed = try #require(results.first)
        #expect(failed.id == "negative-02")
        #expect(failed.status == .failed)
        #expect(failed.output == nil)
        #expect(failed.quality == nil)
        #expect(failed.failure?.code == .stitchUnderconstrained)
        #expect(failed.failure?.message == "frames not reachable from 'a.tif'")
    }

    @Test("Warnings prefixed with a negative id attach to that negative; others stay run-level")
    func warningsAreAttributedByPrefix() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeDone(
                    negativeID: "negative-01", output: "a.tif",
                    width: 100, height: 100, globalRMS: 1.0, maxOverlapMAD: 0.05
                ),
                Self.warningEvent(
                    code: "STITCH_GAIN_DRIFT",
                    message: "negative-01: frame a.tif's brightness needed a larger "
                        + "correction than expected"
                ),
                Self.warningEvent(
                    code: "FILENAME_SORT_USED",
                    message: "a catalogue file has no usable capture timestamp"
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let negative = try #require(run.negativeResults.first)
        #expect(negative.warnings.count == 1)
        // STITCH_GAIN_DRIFT predates this app's code list, so it arrives as
        // an unknown code — the message still carries it.
        #expect(negative.warnings.first?.code == .unknown("STITCH_GAIN_DRIFT"))
        #expect(run.runLevelWarnings.count == 1)
        #expect(run.runLevelWarnings.first?.code == .filenameSortUsed)
    }

    @Test("A convert run's group events produce rows even without stitch numbers")
    func convertGroupsBecomeRows() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.itemDone(sourceIndex: 0, output: "a.tif"),
                Self.groupDone("negative-01"),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(executable: executable, outputFolder: directory)

        let negative = try #require(run.negativeResults.first)
        #expect(negative.id == "negative-01")
        #expect(negative.status == .succeeded)
        // A plain convert publishes per-frame files; there is no single
        // output or quality summary to name.
        #expect(negative.output == nil)
        #expect(negative.quality == nil)
    }

    @Test("group_done and negative_done with different ids merge into one row")
    func negativeResultsMergeConvertAndStitchIDs() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.groupDone("negative-01"),
                Self.negativeDone(
                    negativeID: "run01-negative-01", output: "_DSC4638.tif",
                    width: 6140, height: 7917, globalRMS: 1.57, maxOverlapMAD: 0.04
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let results = run.negativeResults
        #expect(results.count == 1)
        let negative = try #require(results.first)
        #expect(negative.id == "run01-negative-01")
        #expect(negative.status == .succeeded)
        #expect(negative.output == "_DSC4638.tif")
        #expect(negative.quality == .good)
    }

    @Test("group_done and negative_failed with different ids merge into one failed row")
    func negativeResultsMergeConvertAndStitchFailureIDs() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.groupDone("negative-01"),
                Self.negativeFailed(
                    "run01-negative-01", code: "STITCH_UNDERCONSTRAINED",
                    message: "frames not reachable from 'a.tif'"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let results = run.negativeResults
        #expect(results.count == 1)
        let negative = try #require(results.first)
        #expect(negative.id == "run01-negative-01")
        #expect(negative.status == .failed)
        #expect(negative.failure?.code == .stitchUnderconstrained)
    }

    @Test("reportText leads with the output filename for stitched negatives")
    func reportTextLeadsWithOutputFilename() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.groupDone("negative-01"),
                Self.negativeDone(
                    negativeID: "run01-negative-01", output: "_DSC4638.tif",
                    width: 6140, height: 7917, globalRMS: 1.57, maxOverlapMAD: 0.04
                ),
                Self.finished(status: "success", exitStatus: 0),
            ],
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let report = run.reportText
        #expect(report.contains("_DSC4638.tif: converted"))
        #expect(report.contains("  id: run01-negative-01"))
        #expect(!report.contains("negative-01: converted"))
    }

    @Test("reportText carries the summary, codes, raw messages, and quality numbers")
    func reportTextCarriesTheFullLog() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.negativeFailed(
                    "negative-02", code: "STITCH_UNDERCONSTRAINED",
                    message: "frames not reachable from 'a.tif'"
                ),
                Self.warningEvent(
                    code: "FILENAME_SORT_USED",
                    message: "a catalogue file has no usable capture timestamp"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, commandName: "run"
        )

        let report = run.reportText
        #expect(report.contains("Run ID: \(Self.runID)"))
        #expect(report.contains("negative-02: failed"))
        #expect(report.contains("[STITCH_UNDERCONSTRAINED] frames not reachable from 'a.tif'"))
        #expect(report.contains("[FILENAME_SORT_USED] a catalogue file has no usable capture timestamp"))
        #expect(report.contains("The run finished with 1 failed negative."))
    }

    @Test("Skipped metadata lands as one skipped row with its code")
    func skippedMetadataBecomesASkippedRow() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }

        let executable = try Self.fakeConvertExecutable(
            emitting: [
                Self.started,
                Self.metadataApplied("negative-01"),
                Self.metadataSkipped(
                    "negative-02", code: "OUTPUT_MODIFIED_EXTERNALLY",
                    message: "a.tif no longer matches the roll"
                ),
                Self.finished(status: "failed", exitStatus: 1),
            ],
            exitStatus: 1,
            in: directory
        )

        let run = await Self.runToCompletion(
            executable: executable, outputFolder: directory, files: [], commandName: "apply-metadata"
        )

        let results = run.negativeResults
        #expect(results.count == 2)
        let skipped = try #require(results.last)
        #expect(skipped.id == "negative-02")
        #expect(skipped.status == .skipped)
        #expect(skipped.failure?.code == .outputModifiedExternally)
    }

    @Test("Known codes have friendly titles; the raw name remains the fallback")
    func friendlyTitlesCoverTheConversionCodes() {
        #expect(CLICode.stitchUnderconstrained.friendlyTitle == "Not enough usable frames to stitch")
        #expect(CLICode.scanClipped.friendlyTitle == "Some highlights are clipped in the scan")
        #expect(CLICode.normalizeHeadroomClipped.friendlyTitle
            == "Normalization clipped some highlights or shadows")
        // A code the app predates falls back to its raw name in the UI.
        #expect(CLICode.unknown("SOMETHING_NEW").friendlyTitle == nil)
    }
}
