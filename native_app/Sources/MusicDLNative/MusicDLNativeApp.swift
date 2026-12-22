import AppKit
import Darwin
import Foundation
import SwiftUI

final class AppDelegate: NSObject, NSApplicationDelegate {
    var onTerminate: (() -> Void)?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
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
        let tracks = store.loadTracks()
        let playlists = store.loadPlaylists()
        let dspSettings = store.loadDSPSettings()
        let devices = CoreAudioHAL.listOutputDevices()

        // Verify DSPProcessor math (gain, mute, 10-band EQ, soft-clip)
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

    var body: some Scene {
        WindowGroup("MusicDL") {
            MainWindowView()
                .environmentObject(appState)
                .onAppear {
                    appDelegate.onTerminate = { [weak appState] in
                        Task { @MainActor in
                            appState?.shutdown()
                        }
                    }
                }
        }
        .commands {
            CommandMenu("播放") {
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
                NSApp.activate(ignoringOtherApps: true)
                for w in NSApp.windows {
                    if w.canBecomeMain { w.makeKeyAndOrderFront(nil) }
                }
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
