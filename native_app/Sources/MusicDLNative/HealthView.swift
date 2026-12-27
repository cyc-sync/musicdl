import AppKit
import SwiftUI

private func storageText(_ bytes: Int) -> String {
    ByteCountFormatter.string(fromByteCount: Int64(bytes), countStyle: .file)
}

struct HealthView: View {
    @EnvironmentObject var app: AppState
    @ObservedObject var model: HealthCenter

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Text("曲库体检").font(.title2.bold())
                Spacer()
                Menu("历史报告") {
                    ForEach(model.reports) { item in
                        Button(item.label) { model.run(HealthRequest(action: "report", id: item.id), app) }
                    }
                }
                .fixedSize().disabled(model.reports.isEmpty || model.busy)
                if model.action == "scan" {
                    Button("停止体检") { model.cancelScan() }
                } else {
                    Button("快速体检") { scan(false) }
                        .disabled(model.busy || !app.isVolumeAvailable)
                    Menu {
                        Button("使用已有缓存") { scan(true) }
                        Button("重新分析全部文件") { scan(true, force: true) }
                    } label: {
                        Text("深度体检")
                    } primaryAction: { scan(true) }
                    .menuStyle(.button).buttonStyle(.borderedProminent).fixedSize()
                    .disabled(model.busy || !app.isVolumeAvailable)
                }
            }
            if !app.isVolumeAvailable {
                Label("曲库未连接，仍可查看历史报告", systemImage: "externaldrive.badge.exclamationmark")
                    .foregroundStyle(.orange)
            }
            if model.action == "scan" {
                ProgressView(value: model.fraction)
                Text(model.current).lineLimit(1).truncationMode(.middle).font(.caption.monospacedDigit())
            } else if model.busy {
                ProgressView("正在处理…").controlSize(.small)
            }
            if !model.message.isEmpty {
                Text(model.message).font(.callout).foregroundStyle(model.failed ? Color.red : Color.secondary)
                    .textSelection(.enabled)
            }
            if let report = model.report {
                overview(report)
            } else if !model.busy {
                Text("快速体检检查标签、专辑曲序、文件时长和格式占用。深度体检还会完整解码，计算音频指纹、频谱和重复文件占用，首次运行可能较久。")
                    .foregroundStyle(.secondary)
            }
            Divider()
            HStack {
                Picker("类别", selection: $model.category) {
                    Text("需复核").tag("review")
                    Text("全部记录").tag("all")
                    Text("音质分析").tag("quality")
                    Text("重复文件与指纹").tag("duplicate")
                    Text("同名与版本").tag("version")
                    Text("标签").tag("tags")
                    Text("专辑完整性").tag("album")
                    Text("文件健康").tag("file")
                    Text("修改与回滚").tag("changes")
                }
                .labelsHidden().frame(width: 154)
                if model.category != "changes" {
                    Text("\(model.filtered.count) 项").foregroundStyle(.secondary)
                    Spacer()
                    TextField("搜索文件、专辑或问题", text: $model.query)
                        .textFieldStyle(.roundedBorder).frame(maxWidth: 250)
                } else {
                    Text("回滚会先备份当前文件。文件有其他改动时停止回滚。").font(.caption)
                }
            }
            if model.category == "changes" {
                changeList
            } else if model.filtered.isEmpty {
                ContentUnavailableView(model.report == nil ? "尚无报告" : "当前筛选下没有记录",
                                       systemImage: "waveform.path.ecg",
                                       description: Text(model.report?.summary.deep == false ? "音频指纹、完整解码和频谱分析需要深度体检。" : "体检不会自动修改或删除歌曲。"))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                List(model.filtered) { item in
                    HealthRow(item: item, model: model)
                }.listStyle(.inset)
            }
            Text("检测只读 · 最近 10 份报告保存在本机 · 频谱与指纹仅供复核，不会自动删除歌曲")
                .font(.caption).foregroundStyle(.secondary)
        }
        .padding(18)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        .onAppear { model.load(app) }
        .sheet(item: $model.draft) { draft in
            TagEditor(draft: draft, model: model).environmentObject(app)
        }
        .alert("恢复修改前的文件？", isPresented: Binding(
            get: { model.rollback != nil }, set: { if !$0 { model.rollback = nil } }
        ), presenting: model.rollback) { change in
            Button("取消", role: .cancel) {}
            Button("备份并恢复") { model.run(HealthRequest(action: "undo", id: change.id), app) }
        } message: { change in
            Text(change.file + "\n会先校验当前文件和备份，再恢复这次操作前的完整文件。")
        }
    }

    private func scan(_ deep: Bool, force: Bool = false) {
        model.run(HealthRequest(action: "scan", deep: deep, force: force), app)
    }

    private func overview(_ report: HealthReport) -> some View {
        let summary = report.summary
        return VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text(summary.label)
                Spacer()
                if summary.deep { Text("复用缓存 \(summary.cached) 首") }
            }.font(.caption).foregroundStyle(.secondary)
            HStack(spacing: 18) {
                metric("曲库占用", storageText(summary.total))
                metric("需复核曲目", "\(summary.flagged) 首")
                metric("重复文件占用", summary.deep ? storageText(summary.redundant) : "待深度体检")
            }
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 14) {
                    ForEach(report.formats, id: \.name) { fmt in
                        Text("\(fmt.name)  \(fmt.count) 首 · \(storageText(fmt.bytes))")
                            .font(.caption.monospacedDigit())
                    }
                }
            }
            Text(summary.deep ? "指纹比较前 90 秒，空间仅统计内容完全相同的独立副本。证据强度表示多段频谱的一致性。" : "深度体检将完整解码并检查频谱、指纹与完全相同的文件。")
                .font(.caption).foregroundStyle(.secondary)
        }
    }

    private func metric(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.caption).foregroundStyle(.secondary)
            Text(value).font(.title3.weight(.semibold)).monospacedDigit()
        }.frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder private var changeList: some View {
        if model.changes.isEmpty {
            ContentUnavailableView("暂无修改记录", systemImage: "clock.arrow.circlepath")
        } else {
            List(model.changes) { change in
                HStack {
                    VStack(alignment: .leading, spacing: 5) {
                        Text(change.file).lineLimit(1).truncationMode(.middle)
                        Text(String(change.date.prefix(19)) + (change.undo ? " · 回滚" : " · 编辑") +
                             (change.committed ? "" : " · 未确认完成"))
                            .font(.caption).foregroundStyle(.secondary)
                        ForEach(change.fields, id: \.self) { key in
                            let name = TagDraft.keys.firstIndex(of: key).map { TagDraft.names[$0] } ?? key
                            if let values = change.diff?[key], values.count == 2 {
                                let before = values[0].isEmpty ? "空" : values[0]
                                let after = values[1].isEmpty ? "空" : values[1]
                                Text(name + " · " + before + " → " + after).font(.caption).textSelection(.enabled)
                            } else {
                                Text(name).font(.caption)
                            }
                        }
                    }
                    Spacer()
                    Button("回滚") { model.rollback = change }
                        .disabled(model.busy || !app.isVolumeAvailable || app.currentTrack?.file == change.file && app.isPlaying)
                }.padding(.vertical, 4)
            }
        }
    }
}

