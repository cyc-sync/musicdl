import AppKit
import SwiftUI

struct MainWindowView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            NavigationSplitView {
                sidebar
            } detail: {
                detailContent
            }
            Divider()
            PlayerBarView()
        }
        .frame(minWidth: 880, minHeight: 580)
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
    }

    private func submitNewPlaylist() {
        app.createPlaylist(name: app.newPlaylistName)
        app.newPlaylistName = ""
        app.showNewPlaylistSheet = false
    }

    private var sidebar: some View {
        List(selection: $app.selection) {
            Section("音乐") {
                Label("本地曲库 (\(app.tracks.count))", systemImage: "music.note.list")
                    .tag(SidebarDestination.library)
                Label("我喜欢 (\(app.playlistsData.favorites.count))", systemImage: "heart.fill")
                    .tag(SidebarDestination.favorites)
                Label("搜歌与下载", systemImage: "arrow.down.circle")
                    .tag(SidebarDestination.downloads)
                Label("DSP 与音频", systemImage: "slider.vertical.3")
                    .tag(SidebarDestination.dsp)
            }
            Section {
                ForEach(app.playlistsData.playlists) { pl in
                    Label("\(pl.name) (\(pl.tracks.count))", systemImage: "text.badge.plus")
                        .tag(SidebarDestination.playlist(pl.id))
                        .contextMenu {
                            Button("删除歌单", role: .destructive) {
                                app.deletePlaylist(id: pl.id)
                            }
                        }
                }
            } header: {
                HStack {
                    Text("歌单")
                    Spacer()
                    Button {
                        app.showNewPlaylistSheet = true
                    } label: {
                        Image(systemName: "plus")
                    }
                    .buttonStyle(.plain)
                    .help("新建歌单")
                }
            }
        }
        .listStyle(.sidebar)
        .navigationSplitViewColumnWidth(min: 190, ideal: 220, max: 280)
    }

    @ViewBuilder
    private var detailContent: some View {
        switch app.selection ?? .library {
        case .library:
            TrackListView(
                title: "本地曲库",
                tracks: app.filteredLibraryTracks,
                playlistID: nil,
                showSearch: true
            )
        case .favorites:
            TrackListView(
                title: "我喜欢的音乐",
                tracks: app.favoriteTracks,
                playlistID: nil,
                showSearch: false
            )
        case .playlist(let id):
            let name = app.playlistsData.playlists.first(where: { $0.id == id })?.name ?? "歌单"
            TrackListView(
                title: name,
                tracks: app.tracks(forPlaylistID: id),
                playlistID: id,
                showSearch: false
            )
        case .downloads:
            DownloadView()
        case .dsp:
            DSPSettingsView()
        }
    }
}

// MARK: - Track List View (Virtualizing SwiftUI List)

struct TrackListView: View {
    @EnvironmentObject var app: AppState
    let title: String
    let tracks: [Track]
    let playlistID: String?
    let showSearch: Bool

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.title2.bold())
                    Text("\(tracks.count) 首曲目" + (app.isVolumeAvailable ? "" : " · 外置曲库未挂载"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if showSearch {
                    TextField("筛选歌名 / 歌手 / 专辑", text: $app.libraryFilter)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 240)
                }
                Button {
                    if let first = tracks.first {
                        app.playTrack(first, inList: tracks)
                    }
                } label: {
                    Label("播放全部", systemImage: "play.fill")
                }
                .disabled(tracks.isEmpty)

                if showSearch {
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
                    description: Text(showSearch ? "未匹配到符合条件的本地歌曲" : "该歌单中还没有歌曲")
                )
            } else {
                List(tracks) { track in
                    TrackRowView(
                        track: track,
                        isCurrent: app.currentTrack?.file == track.file,
                        isPlaying: app.isPlaying && app.currentTrack?.file == track.file,
                        isFavorite: app.isFavorite(track),
                        onPlay: { app.playTrack(track, inList: tracks) },
                        onToggleFavorite: { app.toggleFavorite(track) }
                    )
                    .contextMenu {
                        Button("播放") { app.playTrack(track, inList: tracks) }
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
                .listStyle(.inset(alternatesRowBackgrounds: true))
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

// MARK: - Search & Download View

struct DownloadView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                TextField("输入歌名或歌手在线搜索（按需调用 Python，平时 0 常驻）", text: $app.searchQuery)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { app.runOnlineSearch() }
                TextField("子目录", text: $app.downloadSubdir)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 100)
                    .help("保存到曲库下的子目录，默认「单曲」")
                Button("搜索") { app.runOnlineSearch() }
                    .keyboardShortcut(.defaultAction)
                    .disabled(app.isSearching || app.searchQuery.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            .padding(14)

            Divider()

            HSplitView {
                VStack(alignment: .leading, spacing: 0) {
                    Text("搜索结果 (\(app.searchResults.count))")
                        .font(.headline)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                    if app.isSearching {
                        ProgressView("正在多源搜索...")
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    } else if app.searchResults.isEmpty {
                        ContentUnavailableView("输入关键词搜索歌曲", systemImage: "magnifyingglass")
                    } else {
                        List(app.searchResults) { item in
                            HStack {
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
                .frame(minWidth: 380)

                VStack(alignment: .leading, spacing: 0) {
                    Text("下载任务 (\(app.downloadJobs.count))")
                        .font(.headline)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 8)
                    if app.downloadJobs.isEmpty {
                        ContentUnavailableView("暂无下载任务", systemImage: "arrow.down.circle")
                    } else {
                        List(app.downloadJobs) { job in
                            HStack {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text(job.title).lineLimit(1)
                                    Text("\(job.artist) · \(job.source)")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                                Spacer()
                                switch job.status {
                                case .downloading:
                                    ProgressView().controlSize(.small)
                                case .done(let fname):
                                    Label(fname, systemImage: "checkmark.circle.fill")
                                        .font(.caption)
                                        .foregroundStyle(.green)
                                        .lineLimit(1)
                                case .failed(let err):
                                    Text(err)
                                        .font(.caption)
                                        .foregroundStyle(.red)
                                        .lineLimit(2)
                                }
                            }
                        }
                    }
                }
                .frame(minWidth: 240, idealWidth: 280)
            }
        }
    }
}

// MARK: - DSP & Audio Settings View

struct DSPSettingsView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        Form {
            Section("CoreAudio 输出设备与采样率") {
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
            }

            Section("响度与耳机安全保护") {
                Picker("ReplayGain 响度均衡", selection: $app.dsp.replaygainMode) {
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
        HStack(spacing: 16) {
            // Left: Cover & Track Info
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
