import AppKit
import SwiftUI

// MARK: - Track List View (Virtualizing SwiftUI List + ScrollViewReader + Reorder)

struct TrackListView: View {
    @EnvironmentObject var app: AppState
    let title: String
    let tracks: [Track]
    let playlistID: String?
    let showSearchAndSort: Bool
    let allowReorder: Bool
    @FocusState private var searching: Bool

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.title.bold()).lineLimit(1).truncationMode(.tail)
                    Text("\(tracks.count) 首曲目" + (app.isVolumeAvailable ? "" : " · 外置曲库未挂载"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if showSearchAndSort {
                    HStack(spacing: 6) {
                        Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                        TextField("歌曲、歌手或专辑", text: $app.libraryFilter)
                            .textFieldStyle(.plain).focused($searching)
                        if !app.libraryFilter.isEmpty {
                            Button { app.libraryFilter = "" } label: { Image(systemName: "xmark.circle.fill") }
                                .buttonStyle(.plain).foregroundStyle(.secondary).accessibilityLabel("清除搜索")
                        }
                    }
                    .frame(minWidth: 134, idealWidth: 190, maxWidth: 260)
                    .padding(.horizontal, 9).padding(.vertical, 6)
                    .background(.quaternary.opacity(0.65), in: RoundedRectangle(cornerRadius: 8))
                    .onChange(of: app.searchFocusRequest, initial: true) { _, request in
                        if request > 0 && app.selection == .library { searching = true }
                    }
                    Menu {
                        Picker("排序依据", selection: $app.sortKey) {
                            ForEach(TrackSortKey.allCases, id: \.self) { key in Text(key.rawValue).tag(key) }
                        }
                        Divider()
                        Picker("顺序", selection: $app.sortAscending) {
                            Text("升序").tag(true)
                            Text("降序").tag(false)
                        }
                    } label: {
                        Label(app.sortKey.rawValue, systemImage: app.sortAscending ? "arrow.up" : "arrow.down")
                    }.fixedSize().help("调整排序")
                }

                if app.selection == .history && !app.recentFiles.isEmpty {
                    Button("清空记录") { app.clearHistory() }
                }
                if app.currentTrack != nil {
                    Button {
                        app.locateCurrentTrack()
                    } label: {
                        Image(systemName: "scope")
                    }
                    .help("定位正在播放的曲目")
                }

                Button {
                    if let first = tracks.first {
                        app.playTrack(first, inList: tracks, playlistID: playlistID)
                    }
                } label: {
                    Label("播放全部", systemImage: "play.fill")
                }
                .buttonStyle(.borderedProminent)
                .disabled(tracks.isEmpty || !app.isVolumeAvailable)

                if showSearchAndSort {
                    Button {
                        app.syncLibraryFromDisk()
                    } label: {
                        if app.isSyncingLibrary { ProgressView().controlSize(.small) }
                        else { Image(systemName: "arrow.clockwise") }
                    }
                    .disabled(app.isSyncingLibrary)
                    .help("增量扫描本地曲库")
                }
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 12)

            Divider()

            if tracks.isEmpty {
                ContentUnavailableView(
                    showSearchAndSort && !app.libraryFilter.isEmpty ? "没有匹配结果" : "暂无曲目",
                    systemImage: "music.note",
                    description: Text(!app.isVolumeAvailable ? "请连接曲库所在磁盘" : showSearchAndSort
                        ? (app.libraryFilter.isEmpty ? "点击右上角刷新按钮扫描本地曲库" : "请更换关键词或清除搜索")
                        : "该列表中还没有歌曲")
                )
            } else {
                ScrollViewReader { proxy in
                    List {
                        ForEach(tracks.indices, id: \.self) { index in
                            let track = tracks[index]
                            TrackRowView(
                                track: track,
                                isCurrent: app.currentTrack?.file == track.file,
                                isPlaying: app.isPlaying && app.currentTrack?.file == track.file,
                                isFavorite: app.isFavorite(track),
                                onPlay: { app.playTrack(track, inList: tracks, playlistID: playlistID, queuePosition: index) },
                                onToggleFavorite: { app.toggleFavorite(track) }
                            )
                            .id(track.file)
                            .contextMenu {
                                Button("播放") { app.playTrack(track, inList: tracks, playlistID: playlistID, queuePosition: index) }
                                Button("下一首播放") { app.playNextInsert(track) }
                                Divider()
                                Button(app.isFavorite(track) ? "取消喜欢" : "添加到我喜欢") {
                                    app.toggleFavorite(track)
                                }
                                Menu("添加到歌单") {
                                    ForEach(app.playlistsData.playlists) { pl in
                                        Button(pl.name) { app.addTrack(track, toPlaylistID: pl.id) }
                                    }
                                }
                                if let pid = playlistID {
                                    Divider()
                                    Button("从当前歌单移除", role: .destructive) {
                                        app.removeTrack(track, fromPlaylistID: pid)
                                    }
                                }
                            }
                        }
                        .onMove { src, dst in
                            if allowReorder, let pid = playlistID {
                                app.movePlaylistTracks(playlistID: pid, from: src, to: dst)
                            }
                        }
                    }
                    .listStyle(.inset(alternatesRowBackgrounds: true))
                    .onChange(of: app.scrollTargetFile) { _, target in
                        if let target {
                            withAnimation {
                                proxy.scrollTo(target, anchor: .center)
                            }
                        }
                    }
                }
            }
        }
    }
}

