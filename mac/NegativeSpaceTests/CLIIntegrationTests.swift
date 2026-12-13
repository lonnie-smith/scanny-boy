import Foundation
import Testing

@testable import NegativeSpace

/// End-to-end runs of the real bundled helper against the real sample NEFs.
///
/// These need both the built app (for the nested helper) and the sample files
/// at `tests/fixtures/nef/`, which are ignored by Git and absent from CI, so
/// they are skipped there with a reason that says what went untested.
@Suite("Bundled helper, end to end")
struct CLIIntegrationTests {
    private static var canRun: Bool { HostBundle.isAvailable && SampleFixtures.areAvailable }

    /// Names only the prerequisite that is actually missing, so a CI skip
    /// does not also claim the app was not built.
    private static var unavailable: Comment {
        var reasons: [String] = []
        if !HostBundle.isAvailable {
            reasons.append(HostBundle.unavailableComment.rawValue)
        }
        if !SampleFixtures.areAvailable {
            reasons.append(SampleFixtures.unavailableComment.rawValue)
        }
        return Comment(rawValue: reasons.joined(separator: "\n"))
    }

    /// A temporary library database, isolated from the user's real one, in
    /// case any scenario here ever starts a command that touches it (see
    /// `RunIntegrationTests.libraryDatabaseURL`).
    private static let libraryDatabaseURL: URL = {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory.appending(path: "library.db")
    }()

    private static func runner() throws -> CLIRunner {
        CLIRunner(
            executable: try #require(HostBundle.helperExecutableURL),
            environmentOverrides: ["NEGATIVE_SPACE_LIBRARY_DB": libraryDatabaseURL.path]
        )
    }

