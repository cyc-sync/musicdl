import AppKit
import SwiftUI

// MARK: - Play Queue Drawer

struct QueueDrawerView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Button { app.showQueueDrawer = false } label: { Image(systemName: "xmark.circle.fill") }
                    .buttonStyle(.plain).foregroundStyle(.secondary).accessibilityLabel("关闭队列")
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
