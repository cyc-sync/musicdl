import AppKit
import SwiftUI

/// Render only the synthetic fixture supplied by the layout test in an offscreen window.
@main
struct LayoutCheck {
    @MainActor static func main() async throws {
        _ = NSApplication.shared
        NSApp.appearance = NSAppearance(named: .aqua)
        let app = AppState()
        let root = app.store.projectRoot
        guard root.lastPathComponent.hasPrefix("musicdl-ui-"), FileManager.default.fileExists(atPath: root.appendingPathComponent(".fixture").path) else { exit(2) }
        for _ in 0..<100 where app.libraryRevision == 0 { try await Task.sleep(for: .milliseconds(20)) }
        guard app.tracks.count == 12 else { exit(3) }
        app.queue = app.tracks
        app.queueIndex = 1
        app.currentTrack = app.tracks[1]
        app.duration = 184
        app.currentTime = 64
        app.playlistsData.favorites = [app.tracks[2].file]
        app.searchResults = app.tracks.map { t in
            SearchResultItem(id: t.file, engine: "local", title: t.title, artist: t.artist, album: t.album, source: "Test", ext: ".flac", duration: 80, sizeMB: 28.2, rawJSON: "{}")
        }
        app.downloadJobs = [DownloadJob(title: "测试任务", artist: "示例", source: "Test", subdir: "", verify: false, status: .paused)]
        let view = NSHostingView(rootView: MainWindowView().environmentObject(app))
        let panel = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 950, height: 620),
                             styleMask: [.titled, .resizable], backing: .buffered, defer: false)
        panel.contentView = view
        let cases: [(String, SidebarDestination, Int, Bool)] = [
            ("library", .library, 950, false), ("drawer", .library, 950, true),
            ("wide", .library, 1260, true), ("downloads", .downloads, 950, false),
            ("health", .health, 950, false), ("dsp", .dsp, 950, false)
        ]
        for (name, destination, width, queue) in cases {
            app.selection = destination
            app.showQueueDrawer = queue
            panel.setContentSize(NSSize(width: width, height: 650))
            try await Task.sleep(for: .milliseconds(330))
            view.layoutSubtreeIfNeeded()
            guard let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { exit(4) }
            view.cacheDisplay(in: view.bounds, to: rep)
            let page = NSImage(size: view.bounds.size)
            page.addRepresentation(rep)
            let output = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(view.bounds.width), pixelsHigh: Int(view.bounds.height),
                bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: output)
            NSColor.windowBackgroundColor.setFill()
            view.bounds.fill()
            page.draw(in: view.bounds)
            NSGraphicsContext.restoreGraphicsState()
            try output.representation(using: .png, properties: [:])!.write(to: root.appendingPathComponent(name + ".png"))
            print(name, view.bounds.size)
        }
    }
}
