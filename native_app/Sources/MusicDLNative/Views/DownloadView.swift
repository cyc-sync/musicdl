import AppKit
import SwiftUI

// MARK: - Search & Download View (Source Filters + Batch Download + Live Progress + Lossless Check)

struct DownloadView: View {
    @EnvironmentObject var app: AppState
    @FocusState private var searchFocused: Bool

    var body: some View {
        VStack(spacing: 0) {
            VStack(spacing: 8) {
                HStack(spacing: 10) {
                    TextField("搜索歌名或歌手", text: $app.searchQuery)
                        .textFieldStyle(.roundedBorder)
                        .focused($searchFocused)
                        .onChange(of: app.searchFocusRequest, initial: true) { _, request in
                            if request > 0 { searchFocused = true }
                        }
                        .onSubmit { app.runOnlineSearch() }
                    Text("保存到").font(.caption).foregroundStyle(.secondary)
                    TextField("子目录", text: $app.downloadSubdir)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 96)
                        .help("保存到曲库下的子目录，默认「单曲」")
                    Button("搜索") { app.runOnlineSearch() }
                        .keyboardShortcut(.defaultAction)
                        .disabled(app.isSearching || app.searchQuery.trimmingCharacters(in: .whitespaces).isEmpty)
                }

                HStack(spacing: 8) {
                    Text(app.selectedSources.isEmpty ? "全部音源" : "音源").font(.caption).foregroundStyle(.secondary)
                    ForEach(DSPSettings.availableSources, id: \.id) { src in
                        let selected = app.selectedSources.contains(src.id)
                        Button { app.toggleSource(src.id) } label: {
                            if selected { Label(src.label, systemImage: "checkmark") }
                            else { Text(src.label) }
                        }
                        .controlSize(.small)
                        .buttonStyle(.bordered)
                        .tint(selected ? .accentColor : .secondary)
                    }
                    Spacer()
                    Toggle("下载后检查频谱", isOn: $app.verifyLosslessAfterDownload)
                        .toggleStyle(.checkbox)
                        .font(.caption)
                }
            }
            .padding(12)

            Divider()

            HSplitView {
                VStack(alignment: .leading, spacing: 0) {
                    HStack {
                        Text("搜索结果 (\(app.searchResults.count))").font(.headline)
                        Spacer()
                        if !app.selectedSearchIDs.isEmpty {
                            Button("批量下载选中 (\(app.selectedSearchIDs.count))") {
                                app.startBatchDownloadSelected()
                            }
                            .controlSize(.small)
                            .buttonStyle(.borderedProminent)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)

                    if app.isSearching {
                        ProgressView("正在多源搜索...")
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    } else if app.searchResults.isEmpty {
                        ContentUnavailableView("输入关键词搜索歌曲", systemImage: "magnifyingglass")
                    } else {
                        List(app.searchResults) { item in
                            HStack(spacing: 8) {
                                Button {
                                    app.toggleSearchSelection(item.id)
                                } label: {
                                    Image(systemName: app.selectedSearchIDs.contains(item.id) ? "checkmark.square.fill" : "square")
                                        .foregroundStyle(app.selectedSearchIDs.contains(item.id) ? Color.accentColor : Color.secondary)
                                }
                                .buttonStyle(.plain)

                                VStack(alignment: .leading, spacing: 2) {
                                    Text(item.title).lineLimit(1)
                                    Text("\(item.artist) · \(item.album)")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                                Spacer()
                                Text("\(item.source) · \(item.ext.uppercased().trimmingCharacters(in: CharacterSet(charactersIn: ".")))")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                if item.sizeMB > 0 {
                                    Text(String(format: "%.1f MB", item.sizeMB))
                                        .font(.caption2.monospacedDigit())
                                        .foregroundStyle(.secondary)
                                }
                                Button("下载") { app.startDownload(item) }
                                    .controlSize(.small)
                            }
                        }
                    }
                }
                .frame(minWidth: 345)

                VStack(alignment: .leading, spacing: 0) {
                    HStack {
                        Text("下载任务").font(.headline)
                        Text("\(app.activeDownloadCount) 进行中").font(.caption).foregroundStyle(.secondary)
                        Spacer()
                        Button("清理已结束") { app.clearFinishedDownloads() }
                            .controlSize(.small).disabled(app.downloadJobs.isEmpty)
                            .help("仅移除已完成和已取消的任务记录，保留文件")
                    }.padding(.horizontal, 12).padding(.vertical, 8)
                    if app.downloadJobs.isEmpty {
                        ContentUnavailableView("暂无下载任务", systemImage: "arrow.down.circle")
                    } else {
                        List(app.downloadJobs) { job in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(job.title).lineLimit(1)
                                    Spacer()
                                    Text(job.source).font(.caption2).foregroundStyle(.secondary)
                                    Group {
                                        switch job.status {
                                        case .queued, .downloading:
                                            Button("暂停") { app.setJob(job.id, to: .paused) }
                                            Button("取消") { app.setJob(job.id, to: .cancelled) }
                                        case .paused:
                                            Button("继续") { app.setJob(job.id, to: .queued) }
                                            Button("取消") { app.setJob(job.id, to: .cancelled) }
                                        case .failed:
                                            Button("重试") { app.setJob(job.id, to: .queued) }
                                        default: EmptyView()
                                        }
                                    }.buttonStyle(.borderless).controlSize(.small)
                                }
                                switch job.status {
                                case .queued: Text("等待下载")
                                case .paused: Text("已暂停")
                                case .cancelled: Text("已取消")
                                case .saving: Text("正在保存并入库")
                                case .downloading(let pct):
                                    HStack(spacing: 6) {
                                        ProgressView(value: Double(pct), total: 100)
                                        Text("\(pct)%").font(.caption2.monospacedDigit()).frame(width: 32, alignment: .trailing)
                                    }
                                case .verifying:
                                    HStack(spacing: 6) {
                                        ProgressView().controlSize(.mini)
                                        Text("频谱复核无损中...").font(.caption2).foregroundStyle(.secondary)
                                    }
                                case .done(let fname, let verdict):
                                    HStack(spacing: 6) {
                                        Label(fname, systemImage: "checkmark.circle.fill")
                                            .font(.caption2)
                                            .foregroundStyle(.green)
                                            .lineLimit(1)
                                        if let v = verdict, !v.isEmpty {
                                            Text(v == "likely_lossless" ? "可能无损" : "需复核")
                                                .font(.caption2)
                                                .padding(.horizontal, 5)
                                                .padding(.vertical, 1)
                                                .background((v.contains("fake") || v.contains("suspect") ? Color.orange : Color.green).opacity(0.2), in: Capsule())
                                        }
                                    }
                                    if !job.warnings.isEmpty {
                                        Text(job.warnings.joined(separator: " / ")).font(.caption).foregroundStyle(.orange)
                                    }
                                case .failed(let err):
                                    Text(err)
                                        .font(.caption2)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                            .padding(.vertical, 2)
                        }
                    }
                }
                .frame(minWidth: 242, idealWidth: 310)
            }
        }
    }
}
