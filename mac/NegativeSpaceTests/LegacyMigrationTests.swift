import Foundation
import Testing

@testable import NegativeSpace

/// What the rename from Scanny Boy carries over. Everything runs against
/// temp directories and throwaway preference suites — never the user's own.
@Suite("LegacyMigration")
struct LegacyMigrationTests {
    private func tempDirectory() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appending(path: "legacy-migration-\(UUID().uuidString)", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func throwawaySuite() -> UserDefaults {
        let name = "com.lonniesmith.negative-space.legacy-tests-\(UUID().uuidString)"
        let suite = UserDefaults(suiteName: name)!
        suite.removePersistentDomain(forName: name)
        return suite
    }

    @Test("an old support folder moves to the new name with its contents")
    func movesSupportDirectory() throws {
        let root = try tempDirectory()
        let legacy = root.appending(path: "ScannyBoy", directoryHint: .isDirectory)
        let current = root.appending(path: "NegativeSpace", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: true)
        try Data("db".utf8).write(to: legacy.appending(path: "library.db"))

        #expect(LegacyMigration.moveDirectory(from: legacy, to: current))

        #expect(try Data(contentsOf: current.appending(path: "library.db")) == Data("db".utf8))
        #expect(!FileManager.default.fileExists(atPath: legacy.path))
    }

    @Test("an existing new folder is never replaced")
    func keepsExistingSupportDirectory() throws {
        let root = try tempDirectory()
        let legacy = root.appending(path: "ScannyBoy", directoryHint: .isDirectory)
        let current = root.appending(path: "NegativeSpace", directoryHint: .isDirectory)
        try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: current, withIntermediateDirectories: true)

        #expect(!LegacyMigration.moveDirectory(from: legacy, to: current))
        #expect(FileManager.default.fileExists(atPath: legacy.path))
    }

    @Test("old preferences are copied once with the key prefix renamed")
    func copiesDefaults() {
        let suite = throwawaySuite()
        let legacy: [String: Any] = [
            "com.lonniesmith.scanny-boy.parallelStitches": 3,
            "unrelatedKey": "kept",
        ]

        LegacyMigration.copyDefaults(from: legacy, into: suite)

        #expect(suite.integer(forKey: "com.lonniesmith.negative-space.parallelStitches") == 3)
        #expect(suite.string(forKey: "unrelatedKey") == "kept")

        // A value changed afterwards is not overwritten by a second run.
        suite.set(5, forKey: "com.lonniesmith.negative-space.parallelStitches")
        LegacyMigration.copyDefaults(from: legacy, into: suite)
        #expect(suite.integer(forKey: "com.lonniesmith.negative-space.parallelStitches") == 5)
    }

    @Test("a value the new domain already has beats the old one")
    func keepsExistingDefaults() {
        let suite = throwawaySuite()
        suite.set(2, forKey: "com.lonniesmith.negative-space.parallelStitches")

        LegacyMigration.copyDefaults(
            from: ["com.lonniesmith.scanny-boy.parallelStitches": 9], into: suite)

        #expect(suite.integer(forKey: "com.lonniesmith.negative-space.parallelStitches") == 2)
    }

    @Test("the old default folder is kept only while the new one is absent")
    func prefersLegacyFolderOnlyWhenNeeded() throws {
        let root = try tempDirectory()
        let legacy = root.appending(path: "Scanny Boy", directoryHint: .isDirectory)
        let current = root.appending(path: "Negative Space", directoryHint: .isDirectory)
        #expect(LegacyMigration.preferredFolder(current: current, legacy: legacy) == current)

        try FileManager.default.createDirectory(at: legacy, withIntermediateDirectories: true)
        #expect(LegacyMigration.preferredFolder(current: current, legacy: legacy) == legacy)

        try FileManager.default.createDirectory(at: current, withIntermediateDirectories: true)
        #expect(LegacyMigration.preferredFolder(current: current, legacy: legacy) == current)
    }

    @Test("a manifest written under the old name still reads")
    func readsLegacyManifest() throws {
        let folder = try tempDirectory()
        let json = """
            {"manifest_format_version": 1, "scanny_boy_version": "0.6.0",
             "run_id": "r1", "status": "complete", "film_date": "2026-01-01",
             "shots_per_negative": 1, "groups": [], "finished_at": null}
            """
        try Data(json.utf8).write(
            to: folder.appending(path: RunManifest.legacyFilename))

        let manifest = try RunManifest.read(inOutputFolder: folder)

        #expect(manifest.runID == "r1")
        #expect(manifest.negativeSpaceVersion == "0.6.0")
    }
}
