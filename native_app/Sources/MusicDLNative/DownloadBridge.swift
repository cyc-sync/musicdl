import Foundation

/// Runs short-lived Python subprocesses on demand for online search, streaming-progress
/// download (+ optional lossless check), library indexing, and foobar2000 import.
/// Exits immediately when done -> 0 MB resident Python.
final class DownloadBridge: @unchecked Sendable {
    let projectRoot: URL
    let musicDir: URL
    private let pythonURL: URL

    init(projectRoot: URL, musicDir: URL) {
        self.projectRoot = projectRoot
        self.musicDir = musicDir
        self.pythonURL = LibraryStore.interpreter(at: projectRoot)
    }

    func search(query: String, sources: [String] = []) async throws -> (items: [SearchResultItem], warnings: [String]) {
        var args = ["-m", "musicdl_tool.native_bridge", "search", query]
        if !sources.isEmpty {
            args += ["--sources", sources.joined(separator: ",")]
        }
        let data = try await runPython(arguments: args, stdinData: nil)
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw BridgeError.invalidOutput
        }
        if (json["ok"] as? Bool) == false {
            throw BridgeError.remoteError((json["error"] as? String) ?? "搜索失败")
        }
        let rawItems = (json["items"] as? [[String: Any]]) ?? []
        let items = rawItems.compactMap { dict -> SearchResultItem? in
            guard let id = dict["id"] as? String else { return nil }
            let rawData = (try? JSONSerialization.data(withJSONObject: dict)) ?? Data()
            let rawStr = String(data: rawData, encoding: .utf8) ?? "{}"
            return SearchResultItem(
                id: id,
                engine: (dict["engine"] as? String) ?? "pymusicdl",
                title: (dict["title"] as? String) ?? "",
                artist: (dict["artist"] as? String) ?? "",
                album: (dict["album"] as? String) ?? "",
                source: (dict["source"] as? String) ?? "",
                ext: (dict["ext"] as? String) ?? "",
                duration: (dict["duration"] as? Double) ?? 0,
                sizeMB: (dict["size_mb"] as? Double) ?? 0,
                rawJSON: rawStr
            )
        }
        return (items, json["errors"] as? [String] ?? [])
    }

    func download(
        item: SearchResultItem,
        subdir: String = "单曲",
        verifyLossless: Bool = true,
        onProgress: @escaping @Sendable (Int) -> Void,
        onSaving: @escaping @Sendable () -> Void,
        onVerifying: @escaping @Sendable () -> Void
    ) async throws -> (path: String, losslessVerdict: String?, warnings: [String]) {
        let dest = subdir.isEmpty ? musicDir : musicDir.appendingPathComponent(subdir)
        var args = [
            "-m", "musicdl_tool.native_bridge",
            "download",
            "--dest-dir", dest.path,
            "--music-dir", musicDir.path,
        ]
        if verifyLossless { args.append("--verify-lossless") }

        let data = try await runPython(arguments: args, stdinData: Data(item.rawJSON.utf8)) { event in
            switch event["event"] as? String {
            case "progress": onProgress(event["percent"] as? Int ?? 0)
            case "saving": onSaving()
            case "verifying": onVerifying()
            default: break
            }
        }
        guard let result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              result["event"] as? String == "done", let path = result["path"] as? String, !path.isEmpty
        else { throw BridgeError.invalidOutput }
        return (path, result["lossless_verdict"] as? String, result["warnings"] as? [String] ?? [])
    }

    func syncLibrary(force: Bool = false) async throws {
        var args = ["-m", "musicdl_tool.native_bridge", "sync-library", "--music-dir", musicDir.path]
        if force { args.append("--force") }
        let data = try await runPython(arguments: args, stdinData: nil)
        if let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           (json["ok"] as? Bool) == false {
            throw BridgeError.remoteError((json["error"] as? String) ?? "曲库刷新失败")
        }
    }

    func importFoobarPlaylists() async throws -> Int {
        let args = ["-m", "musicdl_tool.native_bridge", "import-foobar", "--music-dir", musicDir.path]
        let data = try await runPython(arguments: args, stdinData: nil)
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw BridgeError.invalidOutput
        }
        if (json["ok"] as? Bool) == false {
            throw BridgeError.remoteError((json["error"] as? String) ?? "导入 foobar2000 歌单失败")
        }
        if let res = json["result"] as? [String: Any] {
            return (res["imported_count"] as? Int) ?? (res["imported"] as? Int) ?? 0
        }
        return 0
    }

    // Serialize cancellation against launch, including cancellation while waiting for a worker.
    private final class Worker: @unchecked Sendable {
        let process = Process()
        private let lock = NSLock()
        private var cancelled = false

        func launch() throws {
            lock.lock()
            defer { lock.unlock() }
            if cancelled { throw CancellationError() }
            try process.run()
        }

        func stop() {
            lock.lock()
            defer { lock.unlock() }
            cancelled = true
            if process.isRunning { process.terminate() }
        }
    }

    func runPython(arguments: [String], stdinData: Data?,
                           onEvent: (@Sendable ([String: Any]) -> Void)? = nil) async throws -> Data {
        let worker = Worker()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                DispatchQueue.global(qos: .userInitiated).async {
                    do {
                        let result = try self.execute(worker, arguments, stdinData, onEvent)
                        continuation.resume(returning: result)
                    } catch {
                        continuation.resume(throwing: error)
                    }
                }
            }
        } onCancel: { worker.stop() }
    }

    private final class Diagnostics: @unchecked Sendable {
        let ready = DispatchSemaphore(value: 0)
        private(set) var data = Data()
        func finish(_ tail: Data) {
            data = tail
            ready.signal()
        }
    }

    private func execute(_ worker: Worker, _ arguments: [String], _ input: Data?,
                         _ onEvent: (@Sendable ([String: Any]) -> Void)?) throws -> Data {
        guard FileManager.default.isExecutableFile(atPath: pythonURL.path) else {
            throw BridgeError.remoteError("找不到运行环境，请重新安装完整的 MusicDL 应用")
        }
        let proc = worker.process
        try LibraryStore.configureWorker(proc, root: projectRoot, arguments: arguments)
        let out = Pipe(), err = Pipe(), stdin = Pipe()
        proc.standardOutput = out
        proc.standardError = err
        proc.standardInput = stdin
        try worker.launch()
        // Drain both streams while stdin is written. Keep only the tail of diagnostic output.
        let diagnostics = Diagnostics()
        DispatchQueue.global().async {
            var tail = Data()
            while true {
                let bytes = err.fileHandleForReading.availableData
                if bytes.isEmpty { diagnostics.finish(tail); return }
                tail.append(bytes)
                if tail.count > 8192 { tail.removeFirst(tail.count - 8192) }
            }
        }
        DispatchQueue.global().async {
            let writer = stdin.fileHandleForWriting
            defer { try? writer.close() }
            if let input {
                _ = fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1)
                try? writer.write(contentsOf: input)
            }
        }
        var buffer = Data(), result = Data()
        var failure: String?
        func consume(_ line: Data) {
            guard let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else { return }
            onEvent?(obj)
            if obj["ok"] as? Bool == false || obj["event"] as? String == "error" {
                failure = obj["error"] as? String ?? "操作失败"
            } else if obj["ok"] as? Bool == true {
                result = line
            }
        }
        while true {
            let chunk = out.fileHandleForReading.availableData
            if chunk.isEmpty { break }
            // Search each chunk once. A large library report can span thousands of chunks.
            var start = chunk.startIndex
            for newline in chunk.indices where chunk[newline] == 10 {
                buffer.append(chunk[start..<newline])
                consume(buffer)
                buffer = Data()
                start = chunk.index(after: newline)
            }
            buffer.append(chunk[start...])
        }
        if !buffer.isEmpty { consume(buffer) }
        proc.waitUntilExit()
        diagnostics.ready.wait()
        if let failure { throw BridgeError.remoteError(failure) }
        guard proc.terminationStatus == 0, !result.isEmpty else {
            let message = String(decoding: diagnostics.data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            throw BridgeError.remoteError(message.isEmpty ? "Python 未返回结果 (\(proc.terminationStatus))" : message)
        }
        return result
    }

    enum BridgeError: LocalizedError {
        case invalidOutput
        case remoteError(String)

        var errorDescription: String? {
            switch self {
            case .invalidOutput: return "桥接输出格式无效"
            case .remoteError(let msg): return msg
            }
        }
    }
}