private struct HealthRow: View {
    @EnvironmentObject var app: AppState
    let item: HealthFinding
    @ObservedObject var model: HealthCenter

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            HStack {
                Image(systemName: item.review ? "exclamationmark.circle" : "info.circle")
                    .foregroundStyle(item.review ? Color.orange : Color.secondary)
                Text(item.title).font(.headline)
                if item.size > 0 { Text(storageText(item.size)).foregroundStyle(.secondary) }
            }
            Text(item.detail).font(.callout).foregroundStyle(.secondary).textSelection(.enabled)
            if item.files.count == 1, let file = item.files.first {
                actions(file)
            } else {
                DisclosureGroup("查看 \(item.files.count) 个文件") {
                    ForEach(item.files, id: \.self) { file in actions(file) }
                }
            }
        }.padding(.vertical, 6)
    }

    private func actions(_ file: String) -> some View {
        HStack {
            Text(file).lineLimit(1).truncationMode(.middle).help(file).textSelection(.enabled)
            Spacer()
            if let track = app.tracksByFile[file] {
                Button("试听") { app.playTrack(track, inList: [track]) }
            }
            Button("定位") {
                if let url = app.store.resolveAudioURL(for: file) {
                    NSWorkspace.shared.activateFileViewerSelecting([url])
                } else { app.showStatus("文件已移动或不在曲库中") }
            }
            Button("编辑标签") { model.run(HealthRequest(action: "inspect", file: file), app) }
                .disabled(model.busy || app.currentTrack?.file == file && app.isPlaying)
        }
        .font(.caption).buttonStyle(.borderless).disabled(!app.isVolumeAvailable)
    }
}

private struct TagEditor: View {
    @EnvironmentObject var app: AppState
    @ObservedObject var draft: TagDraft
    @ObservedObject var model: HealthCenter

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("编辑标签").font(.title2.bold())
            Text(draft.file).foregroundStyle(.secondary).lineLimit(2)
            Grid(alignment: .leading, horizontalSpacing: 12, verticalSpacing: 9) {
                ForEach(TagDraft.keys.indices, id: \.self) { i in
                    let key = TagDraft.keys[i]
                    GridRow {
                        Text(TagDraft.names[i])
                        TextField(TagDraft.names[i], text: Binding(
                            get: { draft.values[key] ?? "" }, set: { draft.values[key] = $0 }
                        )).textFieldStyle(.roundedBorder)
                        Text(draft.changes[key] == nil ? "" : "原值 · " + (draft.original[key] ?? ""))
                            .font(.caption).lineLimit(1).frame(width: 135, alignment: .leading)
                    }
                }
            }.disabled(model.busy)
            Text("先保存完整文件备份。留空会清除对应标签，可在「修改与回滚」中恢复。")
                .font(.caption).foregroundStyle(.secondary)
            if model.failed { Text(model.message).foregroundStyle(.red) }
            HStack {
                Spacer()
                Button("取消") { model.draft = nil }.disabled(model.busy)
                Button("备份并保存") {
                    model.run(HealthRequest(action: "edit", file: draft.file, stamp: draft.stamp,
                                            updates: draft.changes), app)
                }
                .buttonStyle(.borderedProminent)
                .disabled(model.busy || draft.changes.isEmpty || !app.isVolumeAvailable ||
                          app.currentTrack?.file == draft.file && app.isPlaying)
            }
        }.padding(22).frame(width: 550).interactiveDismissDisabled(model.busy)
    }
}
