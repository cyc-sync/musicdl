import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

enum SidebarDestination: Hashable {
    case library
    case albums
    case artists
    case health
    case history
    case favorites
    case smart(SmartPlaylistKind)
    case playlist(String)
    case downloads
    case dsp
}

@MainActor
final class AppState: ObservableObject {
    let store: LibraryStore
    let engine: AudioEngine
    let bridge: DownloadBridge

    // Navigation & Filtering
    @Published var selection: SidebarDestination? = .library
    @Published var selectedAlbumName: String? = nil
    @Published var selectedArtistName: String? = nil
    @Published var searchFocusRequest = 0
    @Published var deleteCandidate: Playlist?
    @Published var libraryFilter: String = "" { didSet { filteredCache = nil } }
    @Published var sortKey: TrackSortKey = .defaultOrder { didSet { filteredCache = nil } }
    @Published var sortAscending: Bool = true { didSet { filteredCache = nil } }
    @Published var scrollTargetFile: String? = nil

    // Library & Playlists
    private var filteredCache: [Track]?
    private var smartCache: [SmartPlaylistKind: [Track]] = [:]
    @Published var tracks: [Track] = [] {
        didSet { filteredCache = nil; smartCache.removeAll() }
    }
    @Published var tracksByFile: [String: Track] = [:]
    @Published var albums: [AlbumSummary] = []
    @Published var artists: [ArtistSummary] = []
    @Published var playlistsData: PlaylistsStoreData = PlaylistsStoreData()
    @Published var isVolumeAvailable: Bool = true
    @Published var isSyncingLibrary: Bool = false

    // Playback State
    @Published var currentTrack: Track?
    @Published var currentCover: NSImage?
    @Published var isPlaying: Bool = false
    @Published var currentTime: Double = 0
    @Published var duration: Double = 0
    @Published var queue: [Track] = []
    @Published var queueIndex: Int = -1
    @Published var activePlaylistID: String? = nil
    @Published private(set) var recentFiles: [String] = []
    @Published private(set) var playbackFormat: PlaybackFormat?
    var historyTracks: [Track] { recentFiles.compactMap { tracksByFile[$0] } }
    private var previousIndices: [Int] = []
    private var volumeObservers: [NSObjectProtocol] = []
    private var volumeTask: Task<Void, Never>?
    private var lastCheckpoint = Date()
    private let snapshotWriter = DispatchQueue(label: "MusicDL.snapshot", qos: .utility)
    @Published var showQueueDrawer: Bool = false

    // Track whether restored snapshot needs initial engine.play(startAt:) on first resume
    private var hasLoadedIntoEngine: Bool = false
    private var preloadedForTrackFile: String? = nil

    // DSP & Devices
    @Published var dsp: DSPSettings = DSPSettings()
    @Published var outputDevices: [AudioOutputDevice] = []
    @Published var currentReplayGainDb: Double = 0

    // Online Search & Downloads
    @Published var searchQuery: String = ""
    @Published var selectedSources: Set<String> = []
    @Published var searchResults: [SearchResultItem] = []
    @Published var selectedSearchIDs: Set<String> = []
    @Published var isSearching: Bool = false
    @Published var downloadSubdir: String = "单曲"
    @Published var verifyLosslessAfterDownload: Bool = true
    @Published var downloadJobs: [DownloadJob] = []

    // Toast / Error Banner
    @Published var statusMessage: String?

    // UI Transient State (avoids SwiftUIMacros @State plugin dependency on CommandLineTools-only Macs)
    @Published var showNewPlaylistSheet: Bool = false
    @Published var newPlaylistName: String = ""
    @Published var renamingPlaylistID: String? = nil
    @Published var renamePlaylistName: String = ""
    @Published var isDraggingSlider: Bool = false
    @Published var dragTime: Double = 0

    private var hasLoadedLibrary = false
    @Published private(set) var libraryRevision = 0
    private var loadGeneration = 0

    private var saveDspTask: Task<Void, Never>?
    private var saveSnapshotTask: Task<Void, Never>?

