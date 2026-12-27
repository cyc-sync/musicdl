import AppKit
import AVFoundation
import Foundation
import ImageIO
import SQLite3
import CryptoKit

/// Direct SQLite3 library reader + JSON persistence for playlists, DSP & playback snapshot.
final class LibraryStore: @unchecked Sendable {
    let projectRoot: URL
    let musicDir: URL
    let libraryDBPath: URL
    let playlistsPath: URL
    let playerStatePath: URL
    let playbackSnapshotPath: URL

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
        self.playbackSnapshotPath = dataDir.appendingPathComponent("player_state.playback.json")
        coverCache.countLimit = 80
    }

    private static var runtime: URL? {
        guard Bundle.main.bundleURL.pathExtension == "app" else { return nil }
        return Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/Runtime")
    }

    static func detectProjectRoot() -> URL {
        if runtime != nil {
            if CommandLine.arguments.contains("--self-test"),
               let testRoot = ProcessInfo.processInfo.environment["MUSICDL_SUPPORT_ROOT"], testRoot.hasPrefix("/") {
                return URL(fileURLWithPath: testRoot)
            }
            return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
                .appendingPathComponent("MusicDL", isDirectory: true)
        }
        if let env = ProcessInfo.processInfo.environment["MUSICDL_PROJECT_ROOT"], !env.isEmpty {
            return URL(fileURLWithPath: env)
        }
        // Resolve the source checkout on first launch, even before an index exists.
        let bundle = Bundle.main.bundleURL
        let parent = bundle.deletingLastPathComponent()
        let bases = [parent, URL(fileURLWithPath: FileManager.default.currentDirectoryPath)]
        for base in bases {
            var cur = base
            for _ in 0..<9 {
                if ["pyproject.toml", "musicdl_tool/native_bridge.py"].allSatisfy({
                    FileManager.default.fileExists(atPath: cur.appendingPathComponent($0).path)
                }) { return cur }
                let next = cur.deletingLastPathComponent()
                if next == cur { break }
                cur = next
            }
        }
        return parent
    }

    static func interpreter(at root: URL) -> URL {
        runtime?.appendingPathComponent("bin/python3") ?? root.appendingPathComponent(".venv/bin/python")
    }

    static func configureWorker(_ proc: Process, root: URL, arguments: [String]) throws {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        proc.executableURL = interpreter(at: root)
        proc.currentDirectoryURL = root
        var env = ProcessInfo.processInfo.environment
        env["MUSICDL_SUPPORT_ROOT"] = root.path
        if let runtime {
            env = env.filter { !$0.key.hasPrefix("PYTHON") && !$0.key.hasPrefix("DYLD_") }
            env.removeValue(forKey: "VIRTUAL_ENV")
            env.removeValue(forKey: "MUSICDL_PROJECT_ROOT")
            env["PATH"] = runtime.appendingPathComponent("bin").path + ":/usr/bin:/bin:/usr/sbin:/sbin"
            proc.arguments = ["-I", "-B"] + arguments
        } else {
            env["PYTHONPATH"] = root.path
            proc.arguments = arguments
        }
        proc.environment = env
    }

    var runtimeAvailable: Bool {
        let base = Self.runtime.map { $0.appendingPathComponent("lib/python3.12/site-packages") } ?? projectRoot
        return FileManager.default.isExecutableFile(atPath: Self.interpreter(at: projectRoot).path) &&
        FileManager.default.fileExists(atPath: base.appendingPathComponent("musicdl_tool/native_bridge.py").path)
    }

    var externalVolume: URL? {
        let parts = musicDir.standardizedFileURL.pathComponents
        guard parts.count >= 3, parts[1] == "Volumes" else { return nil }
        return URL(fileURLWithPath: "/Volumes").appendingPathComponent(parts[2])
    }

    var isMusicVolumeAvailable: Bool {
        if let volume = externalVolume {
            guard let mounted = FileManager.default.mountedVolumeURLs(includingResourceValuesForKeys: nil),
                  mounted.contains(where: { $0.standardizedFileURL.path == volume.path }) else { return false }
        }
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

    func loadTracks() throws -> [Track] {
        guard FileManager.default.fileExists(atPath: libraryDBPath.path) else { return [] }
        var db: OpaquePointer?
        guard sqlite3_open_v2(libraryDBPath.path, &db, SQLITE_OPEN_READWRITE, nil) == SQLITE_OK,
              let db else {
            if let db { sqlite3_close(db) }
            throw CocoaError(.fileReadNoPermission)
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
            throw CocoaError(.fileReadCorruptFile)
        }
        defer { sqlite3_finalize(stmt) }

        var tracks: [Track] = []
        tracks.reserveCapacity(1024)
        while true {
            let rc = sqlite3_step(stmt)
            if rc == SQLITE_DONE { break }
            guard rc == SQLITE_ROW else { throw CocoaError(.fileReadUnknown) }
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

    func loadPlaybackSnapshot() -> PlaybackSnapshot? {
        guard let data = try? Data(contentsOf: playbackSnapshotPath),
              let decoded = try? JSONDecoder().decode(PlaybackSnapshot.self, from: data)
        else {
            return nil
        }
        return decoded
    }

    func savePlaybackSnapshot(_ snapshot: PlaybackSnapshot) throws {
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted]
        try atomicWrite(enc.encode(snapshot), to: playbackSnapshotPath)
    }

    /// Native Swift .m3u / .m3u8 parser resolving entries relative to musicDir.
    func parseM3UFile(url: URL, knownFiles: Set<String>) -> [String] {
        guard let text = (try? String(contentsOf: url, encoding: .utf8))
            ?? (try? String(contentsOf: url, encoding: .isoLatin1))
        else { return [] }

        let basePrefix = musicDir.path.hasSuffix("/") ? musicDir.path : musicDir.path + "/"
        var result: [String] = []
        var seen = Set<String>()

        for rawLine in text.components(separatedBy: .newlines) {
            var line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if line.isEmpty || line.hasPrefix("#") { continue }
            if line.hasPrefix("file://") {
                line = line.dropFirst(7).removingPercentEncoding ?? String(line.dropFirst(7))
            }
            line = line.replacingOccurrences(of: "\\", with: "/")
            var rel = line
            if rel.hasPrefix(basePrefix) {
                rel = String(rel.dropFirst(basePrefix.count))
            }
            let nfc = rel.precomposedStringWithCanonicalMapping
            if knownFiles.contains(nfc), !seen.contains(nfc) {
                seen.insert(nfc)
                result.append(nfc)
            } else if resolveAudioURL(for: nfc) != nil, !seen.contains(nfc) {
                seen.insert(nfc)
                result.append(nfc)
            }
        }
        return result
    }

    /// Native ReplayGain reader supporting FLAC/Vorbis/ID3/MP4 REPLAYGAIN_* and Opus/Ogg R128_* (Q7.8).
    func readReplayGainDb(url: URL, mode: ReplayGainMode) -> Double {
        guard mode != .off else { return 0.0 }
        guard let fh = try? FileHandle(forReadingFrom: url) else { return 0.0 }
        defer { try? fh.close() }
        let headerData = (try? fh.read(upToCount: 131_072)) ?? Data()
        guard !headerData.isEmpty else { return 0.0 }
        let ascii = String(decoding: headerData, as: UTF8.self).lowercased()

        let rgKeys: [String] = mode == .album
            ? ["replaygain_album_gain=", "replaygain_track_gain="]
            : ["replaygain_track_gain=", "replaygain_album_gain="]

        for key in rgKeys {
            if let range = ascii.range(of: key) {
                let tail = ascii[range.upperBound...].prefix(24)
                if let val = Self.parseFirstFloat(String(tail)) {
                    return max(-24.0, min(12.0, val))
                }
            }
        }

        // Opus / Ogg R128_TRACK_GAIN / R128_ALBUM_GAIN (Q7.8 fixed-point: value / 256.0 dB)
        let r128Keys: [String] = mode == .album
            ? ["r128_album_gain=", "r128_track_gain="]
            : ["r128_track_gain=", "r128_album_gain="]

        for key in r128Keys {
            if let range = ascii.range(of: key) {
                let tail = ascii[range.upperBound...].prefix(16)
                if let rawVal = Self.parseFirstFloat(String(tail)) {
                    return max(-24.0, min(12.0, rawVal / 256.0))
                }
            }
        }
        return 0.0
    }

    /// Load and downsample embedded cover art (160px) with bounded 80-item LRU cache.
    func loadCoverThumbnail(for relativePath: String) async -> NSImage? {
        guard let url = resolveAudioURL(for: relativePath),
              let attrs = try? url.resourceValues(forKeys: [.contentModificationDateKey, .fileSizeKey]),
              let modified = attrs.contentModificationDate, let size = attrs.fileSize else { return nil }
        let identity = "\(url.path)|\(modified.timeIntervalSince1970)|\(size)"
        let key = identity as NSString
        if let cached = coverCache.object(forKey: key) { return cached }

        // Fixed slots bound disk use. A full digest prevents collisions from showing the wrong art.
        let digest = Data(SHA256.hash(data: Data(identity.utf8)))
        let slot = (Int(digest[0]) * 256 + Int(digest[1])) % 1024
        let dir = projectRoot.appendingPathComponent("data/cover-cache")
        let file = dir.appendingPathComponent(String(slot))
        if let bytes = try? Data(contentsOf: file), bytes.starts(with: digest),
           let thumb = NSImage(data: Data(bytes.dropFirst(digest.count))) {
            coverCache.setObject(thumb, forKey: key)
            return thumb
        }
        guard !Task.isCancelled, let raw = await Self.extractArtworkData(from: url),
              let thumb = Self.downsampleImage(data: raw, maxPixel: 160) else { return nil }
        coverCache.setObject(thumb, forKey: key)
        if let cg = thumb.cgImage(forProposedRect: nil, context: nil, hints: nil),
           let png = NSBitmapImageRep(cgImage: cg).representation(using: .png, properties: [:]),
           png.count <= 128 * 1024 {
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            try? (digest + png).write(to: file, options: .atomic)
        }
        return thumb
    }

    private static func extractArtworkData(from url: URL) async -> Data? {
        if url.pathExtension.lowercased() == "flac",
           let data = extractFlacPicture(url: url) {
            return data
        }
        let asset = AVURLAsset(url: url)
        guard let metadata = try? await asset.load(.commonMetadata) else { return nil }
        for item in metadata where item.commonKey == .commonKeyArtwork {
            if let data = try? await item.load(.dataValue) { return data }
        }
        return nil
    }

    private static func extractFlacPicture(url: URL) -> Data? {
        guard let fh = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? fh.close() }
        guard let magic = try? fh.read(upToCount: 4),
              magic == Data([0x66, 0x4C, 0x61, 0x43]) else { return nil }

        var isLast = false
        while !isLast {
            guard let hdr = try? fh.read(upToCount: 4), hdr.count == 4 else { return nil }
            isLast = (hdr[0] & 0x80) != 0
            let blockType = hdr[0] & 0x7F
            let length = (Int(hdr[1]) << 16) | (Int(hdr[2]) << 8) | Int(hdr[3])
            if blockType == 6 && length > 32 && length < 16_000_000 {
                guard let block = try? fh.read(upToCount: length), block.count == length else { return nil }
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
