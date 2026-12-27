import AppKit
import SwiftUI

// MARK: - Albums Grid & Detail View

struct AlbumThumbnail: View {
    let store: LibraryStore
    let file: String
    let revision: Int
    private final class Thumbnail: ObservableObject {
        @Published var image: NSImage?
    }
    @StateObject private var thumbnail = Thumbnail()

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 8).fill(.quaternary)
            if let image = thumbnail.image {
                Image(nsImage: image).resizable().aspectRatio(contentMode: .fill)
            } else {
                Image(systemName: "opticaldisc").font(.largeTitle).foregroundStyle(.secondary)
            }
        }
        .task(id: "\(revision):\(file)") {
            thumbnail.image = nil
            guard !file.isEmpty else { return }
            let loaded = await store.loadCoverThumbnail(for: file)
            if !Task.isCancelled { thumbnail.image = loaded }
        }
        .onDisappear { thumbnail.image = nil }
    }
}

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
                                AlbumThumbnail(store: app.store, file: album.sampleCoverFile, revision: app.libraryRevision)
                                    .frame(height: 145)
                                    .clipShape(RoundedRectangle(cornerRadius: 8))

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
