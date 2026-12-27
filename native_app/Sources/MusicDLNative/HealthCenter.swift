import SwiftUI
import AppKit

struct HealthSummary: Decodable, Identifiable {
    let id, date: String
    let deep: Bool
    let count, cached, total, redundant, flagged: Int

    var label: String {
        let time = date.prefix(19).replacingOccurrences(of: "T", with: " ")
        return time + (deep ? " · 深度" : " · 快速") + " · " + String(count) + " 首"
    }
}

struct HealthFinding: Decodable, Identifiable {
    let id = UUID()
    let kind, title, detail: String
    let files: [String]
    let size: Int
    let review: Bool
    enum CodingKeys: String, CodingKey { case kind, title, detail, files, size, review }
}

struct HealthReport: Decodable {
    struct Format: Decodable {
        let name: String
        let count, bytes: Int
    }
    let summary: HealthSummary
    let formats: [Format]
    let findings: [HealthFinding]
}

struct TagChange: Decodable, Identifiable {
    let id, date, file: String
    let fields: [String]
    let diff: [String: [String]]?
    let undo, committed: Bool
}

struct HealthResponse: Decodable {
    let reports: [HealthSummary]?
    let report: HealthReport?
    let changes: [TagChange]?
    let tags: [String: String]?
    let stamp, message: String?
}

struct HealthRequest: Encodable {
    let action: String
    var id: String?
    var file: String?
    var deep: Bool?
    var force: Bool?
    var stamp: String?
    var updates: [String: String]?
}

extension DownloadBridge {
    func health(_ request: HealthRequest, progress: @escaping @Sendable (Int, Int, String) -> Void) async throws -> HealthResponse {
        let data = try await runPython(arguments: ["-m", "musicdl_tool.native_bridge", "health", "--music-dir", musicDir.path],
                                       stdinData: JSONEncoder().encode(request)) { event in
            if let current = event["current"] as? Int, let total = event["total"] as? Int {
                progress(current, total, event["file"] as? String ?? "")
            }
        }
        return try JSONDecoder().decode(HealthResponse.self, from: data)
    }
}

final class TagDraft: ObservableObject, Identifiable {
    static let keys = ["title", "artist", "album", "albumartist", "date", "tracknumber", "discnumber", "genre"]
    static let names = ["标题", "歌手", "专辑", "专辑艺人", "年份", "曲序", "碟号", "流派"]
    let file, stamp: String
    let original: [String: String]
    @Published var values: [String: String]

    init(file: String, stamp: String, tags: [String: String]) {
        self.file = file
        self.stamp = stamp
        self.original = tags
        self.values = tags
    }

    var changes: [String: String] { values.filter { original[$0.key] != $0.value } }
}

@MainActor
final class HealthCenter: ObservableObject {
    @Published var reports: [HealthSummary] = []
    @Published var report: HealthReport?
    @Published var changes: [TagChange] = []
    @Published var draft: TagDraft?
    @Published var rollback: TagChange?
    @Published var action = ""
    @Published var message = ""
    @Published var failed = false
    @Published var fraction = 0.0
    @Published var current = ""
    @Published var category = "review" { didSet { filterResults() } }
    @Published var query = "" { didSet { filterResults() } }
    @Published var filtered: [HealthFinding] = []
    private var task: Task<Void, Never>?
    private var loaded = false
    var busy: Bool { !action.isEmpty }

    func load(_ app: AppState) {
        if !loaded && !busy { run(HealthRequest(action: "list"), app) }
    }

    private func filterResults() {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines)
        filtered = report?.findings.filter { item in
            guard category == "all" || (category == "review" && item.review) || item.kind == category else { return false }
            return needle.isEmpty || item.title.localizedCaseInsensitiveContains(needle)
                || item.detail.localizedCaseInsensitiveContains(needle)
                || item.files.contains { $0.localizedCaseInsensitiveContains(needle) }
        } ?? []
    }

    func cancelScan() {
        if action == "scan" { task?.cancel() }
    }

    func run(_ request: HealthRequest, _ app: AppState) {
        guard !busy else { return }
        action = request.action
        message = ""
        failed = false
        current = "正在枚举文件…"
        fraction = 0
        task = Task { [self] in
            defer { action = ""; task = nil }
            do {
                let result = try await app.bridge.health(request) { [weak self] n, total, file in
                    Task { @MainActor in
                        self?.fraction = Double(n) / Double(max(1, total))
                        self?.current = "\(n) / \(total) · \(file)"
                    }
                }
                try Task.checkCancellation()
                if let list = result.reports { reports = list }
                if let history = result.changes { changes = history }
                if request.action == "list" { loaded = true }
                if let tags = result.tags, let stamp = result.stamp, let file = request.file {
                    draft = TagDraft(file: file, stamp: stamp, tags: tags)
                }
                var chosen = result.report
                if request.action == "list", let latest = reports.first {
                    chosen = try await app.bridge.health(HealthRequest(action: "report", id: latest.id)) { _, _, _ in }.report
                }
                if let chosen {
                    report = chosen
                    query = ""
                    category = "review"
                }
                if let text = result.message {
                    draft = nil
                    message = text + "。报告为检测时的快照，请重新体检以更新结果。"
                    _ = await app.reloadLibrary()
                }
            } catch {
                failed = !Task.isCancelled
                message = Task.isCancelled ? "已停止，保留上次报告和已完成的分析缓存。" : error.localizedDescription
            }
        }
    }
}
