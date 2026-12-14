import Foundation

/// Where the app keeps its preferences, state, caches and default folders —
/// and the guarantee that neither a development build nor a test run ever
/// touches the ones belonging to the app installed in `/Applications`.
///
/// There are three profiles:
///
/// - **production** — a Release build (what `scripts/install-mac.sh`
///   installs). The real `UserDefaults` domain,
///   `~/Library/Application Support/NegativeSpace`, `~/Pictures/Negative Space`.
/// - **development** — any Debug build run from Xcode or `xcodebuild`. Its
///   own preferences suite, `~/Library/Application Support/NegativeSpace-Dev`,
///   `~/Library/Caches/NegativeSpace-Dev`, `~/Pictures/Negative Space Dev` and
///   `~/Pictures/Negative Space Dev Captures`. It shares nothing with the
///   installed app, so the two can be used side by side.
/// - **test** — the unit tests, which are hosted inside the app. Everything
///   lives under throwaway temp directories and a throwaway preferences
///   suite. Without this a test that set `captureBaseFolder` to a temp
///   directory left the user's next real capture saving its raw NEFs there,
///   and a hosted app instance restored (and re-ran) the user's persisted
///   stitch queue.
///
/// The CLI helper is told where its library database lives through
/// `NEGATIVE_SPACE_LIBRARY_DB` (`isolateIfNeeded`), and derives its previews,
/// flat-field gain maps and roll locks from that path's folder, so one
/// variable keeps all of its state in the profile too.
enum AppEnvironment {
    enum Profile {
        case production
        case development
        case test
    }

    static let isRunningTests: Bool = {
        let environment = ProcessInfo.processInfo.environment
        return environment["XCTestConfigurationFilePath"] != nil
            || environment["XCTestBundlePath"] != nil
            || environment["XCTestSessionIdentifier"] != nil
    }()

    static let profile: Profile = {
        if isRunningTests { return .test }
        #if DEBUG
        return .development
        #else
        return .production
        #endif
    }()

    /// Whether this process keeps its data away from the installed app's.
    static var isIsolated: Bool { profile != .production }

    /// The preferences every model defaults to. The app's own domain in
    /// production; a separate suite in development; a throwaway suite,
    /// wiped on first use, under test.
    /// `UserDefaults` is thread-safe; it just isn't declared `Sendable`.
    nonisolated(unsafe) static let defaults: UserDefaults = {
        let name: String
        switch profile {
        case .production:
            // The bundle ID changed with the rename, so the old app's
            // preferences live in another domain: copy them across once.
            LegacyMigration.copyDefaults(
                from: UserDefaults.standard.persistentDomain(
                    forName: LegacyMigration.legacyBundleID) ?? [:],
                into: .standard)
            return .standard
        case .development: name = "com.lonniesmith.negative-space.dev"
        case .test: name = "com.lonniesmith.negative-space.tests"
        }
        guard let suite = UserDefaults(suiteName: name) else {
            preconditionFailure("Cannot open the isolated preferences suite \(name)")
        }
        if profile == .test { suite.removePersistentDomain(forName: name) }
        if profile == .development {
            LegacyMigration.copyDefaults(
                from: UserDefaults.standard.persistentDomain(
                    forName: LegacyMigration.legacyBundleID + ".dev") ?? [:],
                into: suite)
        }
        return suite
    }()

    /// Where the Frame log token is kept for this profile: the Keychain
    /// under the installed app's service name (with a `.dev` suffix in
    /// development), or a process-local store under test.
    static let frameLogTokenStore: any FrameLogTokenStore = {
        () -> any FrameLogTokenStore in
        switch profile {
        case .production:
            return KeychainFrameLogTokenStore(
                service: FrameLogCredentials.productionService,
                legacyService: LegacyMigration.keychainLegacyService)
        case .development:
            return KeychainFrameLogTokenStore(
                service: FrameLogCredentials.productionService + ".dev",
                legacyService: LegacyMigration.keychainLegacyService + ".dev")
        case .test:
            return InMemoryFrameLogTokenStore()
        }
    }()

