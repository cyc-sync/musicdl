import Foundation

/// Runs short-lived Python subprocesses on demand for online search, download,
/// and library indexing. Exits immediately when done -> 0 MB resident Python.
final class DownloadBridge: @unchecked Sendable {
    let projectRoot: URL
    let musicDir: URL
    private let pythonURL: URL

    init(projectRoot: URL, musicDir: URL) {
        self.projectRoot = projectRoot
        self.musicDir = musicDir
        let venv = projectRoot.appendingPathComponent(".venv/bin/python")
        if FileManager.default.isExecutableFile(atPath: venv.path) {
            self.pythonURL = venv
        } else {
            self.pythonURL = URL(fileURLWithPath: "/opt/homebrew/bin/python3.12")
        }
    }

    func search(query: String, sources: String = "") async throws -> [SearchResultItem] {
        var args = ["-m", "musicdl_tool.native_bridge", "search", query]
        if !sources.isEmpty {
            args += ["--sources", sources]
        }
        let data = try await runPython(arguments: args, stdinData: nil)
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw BridgeError.invalidOutput
        }
        if (json["ok"] as? Bool) == false {
            throw BridgeError.remoteError((json["error"] as? String) ?? "搜索失败")
        }
        let rawItems = (json["items"] as? [[String: Any]]) ?? []
        return rawItems.compactMap { dict -> SearchResultItem? in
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
    }

    func download(item: SearchResultItem, subdir: String = "单曲") async throws -> String {
        let dest = subdir.isEmpty ? musicDir : musicDir.appendingPathComponent(subdir)
        let args = [
            "-m", "musicdl_tool.native_bridge",
            "download",
            "--dest-dir", dest.path,
            "--music-dir", musicDir.path,
        ]
        let data = try await runPython(arguments: args, stdinData: item.rawJSON.data(using: .utf8))
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw BridgeError.invalidOutput
        }
        if (json["ok"] as? Bool) == false {
            throw BridgeError.remoteError((json["error"] as? String) ?? "下载失败")
        }
        return (json["path"] as? String) ?? ""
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

    private func runPython(arguments: [String], stdinData: Data?) async throws -> Data {
        try await withCheckedThrowingContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let proc = Process()
                proc.executableURL = self.pythonURL
                proc.currentDirectoryURL = self.projectRoot
                proc.arguments = arguments
                var env = ProcessInfo.processInfo.environment
                env["PYTHONPATH"] = self.projectRoot.path
                proc.environment = env

                let outPipe = Pipe()
                let errPipe = Pipe()
                proc.standardOutput = outPipe
                proc.standardError = errPipe

                if let stdinData {
                    let inPipe = Pipe()
                    proc.standardInput = inPipe
                    inPipe.fileHandleForWriting.write(stdinData)
                    try? inPipe.fileHandleForWriting.close()
                }

                do {
                    try proc.run()
                    let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                    let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                    proc.waitUntilExit()
                    if proc.terminationStatus != 0 && outData.isEmpty {
                        let msg = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
                        cont.resume(throwing: BridgeError.remoteError(msg?.isEmpty == false ? msg! : "Python 退出码 \(proc.terminationStatus)"))
                        return
                    }
                    cont.resume(returning: outData)
                } catch {
                    cont.resume(throwing: error)
                }
            }
        }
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
