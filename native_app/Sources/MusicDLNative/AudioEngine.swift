import AudioToolbox
import CoreAudio
import Foundation
import MediaPlayer

/// Native CoreAudio AudioQueue + ExtAudioFile streaming audio engine.
/// Keeps a single persistent AudioQueue open across track switches whenever the
/// output device and sample rate match, with 12-15ms fade-out/fade-in ramps and
/// background file opening for near-instant, pop-free track switching.
final class AudioEngine {
    var onTimeUpdate: ((Double, Double) -> Void)?
    var onTrackFinished: (() -> Void)?
    var onStateChanged: ((Bool) -> Void)?
    var onError: ((String) -> Void)?

    // Remote media-key callbacks
    var onRemoteNext: (() -> Void)?
    var onRemotePrevious: (() -> Void)?

    private let dsp = DSPProcessor()
    private let stateLock = NSLock()
    private let decoderLock = NSLock()
    private let loaderQueue = DispatchQueue(label: "com.musicdl.audio.loader", qos: .userInteractive)

    private var audioQueue: AudioQueueRef?
    private var activeDeviceUID: String = ""
    private var activeSampleRate: Double = 0.0
    private var activeExclusive: Bool = false

    private var extFile: ExtAudioFileRef?
    private var pipeProcess: Process?
    private var pipeHandle: FileHandle?

    private var currentTrack: Track?
    private var currentURL: URL?
    private var currentSampleRate: Double = 48000.0
    private var currentDuration: Double = 0.0
    private var playedFrames: Int64 = 0
    private var seekBaseSeconds: Double = 0.0
    private var isPlayingFlag: Bool = false
    private var isPausedFlag: Bool = false
    private var isStopping: Bool = false
    private var eofReached: Bool = false
    private var finishedNotified: Bool = false
    private var playGeneration: UInt64 = 0

    private var hoggedDeviceID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
    private let projectRoot: URL
    private var pythonExecutable: URL

    // Smaller buffers (1024 frames = 10.6ms @ 96kHz, 21.3ms @ 48kHz) -> fast start & responsive switch
    private let bufferCount = 4
    private let framesPerBuffer: UInt32 = 1024
    private var timer: DispatchSourceTimer?

    init(projectRoot: URL) {
        self.projectRoot = projectRoot
        let venvPy = projectRoot.appendingPathComponent(".venv/bin/python")
        if FileManager.default.isExecutableFile(atPath: venvPy.path) {
            self.pythonExecutable = venvPy
        } else {
            self.pythonExecutable = URL(fileURLWithPath: "/opt/homebrew/bin/python3.12")
        }
        setupRemoteCommands()
    }

    deinit {
        stop()
    }