    init() {
        let store = LibraryStore()
        self.store = store
        self.engine = AudioEngine(projectRoot: store.projectRoot)
        self.bridge = DownloadBridge(projectRoot: store.projectRoot, musicDir: store.musicDir)

        self.dsp = store.loadDSPSettings()
        self.playlistsData = store.loadPlaylists()
        self.outputDevices = CoreAudioHAL.listOutputDevices()
        observeVolumes()
        Task { await reloadLibrary() }

        engine.onTimeUpdate = { [weak self] elapsed, dur in
            guard let self else { return }
            self.currentTime = elapsed
            if dur > 0 { self.duration = dur }
            if Date().timeIntervalSince(self.lastCheckpoint) >= 15 {
                self.savePlaybackSnapshotNow()
            }
            self.maybePreloadNextTrack(elapsed: elapsed, duration: dur)
        }
        engine.onStateChanged = { [weak self] playing in
            self?.isPlaying = playing
            if playing { self?.recordHistory() }
        }
        engine.onTrackFinished = { [weak self] in
            self?.handleTrackFinished()
        }
        engine.onGaplessTransition = { [weak self] nextTrack, nextDur in
            self?.handleGaplessTransition(nextTrack: nextTrack, duration: nextDur)
        }
        engine.onError = { [weak self] msg in
            self?.hasLoadedIntoEngine = false
            self?.isPlaying = false
            self?.playbackFormat = nil
            self?.showStatus(msg)
        }
        engine.onFormat = { [weak self] format in
            if self?.playbackFormat != format { self?.playbackFormat = format }
        }
        engine.onRemotePlayback = { [weak self] desired in
            guard let self, desired != self.isPlaying else { return }
            self.togglePlayPause()
        }
        engine.onRemoteNext = { [weak self] in
            self?.playNext()
        }
        engine.onRemotePrevious = { [weak self] in
            self?.playPrevious()
        }
    }

    func shutdown() {
        guard !closing else { return }
        closing = true
        volumeTask?.cancel()
        saveDspTask?.cancel()
        saveSnapshotTask?.cancel()
        for token in volumeObservers { NSWorkspace.shared.notificationCenter.removeObserver(token) }
        for task in running.values { task.cancel() }
        store.saveDSPSettings(dsp)
        if hasLoadedLibrary { savePlaybackSnapshotNow() }
        snapshotWriter.sync {}
        engine.stop()
    }

    private func observeVolumes() {
        guard let volume = store.externalVolume else { return }
        let center = NSWorkspace.shared.notificationCenter
        for name in [NSWorkspace.willUnmountNotification, NSWorkspace.didUnmountNotification,
                     NSWorkspace.didMountNotification, NSWorkspace.didWakeNotification] {
            volumeObservers.append(center.addObserver(forName: name, object: nil, queue: .main) { [weak self] note in
                let url = note.userInfo?[NSWorkspace.volumeURLUserInfoKey] as? URL
                guard name == NSWorkspace.didWakeNotification || url?.standardizedFileURL.path == volume.path else { return }
                Task { @MainActor in self?.volumeChanged(name) }
            })
        }
    }

    func volumeChanged(_ name: Notification.Name) {
        guard !closing else { return }
        volumeTask?.cancel()
        if name == NSWorkspace.willUnmountNotification || name == NSWorkspace.didUnmountNotification {
            loadGeneration += 1
            isVolumeAvailable = false
            if hasLoadedLibrary { savePlaybackSnapshotNow() }
            suspendPlayback()
            for job in downloadJobs where job.status == .queued { setJob(job.id, to: .paused) }
            for job in downloadJobs {
                if case .downloading = job.status { setJob(job.id, to: .paused) }
            }
            showStatus("外置曲库已断开，播放位置和队列已保留")
            if name == NSWorkspace.didUnmountNotification { return }
        }
        volumeTask = Task {
            // Also recheck a cancelled eject or a volume that takes time to mount.
            for delay in [1, 2, 4] {
                do { try await Task.sleep(for: .seconds(delay)) } catch { return }
                if store.isMusicVolumeAvailable {
                    if !isVolumeAvailable {
                        isVolumeAvailable = true
                        pumpQueue()
                        guard await reloadLibrary() else { return }
                        if let track = currentTrack { loadCurrentCoverAsync(for: track.file) }
                        showStatus("曲库已重新连接，可继续播放")
                    }
                    return
                }
                if isVolumeAvailable { volumeChanged(NSWorkspace.didUnmountNotification); return }
            }
        }
    }

    private func suspendPlayback() {
        hasLoadedIntoEngine = false
        isPlaying = false
        playbackFormat = nil
        preloadedForTrackFile = nil
        coverTask?.cancel()
        engine.stop()
    }

    // MARK: - Library & Aggregations

