import AppKit
import SwiftUI

struct MainWindowView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                NavigationSplitView {
                    sidebar
                } detail: {
                    detailContent
                }
                if app.showQueueDrawer {
                    Divider()
                    QueueDrawerView()
                        .frame(width: 280)
                }
            }
            Divider()
            PlayerBarView()
        }
        .frame(minWidth: 960, minHeight: 600)
        .overlay(alignment: .top) {
            if let msg = app.statusMessage {
                Text(msg)
                    .font(.callout)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)
                    .background(.regularMaterial, in: Capsule())
                    .shadow(radius: 4)
                    .padding(.top, 10)
                    .transition(.opacity)
            }
        }
        .sheet(isPresented: $app.showNewPlaylistSheet) {
            VStack(spacing: 16) {
                Text("新建歌单").font(.headline)
                TextField("输入歌单名称", text: $app.newPlaylistName)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 260)
                    .onSubmit(submitNewPlaylist)
                HStack {
                    Button("取消") { app.showNewPlaylistSheet = false }
                    Button("创建", action: submitNewPlaylist)
                        .keyboardShortcut(.defaultAction)
                        .disabled(app.newPlaylistName.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .padding(20)
        }
        .sheet(isPresented: Binding(
            get: { app.renamingPlaylistID != nil },
            set: { if !$0 { app.renamingPlaylistID = nil } }
        )) {
            VStack(spacing: 16) {
                Text("重命名歌单").font(.headline)
                TextField("输入新名称", text: $app.renamePlaylistName)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 260)
                    .onSubmit(submitRenamePlaylist)
                HStack {
                    Button("取消") { app.renamingPlaylistID = nil }
                    Button("保存", action: submitRenamePlaylist)
                        .keyboardShortcut(.defaultAction)
                        .disabled(app.renamePlaylistName.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .padding(20)
        }
    }

    private func submitNewPlaylist() {
        app.createPlaylist(name: app.newPlaylistName)
        app.newPlaylistName = ""
        app.showNewPlaylistSheet = false
    }

    private func submitRenamePlaylist() {
        if let pid = app.renamingPlaylistID {
            app.renamePlaylist(id: pid, newName: app.renamePlaylistName)
        }
        app.renamingPlaylistID = nil
        app.renamePlaylistName = ""
    }

    private var sidebar: some View {
        List(selection: $app.selection) {
            Section("音乐") {
                Label("本地曲库 (\(app.tracks.count))", systemImage: "music.note.list")
                    .tag(SidebarDestination.library)
                Label("专辑 (\(app.albums.count))", systemImage: "square.stack")
                    .tag(SidebarDestination.albums)
                Label("歌手 (\(app.artists.count))", systemImage: "person.2")
                    .tag(SidebarDestination.artists)
                Label("我喜欢 (\(app.playlistsData.favorites.count))", systemImage: "heart.fill")
                    .tag(SidebarDestination.favorites)
                Label("搜歌与下载", systemImage: "arrow.down.circle")
                    .tag(SidebarDestination.downloads)
                Label("DSP 与音频", systemImage: "slider.vertical.3")
                    .tag(SidebarDestination.dsp)
            }

            Section("智能歌单") {
                ForEach(SmartPlaylistKind.allCases, id: \.self) { kind in
                    Label(kind.title, systemImage: kind.symbolName)
                        .tag(SidebarDestination.smart(kind))
                }
            }

            Section {
                ForEach(app.playlistsData.playlists) { pl in
                    Label("\(pl.name) (\(pl.tracks.count))", systemImage: "text.badge.plus")
                        .tag(SidebarDestination.playlist(pl.id))
                        .contextMenu {
                            Button("重命名歌单") {
                                app.renamingPlaylistID = pl.id
                                app.renamePlaylistName = pl.name
                            }
                            Divider()
                            Button("删除歌单", role: .destructive) {
                                app.deletePlaylist(id: pl.id)
                            }
                        }
                }
            } header: {
                HStack(spacing: 6) {
                    Text("歌单")
                    Spacer()
                    Menu {
                        Button("新建空白歌单") { app.showNewPlaylistSheet = true }
                        Button("导入 .m3u / .m3u8 歌单") { app.importM3UWithPanel() }
                        Button("同步 foobar2000 歌单") { app.importFoobarPlaylists() }
                    } label: {
                        Image(systemName: "plus")
                    }
                    .menuStyle(.borderlessButton)
                    .frame(width: 22)
                    .help("新建或导入歌单")
                }
            }
        }
        .listStyle(.sidebar)
        .navigationSplitViewColumnWidth(min: 200, ideal: 230, max: 280)
    }

    @ViewBuilder
    private var detailContent: some View {
        switch app.selection ?? .library {
        case .library:
            TrackListView(
                title: "本地曲库",
                tracks: app.filteredLibraryTracks,
                playlistID: nil,
                showSearchAndSort: true,
                allowReorder: false
            )
        case .albums:
            AlbumsView()
        case .artists:
            ArtistsView()
        case .favorites:
            TrackListView(
                title: "我喜欢的音乐",
                tracks: app.favoriteTracks,
                playlistID: nil,
                showSearchAndSort: false,
                allowReorder: false
            )
        case .smart(let kind):
            TrackListView(
                title: kind.title,
                tracks: app.smartPlaylistTracks(kind),
                playlistID: nil,
                showSearchAndSort: false,
                allowReorder: false
            )
        case .playlist(let id):
            let name = app.playlistsData.playlists.first(where: { $0.id == id })?.name ?? "歌单"
            TrackListView(
                title: name,
                tracks: app.tracks(forPlaylistID: id),
                playlistID: id,
                showSearchAndSort: false,
                allowReorder: true
            )
        case .downloads:
            DownloadView()
        case .dsp:
            DSPSettingsView()
        }
    }
}

// MARK: - Track List View (Virtualizing SwiftUI List + ScrollViewReader + Reorder)

struct TrackListView: View {
    @EnvironmentObject var app: AppState
    let title: String
    let tracks: [Track]
    let playlistID: String?
    let showSearchAndSort: Bool
    let allowReorder: Bool

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.title2.bold())
                    Text("\(tracks.count) 首曲目" + (app.isVolumeAvailable ? "" : " · 外置曲库未挂载"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if showSearchAndSort {
                    TextField("筛选歌名 / 歌手 / 专辑", text: $app.libraryFilter)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 210)

                    Picker("排序", selection: $app.sortKey) {
                        ForEach(TrackSortKey.allCases, id: \.self) { k in
                            Text(k.rawValue).tag(k)
                        }
                    }
                    .labelsHidden()
                    .frame(width: 96)

                    Button {
                        app.sortAscending.toggle()
                    } label: {
                        Image(systemName: app.sortAscending ? "arrow.up" : "arrow.down")
                    }
                    .help(app.sortAscending ? "升序" : "降序")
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
                .disabled(tracks.isEmpty)

                if showSearchAndSort {
                    Button {
                        app.syncLibraryFromDisk()
                    } label: {
                        Image(systemName: "arrow.clockwise")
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
                    "暂无曲目",
                    systemImage: "music.note",
                    description: Text(showSearchAndSort ? "未匹配到符合条件的本地歌曲" : "该列表中还没有歌曲")
                )
            } else {
                ScrollViewReader { proxy in
                    List {
                        ForEach(tracks) { track in
                            TrackRowView(
                                track: track,
                                isCurrent: app.currentTrack?.file == track.file,
                                isPlaying: app.isPlaying && app.currentTrack?.file == track.file,
                                isFavorite: app.isFavorite(track),
                                onPlay: { app.playTrack(track, inList: tracks, playlistID: playlistID) },
                                onToggleFavorite: { app.toggleFavorite(track) }
                            )
                            .id(track.file)
                            .contextMenu {
                                Button("播放") { app.playTrack(track, inList: tracks, playlistID: playlistID) }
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
    let track: Track
    let isCurrent: Bool
    let isPlaying: Bool
    let isFavorite: Bool
    let onPlay: () -> Void
    let onToggleFavorite: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: isPlaying ? "waveform" : (isCurrent ? "pause.fill" : "music.note"))
                .foregroundStyle(isCurrent ? Color.accentColor : Color.secondary)
                .frame(width: 18)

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

            Text(track.formatBadge)
                .font(.caption2.monospacedDigit())
                .foregroundStyle(.secondary)
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(.quaternary, in: RoundedRectangle(cornerRadius: 4))

            Button(action: onToggleFavorite) {
                Image(systemName: isFavorite ? "heart.fill" : "heart")
                    .foregroundStyle(isFavorite ? .red : .secondary)
            }
            .buttonStyle(.plain)

            Text(track.durationText)
                .font(.caption.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(width: 44, alignment: .trailing)
        }
        .contentShape(Rectangle())
        .onTapGesture(count: 2, perform: onPlay)
    }
}

// MARK: - Albums Grid & Detail View

struct AlbumsView: View {
    @EnvironmentObject var app: AppState

    private let columns = [GridItem(.adaptive(minimum: 145, maximum: 185), spacing: 16)]

    var body: some View {
        if let name = app.selectedAlbumName,
           let album = app.albums.first(where: { $0.name == name }) {
            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Button {
                        app.selectedAlbumName = nil
                    } label: {
                        Label("返回专辑墙", systemImage: "chevron.left")
                    }
                    Spacer()
                }
                .padding(.horizontal, 16)
                .padding(.top, 10)

                TrackListView(
                    title: "\(album.name) — \(album.artist)",
                    tracks: album.tracks,
                    playlistID: nil,
                    showSearchAndSort: false,
                    allowReorder: false
                )
            }
        } else {
            VStack(spacing: 0) {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("专辑").font(.title2.bold())
                        Text("\(app.albums.count) 张专辑").font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                Divider()

                ScrollView {
                    LazyVGrid(columns: columns, spacing: 18) {
                        ForEach(app.albums) { album in
                            VStack(alignment: .leading, spacing: 6) {
                                ZStack {
                                    RoundedRectangle(cornerRadius: 8).fill(.quaternary)
                                    if let img = app.albumCovers[album.sampleCoverFile] {
                                        Image(nsImage: img)
                                            .resizable()
                                            .aspectRatio(contentMode: .fill)
                                    } else {
                                        Image(systemName: "opticaldisc")
                                            .font(.largeTitle)
                                            .foregroundStyle(.secondary)
                                    }
                                }
                                .frame(height: 145)
                                .clipShape(RoundedRectangle(cornerRadius: 8))
                                .onAppear {
                                    app.loadAlbumCoverIfNeeded(file: album.sampleCoverFile)
                                }

                                Text(album.name)
                                    .font(.subheadline.weight(.medium))
                                    .lineLimit(1)
                                Text("\(album.artist) · \(album.trackCount) 首")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                            }
                            .contentShape(Rectangle())
                            .onTapGesture {
                                app.selectedAlbumName = album.name
                            }
                        }
                    }
                    .padding(16)
                }
            }
        }
    }
}

// MARK: - Artists Split View

struct ArtistsView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        HSplitView {
            VStack(alignment: .leading, spacing: 0) {
                Text("歌手 (\(app.artists.count))")
                    .font(.headline)
                    .padding(.horizontal, 14)
                    .padding(.vertical, 10)
                Divider()
                List(app.artists, selection: $app.selectedArtistName) { artist in
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(artist.name).lineLimit(1)
                            Text("\(artist.albumCount) 专辑 · \(artist.trackCount) 首")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                    }
                    .tag(artist.name)
                }
            }
            .frame(minWidth: 210, idealWidth: 240, maxWidth: 300)

            if let name = app.selectedArtistName ?? app.artists.first?.name,
               let artist = app.artists.first(where: { $0.name == name }) {
                TrackListView(
                    title: artist.name,
                    tracks: artist.tracks,
                    playlistID: nil,
                    showSearchAndSort: false,
                    allowReorder: false
                )
            } else {
                ContentUnavailableView("选择一位歌手查看曲目", systemImage: "person.2")
            }
        }
    }
}

// MARK: - Play Queue Drawer

struct QueueDrawerView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text("播放队列 (\(app.queue.count))").font(.headline)
                Spacer()
                Button("清空") { app.clearQueue() }
                    .controlSize(.small)
                    .disabled(app.queue.isEmpty)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)

            Divider()

            if app.queue.isEmpty {
                ContentUnavailableView("队列为空", systemImage: "list.bullet")
            } else {
                List {
                    ForEach(Array(app.queue.enumerated()), id: \.offset) { idx, track in
                        HStack(spacing: 8) {
                            Image(systemName: idx == app.queueIndex ? (app.isPlaying ? "waveform" : "pause.fill") : "music.note")
                                .font(.caption)
                                .foregroundStyle(idx == app.queueIndex ? Color.accentColor : Color.secondary)
                                .frame(width: 14)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(track.displayTitle)
                                    .font(.callout)
                                    .fontWeight(idx == app.queueIndex ? .semibold : .regular)
                                    .foregroundStyle(idx == app.queueIndex ? Color.accentColor : Color.primary)
                                    .lineLimit(1)
                                Text(track.displayArtist)
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                            }
                            Spacer()
                            Button {
                                app.removeQueueItem(at: idx)
                            } label: {
                                Image(systemName: "xmark")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                        .contentShape(Rectangle())
                        .onTapGesture(count: 2) {
                            app.playQueueItem(at: idx)
                        }
                    }
                    .onMove { src, dst in
                        app.moveQueueItems(from: src, to: dst)
                    }
                }
                .listStyle(.inset)
            }
        }
        .background(.background)
    }
}

