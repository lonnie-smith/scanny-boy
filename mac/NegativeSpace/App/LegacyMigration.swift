import Foundation

/// One-time carry-over of data written under the app's earlier name, Scanny
/// Boy: its Application Support folder, preferences and default folders.
/// Everything here is best effort and idempotent — a failure leaves the new
/// name starting fresh rather than blocking launch — and nothing runs under
/// the `.test` profile except from tests that call it directly.
enum LegacyMigration {
    static let legacyBundleID = "com.lonniesmith.scanny-boy"
    static let currentBundleID = "com.lonniesmith.negative-space"
    static let keychainLegacyService = "com.lonniesmith.scanny-boy.framelog"

    /// Written once the preferences copy has run, so a value the user later
    /// deletes in the new app is not resurrected from the old domain.
    static let defaultsMarkerKey = "com.lonniesmith.negative-space.migratedLegacyDefaults"

    /// Moves `legacy` to `current` when `current` does not exist yet.
    /// Returns whether it moved anything.
    @discardableResult
    static func moveDirectory(
        from legacy: URL, to current: URL, fileManager: FileManager = .default
    ) -> Bool {
        guard !fileManager.fileExists(atPath: current.path),
            fileManager.fileExists(atPath: legacy.path)
        else { return false }
        do {
            try fileManager.moveItem(at: legacy, to: current)
            return true
        } catch {
            return false
        }
    }

    /// Copies the old preferences domain's values into `defaults`, renaming
    /// the `com.lonniesmith.scanny-boy.` key prefix. Keys the new domain
    /// already has are kept. Runs at most once per `defaults`.
    static func copyDefaults(
        from legacyValues: [String: Any], into defaults: UserDefaults
    ) {
        guard defaults.object(forKey: defaultsMarkerKey) == nil else { return }
        defaults.set(true, forKey: defaultsMarkerKey)
        for (key, value) in legacyValues {
            let renamed =
                key.hasPrefix(legacyBundleID + ".")
                ? currentBundleID + key.dropFirst(legacyBundleID.count)
                : key
            if defaults.object(forKey: renamed) == nil {
                defaults.set(value, forKey: renamed)
            }
        }
    }

    /// `~/Pictures` default folders: the legacy one wins only while the new
    /// one does not exist, so an existing roll library keeps being found.
    static func preferredFolder(
        current: URL, legacy: URL, fileManager: FileManager = .default
    ) -> URL {
        if !fileManager.fileExists(atPath: current.path),
            fileManager.fileExists(atPath: legacy.path)
        {
            return legacy
        }
        return current
    }
}
