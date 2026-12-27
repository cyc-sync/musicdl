// Opt-in hardware check. Use only with the generated two-second silent WAV fixtures.
import Foundation

@main
struct SilentPlayback {
    @MainActor static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1])
        let engine = AudioEngine(projectRoot: root, systemMedia: false)
        var settings = DSPSettings()
        settings.muted = true
        settings.directMode = true
        settings.volume = 0
        let store = LibraryStore(projectRoot: root, musicDir: root)
        let tracks = try store.loadTracks()
        precondition(tracks.count == 2)
        var transitioned = false
        var finished = false
        var elapsed = 0.0
        var format: PlaybackFormat?
        var failure: String?
        engine.onError = { failure = $0 }
        engine.onTimeUpdate = { elapsed = $0; _ = $1 }
        engine.onGaplessTransition = { track, _ in transitioned = track.file == "b.wav" }
        engine.onTrackFinished = { finished = true }
        engine.onFormat = { format = $0 }
        func wait(_ condition: () -> Bool) async throws {
            for _ in 0..<300 {
                if let failure { throw NSError(domain: failure, code: 1) }
                if condition() { return }
                try await Task.sleep(for: .milliseconds(25))
            }
            throw NSError(domain: "Timed out waiting for audio", code: 2)
        }
        let a = tracks.first { $0.file == "a.wav" }!
        let b = tracks.first { $0.file == "b.wav" }!
        engine.play(track: a, url: root.appendingPathComponent(a.file), settings: settings, replayGainDb: 0)
        try await wait { elapsed > 0 }
        precondition(format?.source == 44100 && format?.output == 44100 && format?.exclusive == false)
        print("CoreAudio started, device Hz", format?.deviceRate ?? 0)
        engine.pause()
        try await Task.sleep(for: .milliseconds(150))
        precondition(!engine.isPlaying)
        engine.resume()
        try await wait { engine.isPlaying }
        engine.preloadNext(track: b, url: root.appendingPathComponent(b.file), settings: settings, replayGainDb: 0)
        try await wait { transitioned }
        try await wait { finished }
        finished = false
        elapsed = 0
        engine.play(track: a, url: root.appendingPathComponent(a.file), settings: settings, replayGainDb: 0, startAt: 1.0)
        try await wait { elapsed >= 1.0 }
        try await wait { finished }
        engine.stop()
        try await Task.sleep(for: .milliseconds(150))
        print("pause, resume, gapless, seek and EOF OK")
    }
}