// MARK: - Search & Download View (Source Filters + Batch Download + Live Progress + Lossless Check)

struct DownloadView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            VStack(spacing: 8) {
                HStack(spacing: 10) {
                    TextField("输入歌名或歌手在线搜索（按需调用 Python，平时 0 常驻）", text: $app.searchQuery)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { app.runOnlineSearch() }
                    TextField("子目录", text: $app.downloadSubdir)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 96)
                        .help("保存到曲库下的子目录，默认「单曲」")
                    Button("搜索") { app.runOnlineSearch() }
                        .keyboardShortcut(.defaultAction)
                        .disabled(app.isSearching || app.searchQuery.trimmingCharacters(in: .whitespaces).isEmpty)
                }

                HStack(spacing: 8) {
                    Text("音源:").font(.caption).foregroundStyle(.secondary)
                    ForEach(DSPSettings.availableSources, id: \.id) { src in
                        let selected = app.selectedSources.contains(src.id)
                        Button(src.label) {
                            app.toggleSource(src.id)
                        }
                        .controlSize(.small)
                        .buttonStyle(.bordered)
                        .tint(selected ? .accentColor : .secondary)
                    }
                    Spacer()
                    Toggle("下载后自动查假无损", isOn: $app.verifyLosslessAfterDownload)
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
                                Text("\(item.source) · \(item.ext.uppercased())")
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
                .frame(minWidth: 400)

                VStack(alignment: .leading, spacing: 0) {
                    Text("下载任务 (\(app.downloadJobs.count))")
                        .font(.headline)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                    if app.downloadJobs.isEmpty {
                        ContentUnavailableView("暂无下载任务", systemImage: "arrow.down.circle")
                    } else {
                        List(app.downloadJobs) { job in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(job.title).lineLimit(1)
                                    Spacer()
                                    Text(job.source).font(.caption2).foregroundStyle(.secondary)
                                }
                                switch job.status {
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
                                            Text(v.contains("fake") || v.contains("suspect") ? "疑似假无损" : "真无损")
                                                .font(.caption2)
                                                .padding(.horizontal, 5)
                                                .padding(.vertical, 1)
                                                .background((v.contains("fake") || v.contains("suspect") ? Color.orange : Color.green).opacity(0.2), in: Capsule())
                                        }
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
                .frame(minWidth: 260, idealWidth: 300)
            }
        }
    }
}