    /// `~/Library/Application Support/NegativeSpace` (`NegativeSpace-Dev` in
    /// development), or a fresh temp directory under test.
    static let supportDirectory: URL = {
        switch profile {
        case .production:
            return migratedSupportDirectory(named: "NegativeSpace", legacyName: "ScannyBoy")
        case .development:
            return migratedSupportDirectory(
                named: "NegativeSpace-Dev", legacyName: "ScannyBoy-Dev")
        case .test:
            return makeTemporaryDirectory("negative-space-test-support")
        }
    }()

    /// The system caches directory `PreviewCache.shared` lives in. Its own
    /// `NegativeSpace` folder sits inside whatever this returns, so development
    /// gets `~/Library/Caches/NegativeSpace-Dev/NegativeSpace`.
    static let cachesDirectory: URL = {
        switch profile {
        case .production:
            return .cachesDirectory
        case .development:
            return userDirectory(.cachesDirectory, named: "NegativeSpace-Dev")
        case .test:
            return makeTemporaryDirectory("negative-space-test-caches")
        }
    }()

    /// Where the roll library lives until the user picks another folder in
    /// Settings: `~/Pictures/Negative Space` (`Negative Space Dev` in development).
    static func defaultLibraryBase(fileManager: FileManager = .default) -> URL {
        defaultFolder(named: "Negative Space", developmentName: "Negative Space Dev", fileManager: fileManager)
    }

    /// Where tethered captures are saved until the user picks another
    /// folder: `~/Pictures/Negative Space Captures` (`Negative Space Dev Captures`
    /// in development).
    static func defaultCaptureBase(fileManager: FileManager = .default) -> URL {
        defaultFolder(
            named: "Negative Space Captures", developmentName: "Negative Space Dev Captures",
            fileManager: fileManager)
    }

    /// The test profile's stand-in for `~/Pictures`, created once per run so
    /// every default folder a hosted instance resolves stays inside it.
    private static let testPictures: URL = makeTemporaryDirectory("negative-space-test-pictures")

    private static func defaultFolder(
        named name: String, developmentName: String, fileManager: FileManager
    ) -> URL {
        let pictures: URL
        switch profile {
        case .test:
            return testPictures.appending(path: name, directoryHint: .isDirectory)
        case .production, .development:
            pictures =
                fileManager.urls(for: .picturesDirectory, in: .userDomainMask).first
                ?? fileManager.homeDirectoryForCurrentUser.appending(
                    path: "Pictures", directoryHint: .isDirectory)
        }
        let current = pictures.appending(
            path: profile == .development ? developmentName : name, directoryHint: .isDirectory)
        // Keep using a roll library created under the old name.
        let legacy = pictures.appending(
            path: current.lastPathComponent.replacingOccurrences(
                of: "Negative Space", with: "Scanny Boy"),
            directoryHint: .isDirectory)
        return LegacyMigration.preferredFolder(current: current, legacy: legacy, fileManager: fileManager)
    }

    /// The Application Support folder `name`, first moving a pre-rename
    /// `legacyName` folder (library database, previews, stitch queue) into
    /// its place.
    private static func migratedSupportDirectory(named name: String, legacyName: String) -> URL {
        let current = userDirectory(.applicationSupportDirectory, named: name)
        LegacyMigration.moveDirectory(
            from: userDirectory(.applicationSupportDirectory, named: legacyName), to: current)
        return current
    }

    private static func userDirectory(
        _ directory: FileManager.SearchPathDirectory, named name: String
    ) -> URL {
        FileManager.default.urls(for: directory, in: .userDomainMask)[0]
            .appending(path: name, directoryHint: .isDirectory)
    }

    private static func makeTemporaryDirectory(_ prefix: String) -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appending(path: "\(prefix)-\(UUID().uuidString)", directoryHint: .isDirectory)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    /// Points the CLI helper's library database at this profile's support
    /// directory, so a development or hosted-test app instance can't read or
    /// write the installed app's. The helper inherits this process's
    /// environment. Under test the value is forced; in development an
    /// explicit `NEGATIVE_SPACE_LIBRARY_DB` (as `NegativeSpaceUITests` sets) wins.
    /// Tests that need a specific database pass their own override.
    static func isolateIfNeeded() {
        switch profile {
        case .production:
            return
        case .development:
            setenv("NEGATIVE_SPACE_LIBRARY_DB", supportDirectory.appending(path: "library.db").path, 0)
        case .test:
            setenv("NEGATIVE_SPACE_LIBRARY_DB", supportDirectory.appending(path: "library.db").path, 1)
        }
    }
}
