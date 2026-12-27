import Foundation
import AppKit

@main
struct QueueCheck {
    @MainActor static func wait(_ condition: () -> Bool) async throws {
        for _ in 0..<250 {
            if condition() { return }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        throw NSError(domain: "Queue timed out", code: 1)
    }

    @MainActor static func main() async throws {
        let app = AppState()
        try await wait { app.libraryRevision == 1 }
        for i in 0..<6 {
            let payload = String(repeating: "x", count: 300_000)
            app.startDownload(SearchResultItem(id: String(i), engine: "test", title: String(i),
                artist: "", album: "", source: "test", ext: ".wav", duration: 0, sizeMB: 0,
                rawJSON: "{\"id\":\(i),\"payload\":\"\(payload)\"}"))
        }
        try await wait { app.downloadJobs.prefix(3).allSatisfy { $0.status == .downloading(25) } }
        precondition(app.downloadJobs.suffix(3).allSatisfy { $0.status == .queued })
        let ids = app.downloadJobs.map(\.id)
        app.setJob(ids[5], to: .cancelled)
        app.setJob(ids[0], to: .paused)
        app.setJob(ids[1], to: .cancelled)
        try await wait { app.downloadJobs[3].status == .downloading(25) }
        try await wait { app.downloadJobs[4].status == .failed("mock failure") }
        app.setJob(ids[4], to: .queued)
        app.setJob(ids[0], to: .queued)
        try Data().write(to: app.store.projectRoot.appendingPathComponent("release"))
        try await wait { app.libraryRevision == 2 }
        for i in [0, 2, 3, 4] {
            precondition(app.downloadJobs[i].status == .done("test.wav", nil))
        }
        for i in [1, 5] { precondition(app.downloadJobs[i].status == .cancelled) }
        precondition(app.activeDownloadCount == 0)
        app.clearFinishedDownloads()
        precondition(app.downloadJobs.isEmpty)
        let first = await app.store.loadCoverThumbnail(for: "cover.flac")
        let fresh = LibraryStore()
        let cached = await fresh.loadCoverThumbnail(for: "cover.flac")
        let slots = try FileManager.default.contentsOfDirectory(atPath: fresh.projectRoot.appendingPathComponent("data/cover-cache").path)
        precondition(first != nil && cached != nil && slots.count == 1)
        try await checkHealth(app.store.projectRoot.appendingPathComponent("health-fixture"))
        try await checkPlayback(app)
        print("queue, playback, storage and cover OK")
    }

    static func checkHealth(_ root: URL) async throws {
        let dir = root.appendingPathComponent("music")
        let bridge = DownloadBridge(projectRoot: root, musicDir: dir)
        let scan = try await bridge.health(HealthRequest(action: "scan", deep: true)) { _, _, _ in }
        precondition(scan.report?.summary.count == 2 && scan.report?.summary.redundant ?? 0 > 0)
        let report = try await bridge.health(HealthRequest(action: "report", id: scan.reports?.first?.id)) { _, _, _ in }
        precondition(report.report?.findings.contains { $0.kind == "duplicate" } == true)
        let source = dir.appendingPathComponent("a.wav")
        let original = try Data(contentsOf: source)
        let metadata = try await bridge.health(HealthRequest(action: "inspect", file: "a.wav")) { _, _, _ in }
        let edit = HealthRequest(action: "edit", file: "a.wav", stamp: metadata.stamp, updates: ["artist": "Test"])
        let saved = try await bridge.health(edit) { _, _, _ in }
        precondition(saved.changes?.first?.committed == true)
        let undo = HealthRequest(action: "undo", id: saved.changes?.first?.id)
        _ = try await bridge.health(undo) { _, _, _ in }
        let restored = try Data(contentsOf: source)
        precondition(original == restored)
        // Large JSON report crosses many pipe chunks, without duplicating the audio on disk.
        for i in 0..<2000 {
            try FileManager.default.linkItem(at: source, to: dir.appendingPathComponent("临时文件-\(i).wav"))
        }
        let large = try await bridge.health(HealthRequest(action: "scan", deep: false)) { _, _, _ in }
        precondition(large.report?.summary.count == 2002 && large.report?.findings.count == 2002)
        precondition(large.reports?.count == 2)
    }

    @MainActor static func checkPlayback(_ app: AppState) async throws {
        let a = app.tracksByFile["a.wav"]!
        let b = app.tracksByFile["b.wav"]!
        app.sortKey = .duration
        app.sortAscending = false
        precondition(app.sortedTracks([a, b]) == [a, b])
        app.libraryFilter = "a.wav"
        precondition(app.filteredLibraryTracks == [a])
        app.libraryFilter = ""
        precondition(app.filteredLibraryTracks.count == 2)
        app.sortKey = .title
        precondition(app.filteredLibraryTracks == [b, a])
        app.sortAscending = true
        precondition(app.filteredLibraryTracks == [a, b])
        let queue = [a, b, a]
        precondition(app.queue == queue && app.queueIndex == 2)
        precondition(app.currentTime == 0.5 && !app.isPlaying)
        precondition(app.historyTracks == [b, a])
        for _ in 0..<100 {
            precondition(QueueNavigation.next(queue, from: 2, mode: .shuffle) == 1)
        }
        precondition(QueueNavigation.next(queue, from: 2, mode: .repeatAll) == 0)
        precondition(QueueNavigation.next(queue, from: 2, mode: .sequence) == nil)
        precondition(QueueNavigation.next(queue, from: 2, mode: .repeatOne) == 2)
        app.moveQueueItems(from: IndexSet(integer: 2), to: 1)
        precondition(app.queueIndex == 1 && app.queue == [a, a, b])
        app.removeQueueItem(at: 0)
        precondition(app.queueIndex == 0 && app.queue == [a, b])
        app.seek(to: 0.75)
        precondition(!app.isPlaying && app.currentTime == 0.75)
        app.volumeChanged(NSWorkspace.didUnmountNotification)
        precondition(!app.isVolumeAvailable && app.queue.count == 2 && !app.isPlaying)
        try await wait { app.store.loadPlaybackSnapshot()?.position == 0.75 }
        app.volumeChanged(NSWorkspace.didMountNotification)
        try await wait { app.isVolumeAvailable }
        precondition(app.currentTime == 0.75 && !app.isPlaying && app.queueIndex == 0)
        app.clearHistory()
        try await wait { app.store.loadPlaybackSnapshot()?.history == [] }
        var settings = DSPSettings()
        settings.eqEnabled = true
        settings.eqPreampDb = -10
        settings.resampleEnabled = true
        settings.replaygainMode = "track"
        precondition(settings.outputRate(source: 44100) == 96000)
        settings.directMode = true
        precondition(settings.outputRate(source: 44100) == 44100)
        precondition(!settings.effective.eqEnabled && settings.effective.parsedReplayGainMode == .off)
        let processor = DSPProcessor()
        settings.volume = 0.9
        settings.maxVolume = 0.5
        processor.configure(sampleRate: 44100, settings: settings, replayGainDb: -6)
        var samples: [Float] = [0.5, -0.5]
        samples.withUnsafeMutableBufferPointer { processor.processInterleavedStereo($0.baseAddress!, frameCount: 1) }
        precondition(samples == [0.25, -0.25])
        settings.muted = true
        processor.updateLive(settings: settings)
        samples.withUnsafeMutableBufferPointer { processor.processInterleavedStereo($0.baseAddress!, frameCount: 1) }
        precondition(samples == [0, 0])
        app.shutdown()
    }
}