    var isPlaying: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return isPlayingFlag
    }

    func updateDSP(_ settings: DSPSettings) {
        dsp.updateLive(settings: settings)
    }

    func play(track: Track, url: URL, settings: DSPSettings, replayGainDb: Double, startAt: Double = 0.0) {
        stateLock.lock()
        playGeneration &+= 1
        let gen = playGeneration
        let wasPlaying = isPlayingFlag
        stateLock.unlock()

        // Smoothly ramp outgoing audio to 0 while the new file opens on loaderQueue
        if wasPlaying {
            dsp.triggerFadeOut(durationMs: 12.0)
        }

        loaderQueue.async { [weak self] in
            self?.prepareAndStart(
                generation: gen,
                track: track,
                url: url,
                settings: settings,
                replayGainDb: replayGainDb,
                startAt: startAt,
                wasPlaying: wasPlaying
            )
        }
    }

    private func prepareAndStart(
        generation gen: UInt64,
        track: Track,
        url: URL,
        settings: DSPSettings,
        replayGainDb: Double,
        startAt: Double,
        wasPlaying: Bool
    ) {
        let fadeStart = CFAbsoluteTimeGetCurrent()

        // 1. Fast device lookup & source format inspection
        let targetDev = CoreAudioHAL.findDevice(named: settings.deviceName)
        let devID = targetDev?.id ?? CoreAudioHAL.defaultOutputDeviceID()
        let desiredUID = targetDev?.uid ?? ""

        var openedExt: ExtAudioFileRef?
        let openStatus = ExtAudioFileOpenURL(url as CFURL, &openedExt)
        var sourceRate = Double(track.sampleRate > 0 ? track.sampleRate : 48000)
        var exactDuration = track.duration

        if openStatus == noErr, let ef = openedExt {
            var fileASBD = AudioStreamBasicDescription()
            var propSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
            if ExtAudioFileGetProperty(ef, kExtAudioFileProperty_FileDataFormat, &propSize, &fileASBD) == noErr,
               fileASBD.mSampleRate > 0 {
                sourceRate = fileASBD.mSampleRate
            }
            var fileFrames: Int64 = 0
            var lenSize = UInt32(MemoryLayout<Int64>.size)
            if ExtAudioFileGetProperty(ef, kExtAudioFileProperty_FileLengthFrames, &lenSize, &fileFrames) == noErr,
               fileFrames > 0, sourceRate > 0 {
                let d = Double(fileFrames) / sourceRate
                if d > 0 { exactDuration = d }
            }
        }

        // Abort early if user already clicked another track
        stateLock.lock()
        let superseded = (gen != playGeneration)
        stateLock.unlock()
        if superseded {
            if let ef = openedExt { ExtAudioFileDispose(ef) }
            return
        }

        let outputRate: Double
        if settings.autoSwitchRate {
            CoreAudioHAL.setNominalSampleRate(devID, rate: sourceRate)
            outputRate = sourceRate
        } else if settings.resampleEnabled && settings.targetSampleRate >= 44100 {
            outputRate = Double(settings.targetSampleRate)
        } else {
            outputRate = sourceRate
        }

        var clientASBD = AudioStreamBasicDescription(
            mSampleRate: outputRate,
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
            mBytesPerPacket: 8,
            mFramesPerPacket: 1,
            mBytesPerFrame: 8,
            mChannelsPerFrame: 2,
            mBitsPerChannel: 32,
            mReserved: 0
        )

        var newExt: ExtAudioFileRef?
        var newPipeProc: Process?
        var newPipeHandle: FileHandle?

        if openStatus == noErr, let ef = openedExt {
            let setSt = ExtAudioFileSetProperty(
                ef,
                kExtAudioFileProperty_ClientDataFormat,
                UInt32(MemoryLayout<AudioStreamBasicDescription>.size),
                &clientASBD
            )
            if setSt != noErr {
                ExtAudioFileDispose(ef)
                DispatchQueue.main.async { [weak self] in
                    self?.onError?("无法初始化音频格式转换 (\(setSt))")
                }
                return
            }
            if startAt > 0.0 {
                let seekFrame = Int64(startAt * sourceRate)
                _ = ExtAudioFileSeek(ef, seekFrame)
            }
            newExt = ef
        } else {
            guard let (proc, fh) = makePCMPipe(url: url, sampleRate: Int(outputRate), seekSeconds: startAt) else {
                DispatchQueue.main.async { [weak self] in
                    self?.onError?("无法解码音频文件: \(url.lastPathComponent)")
                }
                return
            }
            newPipeProc = proc
            newPipeHandle = fh
        }

        // Ensure outgoing 12ms fade-out has reached silence before swapping/rebuilding
        if wasPlaying {
            let elapsedMs = (CFAbsoluteTimeGetCurrent() - fadeStart) * 1000.0
            if elapsedMs < 14.0 {
                Thread.sleep(forTimeInterval: (14.0 - elapsedMs) / 1000.0)
            }
        }

        // Check if we can reuse the already-open AudioQueue (zero DAC pop, instant switch!)
        stateLock.lock()
        if gen != playGeneration {
            stateLock.unlock()
            if let ef = newExt { ExtAudioFileDispose(ef) }
            if let fh = newPipeHandle { try? fh.close() }
            if let p = newPipeProc, p.isRunning { p.terminate() }
            return
        }

        let canReuseQueue = (audioQueue != nil)
            && !isStopping
            && abs(activeSampleRate - outputRate) < 1.0
            && activeDeviceUID == desiredUID
            && activeExclusive == settings.exclusiveMode

        if canReuseQueue, let existingQ = audioQueue {
            let wasPaused = isPausedFlag
            currentTrack = track
            currentURL = url
            currentSampleRate = outputRate
            currentDuration = exactDuration
            playedFrames = 0
            seekBaseSeconds = max(0.0, startAt)
            eofReached = false
            finishedNotified = false
            isPausedFlag = false
            isPlayingFlag = true
            stateLock.unlock()

            // Atomically swap & dispose previous decoder under decoderLock
            decoderLock.lock()
            let oldExt = extFile
            let oldProc = pipeProcess
            let oldFH = pipeHandle
            extFile = newExt
            pipeProcess = newPipeProc
            pipeHandle = newPipeHandle
            if let oldExt { ExtAudioFileDispose(oldExt) }
            if let oldFH { try? oldFH.close() }
            if let oldProc, oldProc.isRunning { oldProc.terminate() }
            decoderLock.unlock()

            dsp.configure(sampleRate: outputRate, settings: settings, replayGainDb: replayGainDb, startFadeIn: true)
            if wasPaused {
                _ = AudioQueueStart(existingQ, nil)
            }

            startProgressTimer()
            updateNowPlaying(track: track, isPlaying: true, elapsed: startAt)
            DispatchQueue.main.async { [weak self] in
                self?.onStateChanged?(true)
            }
            return
        }
        stateLock.unlock()

        // Cold path: device or sample rate changed (or very first track) -> create persistent AudioQueue
        teardownQueueOnly()

        if settings.exclusiveMode {
            if CoreAudioHAL.setHogMode(devID, enable: true) {
                stateLock.lock()
                hoggedDeviceID = devID
                stateLock.unlock()
            }
        }

        stateLock.lock()
        isStopping = false
        isPausedFlag = false
        eofReached = false
        finishedNotified = false
        extFile = newExt
        pipeProcess = newPipeProc
        pipeHandle = newPipeHandle
        currentTrack = track
        currentURL = url
        currentSampleRate = outputRate
        currentDuration = exactDuration
        playedFrames = 0
        seekBaseSeconds = max(0.0, startAt)
        stateLock.unlock()

        dsp.configure(sampleRate: outputRate, settings: settings, replayGainDb: replayGainDb, startFadeIn: true)

        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        var queue: AudioQueueRef?
        let qStatus = AudioQueueNewOutput(
            &clientASBD,
            AudioEngine.audioQueueCallback,
            selfPtr,
            nil,
            nil,
            0,
            &queue
        )
        guard qStatus == noErr, let q = queue else {
            teardownQueueOnly()
            DispatchQueue.main.async { [weak self] in
                self?.onError?("CoreAudio AudioQueue 创建失败 (\(qStatus))")
            }
            return
        }

        if let dev = targetDev {
            let cfUID: CFString = dev.uid as CFString
            var uidRef = Unmanaged.passRetained(cfUID)
            defer { uidRef.release() }
            _ = AudioQueueSetProperty(
                q,
                kAudioQueueProperty_CurrentDevice,
                &uidRef,
                UInt32(MemoryLayout<Unmanaged<CFString>>.size)
            )
        }

        stateLock.lock()
        audioQueue = q
        activeDeviceUID = desiredUID
        activeSampleRate = outputRate
        activeExclusive = settings.exclusiveMode
        stateLock.unlock()

        let byteSize = framesPerBuffer * 8
        for _ in 0..<bufferCount {
            var bufRef: AudioQueueBufferRef?
            if AudioQueueAllocateBuffer(q, byteSize, &bufRef) == noErr, let buf = bufRef {
                fillAndEnqueue(queue: q, buffer: buf)
            }
        }

        let startSt = AudioQueueStart(q, nil)
        if startSt != noErr {
            teardownQueueOnly()
            DispatchQueue.main.async { [weak self] in
                self?.onError?("CoreAudio 启动播放失败 (\(startSt))")
            }
            return
        }

        stateLock.lock()
        isPlayingFlag = true
        stateLock.unlock()

        startProgressTimer()
        updateNowPlaying(track: track, isPlaying: true, elapsed: startAt)
        DispatchQueue.main.async { [weak self] in
            self?.onStateChanged?(true)
        }
    }

    func pause() {
        stateLock.lock()
        let q = audioQueue
        let wasPlaying = isPlayingFlag
        isPlayingFlag = false
        isPausedFlag = true
        let track = currentTrack
        let elapsed = currentElapsedLocked()
        let gen = playGeneration
        stateLock.unlock()

        guard wasPlaying, let q else { return }
        // Click-free 12ms fade-out before pausing AudioQueue
        dsp.triggerFadeOut(durationMs: 12.0)
        DispatchQueue.global(qos: .userInteractive).asyncAfter(deadline: .now() + 0.018) { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let stillPaused = self.isPausedFlag && !self.isPlayingFlag && self.playGeneration == gen
            self.stateLock.unlock()
            if stillPaused {
                AudioQueuePause(q)
            }
        }
        if let track {
            updateNowPlaying(track: track, isPlaying: false, elapsed: elapsed)
        }
        DispatchQueue.main.async { [weak self] in
            self?.onStateChanged?(false)
        }
    }

    func resume() {
        stateLock.lock()
        let q = audioQueue
        let wasPlaying = isPlayingFlag
        let track = currentTrack
        let elapsed = currentElapsedLocked()
        stateLock.unlock()

        guard !wasPlaying, let q else { return }
        dsp.triggerFadeIn(durationMs: 15.0)
        if AudioQueueStart(q, nil) == noErr {
            stateLock.lock()
            isPlayingFlag = true
            isPausedFlag = false
            stateLock.unlock()
            if let track {
                updateNowPlaying(track: track, isPlaying: true, elapsed: elapsed)
            }
            DispatchQueue.main.async { [weak self] in
                self?.onStateChanged?(true)
            }
        }
    }

    func seek(to seconds: Double, settings: DSPSettings, replayGainDb: Double) {
        stateLock.lock()
        let track = currentTrack
        let url = currentURL
        let dur = currentDuration
        stateLock.unlock()

        guard let track, let url else { return }
        let clamped = max(0.0, min(dur > 0 ? dur - 0.2 : seconds, seconds))
        play(track: track, url: url, settings: settings, replayGainDb: replayGainDb, startAt: clamped)
    }

    func stop() {
        stateLock.lock()
        let wasPlaying = isPlayingFlag
        playGeneration &+= 1
        stateLock.unlock()

        if wasPlaying {
            dsp.triggerFadeOut(durationMs: 12.0)
            Thread.sleep(forTimeInterval: 0.016)
        }
        teardownQueueOnly()
        DispatchQueue.main.async { [weak self] in
            self?.onStateChanged?(false)
        }
    }

    private func teardownQueueOnly() {
        stopProgressTimer()

        stateLock.lock()
        isStopping = true
        isPlayingFlag = false
        isPausedFlag = false
        let q = audioQueue
        audioQueue = nil
        activeDeviceUID = ""
        activeSampleRate = 0.0
        activeExclusive = false
        let ef = extFile
        extFile = nil
        let proc = pipeProcess
        pipeProcess = nil
        let fh = pipeHandle
        pipeHandle = nil
        let hogDev = hoggedDeviceID
        hoggedDeviceID = AudioDeviceID(kAudioObjectUnknown)
        stateLock.unlock()

        if let q {
            AudioQueueStop(q, true)
            AudioQueueDispose(q, true)
        }
        if let ef {
            ExtAudioFileDispose(ef)
        }
        if let fh {
            try? fh.close()
        }
        if let proc, proc.isRunning {
            proc.terminate()
        }
        if hogDev != kAudioObjectUnknown {
            CoreAudioHAL.setHogMode(hogDev, enable: false)
        }
        dsp.resetState()
    }

    // MARK: - AudioQueue Callback & Buffer Filling

    private static let audioQueueCallback: AudioQueueOutputCallback = { userData, queue, buffer in
        guard let userData else { return }
        let engine = Unmanaged<AudioEngine>.fromOpaque(userData).takeUnretainedValue()
        engine.fillAndEnqueue(queue: queue, buffer: buffer)
    }

    private func fillAndEnqueue(queue: AudioQueueRef, buffer: AudioQueueBufferRef) {
        stateLock.lock()
        let stopping = isStopping
        let paused = isPausedFlag
        stateLock.unlock()

        if stopping { return }

        let byteSize = Int(framesPerBuffer * 8)
        let dstPtr = buffer.pointee.mAudioData.assumingMemoryBound(to: Float.self)

        // While fading out for pause, feed silence once ramp finishes so AudioQueue stays glitch-free
        if paused {
            memset(buffer.pointee.mAudioData, 0, byteSize)
            buffer.pointee.mAudioDataByteSize = framesPerBuffer * 8
            AudioQueueEnqueueBuffer(queue, buffer, 0, nil)
            return
        }

        var readFrames: UInt32 = 0

        decoderLock.lock()
        if let ef = extFile {
            var numFrames = framesPerBuffer
            var abl = AudioBufferList(
                mNumberBuffers: 1,
                mBuffers: AudioBuffer(
                    mNumberChannels: 2,
                    mDataByteSize: framesPerBuffer * 8,
                    mData: buffer.pointee.mAudioData
                )
            )
            let st = ExtAudioFileRead(ef, &numFrames, &abl)
            if st == noErr && numFrames > 0 {
                readFrames = numFrames
            }
        } else if let fh = pipeHandle {
            var collected = Data()
            collected.reserveCapacity(byteSize)
            while collected.count < byteSize {
                let chunk = (try? fh.read(upToCount: byteSize - collected.count)) ?? Data()
                if chunk.isEmpty { break }
                collected.append(chunk)
            }
            let validFrames = collected.count / 8
            if validFrames > 0 {
                collected.withUnsafeBytes { raw in
                    if let src = raw.baseAddress {
                        memcpy(buffer.pointee.mAudioData, src, validFrames * 8)
                    }
                }
                readFrames = UInt32(validFrames)
            }
        }
        decoderLock.unlock()

        if readFrames > 0 {
            dsp.processInterleavedStereo(dstPtr, frameCount: Int(readFrames))
            buffer.pointee.mAudioDataByteSize = readFrames * 8
            AudioQueueEnqueueBuffer(queue, buffer, 0, nil)
            stateLock.lock()
            playedFrames += Int64(readFrames)
            stateLock.unlock()
        } else {
            // Keep persistent AudioQueue fed with silence while next track loads (zero DAC pop!)
            memset(buffer.pointee.mAudioData, 0, byteSize)
            buffer.pointee.mAudioDataByteSize = framesPerBuffer * 8
            AudioQueueEnqueueBuffer(queue, buffer, 0, nil)

            stateLock.lock()
            let alreadyNotified = finishedNotified
            eofReached = true
            if !alreadyNotified && !isStopping {
                finishedNotified = true
            }
            stateLock.unlock()

            if !alreadyNotified && !stopping {
                DispatchQueue.main.async { [weak self] in
                    self?.onTrackFinished?()
                }
            }
        }
    }

    private func makePCMPipe(url: URL, sampleRate: Int, seekSeconds: Double) -> (Process, FileHandle)? {
        let proc = Process()
        proc.executableURL = pythonExecutable
        proc.currentDirectoryURL = projectRoot
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = projectRoot.path
        proc.environment = env
        proc.arguments = [
            "-m", "musicdl_tool.native_bridge",
            "decode-pcm", url.path,
            "--sample-rate", "\(sampleRate)",
            "--seek", String(format: "%.3f", seekSeconds),
        ]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try proc.run()
            return (proc, pipe.fileHandleForReading)
        } catch {
            return nil
        }
    }

    // MARK: - Progress Timer & macOS Media Keys

    private func currentElapsedLocked() -> Double {
        guard currentSampleRate > 0 else { return seekBaseSeconds }
        let raw = seekBaseSeconds + Double(playedFrames) / currentSampleRate
        if currentDuration > 0 { return min(currentDuration, raw) }
        return raw
    }

    private func startProgressTimer() {
        stopProgressTimer()
        let t = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
        t.schedule(deadline: .now() + 0.25, repeating: 0.5)
        t.setEventHandler { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let playing = self.isPlayingFlag
            let elapsed = self.currentElapsedLocked()
            let dur = self.currentDuration
            self.stateLock.unlock()
            guard playing else { return }
            DispatchQueue.main.async {
                self.onTimeUpdate?(elapsed, dur)
            }
        }
        t.resume()
        timer = t
    }

    private func stopProgressTimer() {
        timer?.cancel()
        timer = nil
    }

    private func setupRemoteCommands() {
        let center = MPRemoteCommandCenter.shared()
        center.playCommand.isEnabled = true
        center.playCommand.addTarget { [weak self] _ in
            self?.resume()
            return .success
        }
        center.pauseCommand.isEnabled = true
        center.pauseCommand.addTarget { [weak self] _ in
            self?.pause()
            return .success
        }
        center.togglePlayPauseCommand.isEnabled = true
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            guard let self else { return .commandFailed }
            if self.isPlaying { self.pause() } else { self.resume() }
            return .success
        }
        center.nextTrackCommand.isEnabled = true
        center.nextTrackCommand.addTarget { [weak self] _ in
            DispatchQueue.main.async { self?.onRemoteNext?() }
            return .success
        }
        center.previousTrackCommand.isEnabled = true
        center.previousTrackCommand.addTarget { [weak self] _ in
            DispatchQueue.main.async { self?.onRemotePrevious?() }
            return .success
        }
    }

    private func updateNowPlaying(track: Track, isPlaying: Bool, elapsed: Double) {
        let info: [String: Any] = [
            MPMediaItemPropertyTitle: track.displayTitle,
            MPMediaItemPropertyArtist: track.displayArtist,
            MPMediaItemPropertyAlbumTitle: track.album,
            MPMediaItemPropertyPlaybackDuration: currentDuration,
            MPNowPlayingInfoPropertyElapsedPlaybackTime: elapsed,
            MPNowPlayingInfoPropertyPlaybackRate: isPlaying ? 1.0 : 0.0,
        ]
        MPNowPlayingInfoCenter.default().nowPlayingInfo = info
        MPNowPlayingInfoCenter.default().playbackState = isPlaying ? .playing : .paused
    }
}
