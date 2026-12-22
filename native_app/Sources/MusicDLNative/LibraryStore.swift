import AppKit
import AVFoundation
import Foundation
import ImageIO
import SQLite3

/// Direct SQLite3 library reader + JSON persistence for playlists & DSP settings.
final class LibraryStore {
    let projectRoot: URL
    let musicDir: URL
    let libraryDBPath: URL
    let playlistsPath: URL
    let playerStatePath: URL

    private let coverCache = NSCache<NSString, NSImage>()

    init(projectRoot: URL? = nil, musicDir: URL? = nil) {
        let resolvedRoot = projectRoot ?? Self.detectProjectRoot()
        self.projectRoot = resolvedRoot
        if let envDir = ProcessInfo.processInfo.environment["MUSICDL_MUSIC_DIR"], !envDir.isEmpty {
            self.musicDir = URL(fileURLWithPath: envDir)
        } else {
            self.musicDir = musicDir ?? URL(fileURLWithPath: "/Volumes/Sandisk TF/音乐")
        }
        let dataDir = resolvedRoot.appendingPathComponent("data")
        self.libraryDBPath = dataDir.appendingPathComponent("library.db")
        self.playlistsPath = dataDir.appendingPathComponent("playlists.json")
        self.playerStatePath = dataDir.appendingPathComponent("player_state.json")
        coverCache.countLimit = 60
    }

    static func detectProjectRoot() -> URL {
        if let env = ProcessInfo.processInfo.environment["MUSICDL_PROJECT_ROOT"], !env.isEmpty {
            return URL(fileURLWithPath: env)
        }
        // Walk up from executable or cwd to locate data/library.db
        let candidates: [URL] = [
            URL(fileURLWithPath: FileManager.default.currentDirectoryPath),
            Bundle.main.bundleURL.deletingLastPathComponent(),
            Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent(),
            URL(fileURLWithPath: "/Users/cycle/Agents/tools/musicdl"),
        ]
        for base in candidates {
            var cur = base
            for _ in 0..<5 {
                let probe = cur.appendingPathComponent("data/library.db")
                if FileManager.default.fileExists(atPath: probe.path) {
                    return cur
                }
                let parent = cur.deletingLastPathComponent()
                if parent.path == cur.path { break }
                cur = parent
            }
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    }

    var isMusicVolumeAvailable: Bool {
        var isDir: ObjCBool = false
        return FileManager.default.fileExists(atPath: musicDir.path, isDirectory: &isDir) && isDir.boolValue
    }

    func resolveAudioURL(for relativePath: String) -> URL? {
        if relativePath.hasPrefix("/") {
            let direct = URL(fileURLWithPath: relativePath)
            if FileManager.default.fileExists(atPath: direct.path) { return direct }
        }
        for normalized in [relativePath.precomposedStringWithCanonicalMapping,
                           relativePath.decomposedStringWithCanonicalMapping] {
            let candidate = musicDir.appendingPathComponent(normalized)
            if FileManager.default.fileExists(atPath: candidate.path) {
                return candidate
            }
        }
        return nil
    }

    func loadTracks() -> [Track] {
        guard FileManager.default.fileExists(atPath: libraryDBPath.path) else { return [] }
        var db: OpaquePointer?
        guard sqlite3_open_v2(libraryDBPath.path, &db, SQLITE_OPEN_READWRITE, nil) == SQLITE_OK,
              let db else {
            if let db { sqlite3_close(db) }
            return []
        }
        defer { sqlite3_close(db) }
        _ = sqlite3_exec(db, "PRAGMA query_only = ON; PRAGMA busy_timeout = 3000;", nil, nil, nil)

        let sql = """
        SELECT file, title, artist, album, albumartist, ext,
               sample_rate, bits_per_sample, bitrate, duration,
               size_bytes, has_cover, lossless_verdict, updated_at
        FROM tracks
        ORDER BY artist COLLATE NOCASE, album COLLATE NOCASE, disc_num_int, track_num_int, title COLLATE NOCASE
        """
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK, let stmt else {
            return []
        }
        defer { sqlite3_finalize(stmt) }

        var tracks: [Track] = []
        tracks.reserveCapacity(1024)
        while sqlite3_step(stmt) == SQLITE_ROW {
            let file = Self.colText(stmt, 0)
            let title = Self.colText(stmt, 1)
            let artist = Self.colText(stmt, 2)
            let album = Self.colText(stmt, 3)
            let albumArtist = Self.colText(stmt, 4)
            let ext = Self.colText(stmt, 5)
            let sampleRate = Int(sqlite3_column_int(stmt, 6))
            let bits = Int(sqlite3_column_int(stmt, 7))
            let bitrate = Int(sqlite3_column_int(stmt, 8))
            let duration = sqlite3_column_double(stmt, 9)
            let sizeBytes = sqlite3_column_int64(stmt, 10)
            let hasCover = sqlite3_column_int(stmt, 11) != 0
            let verdict: String? = sqlite3_column_type(stmt, 12) == SQLITE_NULL ? nil : Self.colText(stmt, 12)
            let updatedAt = sqlite3_column_double(stmt, 13)

            tracks.append(Track(
                file: file,
                title: title,
                artist: artist,
                album: album,
                albumArtist: albumArtist,
                ext: ext,
                sampleRate: sampleRate,
                bitsPerSample: bits,
                bitrate: bitrate,
                duration: duration,
                sizeBytes: sizeBytes,
                hasCover: hasCover,
                losslessVerdict: verdict,
                updatedAt: updatedAt
            ))
        }
        return tracks
    }

    func loadPlaylists() -> PlaylistsStoreData {
        guard let data = try? Data(contentsOf: playlistsPath),
              let decoded = try? JSONDecoder().decode(PlaylistsStoreData.self, from: data)
        else {
            return PlaylistsStoreData()
        }
        return decoded
    }

    func savePlaylists(_ store: PlaylistsStoreData) {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        guard let data = try? enc.encode(store) else { return }
        try? atomicWrite(data, to: playlistsPath)
    }

    func loadDSPSettings() -> DSPSettings {
        guard let data = try? Data(contentsOf: playerStatePath),
              var decoded = try? JSONDecoder().decode(DSPSettings.self, from: data)
        else {
            return DSPSettings()
        }
        if decoded.eqGains.count != 10 {
            decoded.eqGains = Array(repeating: 0.0, count: 10)
        }
        return decoded
    }

    func saveDSPSettings(_ settings: DSPSettings) {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted]
        guard let data = try? enc.encode(settings) else { return }
        try? atomicWrite(data, to: playerStatePath)
    }

