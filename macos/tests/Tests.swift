import AppKit
import Foundation

/// Plain checks, without XCTest: the Command Line Tools do not have it. Run by ../test.sh.
@main
@MainActor
enum Tests {
    static var failures = 0
    static let folder = URL(fileURLWithPath: ProcessInfo.processInfo.environment["FLALAC_TEST_FOLDER"]!)

    static func expect(_ passed: Bool, _ what: String) {
        print(passed ? "ok    \(what)" : "FAIL  \(what)")
        if !passed { failures += 1 }
    }

    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        DispatchQueue.global().asyncAfter(deadline: .now() + 120) {
            print("FAIL  the tests did not finish in two minutes")
            exit(1)
        }
        Task {
            noLyrics()
            notifications()
            await syncs()
            await tester()
            await quitting()
            print(failures == 0 ? "All passed." : "\(failures) failed.")
            exit(failures == 0 ? 0 : 1)
        }
        app.run()
    }

    // MARK: - no-lyrics.txt

    static func noLyrics() {
        let files = FileManager.default
        let drive = folder.appendingPathComponent("drive")
        let unplugged = folder.appendingPathComponent("unplugged")
        let state = drive.appendingPathComponent(".flalac")
        let file = state.appendingPathComponent("no-lyrics.txt")
        let old = "# mine\nA/1.flac\nA/2.flac\n"
        let song = [URL(fileURLWithPath: "/flac/B/9.flac")]
        func write(_ data: Data) { try! data.write(to: file) }
        func text() -> String { String(decoding: try! Data(contentsOf: file), as: UTF8.self) }
        try! files.createDirectory(at: state, withIntermediateDirectories: true)

        write(Data(old.utf8))
        let list = NoLyricsList()
        try! files.moveItem(at: drive, to: unplugged)
        list.load(stateFolder: state)
        list.add(song, flacFolder: "/flac")
        expect(list.problem != nil && !files.fileExists(atPath: drive.path), "adding without the drive is refused")
        try! files.moveItem(at: unplugged, to: drive)
        list.add(song, flacFolder: "/flac")
        expect(text() == old + "B/9.flac\n", "a drive connected after Settings opened keeps its list")

        write(Data((old + "C/new.flac\n").utf8))
        list.remove("A/1.flac")
        expect(text() == "# mine\nA/2.flac\nC/new.flac\n", "lines written meanwhile are kept")

        let broken = Data(old.utf8) + Data([0xE9, 0x0A])
        write(broken)
        list.add(song, flacFolder: "/flac")
        expect(try! Data(contentsOf: file) == broken && list.problem != nil, "an unreadable file is left alone")

        expect(NoLyricsFile.parse("a\r\n\r\nb\r\n") == [.entry("a"), .other(""), .entry("b")], "Windows line ends")
        expect(NoLyricsFile.render(NoLyricsFile.parse(old)) == old, "a file is written back as it was")
    }

    // MARK: - Notifications

    static func notifications() {
        func text(_ summary: SyncSummary) -> (title: String, body: String) {
            Notifier.text(for: LastRun(finished: Date(), outcome: .completed, summary: summary))
        }
        let failed = text(SyncSummary(errors: 5, library: LibrarySummary(app: "Music", failed: 1)))
        expect(failed.title == "Sync finished, with problems"
            && failed.body == "5 songs could not be converted, 1 change to Music failed.", "errors are in the notification")
        let fine = text(SyncSummary(converted: 1, library: LibrarySummary(app: "Music", added: 1, plays: 1)))
        expect(fine.title == "Sync finished" && fine.body == "1 song converted, 1 added to Music, 1 play count set.",
               "only what changed is in the notification")
        expect(text(SyncSummary()).body == "Everything was already in step.", "nothing changed")
    }

    // MARK: - Syncs

    static func scenario(_ name: String) {
        try! name.write(to: folder.appendingPathComponent("scenario"), atomically: true, encoding: .utf8)
    }

    static func configure(_ settings: AppSettings) {
        for name in ["flac", "mirror"] {
            try! FileManager.default.createDirectory(
                at: folder.appendingPathComponent(name), withIntermediateDirectories: true)
        }
        settings.flacFolder = folder.appendingPathComponent("flac").path
        settings.alacFolder = folder.appendingPathComponent("mirror").path
        settings.library = .none  // no Keychain, no iTunes or Music
    }

    static func wait(_ condition: () -> Bool) async {
        for _ in 0..<400 where !condition() {
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
    }

    static func syncs() async {
        let defaults = UserDefaults(suiteName: "flalac-tests-\(UUID().uuidString)")!
        let settings = AppSettings(defaults: defaults)
        configure(settings)
        let controller = SyncController(settings: settings, defaults: defaults)

        scenario("library-error")
        controller.sync()
        await wait { !controller.isRunning }
        expect(controller.lastRun?.outcome == .failed && controller.lastRun?.summary?.converted == 24,
               "a failed library step keeps the converted songs")

        scenario("held-deletes")
        controller.sync()
        await wait { !controller.isRunning }
        expect(controller.pendingDeletes?.count == 40, "held deletions ask")
        controller.removeHeldDeletes()
        await wait { !controller.isRunning }
        expect(controller.lastRun?.outcome == .completed && controller.lastRun?.summary?.converted == 24
            && controller.lastRun?.summary?.removed == 40, "both runs are one summary")

        controller.sync()
        await wait { !controller.isRunning }
        let mirror = folder.appendingPathComponent("mirror"), away = folder.appendingPathComponent("away")
        try! FileManager.default.moveItem(at: mirror, to: away)
        controller.removeHeldDeletes()
        expect(!controller.isRunning && controller.lastRun?.outcome == .failed
            && controller.lastRun?.message?.contains("ALAC folder") == true
            && controller.lastRun?.summary?.converted == 24, "Remove without the drive says so")
        try! FileManager.default.moveItem(at: away, to: mirror)

        scenario("normal")
        controller.sync()
        await wait { controller.conversion != nil }
        controller.cancel()
        await wait { !controller.isRunning }
        expect(controller.lastRun?.outcome == .cancelled, "Cancel")
    }

    // MARK: - The Test button

    static func tester() async {
        let settings = AppSettings(defaults: UserDefaults(suiteName: "flalac-tests-\(UUID().uuidString)")!)
        let tester = JellyfinTester()
        // Its own Keychain item: never the person's real key or token
        settings.jellyfinURL = "http://localhost"
        settings.jellyfinUser = "flalac-tests"
        settings.editKey("not-a-real-key")
        tester.test(settings)
        expect(tester.state == .testing, "a test starts")
        tester.reset()
        try? await Task.sleep(nanoseconds: 3_000_000_000)
        expect(tester.state == .idle, "the answer to an older test is dropped")
        tester.test(settings)
        await wait { tester.state != .testing }
        expect(tester.state == .passed(songs: 2214, plays: 44788), "a test passes")
        settings.editKey("")
        settings.saveKey()
    }

    // MARK: - Quitting

    /// The sync ends while "A sync is running." is still open, then Stop and Quit is clicked.
    static func quitting() async {
        let delegate = AppDelegate()
        let before = (delegate.settings.flacFolder, delegate.settings.alacFolder, delegate.settings.library)
        configure(delegate.settings)
        defer {
            (delegate.settings.flacFolder, delegate.settings.alacFolder, delegate.settings.library) = before
        }
        scenario("normal")
        delegate.controller.sync()
        let click = Timer(timeInterval: 0.1, repeats: true) { timer in
            MainActor.assumeIsolated {
                guard !delegate.controller.isRunning, let window = NSApp.modalWindow else { return }
                button("Stop and Quit", in: window.contentView)?.performClick(nil)
            }
        }
        RunLoop.main.add(click, forMode: .common)
        // From the run loop, as a click on Quit is: inside a Task, the alert would hold up the
        // main queue, and with it the sync
        let reply = await withCheckedContinuation { continuation in
            RunLoop.main.perform(inModes: [.common]) {
                MainActor.assumeIsolated {
                    continuation.resume(returning: delegate.applicationShouldTerminate(NSApp))
                }
            }
        }
        click.invalidate()
        expect(reply == .terminateNow, "quitting after the sync ended does not wait for it")
    }

    static func button(_ title: String, in view: NSView?) -> NSButton? {
        if let button = view as? NSButton, button.title == title { return button }
        return view?.subviews.lazy.compactMap { self.button(title, in: $0) }.first
    }
}