    @discardableResult
    func reloadLibrary() async -> Bool {
        loadGeneration += 1
        let generation = loadGeneration
        let source = store
        do {
            let snapshot = try await Task.detached(priority: .userInitiated) {
                try Self.readLibrary(source)
            }.value
            guard generation == loadGeneration, !closing else { return false }
            isVolumeAvailable = snapshot.online
            if hasLoadedLibrary {
                queue = queue.map { snapshot.map[$0.file] ?? $0 }
                if let currentTrack { self.currentTrack = snapshot.map[currentTrack.file] ?? currentTrack }
            }
            tracks = snapshot.tracks
            tracksByFile = snapshot.map
            albums = snapshot.albums
            artists = snapshot.artists
            libraryRevision += 1
            if !hasLoadedLibrary {
                hasLoadedLibrary = true
                if queue.isEmpty { restorePlaybackSnapshot() }
            }
            return true
        } catch {
            if generation == loadGeneration { showStatus("读取曲库失败 · " + error.localizedDescription) }
            return false
        }
    }

    private struct Snapshot {
        let online: Bool
        let tracks: [Track]
        let map: [String: Track]
        let albums: [AlbumSummary]
        let artists: [ArtistSummary]
    }

    nonisolated private static func readLibrary(_ store: LibraryStore) throws -> Snapshot {
        let list = try store.loadTracks()
        var map: [String: Track] = [:]
        map.reserveCapacity(list.count)
        for track in list { map[track.file] = track }
        var albumGroups: [String: [Track]] = [:]
        var artistGroups: [String: [Track]] = [:]
        for t in list {
            albumGroups[t.displayAlbum, default: []].append(t)
            artistGroups[t.displayArtist, default: []].append(t)
        }
        let albums = albumGroups.map { name, items in
            let sample = items.first(where: { $0.hasCover })?.file ?? items.first?.file ?? ""
            let artist = items.first?.displayArtist ?? "未知歌手"
            let dur = items.reduce(0.0) { $0 + $1.duration }
            return AlbumSummary(name: name, artist: artist, trackCount: items.count, totalDuration: dur, sampleCoverFile: sample, tracks: items)
        }.sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }

