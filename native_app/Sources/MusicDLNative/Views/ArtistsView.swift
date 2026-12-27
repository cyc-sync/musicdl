import AppKit
import SwiftUI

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