    /// Lightweight native ReplayGain reader (FLAC Vorbis comments / general ASCII tag scan in header).
    func readReplayGainDb(url: URL, mode: ReplayGainMode) -> Double {
        guard mode != .off else { return 0.0 }
        guard let fh = try? FileHandle(forReadingFrom: url) else { return 0.0 }
        defer { try? fh.close() }
        // Read first 128 KB of header metadata — sufficient for FLAC/ID3/MP4 tags with negligible I/O.
        let headerData = (try? fh.read(upToCount: 131_072)) ?? Data()
        guard !headerData.isEmpty else { return 0.0 }
        let ascii = String(decoding: headerData, as: UTF8.self).lowercased()

        let keys: [String] = mode == .album
            ? ["replaygain_album_gain=", "replaygain_track_gain="]
            : ["replaygain_track_gain=", "replaygain_album_gain="]

        for key in keys {
            if let range = ascii.range(of: key) {
                let tail = ascii[range.upperBound...].prefix(24)
                if let val = Self.parseFirstFloat(String(tail)) {
                    return max(-24.0, min(12.0, val))
                }
            }
        }
        return 0.0
    }

    /// Load and downsample embedded cover art (96px) with strict 60-item LRU cache.
    func loadCoverThumbnail(for relativePath: String) -> NSImage? {
        let key = relativePath as NSString
        if let cached = coverCache.object(forKey: key) {
            return cached
        }
        guard let url = resolveAudioURL(for: relativePath) else { return nil }
        guard let rawImageData = Self.extractArtworkData(from: url),
              let thumb = Self.downsampleImage(data: rawImageData, maxPixel: 160)
        else { return nil }
        coverCache.setObject(thumb, forKey: key)
        return thumb
    }