// MARK: - DSP & Audio Settings View

struct DSPSettingsView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        Form {
            Section("CoreAudio 输出设备、采样率与缓冲") {
                HStack {
                    Picker("输出设备", selection: $app.dsp.deviceName) {
                        Text("跟随系统默认").tag("")
                        ForEach(app.outputDevices) { dev in
                            Text("\(dev.name) (\(Int(dev.nominalSampleRate)) Hz)").tag(dev.name)
                        }
                    }
                    .onChange(of: app.dsp.deviceName) { _, _ in app.applyDeviceOrRateChange() }

                    Button("刷新设备") { app.refreshAudioDevices() }
                }

                Toggle("无缝播放（Gapless 提前预解码下一首）", isOn: $app.dsp.gaplessEnabled)
                    .onChange(of: app.dsp.gaplessEnabled) { _, _ in app.applyLiveDSP() }

                Toggle("自动切换设备采样率（Bit-Perfect）", isOn: $app.dsp.autoSwitchRate)
                    .onChange(of: app.dsp.autoSwitchRate) { _, _ in app.applyDeviceOrRateChange() }

                Toggle("独占模式（CoreAudio Hog Mode）", isOn: $app.dsp.exclusiveMode)
                    .onChange(of: app.dsp.exclusiveMode) { _, _ in app.applyDeviceOrRateChange() }

                Toggle("软件重采样", isOn: $app.dsp.resampleEnabled)
                    .disabled(app.dsp.autoSwitchRate)
                    .onChange(of: app.dsp.resampleEnabled) { _, _ in app.applyDeviceOrRateChange() }

                if app.dsp.resampleEnabled && !app.dsp.autoSwitchRate {
                    Picker("目标采样率", selection: $app.dsp.targetSampleRate) {
                        ForEach(DSPSettings.sampleRateOptions, id: \.self) { sr in
                            Text("\(sr / 1000 == 44 ? "44.1" : (sr / 1000 == 88 ? "88.2" : (sr / 1000 == 176 ? "176.4" : "\(sr / 1000)"))) kHz").tag(sr)
                        }
                    }
                    .onChange(of: app.dsp.targetSampleRate) { _, _ in app.applyDeviceOrRateChange() }
                }

                Picker("输出缓冲大小 (buffer_ms)", selection: $app.dsp.bufferMs) {
                    ForEach(DSPSettings.bufferMsOptions, id: \.self) { ms in
                        Text("\(ms) ms" + (ms <= 100 ? "（低延迟）" : "")).tag(ms)
                    }
                }
                .onChange(of: app.dsp.bufferMs) { _, _ in app.applyDeviceOrRateChange() }
            }