struct TrackRowView: View {
    @EnvironmentObject var app: AppState
    let track: Track
    let isCurrent: Bool
    let isPlaying: Bool
    let isFavorite: Bool
    let onPlay: () -> Void
    let onToggleFavorite: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            ZStack {
                if track.hasCover && app.isVolumeAvailable {
                    AlbumThumbnail(store: app.store, file: track.file, revision: app.libraryRevision)
                } else {
                    RoundedRectangle(cornerRadius: 6).fill(Color.accentColor.opacity(0.09))
                    Image(systemName: "music.note").foregroundStyle(Color.accentColor)
                }
                if isCurrent {
                    Color.black.opacity(0.48)
                    Image(systemName: isPlaying ? "waveform" : "pause.fill").foregroundStyle(.white)
                }
            }
            .frame(width: 36, height: 36)
            .clipShape(RoundedRectangle(cornerRadius: 6))

            VStack(alignment: .leading, spacing: 2) {
                Text(track.displayTitle)
                    .fontWeight(isCurrent ? .semibold : .regular)
                    .foregroundStyle(isCurrent ? Color.accentColor : Color.primary)
                    .lineLimit(1)
                Text(track.album.isEmpty ? track.displayArtist : "\(track.displayArtist) — \(track.album)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }

            Spacer()

            ViewThatFits(in: .horizontal) {
                Text(track.formatBadge).fixedSize()
                Text(track.ext.uppercased().replacingOccurrences(of: ".", with: ""))
            }
                .font(.caption2.monospacedDigit())
                .foregroundStyle(track.isHiRes ? Color.accentColor : Color.secondary)
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(.quaternary, in: RoundedRectangle(cornerRadius: 4))

            Button(action: onToggleFavorite) {
                Image(systemName: isFavorite ? "heart.fill" : "heart")
                    .foregroundStyle(isFavorite ? .red : .secondary)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(isFavorite ? "取消喜欢" : "添加到我喜欢")

            Text(track.durationText)
                .font(.caption.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(width: 44, alignment: .trailing)
        }
        .contentShape(Rectangle())
        .onTapGesture(count: 2, perform: onPlay)
        .padding(.vertical, 3)
        .listRowBackground(isCurrent ? Color.accentColor.opacity(0.10) : Color.clear)
    }
}
