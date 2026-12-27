import Foundation

struct Track: Identifiable, Hashable {
    var id: String { file }
    let file: String
    let title: String
    let artist: String
    let album: String
    let albumArtist: String
    let ext: String
    let sampleRate: Int
    let bitsPerSample: Int
    let bitrate: Int
    let duration: Double
    let sizeBytes: Int64
    let hasCover: Bool
    let losslessVerdict: String?
    let updatedAt: Double

    var displayTitle: String {
        if !title.isEmpty { return title }
        return URL(fileURLWithPath: file).deletingPathExtension().lastPathComponent
    }

    var displayArtist: String {
        if !artist.isEmpty { return artist }
        if !albumArtist.isEmpty { return albumArtist }
        return "未知歌手"
    }

    var displayAlbum: String {
        album.isEmpty ? "未知专辑" : album
    }

    var isHiRes: Bool {
        sampleRate > 48000 || bitsPerSample >= 24
    }

    var isTrueLossless: Bool {
        guard let v = losslessVerdict?.lowercased() else { return false }
        return ["likely_lossless", "lossless", "true_lossless", "real_lossless"].contains(v)
    }

    var isSuspectFake: Bool {
        guard let v = losslessVerdict?.lowercased() else { return false }
        return [
            "fake_upsampled", "fake_lossy_transcode", "suspicious_cutoff",
            "suspect", "fake", "lossy_transcode", "fake_lossless",
            "suspected_fake", "suspect_fake",
        ].contains(v)
    }

    var formatBadge: String {
        let fmt = ext.replacingOccurrences(of: ".", with: "").uppercased()
        var parts: [String] = []
        if !fmt.isEmpty { parts.append(fmt) }
        if sampleRate > 0 {
            let khz = Double(sampleRate) / 1000.0
            let srStr = khz.truncatingRemainder(dividingBy: 1) == 0
                ? String(format: "%.0fkHz", khz)
                : String(format: "%.1fkHz", khz)
            parts.append(srStr)
        }
        if bitsPerSample > 0 {
            parts.append("\(bitsPerSample)bit")
        }
        return parts.joined(separator: " · ")
    }

    var durationText: String {
        Self.formatTime(duration)
    }

    static func formatTime(_ seconds: Double) -> String {
        guard seconds.isFinite && seconds >= 0 else { return "0:00" }
        let total = Int(seconds.rounded(.down))
        let m = total / 60
        let s = total % 60
        return String(format: "%d:%02d", m, s)
    }
}

struct AlbumSummary: Identifiable, Hashable {
    var id: String { name }
    let name: String
    let artist: String
    let trackCount: Int
    let totalDuration: Double
    let sampleCoverFile: String
    let tracks: [Track]
}

struct ArtistSummary: Identifiable, Hashable {
    var id: String { name }
    let name: String
    let trackCount: Int
    let albumCount: Int
    let tracks: [Track]
}

enum SmartPlaylistKind: String, CaseIterable, Hashable {
    case hires
    case trueLossless = "true_lossless"
    case suspectFake = "suspect_fake"
    case recentAdded = "recent_added"

    var title: String {
        switch self {
        case .hires: return "Hi-Res 高解析"
        case .trueLossless: return "频谱未见明显截频"
        case .suspectFake: return "疑似假无损"
        case .recentAdded: return "最近入库 Top 50"
        }
    }

    var symbolName: String {
        switch self {
        case .hires: return "hifispeaker.fill"
        case .trueLossless: return "checkmark.seal.fill"
        case .suspectFake: return "exclamationmark.triangle"
        case .recentAdded: return "clock.arrow.circlepath"
        }
    }
}

enum TrackSortKey: String, CaseIterable {
    case defaultOrder = "默认"
    case title = "歌名"
    case artist = "歌手"
    case duration = "时长"
    case quality = "采样率"
    case recent = "最近入库"
}

struct Playlist: Identifiable, Codable, Hashable {
    var id: String
    var name: String
    var source: String?
    var tracks: [String]
    var updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case id, name, source, tracks
        case updatedAt = "updated_at"
    }
}

struct PlaylistsStoreData: Codable {
    var version: Int = 1
    var playlists: [Playlist] = []
    var favorites: [String] = []
    var recent: [String] = []

    enum CodingKeys: String, CodingKey {
        case version, playlists, favorites, recent
    }