    private static func extractArtworkData(from url: URL) -> Data? {
        // Fast FLAC METADATA_BLOCK_PICTURE parser (avoids AVAsset overhead for FLAC)
        if url.pathExtension.lowercased() == "flac",
           let data = extractFlacPicture(url: url) {
            return data
        }
        let asset = AVURLAsset(url: url)
        for item in asset.commonMetadata where item.commonKey == .commonKeyArtwork {
            if let data = item.dataValue { return data }
        }
        return nil
    }

    private static func extractFlacPicture(url: URL) -> Data? {
        guard let fh = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? fh.close() }
        guard let magic = try? fh.read(upToCount: 4),
              magic == Data([0x66, 0x4C, 0x61, 0x43]) else { return nil } // "fLaC"

        var isLast = false
        while !isLast {
            guard let hdr = try? fh.read(upToCount: 4), hdr.count == 4 else { return nil }
            isLast = (hdr[0] & 0x80) != 0
            let blockType = hdr[0] & 0x7F
            let length = (Int(hdr[1]) << 16) | (Int(hdr[2]) << 8) | Int(hdr[3])
            if blockType == 6 && length > 32 && length < 16_000_000 {
                guard let block = try? fh.read(upToCount: length), block.count == length else { return nil }
                // Picture block: 4B type + 4B mimeLen + mime + 4B descLen + desc + 16B dims + 4B dataLen + data
                var offset = 4
                guard offset + 4 <= block.count else { return nil }
                let mimeLen = readU32BE(block, offset)
                guard mimeLen >= 0, offset + 4 + mimeLen <= block.count else { return nil }
                offset += 4 + mimeLen
                guard offset + 4 <= block.count else { return nil }
                let descLen = readU32BE(block, offset)
                guard descLen >= 0, offset + 4 + descLen + 16 <= block.count else { return nil }
                offset += 4 + descLen + 16
                guard offset + 4 <= block.count else { return nil }
                let imgLen = readU32BE(block, offset); offset += 4
                guard imgLen > 0, offset + imgLen <= block.count else { return nil }
                return block.subdata(in: offset..<(offset + imgLen))
            } else {
                guard let cur = try? fh.offset() else { return nil }
                try? fh.seek(toOffset: cur + UInt64(length))
            }
        }
        return nil
    }

    private static func readU32BE(_ data: Data, _ offset: Int) -> Int {
        (Int(data[offset]) << 24)
            | (Int(data[offset + 1]) << 16)
            | (Int(data[offset + 2]) << 8)
            | Int(data[offset + 3])
    }

    private static func downsampleImage(data: Data, maxPixel: Int) -> NSImage? {
        guard let src = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
        let opts: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixel,
            kCGImageSourceCreateThumbnailWithTransform: true,
        ]
        guard let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else { return nil }
        return NSImage(cgImage: cg, size: NSSize(width: cg.width, height: cg.height))
    }

    private static func parseFirstFloat(_ s: String) -> Double? {
        var buf = ""
        var started = false
        for ch in s {
            if ch == "-" || ch == "+" {
                if started { break }
                buf.append(ch); started = true
            } else if ch.isNumber || ch == "." {
                buf.append(ch); started = true
            } else if started {
                break
            }
        }
        return Double(buf)
    }

    private static func colText(_ stmt: OpaquePointer, _ idx: Int32) -> String {
        guard let ptr = sqlite3_column_text(stmt, idx) else { return "" }
        return String(cString: ptr)
    }

    private func atomicWrite(_ data: Data, to url: URL) throws {
        let dir = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let tmp = dir.appendingPathComponent(".\(url.lastPathComponent).tmp.\(UUID().uuidString)")
        try data.write(to: tmp, options: .atomic)
        if FileManager.default.fileExists(atPath: url.path) {
            _ = try FileManager.default.replaceItemAt(url, withItemAt: tmp)
        } else {
            try FileManager.default.moveItem(at: tmp, to: url)
        }
    }
}
