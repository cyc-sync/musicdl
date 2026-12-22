import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

enum SidebarDestination: Hashable {
    case library
    case albums
    case artists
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
    @Published var libraryFilter: String = ""
    @Published var sortKey: TrackSortKey = .defaultOrder
    @Published var sortAscending: Bool = true
    @Published var scrollTargetFile: String? = nil

    // Library & Playlists
    @Published var tracks: [Track] = []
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

    // Cached album cover thumbnails for Albums grid
    @Published var albumCovers: [String: NSImage] = [:]

    private var saveDspTask: Task<Void, Never>?
    private var saveSnapshotTask: Task<Void, Never>?

    init() {
        let store = LibraryStore()
        self.store = store
        self.engine = AudioEngine(projectRoot: store.projectRoot)
        self.bridge = DownloadBridge(projectRoot: store.projectRoot, musicDir: store.musicDir)

        self.dsp = store.loadDSPSettings()
        self.playlistsData = store.loadPlaylists()
        self.isVolumeAvailable = store.isMusicVolumeAvailable
        self.outputDevices = CoreAudioHAL.listOutputDevices()
        reloadLibrary()
        restorePlaybackSnapshot()

        engine.onTimeUpdate = { [weak self] elapsed, dur in
            guard let self else { return }
            self.currentTime = elapsed
            if dur > 0 { self.duration = dur }
            self.maybePreloadNextTrack(elapsed: elapsed, duration: dur)
        }
        engine.onStateChanged = { [weak self] playing in
            self?.isPlaying = playing
        }
        engine.onTrackFinished = { [weak self] in
            self?.handleTrackFinished()
        }
        engine.onGaplessTransition = { [weak self] nextTrack, nextDur in
            self?.handleGaplessTransition(nextTrack: nextTrack, duration: nextDur)
        }
        engine.onError = { [weak self] msg in
            self?.showStatus(msg)
        }
        engine.onRemoteNext = { [weak self] in
            self?.playNext()
        }
        engine.onRemotePrevious = { [weak self] in
            self?.playPrevious()
        }
    }

    func shutdown() {
        store.saveDSPSettings(dsp)
        savePlaybackSnapshotNow()
        engine.stop()
    }

    // MARK: - Library & Aggregations

    func reloadLibrary() {
        isVolumeAvailable = store.isMusicVolumeAvailable
        let loaded = store.loadTracks()
        tracks = loaded
        var map: [String: Track] = [:]
        map.reserveCapacity(loaded.count)
        for t in loaded { map[t.file] = t }
        tracksByFile = map
        rebuildAlbumsAndArtists(from: loaded)
    }

    private func rebuildAlbumsAndArtists(from list: [Track]) {
        var albumGroups: [String: [Track]] = [:]
        var artistGroups: [String: [Track]] = [:]
        for t in list {
            albumGroups[t.displayAlbum, default: []].append(t)
            artistGroups[t.displayArtist, default: []].append(t)
        }
        albums = albumGroups.map { name, items in
            let sample = items.first(where: { $0.hasCover })?.file ?? items.first?.file ?? ""
            let artist = items.first?.displayArtist ?? "未知歌手"
            let dur = items.reduce(0.0) { $0 + $1.duration }
            return AlbumSummary(name: name, artist: artist, trackCount: items.count, totalDuration: dur, sampleCoverFile: sample, tracks: items)
        }.sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }

        artists = artistGroups.map { name, items in
            let albumSet = Set(items.map(\.displayAlbum))
            return ArtistSummary(name: name, trackCount: items.count, albumCount: albumSet.count, tracks: items)
        }.sorted { $0.trackCount > $1.trackCount }
    }

    func loadAlbumCoverIfNeeded(file: String) {
        guard !file.isEmpty, albumCovers[file] == nil else { return }
        let storeRef = self.store
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let img = storeRef.loadCoverThumbnail(for: file) else { return }
            DispatchQueue.main.async {
                self?.albumCovers[file] = img
            }
        }
    }

    func syncLibraryFromDisk() {
        guard !isSyncingLibrary else { return }
        isSyncingLibrary = true
        showStatus("正在扫描曲库...")
        Task {
            do {
                try await bridge.syncLibrary(force: false)
                reloadLibrary()
                showStatus("曲库刷新完成（共 \(tracks.count) 首）")
            } catch {
                showStatus("曲库刷新失败: \(error.localizedDescription)")
            }
            isSyncingLibrary = false
        }
    }

    func sortedTracks(_ input: [Track]) -> [Track] {
        guard sortKey != .defaultOrder || !sortAscending else { return input }
        let asc = sortAscending
        return input.sorted { a, b in
            let cmp: Bool
            switch sortKey {
            case .defaultOrder:
                cmp = a.file < b.file
            case .title:
                cmp = a.displayTitle.localizedCaseInsensitiveCompare(b.displayTitle) == .orderedAscending
            case .artist:
                cmp = a.displayArtist.localizedCaseInsensitiveCompare(b.displayArtist) == .orderedAscending
            case .duration:
                cmp = a.duration < b.duration
            case .quality:
                cmp = (a.sampleRate, a.bitsPerSample) < (b.sampleRate, b.bitsPerSample)
            case .recent:
                cmp = a.updatedAt < b.updatedAt
            }
            return asc ? cmp : !cmp
        }
    }

    var filteredLibraryTracks: [Track] {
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
        return sortedTracks(base)
    }

    var favoriteTracks: [Track] {
        playlistsData.favorites.compactMap { tracksByFile[$0] }
    }

    func smartPlaylistTracks(_ kind: SmartPlaylistKind) -> [Track] {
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
        let resolvedQueue = snap.queue.compactMap { tracksByFile[$0] }
        guard !resolvedQueue.isEmpty else { return }
        queue = resolvedQueue
        activePlaylistID = snap.playlistId
        if let file = snap.currentFile, let idx = resolvedQueue.firstIndex(where: { $0.file == file }) {
            queueIndex = idx
        } else if snap.queueIndex >= 0 && snap.queueIndex < resolvedQueue.count {
            queueIndex = snap.queueIndex
        } else {
            queueIndex = 0
        }
        let track = resolvedQueue[queueIndex]
        currentTrack = track
        duration = track.duration
        currentTime = max(0, min(track.duration, snap.position))
        hasLoadedIntoEngine = false
        loadCurrentCoverAsync(for: track.file)
    }

    private func savePlaybackSnapshotNow() {
        let snap = PlaybackSnapshot(
            queue: queue.map(\.file),
            queueIndex: queueIndex,
            currentFile: currentTrack?.file,
            playlistId: activePlaylistID,
            playMode: dsp.playMode,
            position: currentTime
        )
        store.savePlaybackSnapshot(snap)
    }

    private func scheduleSaveSnapshot() {
        saveSnapshotTask?.cancel()
        saveSnapshotTask = Task {
            try? await Task.sleep(nanoseconds: 800_000_000)
            guard !Task.isCancelled else { return }
            savePlaybackSnapshotNow()
        }
    }

    func playTrack(_ track: Track, inList list: [Track], playlistID: String? = nil, startAt: Double = 0.0) {
        guard let url = store.resolveAudioURL(for: track.file) else {
            showStatus("找不到音频文件（请检查外置曲库是否挂载）")
            return
        }
        queue = list.isEmpty ? [track] : list
        queueIndex = queue.firstIndex(of: track) ?? 0
        activePlaylistID = playlistID
        currentTrack = track
        currentTime = startAt
        duration = track.duration
        hasLoadedIntoEngine = true
        preloadedForTrackFile = nil

        let rgDb = store.readReplayGainDb(url: url, mode: dsp.parsedReplayGainMode)
        currentReplayGainDb = rgDb
        engine.play(track: track, url: url, settings: dsp, replayGainDb: rgDb, startAt: startAt)
        loadCurrentCoverAsync(for: track.file)
        scheduleSaveSnapshot()
    }

    func playQueueItem(at index: Int) {
        guard index >= 0 && index < queue.count else { return }
        playTrack(queue[index], inList: queue, playlistID: activePlaylistID)
    }

    func playNextInsert(_ track: Track) {
        if queue.isEmpty {
            playTrack(track, inList: [track])
            return
        }
        let insertAt = min(queue.count, max(0, queueIndex + 1))
        queue.insert(track, at: insertAt)
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
        showStatus("已添加到下一首播放：\(track.displayTitle)")
    }

    func removeQueueItem(at index: Int) {
        guard index >= 0 && index < queue.count else { return }
        let removedCurrent = (index == queueIndex)
        queue.remove(at: index)
        if index < queueIndex {
            queueIndex -= 1
        } else if removedCurrent {
            if queue.isEmpty {
                queueIndex = -1
                currentTrack = nil
                engine.stop()
            } else {
                let nextIdx = min(queueIndex, queue.count - 1)
                playQueueItem(at: nextIdx)
            }
        }
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
    }

    func moveQueueItems(from source: IndexSet, to destination: Int) {
        let curFile = currentTrack?.file
        queue.move(fromOffsets: source, toOffset: destination)
        if let f = curFile, let idx = queue.firstIndex(where: { $0.file == f }) {
            queueIndex = idx
        }
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveSnapshot()
    }

    func clearQueue() {
        engine.stop()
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
        scrollTargetFile = nil
        DispatchQueue.main.async {
            self.scrollTargetFile = file
        }
    }

    private func selectionShowsTrack(_ file: String) -> Bool {
        switch selection {
        case .library: return filteredLibraryTracks.contains(where: { $0.file == file })
        case .favorites: return favoriteTracks.contains(where: { $0.file == file })
        case .smart(let k): return smartPlaylistTracks(k).contains(where: { $0.file == file })
        case .playlist(let id): return tracks(forPlaylistID: id).contains(where: { $0.file == file })
        default: return false
        }
    }

    func togglePlayPause() {
        if isPlaying {
            engine.pause()
            scheduleSaveSnapshot()
        } else if let cur = currentTrack {
            if hasLoadedIntoEngine {
                engine.resume()
            } else {
                // Resume from restored playback snapshot position!
                playTrack(cur, inList: queue, playlistID: activePlaylistID, startAt: currentTime)
            }
        } else if let first = filteredLibraryTracks.first {
            playTrack(first, inList: filteredLibraryTracks)
        }
    }

    func seek(to seconds: Double) {
        currentTime = seconds
        if hasLoadedIntoEngine {
            engine.seek(to: seconds, settings: dsp, replayGainDb: currentReplayGainDb)
        } else if let cur = currentTrack {
            playTrack(cur, inList: queue, playlistID: activePlaylistID, startAt: seconds)
        }
        scheduleSaveSnapshot()
    }

    private func computeNextIndex() -> Int? {
        guard !queue.isEmpty else { return nil }
        switch dsp.parsedPlayMode {
        case .shuffle:
            return queue.count > 1 ? Int.random(in: 0..<queue.count) : 0
        case .repeatOne:
            return max(0, queueIndex)
        case .repeatAll:
            return (queueIndex + 1) % queue.count
        case .sequence:
            return queueIndex + 1 < queue.count ? queueIndex + 1 : nil
        }
    }

    func playNext() {
        guard let nextIdx = computeNextIndex() else {
            engine.stop()
            return
        }
        playTrack(queue[nextIdx], inList: queue, playlistID: activePlaylistID)
    }

    func playPrevious() {
        guard !queue.isEmpty else { return }
        if currentTime > 3.0 {
            seek(to: 0)
            return
        }
        let prevIdx = queueIndex > 0 ? queueIndex - 1 : queue.count - 1
        playTrack(queue[prevIdx], inList: queue, playlistID: activePlaylistID)
    }

    func cyclePlayMode() {
        dsp.playMode = dsp.parsedPlayMode.next.rawValue
        engine.clearPreloadedNext()
        preloadedForTrackFile = nil
        scheduleSaveDSP()
        scheduleSaveSnapshot()
    }

    private func maybePreloadNextTrack(elapsed: Double, duration: Double) {
        guard dsp.gaplessEnabled, duration > 8.0, (duration - elapsed) < 6.0 else { return }
        guard let curFile = currentTrack?.file, preloadedForTrackFile != curFile else { return }
        // Only pre-open deterministic next track (sequence / repeatAll / repeatOne)
        let mode = dsp.parsedPlayMode
        guard mode != .shuffle, let nextIdx = computeNextIndex() else { return }
        let nextTrack = queue[nextIdx]
        guard let url = store.resolveAudioURL(for: nextTrack.file) else { return }
        preloadedForTrackFile = curFile
        let rgDb = store.readReplayGainDb(url: url, mode: dsp.parsedReplayGainMode)
        engine.preloadNext(track: nextTrack, url: url, settings: dsp, replayGainDb: rgDb)
    }

    private func handleGaplessTransition(nextTrack: Track, duration: Double) {
        if let idx = queue.firstIndex(of: nextTrack) {
            queueIndex = idx
        }
        currentTrack = nextTrack
        currentTime = 0
        self.duration = duration > 0 ? duration : nextTrack.duration
        preloadedForTrackFile = nil
        loadCurrentCoverAsync(for: nextTrack.file)
        scheduleSaveSnapshot()
    }

    private func handleTrackFinished() {
        playNext()
    }

    private func loadCurrentCoverAsync(for filePath: String) {
        let storeRef = self.store
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let img = storeRef.loadCoverThumbnail(for: filePath)
            DispatchQueue.main.async {
                if self?.currentTrack?.file == filePath {
                    self?.currentCover = img
                }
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
        engine.updateDSP(dsp)
        scheduleSaveDSP()
    }

    func applyDeviceOrRateChange() {
        applyLiveDSP()
        if currentTrack != nil, isPlaying {
            seek(to: currentTime)
        }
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
                let items = try await bridge.search(query: q, sources: sources)
                searchResults = items
                if items.isEmpty {
                    showStatus("未找到相关歌曲")
                }
            } catch {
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

    func startDownload(_ item: SearchResultItem) {
        let job = DownloadJob(
            title: item.title,
            artist: item.artist,
            source: item.source,
            status: .downloading(0)
        )
        downloadJobs.insert(job, at: 0)
        let jobID = job.id
        let subdir = downloadSubdir
        let verify = verifyLosslessAfterDownload

        Task {
            do {
                let res = try await bridge.download(
                    item: item,
                    subdir: subdir,
                    verifyLossless: verify,
                    onProgress: { pct in
                        Task { @MainActor [weak self] in
                            guard let self, let idx = self.downloadJobs.firstIndex(where: { $0.id == jobID }) else { return }
                            self.downloadJobs[idx].status = .downloading(pct)
                        }
                    },
                    onVerifying: {
                        Task { @MainActor [weak self] in
                            guard let self, let idx = self.downloadJobs.firstIndex(where: { $0.id == jobID }) else { return }
                            self.downloadJobs[idx].status = .verifying
                        }
                    }
                )
                if let idx = downloadJobs.firstIndex(where: { $0.id == jobID }) {
                    downloadJobs[idx].status = .done(URL(fileURLWithPath: res.path).lastPathComponent, res.losslessVerdict)
                }
                reloadLibrary()
                showStatus("下载完成: \(item.title)")
            } catch {
                if let idx = downloadJobs.firstIndex(where: { $0.id == jobID }) {
                    downloadJobs[idx].status = .failed(error.localizedDescription)
                }
                showStatus("下载失败: \(error.localizedDescription)")
            }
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