            Section("响度与耳机安全保护") {
                Picker("ReplayGain 响度均衡（含 Opus R128）", selection: $app.dsp.replaygainMode) {
                    ForEach(ReplayGainMode.allCases, id: \.rawValue) { m in
                        Text(m.label).tag(m.rawValue)
                    }
                }
                .onChange(of: app.dsp.replaygainMode) { _, _ in app.applyDeviceOrRateChange() }

                HStack {
                    Text("软件音量安全上限")
                    Slider(value: $app.dsp.maxVolume, in: 0.1...1.0, step: 0.05)
                        .onChange(of: app.dsp.maxVolume) { _, _ in app.applyLiveDSP() }
                    Text("\(Int((app.dsp.maxVolume * 100).rounded()))%")
                        .monospacedDigit()
                        .frame(width: 44, alignment: .trailing)
                }
            }

            Section("10 段参数均衡器 (EQ)") {
                HStack {
                    Toggle("启用 10 段 EQ", isOn: $app.dsp.eqEnabled)
                        .onChange(of: app.dsp.eqEnabled) { _, _ in app.applyLiveDSP() }
                    Spacer()
                    Menu("加载预设") {
                        ForEach(DSPSettings.eqPresets, id: \.id) { preset in
                            Button(preset.name) { app.applyEQPreset(preset.gains) }
                        }
                    }
                    Button("全部归零") {
                        app.dsp.eqGains = Array(repeating: 0.0, count: 10)
                        app.dsp.eqPreampDb = 0.0
                        app.applyLiveDSP()
                    }
                }

                HStack {
                    Text("前级增益 (Preamp)")
                    Slider(value: $app.dsp.eqPreampDb, in: -12...6, step: 0.5)
                        .onChange(of: app.dsp.eqPreampDb) { _, _ in app.applyLiveDSP() }
                    Text(String(format: "%+.1f dB", app.dsp.eqPreampDb))
                        .monospacedDigit()
                        .frame(width: 64, alignment: .trailing)
                }
                .disabled(!app.dsp.eqEnabled)

                HStack(spacing: 10) {
                    ForEach(0..<10, id: \.self) { idx in
                        VStack(spacing: 6) {
                            Text(String(format: "%+.0f", app.dsp.eqGains[idx]))
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                            Slider(
                                value: Binding(
                                    get: { app.dsp.eqGains[idx] },
                                    set: {
                                        app.dsp.eqGains[idx] = $0
                                        app.applyLiveDSP()
                                    }
                                ),
                                in: -12...12,
                                step: 0.5
                            )
                            .rotationEffect(.degrees(-90))
                            .frame(width: 90, height: 24)
                            .frame(width: 28, height: 96)
                            Text(DSPSettings.eqBandLabels[idx])
                                .font(.caption2)
                        }
                        .frame(maxWidth: .infinity)
                    }
                }
                .padding(.vertical, 6)
                .disabled(!app.dsp.eqEnabled)
            }
        }
        .formStyle(.grouped)
    }
}

