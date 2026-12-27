import AppKit
import Darwin
import Foundation
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    var onTerminate: (() -> Void)?
    var onReopenMainWindow: (() -> Void)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            onReopenMainWindow?()
        }
        NSApp.activate(ignoringOtherApps: true)
        for w in NSApp.windows where w.canBecomeMain {
            w.makeKeyAndOrderFront(nil)
        }
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        onTerminate?()
    }
}

enum SelfTestRunner {
    static func currentRSSMB() -> Double {
        var info = mach_task_basic_info()
        var count = mach_msg_type_number_t(MemoryLayout<mach_task_basic_info>.size) / 4
        let kr: kern_return_t = withUnsafeMutablePointer(to: &info) {
            $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
                task_info(mach_task_self_, task_flavor_t(MACH_TASK_BASIC_INFO), $0, &count)
            }
        }
        guard kr == KERN_SUCCESS else { return 0 }
        return Double(info.resident_size) / (1024.0 * 1024.0)
    }

    static func run() -> Int32 {
        let t0 = CFAbsoluteTimeGetCurrent()
        let store = LibraryStore()
        if Bundle.main.bundleURL.pathExtension == "app" {
            let proc = Process()
            let check = """
            import sys, pathlib, av, numpy, sqlite3, ssl, bs4, httpx, mutagen
            from musicdl import musicdl
            from musicdl_tool import native_bridge, health, storage_utils
            root = pathlib.Path(sys.executable).resolve().parents[1]
            assert pathlib.Path(sys.prefix).resolve() == root
            assert all(pathlib.Path(p).resolve().is_relative_to(root) for p in sys.path)
            assert storage_utils.PROJECT_ROOT.resolve() == pathlib.Path.cwd()
            """
            do {
                guard store.runtimeAvailable else { return 1 }
                try LibraryStore.configureWorker(proc, root: store.projectRoot, arguments: ["-c", check])
                proc.standardOutput = FileHandle.nullDevice
                try proc.run()
                proc.waitUntilExit()
                guard proc.terminationStatus == 0 else { return 1 }
            } catch {
                fputs("FAIL: bundled worker could not start\n", stderr)
                return 1
            }
        }
        guard let tracks = try? store.loadTracks() else { return 1 }
        let playlists = store.loadPlaylists()
        let dspSettings = store.loadDSPSettings()
        let devices = CoreAudioHAL.listOutputDevices()

        let dsp = DSPProcessor()
        var testCfg = DSPSettings()
        testCfg.volume = 0.5
        testCfg.maxVolume = 1.0
        testCfg.eqEnabled = false
        dsp.configure(sampleRate: 48000, settings: testCfg, replayGainDb: 0.0)
        var buf: [Float] = [0.8, -0.8, 0.4, -0.4]
        buf.withUnsafeMutableBufferPointer { dsp.processInterleavedStereo($0.baseAddress!, frameCount: 2) }
        guard abs(buf[0] - 0.4) < 1e-4 && abs(buf[1] + 0.4) < 1e-4 else {
            fputs("FAIL: DSP gain check failed\n", stderr)
            return 1
        }
        testCfg.eqEnabled = true
        testCfg.eqGains = [6.0, 0, 0, 0, 0, 0, 0, 0, 0, -6.0]
        dsp.updateLive(settings: testCfg)
        var eqBuf = [Float](repeating: 0.25, count: 64)
        eqBuf.withUnsafeMutableBufferPointer { dsp.processInterleavedStereo($0.baseAddress!, frameCount: 32) }
        guard eqBuf.allSatisfy({ $0.isFinite && abs($0) <= 1.0 }) else {
            fputs("FAIL: DSP 10-band EQ stability check failed\n", stderr)
            return 1
        }

        let elapsedMs = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
        let rssMB = currentRSSMB()
        let payload: [String: Any] = [
            "ok": true,
            "tracks_loaded": tracks.count,
            "playlists_loaded": playlists.playlists.count,
            "favorites_loaded": playlists.favorites.count,
            "audio_devices": devices.map(\.name),
            "dsp_device": dspSettings.deviceName,
            "dsp_max_volume": dspSettings.maxVolume,
            "load_ms": (elapsedMs * 100).rounded() / 100,
            "rss_mb": (rssMB * 100).rounded() / 100,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted]),
           let str = String(data: data, encoding: .utf8) {
            print(str)
        }
        return 0
    }
}

struct MusicDLNativeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) var appDelegate
    @StateObject private var appState = AppState()
    @Environment(\.openWindow) private var openWindow

    var body: some Scene {
        Window("MusicDL", id: "main") {
            MainWindowView()
                .environmentObject(appState)
                .onAppear {
                    let state = appState
                    let opener = openWindow
                    appDelegate.onTerminate = { state.shutdown() }
                    appDelegate.onReopenMainWindow = {
                        opener(id: "main")
                    }
                }
        }
        .defaultSize(width: 1160, height: 780)
        .commands {
            CommandMenu("资料库") {
                Button("搜索当前曲库或音源") {
                    if appState.selection != .downloads { appState.selection = .library }
                    appState.searchFocusRequest &+= 1
                }.keyboardShortcut("f", modifiers: .command)
                Button("刷新曲库") { appState.syncLibraryFromDisk() }
                    .keyboardShortcut("r", modifiers: .command)
                    .disabled(appState.isSyncingLibrary)
                Button("新建歌单") { appState.showNewPlaylistSheet = true }
                    .keyboardShortcut("n", modifiers: .command)
                Divider()
                Button("曲库体检") { appState.selection = .health }
                    .keyboardShortcut("h", modifiers: [.command, .shift])
                Button("搜歌与下载") { appState.selection = .downloads }
                    .keyboardShortcut("d", modifiers: [.command, .shift])
                Button("音频设置") { appState.selection = .dsp }
                    .keyboardShortcut(",", modifiers: .command)
            }
            CommandMenu("播放") {
                Button("显示或隐藏播放队列") { appState.showQueueDrawer.toggle() }
                    .keyboardShortcut("j", modifiers: .command)
                Button("定位当前歌曲") { appState.locateCurrentTrack() }
                    .keyboardShortcut("l", modifiers: .command)
                    .disabled(appState.currentTrack == nil)
                Divider()
                Button(appState.isPlaying ? "暂停" : "播放") {
                    appState.togglePlayPause()
                }
                .keyboardShortcut("p", modifiers: [.command])

                Button("下一首") { appState.playNext() }
                    .keyboardShortcut(.rightArrow, modifiers: [.command])

                Button("上一首") { appState.playPrevious() }
                    .keyboardShortcut(.leftArrow, modifiers: [.command])
            }
        }

        MenuBarExtra {
            if let track = appState.currentTrack {
                Text("\(track.displayTitle) — \(track.displayArtist)")
                Divider()
            }
            Button(appState.isPlaying ? "暂停" : "播放") { appState.togglePlayPause() }
            Button("下一首") { appState.playNext() }
            Button("上一首") { appState.playPrevious() }
            Divider()
            Button("显示主窗口") {
                openWindow(id: "main")
                NSApp.activate(ignoringOtherApps: true)
            }
            Button("退出 MusicDL") {
                appState.shutdown()
                NSApp.terminate(nil)
            }
        } label: {
            Image(systemName: appState.isPlaying ? "music.note" : "music.quarternote.3")
        }
    }
}

@main
enum MusicDLMainEntry {
    static func main() {
        if CommandLine.arguments.contains("--self-test") {
            exit(SelfTestRunner.run())
        }
        MusicDLNativeApp.main()
    }
}