    private static func stagingDirectories(in folder: URL) throws -> [URL] {
        try FileManager.default
            .contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.hasSuffix(".negative-space-staging") }
            .sorted { $0.path < $1.path }
    }

    private static func manifestStatus(in folder: URL) throws -> String? {
        let url = folder.appending(path: "negative-space-manifest.json")
        let data = try Data(contentsOf: url)
        let json = try JSONDecoder().decode(JSONValue.self, from: data)
        return json.objectValue?["status"]?.stringValue
    }

    @Test(
        "probe returns the catalogue in canonical order",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable)
    )
    func probeReturnsTheCatalogue() async throws {
        let session = try Self.runner().session(
            for: .probe(input: SampleFixtures.directory)
        )
        let collected = await TestSupport.drain(try await session.start())

        #expect(collected.failures.isEmpty)
        let result = try #require(collected.events.first { $0.kind == .probeResult })
        let catalogue = try #require(result.catalogue)
        // The fixture folder also holds the gate-B stitching scans, which
        // this test does not use, so the catalogue is not asserted in full —
        // only that the six files this test names appear in it in canonical
        // order, which INVENTORY.md records as one uninterrupted run of
        // capture times.
        var searchFrom = catalogue.startIndex
        for name in SampleFixtures.files {
            guard let found = catalogue[searchFrom...].firstIndex(of: name) else {
                Issue.record(
                    "\(name) is missing from the catalogue, or out of canonical order"
                )
                return
            }
            searchFrom = catalogue.index(after: found)
        }
        #expect(collected.terminalCompletion?.outcome == .success)
    }

    @Test(
        "probe with a selection reports two negatives of three frames",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable)
    )
    func probeWithSelectionReportsGroups() async throws {
        // Staged: only the six sample files, so the selection is contiguous
        // in its catalogue.
        let session = try Self.runner().session(
            for: .probe(
                input: SampleFixtures.stagedDirectory(),
                files: SampleFixtures.files,
                across: 3
            )
        )
        let collected = await TestSupport.drain(try await session.start())

        let result = try #require(collected.events.first { $0.kind == .probeResult })
        #expect(result.groups == [Array(SampleFixtures.files[0..<3]), Array(SampleFixtures.files[3..<6])])
        #expect(collected.terminalCompletion?.outcome == .success)
    }

    @Test(
        "a usage error from the real helper is classified as one",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable)
    )
    func realUsageErrorIsClassified() async throws {
        let session = try Self.runner().session(
            for: CLICommand(arguments: ["probe", "--nonsense"])
        )
        let collected = await TestSupport.drain(try await session.start())
        #expect(collected.terminalCompletion?.outcome == .usageError)
    }

    // MARK: - The resident helper

    /// The same runner, with the daemon routing the app's own runner has.
    private static func servingRunner() throws -> CLIRunner {
        CLIRunner(
            executable: try #require(HostBundle.helperExecutableURL),
            environmentOverrides: ["NEGATIVE_SPACE_LIBRARY_DB": libraryDatabaseURL.path],
            daemonRouting: true
        )
    }

    @Test(
        "a served query answers through the resident helper, one-shot does not",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable)
    )
    func servedQueryCarriesRequestID() async throws {
        let runner = try Self.servingRunner()
        let libraryDirectory = Self.libraryDatabaseURL.deletingLastPathComponent()
        let served = await TestSupport.drain(
            try await runner
                .session(for: .rollList(library: libraryDirectory))
                .start()
        )
        #expect(served.failures.isEmpty)
        let servedEvents = served.events
        #expect(servedEvents.map(\.kind) == [.started, .rollList, .finished])
        // Every event of a served request carries its request_id.
        #expect(servedEvents.allSatisfy { $0.requestID != nil })
        #expect(served.terminalCompletion?.outcome == .success)

        // A not-routed command stays one-shot: no request_id on its events.
        let oneShot = await TestSupport.drain(
            try await runner
                .session(for: .probe(input: SampleFixtures.directory))
                .start()
        )
        #expect(oneShot.failures.isEmpty)
        #expect(oneShot.events.allSatisfy { $0.requestID == nil })
        #expect(oneShot.terminalCompletion?.outcome == .success)
    }

    @Test(
        "two served queries partition the shared stream by request_id",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable)
    )
    func servedQueriesPartition() async throws {
        let runner = try Self.servingRunner()
        let libraryDirectory = Self.libraryDatabaseURL.deletingLastPathComponent()
        let first = runner.session(for: .rollList(library: libraryDirectory))
        let second = runner.session(for: .rigList())
        async let firstCollected = TestSupport.drain(try await first.start())
        async let secondCollected = TestSupport.drain(try await second.start())
        let (one, two) = try await (firstCollected, secondCollected)

        for collected in [one, two] {
            #expect(collected.failures.isEmpty)
            let kinds = collected.events.map { $0.kind }
            #expect(kinds.contains(.finished))
            #expect(collected.events.allSatisfy { $0.requestID != nil })
            #expect(collected.terminalCompletion?.outcome == .success)
        }
        // The two requests' ids differ, and each stream saw only its own.
        let firstIDs = Set(one.events.compactMap { $0.requestID })
        let secondIDs = Set(two.events.compactMap { $0.requestID })
        #expect(firstIDs.count == 1)
        #expect(secondIDs.count == 1)
        #expect(firstIDs != secondIDs)
    }

    /// Section 3.8: "A forced stop cannot clean files, update the manifest, or
    /// emit a final event... The next probe or conversion detects a manifest
    /// left as `running` and staging directories owned by that run. It removes
    /// those staging directories before rerunning."
    ///
    /// Driven entirely through `CLISession`, so what is under test is the
    /// Swift side's forced-cancel classification alongside the recovery it
    /// leaves the next run to perform.
    @Test(
        "a forced stop leaves a running manifest that the next run recovers",
        .enabled(if: CLIIntegrationTests.canRun, CLIIntegrationTests.unavailable),
        .enabled(if: SlowTests.isEnabled, SlowTests.disabledComment),
        .timeLimit(.minutes(5))
    )
    func forcedStopIsRecoveredByTheNextRun() async throws {
        try await TestSupport.withTemporaryDirectory { directory in
            let out = directory.appending(path: "out", directoryHint: .isDirectory)
            try FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)

            let runner = try Self.runner()
            // Staged: only the six sample files, so the selection is
            // contiguous in its catalogue.
            let command = try CLICommand.prepare(
                input: SampleFixtures.stagedDirectory(),
                files: SampleFixtures.files,
                out: out,
                across: 3,
                jobs: 2
            )

            // First run: killed outright once conversion is genuinely under
            // way, with no chance to clean up after itself.
            let first = runner.session(for: command)
            var killed = false
            var collected: [CLISessionOutput] = []
            for await output in try await first.start() {
                collected.append(output)
                if !killed, case .event(let event) = output, event.kind == .progress {
                    killed = true
                    await first.forceTerminate()
                }
            }
            #expect(killed, "the helper never reported progress, so nothing was force-stopped")

            let completion = try #require(collected.terminalCompletion)
            #expect(completion.outcome == .cancelled(forced: true))
            #expect(completion.terminationReason == .uncaughtSignal)
            #expect(completion.terminationStatus == SIGKILL)

            // Exactly the wreckage a forced kill leaves behind.
            #expect(try Self.manifestStatus(in: out) == "running")
            #expect(try Self.stagingDirectories(in: out).count == 1)

            // Second run: cleans it up and finishes the roll.
            let second = runner.session(for: command)
            let recovered = await TestSupport.drain(try await second.start())

            #expect(recovered.failures.isEmpty)
            #expect(recovered.terminalCompletion?.outcome == .success)
            let finished = try #require(recovered.events.last)
            #expect(finished.kind == .finished)
            // The event's own vocabulary: `success`, where the manifest
            // written beside it says `complete`.
            #expect(finished.status == "success")
            #expect(finished.exitStatus == 0)

            #expect(try Self.manifestStatus(in: out) == "complete")
            #expect(try Self.stagingDirectories(in: out).isEmpty)
            for name in SampleFixtures.files {
                let tiff = out.appending(path: (name as NSString).deletingPathExtension + ".tif")
                #expect(
                    FileManager.default.fileExists(atPath: tiff.path),
                    "the rerun did not publish \(tiff.lastPathComponent)"
                )
            }
        }
    }
}