// MARK: - Bottom Player Bar

struct PlayerBarView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        HStack(spacing: 14) {
            // Left: Cover & Track Info (clickable to locate current track)
            HStack(spacing: 10) {
                Group {
                    if let img = app.currentCover {
                        Image(nsImage: img)
                            .resizable()
                            .aspectRatio(contentMode: .fill)
                    } else {
                        ZStack {
                            RoundedRectangle(cornerRadius: 6).fill(.quaternary)
                            Image(systemName: "music.note").foregroundStyle(.secondary)
                        }
                    }
                }
                .frame(width: 44, height: 44)
                .clipShape(RoundedRectangle(cornerRadius: 6))

                VStack(alignment: .leading, spacing: 2) {
                    Text(app.currentTrack?.displayTitle ?? "未在播放")
                        .font(.subheadline.weight(.medium))
                        .lineLimit(1)
                    Text(app.currentTrack.map { "\($0.displayArtist) · \($0.formatBadge)" } ?? "双击曲库中的歌曲开始播放")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .frame(width: 250, alignment: .leading)
            .contentShape(Rectangle())
            .onTapGesture { app.locateCurrentTrack() }
            .help("点击定位当前播放歌曲")

            // Center: Controls & Seek Bar
            VStack(spacing: 4) {
                HStack(spacing: 18) {
                    Button(action: app.cyclePlayMode) {
                        Image(systemName: app.dsp.parsedPlayMode.symbolName)
                    }
                    .buttonStyle(.plain)
                    .help(app.dsp.parsedPlayMode.label)

                    Button(action: app.playPrevious) {
                        Image(systemName: "backward.fill")
                    }
                    .buttonStyle(.plain)

                    Button(action: app.togglePlayPause) {
                        Image(systemName: app.isPlaying ? "pause.circle.fill" : "play.circle.fill")
                            .font(.title2)
                    }
                    .buttonStyle(.plain)
                    .keyboardShortcut(.space, modifiers: [])

                    Button(action: app.playNext) {
                        Image(systemName: "forward.fill")
                    }
                    .buttonStyle(.plain)

                    Button {
                        app.selection = .dsp
                    } label: {
                        Image(systemName: "slider.vertical.3")
                            .foregroundStyle(app.dsp.eqEnabled ? Color.accentColor : Color.primary)
                    }
                    .buttonStyle(.plain)
                    .help("DSP 设置")

                    Button {
                        app.showQueueDrawer.toggle()
                    } label: {
                        Image(systemName: "list.bullet.indent")
                            .foregroundStyle(app.showQueueDrawer ? Color.accentColor : Color.primary)
                    }
                    .buttonStyle(.plain)
                    .help("显示/隐藏播放队列")
                }

                HStack(spacing: 8) {
                    Text(Track.formatTime(app.isDraggingSlider ? app.dragTime : app.currentTime))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                        .frame(width: 36, alignment: .trailing)

                    Slider(
                        value: Binding(
                            get: { app.isDraggingSlider ? app.dragTime : app.currentTime },
                            set: { app.dragTime = $0 }
                        ),
                        in: 0...max(1, app.duration),
                        onEditingChanged: { editing in
                            app.isDraggingSlider = editing
                            if !editing {
                                app.seek(to: app.dragTime)
                            }
                        }
                    )
                    .disabled(app.currentTrack == nil)

                    Text(Track.formatTime(app.duration))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                        .frame(width: 36, alignment: .leading)
                }
            }
            .frame(maxWidth: .infinity)

            // Right: Safety-capped Volume
            HStack(spacing: 8) {
                Button {
                    app.dsp.muted.toggle()
                    app.applyLiveDSP()
                } label: {
                    Image(systemName: app.dsp.muted || app.dsp.volume <= 0.001 ? "speaker.slash.fill" : "speaker.wave.2.fill")
                }
                .buttonStyle(.plain)

                Slider(
                    value: Binding(
                        get: { app.dsp.clampedVolume },
                        set: {
                            app.dsp.volume = $0
                            app.dsp.muted = false
                            app.applyLiveDSP()
                        }
                    ),
                    in: 0...max(0.05, app.dsp.maxVolume)
                )
                .frame(width: 96)

                Text("\(Int((app.dsp.clampedVolume * 100).rounded()))%")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                    .frame(width: 32, alignment: .trailing)
            }
            .frame(width: 170, alignment: .trailing)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(.bar)
    }
}