        let artists = artistGroups.map { name, items in
            let albumSet = Set(items.map(\.displayAlbum))
            return ArtistSummary(name: name, trackCount: items.count, albumCount: albumSet.count, tracks: items)
        }.sorted { $0.trackCount > $1.trackCount }
        return Snapshot(online: store.isMusicVolumeAvailable, tracks: list, map: map, albums: albums, artists: artists)
    }

    func syncLibraryFromDisk() {
        guard !isSyncingLibrary else { return }
        isSyncingLibrary = true
        showStatus("正在扫描曲库...")
        Task {
            do {
                try await bridge.syncLibrary(force: false)
                guard await reloadLibrary() else { isSyncingLibrary = false; return }
                showStatus("曲库刷新完成（共 \(tracks.count) 首）")
            } catch {
                showStatus("曲库刷新失败: \(error.localizedDescription)")
            }
            isSyncingLibrary = false
        }
    }

    func sortedTracks(_ input: [Track]) -> [Track] {
        if sortKey == .defaultOrder { return sortAscending ? input : Array(input.reversed()) }
        let ascending = sortAscending
        return input.sorted { left, right in
            let (a, b) = ascending ? (left, right) : (right, left)
            switch sortKey {
            case .defaultOrder: return false
            case .title: return a.displayTitle.localizedCaseInsensitiveCompare(b.displayTitle) == .orderedAscending
            case .artist: return a.displayArtist.localizedCaseInsensitiveCompare(b.displayArtist) == .orderedAscending
            case .duration: return a.duration < b.duration
            case .quality: return (a.sampleRate, a.bitsPerSample) < (b.sampleRate, b.bitsPerSample)
            case .recent: return a.updatedAt < b.updatedAt
            }
        }
    }

    var filteredLibraryTracks: [Track] {
        if let filteredCache { return filteredCache }
        let q = libraryFilter.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let base: [Track]
        if q.isEmpty {
            base = tracks
        } else {
            base = tracks.filter { t in
                t.title.lowercased().contains(q)
                    || t.artist.lowercased().contains(q)
                    || t.album.lowercased().contains(q)
                    || t.file.lowercased().contains(q)
            }
        }
        let result = sortedTracks(base)
        filteredCache = result
        return result
    }

    var favoriteTracks: [Track] {
        playlistsData.favorites.compactMap { tracksByFile[$0] }
    }

    func smartPlaylistTracks(_ kind: SmartPlaylistKind) -> [Track] {
        if let cached = smartCache[kind] { return cached }
        let result = buildSmartPlaylist(kind)
        smartCache[kind] = result
        return result
    }

    private func buildSmartPlaylist(_ kind: SmartPlaylistKind) -> [Track] {
        switch kind {
        case .hires:
            return tracks.filter(\.isHiRes)
        case .trueLossless:
            return tracks.filter(\.isTrueLossless)
        case .suspectFake:
            return tracks.filter(\.isSuspectFake)
        case .recentAdded:
            return Array(tracks.sorted { $0.updatedAt > $1.updatedAt }.prefix(50))
        }
    }

    func tracks(forPlaylistID id: String) -> [Track] {
        guard let pl = playlistsData.playlists.first(where: { $0.id == id }) else { return [] }
        return pl.tracks.compactMap { tracksByFile[$0] }
    }

    func isFavorite(_ track: Track) -> Bool {
        playlistsData.favorites.contains(track.file)
    }

    func toggleFavorite(_ track: Track) {
        if let idx = playlistsData.favorites.firstIndex(of: track.file) {
            playlistsData.favorites.remove(at: idx)
        } else {
            playlistsData.favorites.insert(track.file, at: 0)
        }
        store.savePlaylists(playlistsData)
    }

    // MARK: - Playlists CRUD & Import

    func createPlaylist(name: String) {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let pl = Playlist(
            id: "pl_\(UUID().uuidString.prefix(8))",
            name: trimmed,
            source: "native",
            tracks: [],
            updatedAt: ISO8601DateFormatter().string(from: Date())
        )
        playlistsData.playlists.append(pl)
        store.savePlaylists(playlistsData)
        selection = .playlist(pl.id)
    }

    func renamePlaylist(id: String, newName: String) {
        let trimmed = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let idx = playlistsData.playlists.firstIndex(where: { $0.id == id }) else { return }
        playlistsData.playlists[idx].name = trimmed
        playlistsData.playlists[idx].updatedAt = ISO8601DateFormatter().string(from: Date())
        store.savePlaylists(playlistsData)
        showStatus("歌单已重命名为「\(trimmed)」")
    }

    func deletePlaylist(id: String) {
        playlistsData.playlists.removeAll { $0.id == id }
        store.savePlaylists(playlistsData)
        if selection == .playlist(id) {
            selection = .library
        }
    }

    func addTrack(_ track: Track, toPlaylistID id: String) {
        guard let idx = playlistsData.playlists.firstIndex(where: { $0.id == id }) else { return }
        if !playlistsData.playlists[idx].tracks.contains(track.file) {
            playlistsData.playlists[idx].tracks.append(track.file)
            playlistsData.playlists[idx].updatedAt = ISO8601DateFormatter().string(from: Date())
            store.savePlaylists(playlistsData)
            showStatus("已添加到「\(playlistsData.playlists[idx].name)」")
        }
    }

    func removeTrack(_ track: Track, fromPlaylistID id: String) {
        guard let idx = playlistsData.playlists.firstIndex(where: { $0.id == id }) else { return }
        playlistsData.playlists[idx].tracks.removeAll { $0 == track.file }
        playlistsData.playlists[idx].updatedAt = ISO8601DateFormatter().string(from: Date())
        store.savePlaylists(playlistsData)
    }

    func movePlaylistTracks(playlistID id: String, from source: IndexSet, to destination: Int) {
        guard let idx = playlistsData.playlists.firstIndex(where: { $0.id == id }) else { return }
        playlistsData.playlists[idx].tracks.move(fromOffsets: source, toOffset: destination)
        playlistsData.playlists[idx].updatedAt = ISO8601DateFormatter().string(from: Date())
        store.savePlaylists(playlistsData)
    }

    func importM3UWithPanel() {
        let panel = NSOpenPanel()
        panel.title = "选择 .m3u / .m3u8 歌单文件"
        panel.allowedContentTypes = [
            UTType(filenameExtension: "m3u") ?? .plainText,
            UTType(filenameExtension: "m3u8") ?? .plainText,
        ]
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }

        let known = Set(tracksByFile.keys)
        let matched = store.parseM3UFile(url: url, knownFiles: known)
        guard !matched.isEmpty else {
            showStatus("未在 M3U 中匹配到当前曲库歌曲")
            return
        }
        let name = url.deletingPathExtension().lastPathComponent
        let pl = Playlist(
            id: "m3u_\(UUID().uuidString.prefix(8))",
            name: name,
            source: "m3u",
            tracks: matched,
            updatedAt: ISO8601DateFormatter().string(from: Date())
        )
        playlistsData.playlists.append(pl)
        store.savePlaylists(playlistsData)
        selection = .playlist(pl.id)
        showStatus("已导入歌单「\(name)」（\(matched.count) 首）")
    }

    func importFoobarPlaylists() {
        showStatus("正在导入 foobar2000 歌单...")
        Task {
            do {
                let count = try await bridge.importFoobarPlaylists()
                playlistsData = store.loadPlaylists()
                showStatus("foobar2000 歌单同步完成（更新 \(count) 个）")
            } catch {
                showStatus("导入失败: \(error.localizedDescription)")
            }
        }
    }

    // MARK: - Playback, Queue & Resume Snapshot

    private func restorePlaybackSnapshot() {
        guard let snap = store.loadPlaybackSnapshot() else { return }
        recentFiles = Array((snap.history ?? []).prefix(100))
        let (resolvedQueue, index) = QueueNavigation.restore(snap, tracks: tracksByFile)
        guard !resolvedQueue.isEmpty else { return }
        queue = resolvedQueue
        activePlaylistID = snap.playlistId
        queueIndex = index
        let track = resolvedQueue[queueIndex]
        currentTrack = track
        duration = track.duration
        currentTime = track.file == snap.currentFile ? max(0, min(track.duration, snap.position)) : 0
        hasLoadedIntoEngine = false
        loadCurrentCoverAsync(for: track.file)
    }

    private func recordHistory() {
        guard let file = currentTrack?.file, recentFiles.first != file else { return }
        recentFiles.removeAll { $0 == file }
        recentFiles.insert(file, at: 0)
        recentFiles = Array(recentFiles.prefix(100))
        scheduleSaveSnapshot()
    }

    func clearHistory() {
        recentFiles = []
        savePlaybackSnapshotNow()
    }

    private func savePlaybackSnapshotNow() {
        lastCheckpoint = Date()
        let snap = PlaybackSnapshot(
            queue: queue.map(\.file),
            queueIndex: queueIndex,
            currentFile: currentTrack?.file,
            playlistId: activePlaylistID,
            playMode: dsp.playMode,
            position: currentTime, history: recentFiles
        )
        snapshotWriter.async { [weak self, store] in
            do { try store.savePlaybackSnapshot(snap) }
            catch { Task { @MainActor in self?.showStatus("保存播放进度失败 · " + error.localizedDescription) } }
        }
    }

    private func scheduleSaveSnapshot() {
        saveSnapshotTask?.cancel()
        saveSnapshotTask = Task {
            try? await Task.sleep(nanoseconds: 800_000_000)
            guard !Task.isCancelled else { return }
            savePlaybackSnapshotNow()
        }
    }

    func playTrack(_ track: Track, inList list: [Track], playlistID: String? = nil,
                   startAt: Double = 0.0, queuePosition: Int? = nil, keepingQueue: Bool = false) {
        guard isVolumeAvailable, let url = store.resolveAudioURL(for: track.file) else {
            showStatus("找不到音频文件（请检查外置曲库是否挂载）")
            return
        }
        if !keepingQueue { previousIndices.removeAll() }
        queue = list.isEmpty ? [track] : list
        if let queuePosition, queue.indices.contains(queuePosition), queue[queuePosition].file == track.file {
            queueIndex = queuePosition
        } else {
            previousIndices = []
            queueIndex = queue.firstIndex(of: track) ?? 0
        }
        let needsCover = currentTrack?.file != track.file || currentCover == nil
        playbackFormat = nil
        activePlaylistID = playlistID
        currentTrack = track
        currentTime = startAt
        duration = track.duration
        hasLoadedIntoEngine = true
        preloadedForTrackFile = nil

        let rgDb = store.readReplayGainDb(url: url, mode: dsp.effective.parsedReplayGainMode)
        currentReplayGainDb = rgDb
        engine.play(track: track, url: url, settings: dsp.effective, replayGainDb: rgDb, startAt: startAt)
        if needsCover { loadCurrentCoverAsync(for: track.file) }
        scheduleSaveSnapshot()
    }

    func playQueueItem(at index: Int) {
        guard index >= 0 && index < queue.count else { return }
        playTrack(queue[index], inList: queue, playlistID: activePlaylistID, queuePosition: index, keepingQueue: true)
    }

    func playNextInsert(_ track: Track) {
        if queue.isEmpty {
            playTrack(track, inList: [track])
            return
        }
        let insertAt = min(queue.count, max(0, queueIndex + 1))
        previousIndices.removeAll()
        queue.insert(track, at: insertAt)
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
        showStatus("已添加到下一首播放：\(track.displayTitle)")
    }

    func removeQueueItem(at index: Int) {
        guard index >= 0 && index < queue.count else { return }
        let removedCurrent = (index == queueIndex)
        previousIndices.removeAll()
        queue.remove(at: index)
        if index < queueIndex {
            queueIndex -= 1
        } else if removedCurrent {
            if queue.isEmpty { clearQueue(); return }
            let resume = isPlaying
            suspendPlayback()
            queueIndex = min(queueIndex, queue.count - 1)
            let next = queue[queueIndex]
            currentTrack = next
            currentTime = 0
            duration = next.duration
            loadCurrentCoverAsync(for: next.file)
            if resume { playQueueItem(at: queueIndex) }
        }
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
    }

    func moveQueueItems(from source: IndexSet, to destination: Int) {
        var order = Array(queue.indices)
        order.move(fromOffsets: source, toOffset: destination)
        queue = order.map { queue[$0] }
        queueIndex = order.firstIndex(of: queueIndex) ?? -1
        previousIndices.removeAll()
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
    }

    func clearQueue() {
        suspendPlayback()
        previousIndices.removeAll()
        queue = []
        queueIndex = -1
        currentTrack = nil
        currentCover = nil
        currentTime = 0
        duration = 0
        hasLoadedIntoEngine = false
        scheduleSaveSnapshot()
    }

    func locateCurrentTrack() {
        guard let file = currentTrack?.file else { return }
        if selection != .library && !selectionShowsTrack(file) {
            selection = .library
        }
        if selection == .library && !selectionShowsTrack(file) { libraryFilter = "" }
        scrollTargetFile = nil
        DispatchQueue.main.async {
            self.scrollTargetFile = file
        }
    }

    private func selectionShowsTrack(_ file: String) -> Bool {
        switch selection {
        case .library: return filteredLibraryTracks.contains(where: { $0.file == file })
        case .history: return recentFiles.contains(file)
        case .favorites: return favoriteTracks.contains(where: { $0.file == file })
        case .smart(let k): return smartPlaylistTracks(k).contains(where: { $0.file == file })
        case .playlist(let id): return tracks(forPlaylistID: id).contains(where: { $0.file == file })
        default: return false
        }
    }

    func togglePlayPause() {
        if isPlaying {
            isPlaying = false
            engine.pause()
            scheduleSaveSnapshot()
        } else if let cur = currentTrack {
            guard isVolumeAvailable else { showStatus("请先连接外置曲库"); return }
            if hasLoadedIntoEngine {
                engine.resume()
            } else {
                // Resume from restored playback snapshot position!
                playTrack(cur, inList: queue, playlistID: activePlaylistID, startAt: currentTime, queuePosition: queueIndex, keepingQueue: true)
            }
        } else if let first = filteredLibraryTracks.first {
            playTrack(first, inList: filteredLibraryTracks)
        }
    }

    func seek(to seconds: Double) {
        guard let track = currentTrack else { return }
        guard seconds.isFinite else { return }
        currentTime = max(0, min(seconds, duration > 0 ? max(0, duration - 0.05) : seconds))
        if isPlaying {
            playTrack(track, inList: queue, playlistID: activePlaylistID, startAt: currentTime, queuePosition: queueIndex, keepingQueue: true)
        } else if hasLoadedIntoEngine {
            suspendPlayback()
        }
        scheduleSaveSnapshot()
    }

    private func computeNextIndex() -> Int? {
        QueueNavigation.next(queue, from: queueIndex, mode: dsp.parsedPlayMode)
    }

    func playNext() {
        guard let index = computeNextIndex() else {
            suspendPlayback()
            currentTime = 0
            scheduleSaveSnapshot()
            return
        }
        guard isVolumeAvailable, store.resolveAudioURL(for: queue[index].file) != nil else {
            suspendPlayback()
            showStatus("下一首不可用，已暂停播放")
            return
        }
        if dsp.parsedPlayMode == .shuffle {
            previousIndices.append(queueIndex)
            if previousIndices.count > 100 { previousIndices.removeFirst() }
        }
        playQueueItem(at: index)
    }

    func playPrevious() {
        guard !queue.isEmpty else { return }
        if dsp.parsedPlayMode == .shuffle, let previous = previousIndices.popLast() {
            playQueueItem(at: previous)
        } else if currentTime > 3 {
            seek(to: 0)
        } else {
            playQueueItem(at: queueIndex > 0 ? queueIndex - 1 : queue.count - 1)
        }
    }

    func cyclePlayMode() {
        previousIndices.removeAll()
        dsp.playMode = dsp.parsedPlayMode.next.rawValue
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveDSP()
        scheduleSaveSnapshot()
    }

    private func maybePreloadNextTrack(elapsed: Double, duration: Double) {
        guard dsp.gaplessEnabled, duration > 1.0, (duration - elapsed) < 6.0 else { return }
        guard let curFile = currentTrack?.file, preloadedForTrackFile != curFile else { return }
        // Only pre-open deterministic next track (sequence / repeatAll / repeatOne)
        let mode = dsp.parsedPlayMode
        guard mode != .shuffle, let nextIdx = computeNextIndex() else { return }
        let nextTrack = queue[nextIdx]
        guard let url = store.resolveAudioURL(for: nextTrack.file) else { return }
        preloadedForTrackFile = curFile
        let rgDb = store.readReplayGainDb(url: url, mode: dsp.effective.parsedReplayGainMode)
        engine.preloadNext(track: nextTrack, url: url, settings: dsp.effective, replayGainDb: rgDb)
    }

    private func handleGaplessTransition(nextTrack: Track, duration: Double) {
        if let idx = computeNextIndex(), queue[idx].file == nextTrack.file {
            queueIndex = idx
        }
        currentTrack = nextTrack
        recordHistory()
        currentTime = 0
        self.duration = duration > 0 ? duration : nextTrack.duration
        preloadedForTrackFile = nil
        loadCurrentCoverAsync(for: nextTrack.file)
        scheduleSaveSnapshot()
    }

    private func handleTrackFinished() {
        playNext()
    }

    private var coverTask: Task<Void, Never>?

    private func loadCurrentCoverAsync(for filePath: String) {
        coverTask?.cancel()
        currentCover = nil
        coverTask = Task { [weak self, store] in
            let image = await store.loadCoverThumbnail(for: filePath)
            if !Task.isCancelled, self?.currentTrack?.file == filePath {
                self?.currentCover = image
            }
        }
    }

    // MARK: - DSP & Devices

    func refreshAudioDevices() {
        outputDevices = CoreAudioHAL.listOutputDevices()
    }

    func applyLiveDSP() {
        let cap = max(0.05, min(1.0, dsp.maxVolume))
        if dsp.volume > cap {
            dsp.volume = cap
        }
        if preloadedForTrackFile != nil {
            engine.clearPreloadedNext()
            preloadedForTrackFile = nil
        }
        engine.updateDSP(dsp.effective)
        scheduleSaveDSP()
    }

    func applyDeviceOrRateChange() {
        applyLiveDSP()
        if isPlaying { seek(to: currentTime) }
        else if hasLoadedIntoEngine { suspendPlayback() }
    }

    func applyEQPreset(_ gains: [Double]) {
        guard gains.count == 10 else { return }
        dsp.eqGains = gains
        dsp.eqEnabled = true
        applyLiveDSP()
    }

    private func scheduleSaveDSP() {
        saveDspTask?.cancel()
        let snapshot = dsp
        saveDspTask = Task {
            try? await Task.sleep(nanoseconds: 350_000_000)
            guard !Task.isCancelled else { return }
            store.saveDSPSettings(snapshot)
        }
    }

    // MARK: - Online Search & Batch Download with Live Progress

    func toggleSource(_ id: String) {
        if selectedSources.contains(id) {
            selectedSources.remove(id)
        } else {
            selectedSources.insert(id)
        }
    }

    func toggleSearchSelection(_ id: String) {
        if selectedSearchIDs.contains(id) {
            selectedSearchIDs.remove(id)
        } else {
            selectedSearchIDs.insert(id)
        }
    }

    func runOnlineSearch() {
        let q = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !q.isEmpty, !isSearching else { return }
        isSearching = true
        selectedSearchIDs.removeAll()
        let sources = Array(selectedSources).sorted()
        Task {
            do {
                let (items, warnings) = try await bridge.search(query: q, sources: sources)
                searchResults = items
                if !warnings.isEmpty {
                    showStatus(warnings.joined(separator: " / "))
                } else if items.isEmpty {
                    showStatus("未找到相关歌曲")
                }
            } catch {
                searchResults = []
                showStatus("搜索失败: \(error.localizedDescription)")
            }
            isSearching = false
        }
    }

    func startBatchDownloadSelected() {
        let chosen = searchResults.filter { selectedSearchIDs.contains($0.id) }
        guard !chosen.isEmpty else { return }
        selectedSearchIDs.removeAll()
        for item in chosen {
            startDownload(item)
        }
        showStatus("已加入 \(chosen.count) 首下载任务")
    }

    private var running: [UUID: Task<Void, Never>] = [:]
    private var needsRefresh = false
    private var closing = false

    var activeDownloadCount: Int {
        downloadJobs.reduce(0) { count, job in
            switch job.status {
            case .queued, .downloading, .verifying, .saving: return count + 1
            default: return count
            }
        }
    }

    func clearFinishedDownloads() {
        downloadJobs.removeAll { job in
            switch job.status {
            case .done, .cancelled: return true
            default: return false
            }
        }
    }

    func startDownload(_ item: SearchResultItem) {
        guard isVolumeAvailable else { showStatus("请先连接曲库"); return }
        downloadJobs.append(DownloadJob(title: item.title, artist: item.artist, source: item.source,
                                        subdir: downloadSubdir, verify: verifyLosslessAfterDownload, item: item))
        pumpQueue()
    }

    func setJob(_ id: UUID, to state: DownloadJob.Status) {
        guard let index = downloadJobs.firstIndex(where: { $0.id == id }) else { return }
        switch (downloadJobs[index].status, state) {
        case (.queued, .paused), (.downloading, .paused), (.paused, .queued), (.failed, .queued),
             (.queued, .cancelled), (.downloading, .cancelled), (.paused, .cancelled):
            downloadJobs[index].status = state
            if state == .cancelled { downloadJobs[index].item = nil }
            if state != .queued { running[id]?.cancel() }
            pumpQueue()
        default: break
        }
    }

    private func updateProgress(_ id: UUID, _ state: DownloadJob.Status) {
        guard let index = downloadJobs.firstIndex(where: { $0.id == id }),
              running[id]?.isCancelled == false else { return }
        switch (downloadJobs[index].status, state) {
        case (.downloading, _), (.saving, .verifying): downloadJobs[index].status = state
        default: break
        }
    }

    private func pumpQueue() {
        guard !closing, isVolumeAvailable else { return }
        while running.count < 3, let i = downloadJobs.firstIndex(where: {
            $0.status == .queued && running[$0.id] == nil
        }) {
            let job = downloadJobs[i]
            guard let item = job.item else { break }
            downloadJobs[i].status = .downloading(0)
            running[job.id] = Task { await runDownload(job, item: item) }
        }
        if running.isEmpty && needsRefresh {
            needsRefresh = false
            Task { await reloadLibrary() }
        }
    }

    private func runDownload(_ job: DownloadJob, item: SearchResultItem) async {
        let id = job.id
        defer {
            running[id] = nil
            pumpQueue()
        }
        do {
            let result = try await bridge.download(
                item: item, subdir: job.subdir, verifyLossless: job.verify,
                onProgress: { [weak self] pct in
                    Task { @MainActor in self?.updateProgress(id, .downloading(pct)) }
                }, onSaving: { [weak self] in
                    Task { @MainActor in self?.updateProgress(id, .saving) }
                }, onVerifying: { [weak self] in
                    Task { @MainActor in self?.updateProgress(id, .verifying) }
                })
            if let i = downloadJobs.firstIndex(where: { $0.id == id }) {
                downloadJobs[i].status = .done(URL(fileURLWithPath: result.path).lastPathComponent, result.losslessVerdict)
                downloadJobs[i].warnings = result.warnings
                downloadJobs[i].item = nil
            }
            needsRefresh = true
            showStatus(result.warnings.first ?? "下载完成 · " + item.title)
        } catch {
            guard !Task.isCancelled, let i = downloadJobs.firstIndex(where: { $0.id == id }) else { return }
            downloadJobs[i].status = .failed(error.localizedDescription)
            showStatus("下载失败 · " + error.localizedDescription)
        }
    }

    func showStatus(_ msg: String) {
        statusMessage = msg
        Task {
            try? await Task.sleep(nanoseconds: 3_500_000_000)
            if statusMessage == msg {
                statusMessage = nil
            }
        }
    }
}