    init(version: Int = 1, playlists: [Playlist] = [], favorites: [String] = [], recent: [String] = []) {
        self.version = version
        self.playlists = playlists
        self.favorites = favorites
        self.recent = recent
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        version = try c.decodeIfPresent(Int.self, forKey: .version) ?? 1
        playlists = try c.decodeIfPresent([Playlist].self, forKey: .playlists) ?? []
        favorites = try c.decodeIfPresent([String].self, forKey: .favorites) ?? []
        if let arr = try? c.decodeIfPresent([String].self, forKey: .recent) {
            recent = arr
        } else {
            recent = []
        }
    }
}

struct PlaybackSnapshot: Codable {
    var queue: [String] = []
    var queueIndex: Int = -1
    var currentFile: String? = nil
    var playlistId: String? = nil
    var playMode: String = "sequence"
    var position: Double = 0.0
    var history: [String]? = nil

    enum CodingKeys: String, CodingKey {
        case queue
        case queueIndex = "queue_index"
        case currentFile = "current_file"
        case playlistId = "playlist_id"
        case playMode = "play_mode"
        case position, history
    }
}

enum PlayMode: String, CaseIterable, Codable {
    case sequence
    case shuffle
    case repeatAll = "repeat_all"
    case repeatOne = "repeat_one"

    var label: String {
        switch self {
        case .sequence: return "顺序播放"
        case .shuffle: return "随机播放"
        case .repeatAll: return "列表循环"
        case .repeatOne: return "单曲循环"
        }
    }

    var symbolName: String {
        switch self {
        case .sequence: return "arrow.right"
        case .shuffle: return "shuffle"
        case .repeatAll: return "repeat"
        case .repeatOne: return "repeat.1"
        }
    }

    var next: PlayMode {
        switch self {
        case .sequence: return .shuffle
        case .shuffle: return .repeatAll
        case .repeatAll: return .repeatOne
        case .repeatOne: return .sequence
        }
    }
}

enum ReplayGainMode: String, CaseIterable, Codable {
    case off
    case track
    case album

    var label: String {
        switch self {
        case .off: return "关闭"
        case .track: return "单曲响度 (Track)"
        case .album: return "专辑响度 (Album)"
        }
    }
}

struct DSPSettings: Codable, Equatable {
    // Optional so snapshots written by earlier versions still decode.
    var directMode: Bool? = nil
    var effective: DSPSettings {
        var result = self
        if directMode == true {
            result.eqEnabled = false
            result.replaygainMode = "off"
            result.resampleEnabled = false
        }
        return result
    }

    func outputRate(source: Double) -> Double {
        guard directMode != true, !autoSwitchRate, resampleEnabled, targetSampleRate >= 44100 else { return source }
        return Double(targetSampleRate)
    }

    var deviceName: String = ""
    var resampleEnabled: Bool = false
    var targetSampleRate: Int = 96000
    var autoSwitchRate: Bool = false
    var gaplessEnabled: Bool = true
    var exclusiveMode: Bool = false
    var replaygainMode: String = "off"
    var eqEnabled: Bool = false
    var eqGains: [Double] = Array(repeating: 0.0, count: 10)
    var eqPreampDb: Double = 0.0
    var bufferMs: Int = 80
    var volume: Double = 0.25
    var maxVolume: Double = 0.5
    var muted: Bool = false
    var playMode: String = "sequence"

    enum CodingKeys: String, CodingKey {
        case directMode = "direct_mode"
        case deviceName = "device_name"
        case resampleEnabled = "resample_enabled"
        case targetSampleRate = "target_sample_rate"
        case autoSwitchRate = "auto_switch_rate"
        case gaplessEnabled = "gapless_enabled"
        case exclusiveMode = "exclusive_mode"
        case replaygainMode = "replaygain_mode"
        case eqEnabled = "eq_enabled"
        case eqGains = "eq_gains"
        case eqPreampDb = "eq_preamp_db"
        case bufferMs = "buffer_ms"
        case volume
        case maxVolume = "max_volume"
        case muted
        case playMode = "play_mode"
    }

    var clampedVolume: Double {
        let cap = max(0.05, min(1.0, maxVolume))
        return max(0.0, min(cap, volume))
    }

    var parsedPlayMode: PlayMode {
        PlayMode(rawValue: playMode) ?? .sequence
    }

