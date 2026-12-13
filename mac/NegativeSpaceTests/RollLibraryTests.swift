import Foundation
import Testing

@testable import NegativeSpace

/// Drives `RollLibrary` against fake CLI executables, in the same style as
/// `RunModelTests` and `ConfigurationModelTests`: a `/bin/sh` script is the
/// cheapest thing that can emit exactly the events each case needs. No test
/// here touches the real bundled helper — that is exercised by
/// `CLIIntegrationTests` and by the CLI's own suite.
///
/// Section 3.1's rule is the point of this whole suite: `RollLibrary` does
/// no directory enumeration and no manifest parsing of its own. Every test
/// injects `libraryBase` explicitly — never `.picturesDirectory` (section
/// 4's test rule).
@Suite("Roll library (Chunk P3-10)")
@MainActor
struct RollLibraryTests {
    private static func makeTemporaryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "negative-space-tests", directoryHint: .isDirectory)
            .appending(path: UUID().uuidString, directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    private static func isolatedDefaults() -> UserDefaults {
        UserDefaults(suiteName: "negative-space-tests-\(UUID().uuidString)")!
    }

    private static func echoLines(_ lines: [String]) -> String {
        lines.map { "echo '\($0.replacingOccurrences(of: "'", with: "'\\''"))'" }
            .joined(separator: "\n")
    }

    /// A fake `negative-space` that answers `roll list` from `listLines`,
    /// `roll init` from `initLines`, `roll rename` from `renameLines`,
    /// `roll delete` from `deleteLines`, all distinguished by `$1 $2`
    /// (`roll list`/`roll init`/...) — the same discriminator the real CLI's
    /// own subcommands use.
    private static func fakeRollExecutable(
        in directory: URL,
        listLines: [String] = [],
        initLines: [String] = [],
        renameLines: [String] = [],
        deleteLines: [String] = []
    ) throws -> URL {
        let script = """
            if [ "$1" = "roll" ] && [ "$2" = "list" ]; then
            \(echoLines(listLines))
            exit 0
            fi
            if [ "$1" = "roll" ] && [ "$2" = "init" ]; then
            \(echoLines(initLines))
            exit 0
            fi
            if [ "$1" = "roll" ] && [ "$2" = "rename" ]; then
            \(echoLines(renameLines))
            exit 0
            fi
            if [ "$1" = "roll" ] && [ "$2" = "delete" ]; then
            \(echoLines(deleteLines))
            exit 0
            fi
            exit 1
            """
        return try TestSupport.writeTestExecutable(script, in: directory)
    }

    private static func rollListEvent(entries: [String]) -> String {
        TestEvents.line(#"{"event":"roll_list","rolls":[\#(entries.joined(separator: ","))]}"#)
    }

    private static func listingEntry(
        path: URL,
        status: String = "ok",
        reason: String = "null",
        rollID: String? = "roll-1",
        rollName: String? = "Roll A",
        negativeCount: Int? = 2,
        film: String? = nil,
        format: String? = nil
    ) -> String {
        let filmField = film.map { "\"\($0)\"" } ?? "null"
        let formatField = format.map { "\"\($0)\"" } ?? "null"
        let idField = rollID.map { "\"\($0)\"" } ?? "null"
        let nameField = rollName.map { "\"\($0)\"" } ?? "null"
        let countField = negativeCount.map(String.init) ?? "null"
        return #"{"path":"\#(path.path)","status":"\#(status)","reason":\#(reason),"roll_id":\#(idField),"roll_name":\#(nameField),"negative_count":\#(countField),"film":\#(filmField),"format":\#(formatField)}"#
    }

    // MARK: - Scanning

    @Test("scan() finds only what roll list reports, not what is really on disk")
    func testScanFindsOnlyDirectoriesWithAManifest() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: libraryBase, withIntermediateDirectories: true)

        // A real sibling directory that holds no roll -- and is not named in
        // the canned `roll_list` response below.
        try FileManager.default.createDirectory(
            at: libraryBase.appending(path: "not-a-roll", directoryHint: .isDirectory),
            withIntermediateDirectories: true
        )

        let rollPath = libraryBase.appending(path: "Roll-A", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [Self.listingEntry(path: rollPath)])]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        library.scan()
        await library.waitForScan()

        #expect(library.rolls.count == 1)
        #expect(library.rolls.first?.path.path == rollPath.path)
    }

    @Test("An unreadable roll is listed with its reason")
    func testUnreadableRollIsListedWithItsReason() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)

        let rollPath = libraryBase.appending(path: "broken-roll", directoryHint: .isDirectory)
        let entry = Self.listingEntry(
            path: rollPath,
            status: "unreadable",
            reason: #"{"code":"BAD_MANIFEST","message":"not valid JSON"}"#,
            rollID: nil,
            rollName: nil,
            negativeCount: nil
        )
        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [entry])]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        library.scan()
        await library.waitForScan()

        let roll = try #require(library.rolls.first)
        #expect(roll.status == .unreadable)
        #expect(roll.reason?.code == .badManifest)
        #expect(roll.reason?.message == "not valid JSON")
        #expect(roll.rollID == nil)
        #expect(roll.displayName == "broken-roll")
    }

    @Test("The sidebar is built from roll list alone, never by enumerating the library")
    func testLibraryIsBuiltFromRollListWithoutEnumeratingTheFilesystem() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: libraryBase, withIntermediateDirectories: true)

        // Two *real* roll folders on disk, each with a real manifest file --
        // and neither named in the canned `roll_list` response. If
        // `RollLibrary` ever enumerated the filesystem itself, these would
        // show up; the whole point of this test is that they must not.
        for name in ["Real-Roll-One", "Real-Roll-Two"] {
            let rollDir = libraryBase.appending(path: name, directoryHint: .isDirectory)
            try FileManager.default.createDirectory(at: rollDir, withIntermediateDirectories: true)
            try "{}".write(
                to: rollDir.appending(path: "negative-space-roll.json", directoryHint: .notDirectory),
                atomically: true, encoding: .utf8
            )
        }

        let reportedPath = libraryBase.appending(path: "Reported-Roll", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [Self.listingEntry(path: reportedPath)])]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        library.scan()
        await library.waitForScan()

        #expect(library.rolls.map { $0.path.path } == [reportedPath.path])
    }

    // MARK: - Create

    @Test("createRoll issues roll init and returns the created roll")
    func testCreateRollIssuesRollInit() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)

        let rollPath = libraryBase.appending(path: "New-Roll", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            initLines: [
                TestEvents.line(#"{"event":"roll_created","roll_id":"id-9","roll_name":"New Roll","path":"\#(rollPath.path)"}"#)
            ]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )

        let result = await library.createRoll(name: "New Roll")
        guard case .success(let roll) = result else {
            Issue.record("expected a created roll, got \(result)")
            return
        }
        #expect(roll.path.path == rollPath.path)
        #expect(roll.rollName == "New Roll")
    }

    // MARK: - Rename

    @Test("renameRoll moves the folder (via roll rename) and updates the name")
    func testRenameMovesTheFolder() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)

        let oldPath = libraryBase.appending(path: "Old-Name", directoryHint: .isDirectory)
        let newPath = libraryBase.appending(path: "New-Name", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            renameLines: [
                TestEvents.line(#"{"event":"roll_renamed","roll_id":"id-1","roll_name":"New Name","path":"\#(newPath.path)"}"#)
            ]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        let oldRoll = Roll(
            path: oldPath, status: .ok, reason: nil,
            rollID: "id-1", rollName: "Old Name", negativeCount: 0
        )

        let renamed = try await library.renameRoll(oldRoll, to: "New Name", runIsActive: false)

        #expect(renamed.path.path == newPath.path)
        #expect(renamed.rollName == "New Name")
    }

    @Test("renameRoll is refused while a run is active, without calling the CLI")
    func testRenameIsRefusedDuringARun() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)

        // An executable that does not exist: if `renameRoll` refuses before
        // ever building the CLI command, this is never reached, so any error
        // other than `.runInProgress` means the guard did not fire first.
        let missingExecutable = directory.appending(path: "does-not-exist")
        let library = RollLibrary(
            runner: CLIRunner(executable: missingExecutable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        let roll = Roll(
            path: libraryBase.appending(path: "Roll-A", directoryHint: .isDirectory),
            status: .ok, reason: nil, rollID: "id-1", rollName: "Roll A", negativeCount: 0
        )

        do {
            _ = try await library.renameRoll(roll, to: "New Name", runIsActive: true)
            Issue.record("expected renameRoll to throw")
        } catch RollLibrary.RenameError.runInProgress {
            // Expected.
        } catch {
            Issue.record("expected .runInProgress, got \(error)")
        }
    }

    // MARK: - Delete

    @Test("deleteRoll trashes the folder, unregisters the roll, and rescans")
    func testDeleteRecyclesTheFolderAndUnregisters() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: libraryBase, withIntermediateDirectories: true)

        let rollPath = libraryBase.appending(path: "Roll-To-Delete", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: rollPath, withIntermediateDirectories: true)
        try "{}".write(
            to: rollPath.appending(path: "negative-space-roll.json", directoryHint: .notDirectory),
            atomically: true, encoding: .utf8
        )

        let executable = try Self.fakeRollExecutable(
            in: directory,
            // The next scan reports an empty library: unregistering means
            // `roll list` no longer names the roll.
            listLines: [Self.rollListEvent(entries: [])],
            deleteLines: [
                TestEvents.line(#"{"event":"roll_deleted","roll_id":"id-1","path":"\#(rollPath.path)"}"#)
            ]
        )
        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        let roll = Roll(
            path: rollPath, status: .ok, reason: nil,
            rollID: "id-1", rollName: "Roll To Delete", negativeCount: 0
        )

        try await library.deleteRoll(roll)

        // The folder went to the Trash and the rescan (fed by the fake's
        // `roll list`) no longer reports the roll.
        #expect(!FileManager.default.fileExists(atPath: rollPath.path))
        await library.waitForScan()
        #expect(library.rolls.isEmpty)
    }

    @Test("deleteRoll still unregisters when the folder is already gone")
    func testDeleteRegistersEvenWithoutAFolder() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)

        // An `unreadable` roll: registered, but its folder vanished (which
        // is also the state a crash between the Trash move and the
        // unregister leaves behind). Delete must still unregister it.
        let rollPath = libraryBase.appending(path: "Vanished-Roll", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [
                Self.listingEntry(
                    path: rollPath, status: "unreadable",
                    reason: #"{"code":"ROLL_NOT_FOUND","message":"gone"}"#,
                    rollID: nil, rollName: "Vanished Roll", negativeCount: nil
                )
            ])],
            deleteLines: [
                TestEvents.line(#"{"event":"roll_deleted","roll_id":"id-2","path":"\#(rollPath.path)"}"#)
            ]
        )
        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        library.scan()
        await library.waitForScan()

        // The unreadable listing carries no roll_id, so its id is the path.
        let roll = try #require(library.rolls.first)
        #expect(roll.status == .unreadable)
        try await library.deleteRoll(roll)
    }

    /// Seeds both render caches for `rollID` and returns the two directories
    /// that should not survive the roll.
    private static func seedPreviewCache(
        _ cache: PreviewCache, rollID: String, negativeID: String
    ) throws -> [URL] {
        let urls = [
            cache.regionURL(
                rollID: rollID, negativeID: negativeID, generation: "0#false#flat",
                mode: .positive, rect: CGRect(x: 0, y: 0, width: 8, height: 8)
            ),
            cache.previewURL(
                rollID: rollID, negativeID: negativeID, generation: "0#false#flat",
                mode: .negative
            ),
        ]
        for url in urls {
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(), withIntermediateDirectories: true
            )
            try Data("png".utf8).write(to: url)
        }
        return urls
    }

    @Test("deleteRoll drops the roll's render caches and no one else's")
    func testDeleteRemovesTheRollsRenderCaches() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: libraryBase, withIntermediateDirectories: true)

        let rollPath = libraryBase.appending(path: "Roll-To-Delete", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: rollPath, withIntermediateDirectories: true)

        let cache = PreviewCache(cachesDirectory: directory)
        let doomed = try Self.seedPreviewCache(cache, rollID: "id-1", negativeID: "aaa-negative-01")
        let keeper = try Self.seedPreviewCache(cache, rollID: "id-2", negativeID: "bbb-negative-01")

        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [])],
            deleteLines: [
                TestEvents.line(#"{"event":"roll_deleted","roll_id":"id-1","path":"\#(rollPath.path)"}"#)
            ]
        )
        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults(),
            previewCache: cache
        )
        let roll = Roll(
            path: rollPath, status: .ok, reason: nil,
            rollID: "id-1", rollName: "Roll To Delete", negativeCount: 1
        )

        try await library.deleteRoll(roll)

        for url in doomed {
            #expect(!FileManager.default.fileExists(atPath: url.path))
        }
        for url in keeper {
            #expect(FileManager.default.fileExists(atPath: url.path))
        }
    }

    @Test("deleteRoll purges caches for an unreadable roll using the CLI's id")
    func testDeleteRemovesCachesForAnUnreadableRoll() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        let rollPath = libraryBase.appending(path: "Vanished-Roll", directoryHint: .isDirectory)

        // The sidebar row for an unreadable roll carries no roll_id, so the
        // only id that can name its caches is the one `roll_deleted` reports.
        let cache = PreviewCache(cachesDirectory: directory)
        let cached = try Self.seedPreviewCache(cache, rollID: "id-2", negativeID: "ccc-negative-01")

        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [Self.rollListEvent(entries: [])],
            deleteLines: [
                TestEvents.line(#"{"event":"roll_deleted","roll_id":"id-2","path":"\#(rollPath.path)"}"#)
            ]
        )
        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults(),
            previewCache: cache
        )
        let roll = Roll(
            path: rollPath, status: .unreadable,
            reason: Roll.Reason(code: .rollNotFound, message: "gone"),
            rollID: nil, rollName: "Vanished Roll", negativeCount: nil
        )

        try await library.deleteRoll(roll)

        for url in cached {
            #expect(!FileManager.default.fileExists(atPath: url.path))
        }
    }

    @Test("RollManifest decodes film_base including lockedAt")
    func filmBaseDecodesFromManifest() throws {
        let manifestJSON = """
        {"roll_id":"roll-1","roll_name":"Roll","created_at":"2026-01-01T00:00:00Z","updated_at":"2026-01-01T00:00:00Z","runs":[],"negatives":[],"metadata":{},"film_base":{"density":[-0.42,-0.12,-0.99],"locked_at":"2026-09-06T19:00:00Z","source_name":"_DSC5012.NEF","populations":[{"density":[-0.42,-0.12,-0.99],"luma":-0.25,"area_fraction":0.44,"cells":34100,"spread":0.012}]}}
        """
        let fields = try #require(
            try JSONDecoder().decode(JSONValue.self, from: Data(manifestJSON.utf8)).objectValue
        )
        let manifest = try #require(RollManifest(fields: fields))
        #expect(manifest.filmBase?.sourceName == "_DSC5012.NEF")
        #expect(manifest.filmBase?.lockedAt == "2026-09-06T19:00:00Z")
        #expect(manifest.filmBase?.areaFractionPercent == 44)
    }

    // MARK: - Film stock and format (protocol 28)

    @Test("scan() decodes each roll's film stock and format")
    func testScanDecodesFilmAndFormat() async throws {
        let directory = try Self.makeTemporaryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let libraryBase = directory.appending(path: "library", directoryHint: .isDirectory)
        let withBoth = libraryBase.appending(path: "Roll-A", directoryHint: .isDirectory)
        let without = libraryBase.appending(path: "Roll-B", directoryHint: .isDirectory)
        let executable = try Self.fakeRollExecutable(
            in: directory,
            listLines: [
                Self.rollListEvent(entries: [
                    Self.listingEntry(
                        path: withBoth, film: "Kodak Portra 400", format: "6x6"),
                    Self.listingEntry(
                        path: without, rollID: "roll-2", rollName: "Roll B"),
                ])
            ]
        )

        let library = RollLibrary(
            runner: CLIRunner(executable: executable),
            libraryBase: libraryBase,
            defaults: Self.isolatedDefaults()
        )
        library.scan()
        await library.waitForScan()

        #expect(library.rolls.count == 2)
        #expect(library.rolls[0].film == "Kodak Portra 400")
        #expect(library.rolls[0].format == "6x6")
        #expect(library.rolls[0].filmSummary == "Kodak Portra 400 · 6×6")
        #expect(library.rolls[1].film == nil)
        #expect(library.rolls[1].format == nil)
        #expect(library.rolls[1].filmSummary == nil)
    }

    @Test("the sidebar's film line joins whichever of stock and format are set")
    func filmSummaryJoinsWhatIsSet() {
        func roll(film: String?, format: String?) -> Roll {
            Roll(
                path: URL(filePath: "/tmp/roll"), status: .ok, reason: nil,
                rollID: "r", rollName: "R", negativeCount: 1, film: film, format: format
            )
        }
        #expect(roll(film: "Ilford HP5+", format: nil).filmSummary == "Ilford HP5+")
        #expect(roll(film: nil, format: "35mm").filmSummary == "35mm")
        #expect(roll(film: "Ilford HP5+", format: "half-frame").filmSummary == "Ilford HP5+ · Half Frame")
        #expect(roll(film: nil, format: nil).filmSummary == nil)
        #expect(roll(film: "", format: nil).filmSummary == nil)
        // A format this build does not know is left out rather than shown raw.
        #expect(roll(film: "Ilford HP5+", format: "8x10").filmSummary == "Ilford HP5+")
    }

    @Test("a roll_list entry from before protocol 28 decodes with no film or format")
    func entryWithoutFilmFieldsDecodes() throws {
        let fields = try #require(
            try JSONDecoder().decode(
                JSONValue.self,
                from: Data(
                    #"{"path":"/tmp/r","status":"ok","reason":null,"roll_id":"r","roll_name":"R","negative_count":3}"#
                        .utf8)
            ).objectValue
        )
        let roll = try #require(Roll(fields: fields))
        #expect(roll.film == nil)
        #expect(roll.format == nil)
        #expect(roll.negativeCount == 3)
    }
}
