import AppKit
@preconcurrency import UserNotifications

/// Tells the user about a sync that ended while flalac was in the background.
@MainActor
enum Notifier {
    static func syncFinished(_ run: LastRun) {
        guard !NSApp.isActive else { return }
        let (title, body) = text(for: run)
        post(title: title, body: body)
    }

    /// What the notification says: only what changed, and always what went wrong.
    static func text(for run: LastRun) -> (title: String, body: String) {
        switch run.outcome {
        case .failed:
            return ("Sync failed", run.message ?? "The sync failed.")
        case .cancelled:
            return ("Sync cancelled", "The sync was cancelled.")
        case .completed:
            guard let summary = run.summary, !summary.changedNothing else {
                return ("Sync finished", "Everything was already in step.")
            }
            var parts: [String] = []
            func add(_ count: Int, _ text: String) {
                if count > 0 { parts.append(text) }
            }
            let library = summary.library
            let app = library.map { $0.app.isEmpty ? "the library" : $0.app } ?? ""
            let failed = library?.failed ?? 0
            add(summary.errors, "\(Format.songs(summary.errors)) could not be converted")
            add(failed, "\(failed == 1 ? "1 change" : "\(Format.count(failed)) changes") to \(app) failed")
            add(summary.converted, "\(Format.songs(summary.converted)) converted")
            add(summary.retagged, "\(Format.count(summary.retagged)) updated with new tags")
            add(summary.renamed, "\(Format.count(summary.renamed)) renamed")
            add(summary.removed, "\(Format.count(summary.removed)) removed")
            if let library {
                add(library.added, "\(Format.count(library.added)) added to \(app)")
                add(library.plays, library.plays == 1 ? "1 play count set" : "\(Format.count(library.plays)) play counts set")
            }
            add(summary.unsettled, "\(Format.count(summary.unsettled)) still being written, left for the next sync")
            let problems = summary.errors > 0 || failed > 0
            return (problems ? "Sync finished, with problems" : "Sync finished",
                    parts.isEmpty ? "The library is up to date." : parts.joined(separator: ", ") + ".")
        }
    }

    static func needsConfirmation(_ pending: PendingDeletes) {
        guard !NSApp.isActive else { return }
        NSApp.requestUserAttention(.informationalRequest)
        post(
            title: "Flalac is waiting for you",
            body: (pending.count == 1 ? "1 song is gone" : "\(Format.count(pending.count)) songs are gone")
                + " from the FLAC folder. Remove them from the drive?"
        )
    }

    private static func post(title: String, body: String) {
        // Notifications need a real app bundle (not a bare binary run from Terminal).
        guard Bundle.main.bundleURL.pathExtension == "app", Bundle.main.bundleIdentifier != nil else {
            return
        }
        // The async calls, not the completion-handler ones: macOS calls those handlers on its own
        // queue, and a closure written here is main-actor code, so Swift 6 stops the app there.
        let center = UNUserNotificationCenter.current()
        Task {
            guard (try? await center.requestAuthorization(options: [.alert])) == true else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body
            try? await center.add(
                UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
            )
        }
    }
}
