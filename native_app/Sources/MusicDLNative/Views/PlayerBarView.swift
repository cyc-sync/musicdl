import AppKit
import SwiftUI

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
                .frame(width: 52, height: 52)
                .clipShape(RoundedRectangle(cornerRadius: 6))

                VStack(alignment: .leading, spacing: 2) {
                    Text(app.isVolumeAvailable ? (app.currentTrack?.displayTitle ?? "未在播放") : "外置曲库未连接")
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
                            .font(.system(size: 31))
                            .foregroundStyle(Color.accentColor)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(app.isPlaying ? "暂停" : "播放")
                    .keyboardShortcut(.space, modifiers: [])

                    Button(action: app.playNext) {
                        Image(systemName: "forward.fill")
                    }
                    .buttonStyle(.plain)

                    Button {
                        app.selection = .dsp
                    } label: {
                        Image(systemName: "slider.vertical.3")
                            .foregroundStyle(app.dsp.effective.eqEnabled ? Color.accentColor : Color.primary)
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
                    .help("显示或隐藏播放队列 ⌘J")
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
                            if editing { app.dragTime = app.currentTime }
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
