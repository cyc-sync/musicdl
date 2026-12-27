import AppKit
import SwiftUI

struct MainWindowView: View {
    @StateObject private var health = HealthCenter()
    @Environment(\.colorScheme) private var scheme
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            GeometryReader { bounds in
                let docked = bounds.size.width >= 1230
                HStack(spacing: 0) {
                    NavigationSplitView {
                        sidebar
                    } detail: {
                        detailContent.background(Color(nsColor: .windowBackgroundColor))
                    }
                    if app.showQueueDrawer && docked {
                        Divider()
                        QueueDrawerView().frame(width: 300)
                    }
                }
                .overlay(alignment: .trailing) {
                    if app.showQueueDrawer && !docked {
                        Color.black.opacity(0.12).onTapGesture { app.showQueueDrawer = false }
                        QueueDrawerView()
                            .frame(width: 308)
                            .background(.regularMaterial)
                            .shadow(color: .black.opacity(0.15), radius: 14, x: -4)
                            .transition(.move(edge: .trailing))
                            .frame(maxWidth: .infinity, alignment: .trailing)
                    }
                }
                .animation(.easeOut(duration: 0.16), value: app.showQueueDrawer)
            }
            Divider()
            PlayerBarView()
        }
        .frame(minWidth: 950, minHeight: 620)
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
        .alert("删除歌单？", isPresented: Binding(
            get: { app.deleteCandidate != nil },
            set: { if !$0 { app.deleteCandidate = nil } }
        ), presenting: app.deleteCandidate) { playlist in
            Button("取消", role: .cancel) {}
            Button("删除歌单", role: .destructive) { app.deletePlaylist(id: playlist.id) }
        } message: { playlist in
            Text("将删除「" + playlist.name + "」，音乐文件会保留。")
        }
        .onChange(of: app.isVolumeAvailable) { _, available in
            if !available { health.cancelScan() }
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

    private func destination(_ id: SidebarDestination, _ name: String, _ symbol: String,
                             _ count: Int? = nil) -> some View {
        let selected = app.selection == id
        return Button {
            app.selection = id
        } label: {
            HStack(spacing: 9) {
                Image(systemName: symbol)
                    .frame(width: 18)
                    .symbolRenderingMode(.monochrome)
                    .foregroundStyle(selected ? Color.accentColor : Color(white: scheme == .dark ? 0.78 : 0.36))
                Text(name).fontWeight(selected ? .semibold : .regular).lineLimit(1)
                Spacer(minLength: 2)
                if let count {
                    Text(count.formatted()).font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 9)
            .frame(maxWidth: .infinity, minHeight: 30, alignment: .leading)
            .background(selected ? Color.accentColor.opacity(0.15) : Color.clear,
                        in: RoundedRectangle(cornerRadius: 8))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
        .listRowInsets(EdgeInsets(top: 1, leading: 0, bottom: 1, trailing: 0))
    }

    private var sidebar: some View {
        List {
            Section("资料库") {
                destination(.library, "全部歌曲", "music.note.list", app.tracks.count)
                destination(.albums, "专辑", "square.grid.2x2", app.albums.count)
                destination(.artists, "歌手", "person.2", app.artists.count)
                destination(.favorites, "我喜欢", "heart.fill", app.playlistsData.favorites.count)
                destination(.history, "最近播放", "clock.arrow.circlepath")
            }
            Section("工具") {
                destination(.health, "曲库体检", "waveform.path.ecg")
                destination(.downloads, "搜歌与下载", "arrow.down.circle",
                            app.activeDownloadCount == 0 ? nil : app.activeDownloadCount)
                destination(.dsp, "音频设置", "slider.vertical.3")
            }
            Section("智能歌单") {
                ForEach(SmartPlaylistKind.allCases, id: \.self) { kind in
                    destination(.smart(kind), kind.title, kind.symbolName)
                }
            }
            Section {
                ForEach(app.playlistsData.playlists) { pl in
                    destination(.playlist(pl.id), pl.name, "music.note.list", pl.tracks.count)
                        .contextMenu {
                            Button("重命名歌单") {
                                app.renamingPlaylistID = pl.id
                                app.renamePlaylistName = pl.name
                            }
                            Divider()
                            Button("删除歌单", role: .destructive) {
                                app.deleteCandidate = pl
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
                    .menuIndicator(.hidden)
                    .frame(width: 22)
                    .help("新建或导入歌单")
                }
            }
        }
        .listStyle(.sidebar)
        .onMoveCommand { direction in
            guard direction == .up || direction == .down else { return }
            let order: [SidebarDestination] = [.library, .albums, .artists, .favorites, .history, .health, .downloads, .dsp]
                + SmartPlaylistKind.allCases.map(SidebarDestination.smart)
                + app.playlistsData.playlists.map { .playlist($0.id) }
            let index = (order.firstIndex(of: app.selection ?? .library) ?? 0) + (direction == .up ? -1 : 1)
            if order.indices.contains(index) { app.selection = order[index] }
        }
        .navigationSplitViewColumnWidth(min: 185, ideal: 213, max: 255)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            VStack(alignment: .leading, spacing: 7) {
                Divider()
                Button {
                    if app.isVolumeAvailable {
                        NSWorkspace.shared.open(app.store.musicDir)
                    } else { app.syncLibraryFromDisk() }
                } label: {
                    HStack(spacing: 9) {
                        Image(systemName: app.isVolumeAvailable ? "externaldrive.fill" : "externaldrive.badge.exclamationmark")
                            .foregroundStyle(app.isVolumeAvailable ? Color.secondary : Color.orange)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(app.store.externalVolume?.lastPathComponent ?? app.store.musicDir.lastPathComponent)
                                .font(.callout.weight(.medium)).lineLimit(1)
                            Text(app.isSyncingLibrary ? "正在扫描…" : app.isVolumeAvailable ? "已连接 · 在访达中打开" : "未连接 · 重新检查")
                                .font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                    }.contentShape(Rectangle())
                }
                .buttonStyle(.plain).help(app.store.musicDir.path)
                .padding(.horizontal, 14).padding(.bottom, 11)
                if !app.store.runtimeAvailable {
                    Text("应用组件缺失，请重新安装完整的 MusicDL 应用。")
                        .font(.caption).foregroundStyle(.orange).padding(.horizontal, 12).padding(.bottom, 8)
                }
            }.background(.bar)
        }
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
        case .health:
            HealthView(model: health)
        case .history:
            TrackListView(title: "最近播放", tracks: app.historyTracks, playlistID: nil,
                          showSearchAndSort: false, allowReorder: false)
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
