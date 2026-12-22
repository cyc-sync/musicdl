import AppKit
import Foundation
import SwiftUI

enum SidebarDestination: Hashable {
    case library
    case favorites
    case playlist(String)
    case downloads
    case dsp
}

@MainActor
final class AppState: ObservableObject {
    let store: LibraryStore
    let engine: AudioEngine
    let bridge: DownloadBridge

    // Navigation & Search
    @Published var selection: SidebarDestination? = .library
    @Published var libraryFilter: String = ""

    // Library & Playlists
    @Published var tracks: [Track] = []
    @Published var tracksByFile: [String: Track] = [:]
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

    // DSP & Devices
    @Published var dsp: DSPSettings = DSPSettings()
    @Published var outputDevices: [AudioOutputDevice] = []
    @Published var currentReplayGainDb: Double = 0

    // Online Search & Downloads
    @Published var searchQuery: String = ""
    @Published var searchResults: [SearchResultItem] = []
    @Published var isSearching: Bool = false
    @Published var downloadSubdir: String = "单曲"
    @Published var downloadJobs: [DownloadJob] = []

    // Toast / Error Banner
    @Published var statusMessage: String?

    // UI Transient State (avoids SwiftUIMacros @State plugin dependency on CommandLineTools-only Macs)
    @Published var showNewPlaylistSheet: Bool = false
    @Published var newPlaylistName: String = ""
    @Published var isDraggingSlider: Bool = false
    @Published var dragTime: Double = 0

    private var saveDspTask: Task<Void, Never>?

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

        engine.onTimeUpdate = { [weak self] elapsed, dur in
            guard let self else { return }
            self.currentTime = elapsed
            if dur > 0 { self.duration = dur }
        }
        engine.onStateChanged = { [weak self] playing in
            self?.isPlaying = playing
        }
        engine.onTrackFinished = { [weak self] in
            self?.handleTrackFinished()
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
        engine.stop()
    }

    // MARK: - Library

    func reloadLibrary() {
        isVolumeAvailable = store.isMusicVolumeAvailable
        let loaded = store.loadTracks()
        tracks = loaded
        var map: [String: Track] = [:]
        map.reserveCapacity(loaded.count)
        for t in loaded { map[t.file] = t }
        tracksByFile = map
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

    var filteredLibraryTracks: [Track] {
        let q = libraryFilter.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !q.isEmpty else { return tracks }
        return tracks.filter { t in
            t.title.lowercased().contains(q)
                || t.artist.lowercased().contains(q)
                || t.album.lowercased().contains(q)
                || t.file.lowercased().contains(q)
        }
    }

    var favoriteTracks: [Track] {
        playlistsData.favorites.compactMap { tracksByFile[$0] }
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

    // MARK: - Playlists CRUD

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

    // MARK: - Playback

    func playTrack(_ track: Track, inList list: [Track]) {
        guard let url = store.resolveAudioURL(for: track.file) else {
            showStatus("找不到音频文件（请检查外置曲库是否挂载）")
            return
        }
        queue = list.isEmpty ? [track] : list
        queueIndex = queue.firstIndex(of: track) ?? 0
        currentTrack = track
        currentTime = 0
        duration = track.duration

        let rgDb = store.readReplayGainDb(url: url, mode: dsp.parsedReplayGainMode)
        currentReplayGainDb = rgDb
        engine.play(track: track, url: url, settings: dsp, replayGainDb: rgDb, startAt: 0)

        let filePath = track.file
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

    func togglePlayPause() {
        if isPlaying {
            engine.pause()
        } else if currentTrack != nil {
            engine.resume()
        } else if let first = filteredLibraryTracks.first {
            playTrack(first, inList: filteredLibraryTracks)
        }
    }

    func seek(to seconds: Double) {
        currentTime = seconds
        engine.seek(to: seconds, settings: dsp, replayGainDb: currentReplayGainDb)
    }

    func playNext() {
        guard !queue.isEmpty else { return }
        let mode = dsp.parsedPlayMode
        let nextIdx: Int
        switch mode {
        case .shuffle:
            nextIdx = queue.count > 1 ? Int.random(in: 0..<queue.count) : 0
        case .repeatOne:
            nextIdx = max(0, queueIndex)
        case .repeatAll:
            nextIdx = (queueIndex + 1) % queue.count
        case .sequence:
            if queueIndex + 1 < queue.count {
                nextIdx = queueIndex + 1
            } else {
                engine.stop()
                return
            }
        }
        playTrack(queue[nextIdx], inList: queue)
    }

    func playPrevious() {
        guard !queue.isEmpty else { return }
        if currentTime > 3.0 {
            seek(to: 0)
            return
        }
        let prevIdx = queueIndex > 0 ? queueIndex - 1 : queue.count - 1
        playTrack(queue[prevIdx], inList: queue)
    }

    func cyclePlayMode() {
        dsp.playMode = dsp.parsedPlayMode.next.rawValue
        scheduleSaveDSP()
    }

    private func handleTrackFinished() {
        playNext()
    }

    // MARK: - DSP & Devices

    func refreshAudioDevices() {
        outputDevices = CoreAudioHAL.listOutputDevices()
    }

    func applyLiveDSP() {
        // Clamp volume to maxVolume safety cap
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

    // MARK: - Online Search & Download

    func runOnlineSearch() {
        let q = searchQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !q.isEmpty, !isSearching else { return }
        isSearching = true
        Task {
            do {
                let items = try await bridge.search(query: q)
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

    func startDownload(_ item: SearchResultItem) {
        let job = DownloadJob(
            title: item.title,
            artist: item.artist,
            source: item.source,
            status: .downloading
        )
        downloadJobs.insert(job, at: 0)
        let jobID = job.id
        let subdir = downloadSubdir

        Task {
            do {
                let savedPath = try await bridge.download(item: item, subdir: subdir)
                if let idx = downloadJobs.firstIndex(where: { $0.id == jobID }) {
                    downloadJobs[idx].status = .done(URL(fileURLWithPath: savedPath).lastPathComponent)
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
