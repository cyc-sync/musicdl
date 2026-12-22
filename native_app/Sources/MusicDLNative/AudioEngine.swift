import AudioToolbox
import CoreAudio
import Foundation
import MediaPlayer

/// Native CoreAudio AudioQueue + ExtAudioFile streaming audio engine.
/// Decodes FLAC/ALAC/M4A/WAV/AIFF/MP3 directly in-process with zero Python overhead,
/// and falls back to an on-demand PCM pipe only for non-CoreAudio formats (.dsf/.ogg).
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

    private var audioQueue: AudioQueueRef?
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
    private var isStopping: Bool = false
    private var eofReached: Bool = false
    private var finishedNotified: Bool = false

    private var hoggedDeviceID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
    private let projectRoot: URL
    private var pythonExecutable: URL

    private let bufferCount = 3
    private let framesPerBuffer: UInt32 = 4096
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
        stop()

        stateLock.lock()
        isStopping = false
        eofReached = false
        finishedNotified = false
        currentTrack = track
        currentURL = url
        currentDuration = track.duration
        playedFrames = 0
        seekBaseSeconds = max(0.0, startAt)
        stateLock.unlock()

        // 1. Resolve output device & desired sample rate
        let targetDev = CoreAudioHAL.findDevice(named: settings.deviceName)
        let devID = targetDev?.id ?? CoreAudioHAL.defaultOutputDeviceID()

        // Try native ExtAudioFile first (handles FLAC, ALAC, M4A, WAV, AIFF, MP3)
        var openedExt: ExtAudioFileRef?
        let openStatus = ExtAudioFileOpenURL(url as CFURL, &openedExt)
        var sourceRate = Double(track.sampleRate > 0 ? track.sampleRate : 48000)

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
                let exactDur = Double(fileFrames) / sourceRate
                if exactDur > 0 { currentDuration = exactDur }
            }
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

        if settings.exclusiveMode {
            if CoreAudioHAL.setHogMode(devID, enable: true) {
                hoggedDeviceID = devID
            }
        }

        currentSampleRate = outputRate
        dsp.configure(sampleRate: outputRate, settings: settings, replayGainDb: replayGainDb)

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

        if openStatus == noErr, let ef = openedExt {
            let setSt = ExtAudioFileSetProperty(
                ef,
                kExtAudioFileProperty_ClientDataFormat,
                UInt32(MemoryLayout<AudioStreamBasicDescription>.size),
                &clientASBD
            )
            if setSt != noErr {
                ExtAudioFileDispose(ef)
                onError?("无法初始化音频格式转换 (\(setSt))")
                return
            }
            if startAt > 0.0 {
                let seekFrame = Int64(startAt * sourceRate)
                _ = ExtAudioFileSeek(ef, seekFrame)
            }
            stateLock.lock()
            self.extFile = ef
            stateLock.unlock()
        } else {
            // Fallback for .dsf / .ogg via short-lived Python PyAV PCM pipe
            guard startPCMPipe(url: url, sampleRate: Int(outputRate), seekSeconds: startAt) else {
                onError?("无法解码音频文件: \(url.lastPathComponent)")
                return
            }
        }

        // 2. Create AudioQueue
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
            stop()
            onError?("CoreAudio AudioQueue 创建失败 (\(qStatus))")
            return
        }

        // Route to selected output device if specified (retain CFString across C call!)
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
        self.audioQueue = q
        stateLock.unlock()

        // 3. Allocate & prime buffers
        let byteSize = framesPerBuffer * 8
        for _ in 0..<bufferCount {
            var bufRef: AudioQueueBufferRef?
            if AudioQueueAllocateBuffer(q, byteSize, &bufRef) == noErr, let buf = bufRef {
                fillAndEnqueue(queue: q, buffer: buf)
            }
        }

        let startSt = AudioQueueStart(q, nil)
        if startSt != noErr {
            stop()
            onError?("CoreAudio 启动播放失败 (\(startSt))")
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
        let track = currentTrack
        let elapsed = currentElapsedLocked()
        stateLock.unlock()

        guard wasPlaying, let q else { return }
        AudioQueuePause(q)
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
        if AudioQueueStart(q, nil) == noErr {
            stateLock.lock()
            isPlayingFlag = true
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
        stopProgressTimer()

        stateLock.lock()
        isStopping = true
        isPlayingFlag = false
        let q = audioQueue
        audioQueue = nil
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

        DispatchQueue.main.async { [weak self] in
            self?.onStateChanged?(false)
        }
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
        let ef = extFile
        let fh = pipeHandle
        stateLock.unlock()

        if stopping { return }

        let dstPtr = buffer.pointee.mAudioData.assumingMemoryBound(to: Float.self)
        var readFrames: UInt32 = 0

        if let ef {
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
        } else if let fh {
            let bytesWanted = Int(framesPerBuffer * 8)
            var collected = Data()
            collected.reserveCapacity(bytesWanted)
            while collected.count < bytesWanted {
                let chunk = (try? fh.read(upToCount: bytesWanted - collected.count)) ?? Data()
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

        if readFrames > 0 {
            dsp.processInterleavedStereo(dstPtr, frameCount: Int(readFrames))
            buffer.pointee.mAudioDataByteSize = readFrames * 8
            AudioQueueEnqueueBuffer(queue, buffer, 0, nil)
            stateLock.lock()
            playedFrames += Int64(readFrames)
            stateLock.unlock()
        } else {
            stateLock.lock()
            let alreadyNotified = finishedNotified
            eofReached = true
            if !alreadyNotified && !isStopping {
                finishedNotified = true
            }
            stateLock.unlock()

            if !alreadyNotified && !stopping {
                AudioQueueStop(queue, false)
                DispatchQueue.main.async { [weak self] in
                    self?.onTrackFinished?()
                }
            }
        }
    }

    private func startPCMPipe(url: URL, sampleRate: Int, seekSeconds: Double) -> Bool {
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
            stateLock.lock()
            pipeProcess = proc
            pipeHandle = pipe.fileHandleForReading
            stateLock.unlock()
            return true
        } catch {
            return false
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