    var parsedReplayGainMode: ReplayGainMode {
        ReplayGainMode(rawValue: replaygainMode) ?? .off
    }

    static let eqBands: [Double] = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
    static let eqBandLabels: [String] = ["31", "62", "125", "250", "500", "1k", "2k", "4k", "8k", "16k"]
    static let sampleRateOptions: [Int] = [44100, 48000, 88200, 96000, 176400, 192000]
    static let bufferMsOptions: [Int] = [60, 80, 100, 200, 350, 500]
    static let availableSources: [(id: String, label: String)] = [
        ("netease", "网易云"),
        ("qq", "QQ音乐"),
        ("kugou", "酷狗"),
        ("kuwo", "酷我"),
        ("migu", "咪咕"),
    ]

    static let eqPresets: [(id: String, name: String, gains: [Double])] = [
        ("flat", "平直 (Flat)", [0, 0, 0, 0, 0, 0, 0, 0, 0, 0]),
        ("bass_boost", "低音增强", [5.5, 4.5, 3.0, 1.5, 0.0, 0.0, 0.0, 0.5, 1.0, 1.0]),
        ("vocal", "人声突出", [-2.0, -1.5, -1.0, 0.5, 2.5, 3.5, 3.0, 1.5, 0.0, -1.0]),
        ("treble_boost", "高音通透", [-1.0, -0.5, 0.0, 0.0, 0.0, 1.0, 2.0, 3.5, 4.5, 5.0]),
        ("acoustic", "原声木吉他", [3.0, 2.5, 1.5, 0.5, 1.0, 1.0, 2.0, 2.5, 2.0, 1.0]),
        ("electronic", "电子", [4.5, 3.5, 1.5, 0.0, -1.5, -1.0, 0.5, 2.0, 3.5, 4.0]),
        ("classical", "古典", [3.5, 2.5, 1.5, 0.5, -0.5, -0.5, 0.0, 1.5, 2.5, 3.5]),
        ("loudness", "等响度", [4.0, 3.0, 1.0, 0.0, -1.0, -1.0, 0.0, 1.5, 3.0, 4.0]),
    ]
}

struct AudioOutputDevice: Identifiable, Hashable {
    var id: UInt32
    var uid: String
    var name: String
    var nominalSampleRate: Double
    var availableSampleRates: [Double]
}

struct SearchResultItem: Identifiable, Hashable {
    let id: String
    let engine: String
    let title: String
    let artist: String
    let album: String
    let source: String
    let ext: String
    let duration: Double
    let sizeMB: Double
    let rawJSON: String
}

struct DownloadJob: Identifiable {
    enum Status: Equatable {
        case queued, paused, cancelled, saving
        case downloading(Int)
        case verifying
        case done(String, String?)
        case failed(String)
    }
    let id = UUID()
    let title: String
    let artist: String
    let source: String
    let subdir: String
    let verify: Bool
    var item: SearchResultItem?
    var warnings: [String] = []
    var status: Status = .queued
}

struct PlaybackFormat: Equatable {
    let source: Int
    let output: Int
    let deviceRate: Int?
    let deviceID: UInt32
    let exclusive: Bool
    let viaPython: Bool
}

enum QueueNavigation {
    static func next(_ queue: [Track], from index: Int, mode: PlayMode) -> Int? {
        guard queue.indices.contains(index) else { return nil }
        switch mode {
        case .sequence: return index + 1 < queue.count ? index + 1 : nil
        case .repeatOne: return index
        case .repeatAll: return (index + 1) % queue.count
        case .shuffle:
            let otherSongs = queue.indices.filter { queue[$0].file != queue[index].file }
            return otherSongs.randomElement() ?? (index + 1) % queue.count
        }
    }

    static func restore(_ snapshot: PlaybackSnapshot, tracks: [String: Track]) -> ([Track], Int) {
        let entries = snapshot.queue.enumerated().compactMap { offset, file in
            tracks[file].map { (offset, $0) }
        }
        let index = entries.firstIndex { $0.0 == snapshot.queueIndex &&
            (snapshot.currentFile == nil || $0.1.file == snapshot.currentFile) }
            ?? entries.firstIndex { $0.1.file == snapshot.currentFile }
            ?? entries.firstIndex { $0.0 >= snapshot.queueIndex } ?? 0
        return (entries.map { $0.1 }, index)
    }
}
