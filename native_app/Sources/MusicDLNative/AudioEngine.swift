import AudioToolbox
import CoreAudio
import Foundation
import MediaPlayer

/// Native CoreAudio AudioQueue + ExtAudioFile streaming audio engine.
/// Supports persistent AudioQueue reuse, 12-15ms click-free fade-out/fade-in ramps,
/// sample-accurate gapless next-track pre-opening, and configurable buffer_ms.
final class AudioEngine {
    var onTimeUpdate: ((Double, Double) -> Void)?
    var onTrackFinished: (() -> Void)?
    var onGaplessTransition: ((Track, Double) -> Void)?
    var onStateChanged: ((Bool) -> Void)?
    var onError: ((String) -> Void)?

    // Remote media-key callbacks
    var onFormat: ((PlaybackFormat) -> Void)?
    var onRemotePlayback: ((Bool) -> Void)?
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
    private var activeBufferMs: Int = 80

    private var extFile: ExtAudioFileRef?
    private var pipeProcess: Process?
    private var pipeHandle: FileHandle?

    // Gapless pre-opened next track
    private var preloadedTrack: Track?
    private var preloadedURL: URL?
    private var preloadedExt: ExtAudioFileRef?
    private var preloadedDuration: Double = 0.0
    private var preloadedReplayGainDb: Double = 0.0
    private var preloadedSettings: DSPSettings?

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
    private var activeGeneration: UInt64 = 0
    private var preloadRevision: UInt64 = 0
    private var pendingAudioBuffers = 0
    private var sourceHz = 0
    private var outputDevice: AudioDeviceID = 0
    private var usingPipe = false
    private var preloadedSourceHz = 0
    private var playGeneration: UInt64 = 0

    private var hoggedDeviceID: AudioDeviceID = AudioDeviceID(kAudioObjectUnknown)
    private let projectRoot: URL

    private var bufferCount: Int = 4
    private var framesPerBuffer: UInt32 = 1024
    private var timer: DispatchSourceTimer?

    private let systemMedia: Bool

    init(projectRoot: URL, systemMedia: Bool = true) {
        self.systemMedia = systemMedia
        self.projectRoot = projectRoot
        if systemMedia { setupRemoteCommands() }
    }

    deinit {
        teardownQueueOnly()
    }

    var isPlaying: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return isPlayingFlag
    }

    func updateDSP(_ settings: DSPSettings) {
        dsp.updateLive(settings: settings)
    }

    func clearPreloadedNext() {
        decoderLock.lock()
        preloadRevision &+= 1
        if let ef = preloadedExt { ExtAudioFileDispose(ef) }
        preloadedExt = nil
        preloadedTrack = nil
        preloadedURL = nil
        preloadedDuration = 0
        preloadedSettings = nil
        decoderLock.unlock()
    }

    /// Pre-open the next track on loaderQueue for 0ms sample-accurate gapless playback.
    func preloadNext(track: Track, url: URL, settings: DSPSettings, replayGainDb: Double) {
        guard settings.gaplessEnabled else { return }
        decoderLock.lock()
        let revision = preloadRevision
        if preloadedTrack?.file == track.file && preloadedExt != nil {
            decoderLock.unlock()
            return
        }
        decoderLock.unlock()

        loaderQueue.async { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let targetRate = self.activeSampleRate
            let hasQueue = self.audioQueue != nil && !self.isStopping
            self.stateLock.unlock()
            guard hasQueue, targetRate >= 44100 else { return }

            var opened: ExtAudioFileRef?
            guard ExtAudioFileOpenURL(url as CFURL, &opened) == noErr, let ef = opened else { return }

            var fileASBD = AudioStreamBasicDescription()
            var propSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
            var srcRate = Double(track.sampleRate > 0 ? track.sampleRate : 48000)
            if ExtAudioFileGetProperty(ef, kExtAudioFileProperty_FileDataFormat, &propSize, &fileASBD) == noErr,
               fileASBD.mSampleRate > 0 {
                srcRate = fileASBD.mSampleRate
            }
            // Do not silently resample the next song to the previous song’s rate.
            if abs(settings.outputRate(source: srcRate) - targetRate) > 1.0 {
                ExtAudioFileDispose(ef)
                return
            }

            var exactDur = track.duration
            var fileFrames: Int64 = 0
            var lenSize = UInt32(MemoryLayout<Int64>.size)
            if ExtAudioFileGetProperty(ef, kExtAudioFileProperty_FileLengthFrames, &lenSize, &fileFrames) == noErr,
               fileFrames > 0, srcRate > 0 {
                let d = Double(fileFrames) / srcRate
                if d > 0 { exactDur = d }
            }

            var clientASBD = AudioStreamBasicDescription(
                mSampleRate: targetRate,
                mFormatID: kAudioFormatLinearPCM,
                mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
                mBytesPerPacket: 8,
                mFramesPerPacket: 1,
                mBytesPerFrame: 8,
                mChannelsPerFrame: 2,
                mBitsPerChannel: 32,
                mReserved: 0
            )
            guard ExtAudioFileSetProperty(
                ef,
                kExtAudioFileProperty_ClientDataFormat,
                UInt32(MemoryLayout<AudioStreamBasicDescription>.size),
                &clientASBD
            ) == noErr else {
                ExtAudioFileDispose(ef)
                return
            }

            self.decoderLock.lock()
            guard self.preloadRevision == revision else {
                self.decoderLock.unlock()
                ExtAudioFileDispose(ef)
                return
            }
            self.preloadedSourceHz = Int(srcRate)
            if let old = self.preloadedExt { ExtAudioFileDispose(old) }
            self.preloadedExt = ef
            self.preloadedTrack = track
            self.preloadedURL = url
            self.preloadedDuration = exactDur
            self.preloadedReplayGainDb = replayGainDb
            self.preloadedSettings = settings
            self.decoderLock.unlock()
        }
    }

    func play(track: Track, url: URL, settings: DSPSettings, replayGainDb: Double, startAt: Double = 0.0) {
        clearPreloadedNext()

        stateLock.lock()
        playGeneration &+= 1
        let gen = playGeneration
        let wasPlaying = isPlayingFlag
        stateLock.unlock()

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

    private func computeBufferLayout(sampleRate: Double, bufferMs: Int) -> (count: Int, frames: UInt32) {
        let clampedMs = max(50, min(500, bufferMs))
        let totalFrames = max(3072, Int(sampleRate * (Double(clampedMs) / 1000.0)))
        let count = 4
        let perBuf = max(1024, min(4096, ((totalFrames / count) / 256) * 256))
        return (count, UInt32(perBuf))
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

        guard isCurrent(gen) else { return }
        let targetDev = CoreAudioHAL.findDevice(named: settings.deviceName)
        let devID = targetDev?.id ?? CoreAudioHAL.defaultOutputDeviceID()
        guard settings.deviceName.isEmpty || targetDev?.name == settings.deviceName else {
            fail(gen, "所选输出设备已断开，请重新选择设备")
            return
        }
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

        stateLock.lock()
        let superseded = (gen != playGeneration)
        stateLock.unlock()
        if superseded {
            if let ef = openedExt { ExtAudioFileDispose(ef) }
            return
        }

        let outputRate = settings.outputRate(source: sourceRate)
        if settings.autoSwitchRate {
            CoreAudioHAL.setNominalSampleRate(devID, rate: sourceRate)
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
                fail(gen, "无法初始化音频格式转换 (\(setSt))")
                return
            }
            if startAt > 0.0 {
                let seekFrame = Int64(startAt * sourceRate)
                guard ExtAudioFileSeek(ef, seekFrame) == noErr else {
                    ExtAudioFileDispose(ef)
                    fail(gen, "无法跳转到指定位置")
                    return
                }
            }
            newExt = ef
        } else {
            guard let (proc, fh) = makePCMPipe(url: url, sampleRate: Int(outputRate), seekSeconds: startAt) else {
                fail(gen, "无法解码音频文件: \(url.lastPathComponent)")
                return
            }
            newPipeProc = proc
            newPipeHandle = fh
        }

        if wasPlaying {
            let elapsedMs = (CFAbsoluteTimeGetCurrent() - fadeStart) * 1000.0
            if elapsedMs < 14.0 {
                Thread.sleep(forTimeInterval: (14.0 - elapsedMs) / 1000.0)
            }
        }

        stateLock.lock()
        if gen != playGeneration {
            stateLock.unlock()
            if let ef = newExt { ExtAudioFileDispose(ef) }
            if let fh = newPipeHandle { try? fh.close() }
            if let p = newPipeProc, p.isRunning { p.terminate() }
            return
        }

        let desiredBufferMs = max(50, min(500, settings.bufferMs))
        let canReuseQueue = (audioQueue != nil)
            && !eofReached && !isPausedFlag && startAt == 0 && currentURL != url
            && outputDevice == devID
            && !isStopping
            && abs(activeSampleRate - outputRate) < 1.0
            && activeDeviceUID == desiredUID
            && activeExclusive == settings.exclusiveMode
            && activeBufferMs == desiredBufferMs

        activeGeneration = gen
        outputDevice = devID
        sourceHz = Int(sourceRate)
        usingPipe = newPipeProc != nil
        if canReuseQueue {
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

            startProgressTimer()
            updateNowPlaying(track: track, isPlaying: true, elapsed: startAt)
            DispatchQueue.main.async { [weak self] in
                guard self?.isCurrent(gen) == true else { return }
                self?.onStateChanged?(true)
            }
            return
        }
        stateLock.unlock()

        teardownQueueOnly()

        let layout = computeBufferLayout(sampleRate: outputRate, bufferMs: desiredBufferMs)
        bufferCount = layout.count
        framesPerBuffer = layout.frames

        if settings.exclusiveMode {
            if CoreAudioHAL.setHogMode(devID, enable: true) {
                stateLock.lock()
                hoggedDeviceID = devID
                stateLock.unlock()
            }
        }

        stateLock.lock()
        isStopping = false
        pendingAudioBuffers = 0
        isPausedFlag = false
        eofReached = false
        finishedNotified = false
        currentTrack = track
        currentURL = url
        currentSampleRate = outputRate
        currentDuration = exactDuration
        playedFrames = 0
        seekBaseSeconds = max(0.0, startAt)
        stateLock.unlock()

        decoderLock.lock()
        extFile = newExt
        pipeProcess = newPipeProc
        pipeHandle = newPipeHandle
        decoderLock.unlock()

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
            fail(gen, "CoreAudio AudioQueue 创建失败 (\(qStatus))")
            return
        }

        if let dev = targetDev {
            let cfUID: CFString = dev.uid as CFString
            var uidRef = Unmanaged.passRetained(cfUID)
            defer { uidRef.release() }
            let selected = AudioQueueSetProperty(
                q,
                kAudioQueueProperty_CurrentDevice,
                &uidRef,
                UInt32(MemoryLayout<Unmanaged<CFString>>.size)
            )
            guard selected == noErr else {
                AudioQueueDispose(q, true)
                fail(gen, "无法使用所选音频设备")
                return
            }
        }

        stateLock.lock()
        audioQueue = q
        activeDeviceUID = desiredUID
        activeSampleRate = outputRate
        activeExclusive = settings.exclusiveMode
        activeBufferMs = desiredBufferMs
        stateLock.unlock()

        let byteSize = framesPerBuffer * 8
        for _ in 0..<bufferCount {
            var bufRef: AudioQueueBufferRef?
            if AudioQueueAllocateBuffer(q, byteSize, &bufRef) == noErr, let buf = bufRef {
                fillAndEnqueue(queue: q, buffer: buf)
            }
        }

        stateLock.lock()
        let hasAudio = pendingAudioBuffers > 0
        let stillCurrent = gen == playGeneration
        stateLock.unlock()
        guard stillCurrent else { teardownQueueOnly(); return }
        guard hasAudio else { fail(gen, "无法读取音频数据"); return }
        let startSt = AudioQueueStart(q, nil)
        if startSt != noErr {
            fail(gen, "CoreAudio 启动播放失败 (\(startSt))")
            return
        }

        stateLock.lock()
        isPlayingFlag = true
        stateLock.unlock()

        startProgressTimer()
        updateNowPlaying(track: track, isPlaying: true, elapsed: startAt)
        DispatchQueue.main.async { [weak self] in
            guard self?.isCurrent(gen) == true else { return }
            self?.onStateChanged?(true)
        }
    }

    private func isCurrent(_ generation: UInt64) -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return playGeneration == generation
    }

    private func fail(_ generation: UInt64, _ message: String) {
        guard isCurrent(generation) else { return }
        teardownQueueOnly()
        DispatchQueue.main.async { [weak self] in
            guard let self, self.isCurrent(generation) else { return }
            self.onError?(message)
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
        dsp.triggerFadeOut(durationMs: 12.0)
        loaderQueue.asyncAfter(deadline: .now() + 0.018) { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let stillPaused = self.isPausedFlag && !self.isPlayingFlag && self.playGeneration == gen && self.audioQueue == q
            self.stateLock.unlock()
            if stillPaused {
                if AudioQueuePause(q) != noErr { self.fail(gen, "无法暂停音频设备") }
            }
        }
        if let track {
            updateNowPlaying(track: track, isPlaying: false, elapsed: elapsed)
        }
        DispatchQueue.main.async { [weak self] in
            guard self?.isCurrent(gen) == true else { return }
            self?.onStateChanged?(false)
        }
    }

    func resume() {
        loaderQueue.async { [weak self] in
            guard let self else { return }
            self.stateLock.lock()
            let q = self.audioQueue
            let canResume = self.isPausedFlag && !self.isStopping && !self.isPlayingFlag
            let track = self.currentTrack
            let elapsed = self.currentElapsedLocked()
            let gen = self.activeGeneration
            self.stateLock.unlock()
            guard canResume, let q, self.isCurrent(gen) else { return }
            self.dsp.triggerFadeIn(durationMs: 15)
            guard AudioQueueStart(q, nil) == noErr else {
                self.fail(gen, "无法继续播放，请检查输出设备")
                return
            }
            self.stateLock.lock()
            self.isPlayingFlag = true
            self.isPausedFlag = false
            self.stateLock.unlock()
            if let track { self.updateNowPlaying(track: track, isPlaying: true, elapsed: elapsed) }
            DispatchQueue.main.async {
                guard self.isCurrent(gen) else { return }
                self.onStateChanged?(true)
            }
        }
    }

    func stop() {
        stateLock.lock()
        playGeneration &+= 1
        let gen = playGeneration
        isPlayingFlag = false
        isStopping = true
        stateLock.unlock()
        loaderQueue.async { [weak self] in
            guard let self else { return }
            self.teardownQueueOnly()
            DispatchQueue.main.async {
                guard self.isCurrent(gen) else { return }
                if self.systemMedia {
                    MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
                    MPNowPlayingInfoCenter.default().playbackState = .stopped
                }
                self.onStateChanged?(false)
            }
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
        let hogDev = hoggedDeviceID
        hoggedDeviceID = AudioDeviceID(kAudioObjectUnknown)
        stateLock.unlock()

        if let proc = pipeProcess, proc.isRunning { proc.terminate() }
        if let q {
            AudioQueueStop(q, true)
            AudioQueueDispose(q, true)
        }

        decoderLock.lock()
        if let ef = extFile { ExtAudioFileDispose(ef); extFile = nil }
        if let fh = pipeHandle { try? fh.close(); pipeHandle = nil }
        pipeProcess = nil
        if let pef = preloadedExt { ExtAudioFileDispose(pef); preloadedExt = nil }
        preloadedTrack = nil
        preloadedURL = nil
        decoderLock.unlock()

        if hogDev != kAudioObjectUnknown {
            CoreAudioHAL.setHogMode(hogDev, enable: false)
        }
        dsp.resetState()
    }

    // MARK: - AudioQueue Callback & Sample-Accurate Gapless Buffer Filling

    private static let audioQueueCallback: AudioQueueOutputCallback = { userData, queue, buffer in
        guard let userData else { return }
        let engine = Unmanaged<AudioEngine>.fromOpaque(userData).takeUnretainedValue()
        engine.fillAndEnqueue(queue: queue, buffer: buffer, returned: true)
    }

    private func fillAndEnqueue(queue: AudioQueueRef, buffer: AudioQueueBufferRef, returned: Bool = false) {
        stateLock.lock()
        let stopping = isStopping || audioQueue != queue
        let gen = activeGeneration
        if returned && !stopping { pendingAudioBuffers = max(0, pendingAudioBuffers - 1) }
        let paused = isPausedFlag
        stateLock.unlock()

        if stopping { return }

        let byteSize = Int(framesPerBuffer * 8)
        let dstPtr = buffer.pointee.mAudioData.assumingMemoryBound(to: Float.self)

        if paused {
            stateLock.lock()
            pendingAudioBuffers += 1
            stateLock.unlock()
            memset(buffer.pointee.mAudioData, 0, byteSize)
            buffer.pointee.mAudioDataByteSize = framesPerBuffer * 8
            AudioQueueEnqueueBuffer(queue, buffer, 0, nil)
            return
        }

        var readFrames: UInt32 = 0
        var transitionedTrack: (Track, Double)?
        var processedFrames = 0
        var readFailed = false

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
            readFailed = st != noErr
            if st == noErr && numFrames > 0 {
                readFrames = numFrames
            }

            // Sample-accurate Gapless Transition: if current track reached EOF and next track is pre-opened,
            // immediately swap in-callback and fill the remaining frames with zero silence gap!
            if !readFailed, readFrames < framesPerBuffer, let nextEF = preloadedExt, let nextTrack = preloadedTrack {
                processedFrames = Int(readFrames)
                dsp.processInterleavedStereo(dstPtr, frameCount: processedFrames)
                ExtAudioFileDispose(ef)
                extFile = nextEF
                preloadedExt = nil
                let nextURL = preloadedURL
                let nextDur = preloadedDuration
                let nextRG = preloadedReplayGainDb
                let nextCfg = preloadedSettings
                preloadedTrack = nil
                preloadedURL = nil
                preloadedSettings = nil

                let remaining = framesPerBuffer - readFrames
                if remaining > 0 {
                    var remFrames = remaining
                    let offsetPtr = buffer.pointee.mAudioData.advanced(by: Int(readFrames) * 8)
                    var remABL = AudioBufferList(
                        mNumberBuffers: 1,
                        mBuffers: AudioBuffer(
                            mNumberChannels: 2,
                            mDataByteSize: remaining * 8,
                            mData: offsetPtr
                        )
                    )
                    if ExtAudioFileRead(nextEF, &remFrames, &remABL) == noErr && remFrames > 0 {
                        readFrames += remFrames
                    }
                }

                if let cfg = nextCfg {
                    dsp.resetState()
                    dsp.updateLive(settings: cfg, replayGainDb: nextRG)
                }

                stateLock.lock()
                currentTrack = nextTrack
                currentURL = nextURL
                currentDuration = nextDur
                sourceHz = preloadedSourceHz
                playedFrames = Int64(readFrames) - Int64(processedFrames)
                seekBaseSeconds = 0.0
                eofReached = false
                finishedNotified = false
                stateLock.unlock()

                transitionedTrack = (nextTrack, nextDur)
            }
        } else if let fh = pipeHandle {
            var collected = Data()
            collected.reserveCapacity(byteSize)
            while collected.count < byteSize {
                let chunk = (try? fh.read(upToCount: byteSize - collected.count)) ?? Data()
                if chunk.isEmpty { break }
                collected.append(chunk)
            }
            if collected.count < byteSize, let proc = pipeProcess {
                proc.waitUntilExit()
                readFailed = proc.terminationStatus != 0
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

        if readFailed {
            stateLock.lock()
            let notify = !finishedNotified
            finishedNotified = true
            stateLock.unlock()
            if notify { loaderQueue.async { [weak self] in self?.fail(gen, "音频读取中断，请检查文件或外置存储") } }
            return
        }
        if let (nextTrack, nextDur) = transitionedTrack {
            updateNowPlaying(track: nextTrack, isPlaying: true, elapsed: 0)
            DispatchQueue.main.async { [weak self] in
                guard self?.isCurrent(gen) == true else { return }
                self?.onGaplessTransition?(nextTrack, nextDur)
            }
        }

        if readFrames > 0 {
            dsp.processInterleavedStereo(dstPtr.advanced(by: processedFrames * 2),
                                         frameCount: Int(readFrames) - processedFrames)
            buffer.pointee.mAudioDataByteSize = readFrames * 8
            stateLock.lock()
            pendingAudioBuffers += 1
            if transitionedTrack == nil { playedFrames += Int64(readFrames) }
            stateLock.unlock()
            if AudioQueueEnqueueBuffer(queue, buffer, 0, nil) != noErr {
                loaderQueue.async { [weak self] in self?.fail(gen, "音频输出缓冲提交失败") }
            }
        } else {
            // EOF is a decoder event. Let every outstanding audio buffer finish first.
            stateLock.lock()
            eofReached = true
            let notify = !finishedNotified && !isStopping && pendingAudioBuffers == 0
            if notify { finishedNotified = true }
            stateLock.unlock()
            if notify {
                DispatchQueue.main.async { [weak self] in
                    guard self?.isCurrent(gen) == true else { return }
                    self?.onTrackFinished?()
                }
            }
        }
    }

    private func makePCMPipe(url: URL, sampleRate: Int, seekSeconds: Double) -> (Process, FileHandle)? {
        let proc = Process()
        let arguments = [
            "-m", "musicdl_tool.native_bridge",
            "decode-pcm", url.path,
            "--sample-rate", "\(sampleRate)",
            "--seek", String(format: "%.3f", seekSeconds),
        ]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do {
            try LibraryStore.configureWorker(proc, root: projectRoot, arguments: arguments)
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
            let gen = self.activeGeneration
            let source = self.sourceHz
            let output = Int(self.currentSampleRate)
            let device = self.activeDeviceUID.isEmpty ? nil : self.outputDevice
            let exclusive = self.hoggedDeviceID != kAudioObjectUnknown
            let viaPython = self.usingPipe
            self.stateLock.unlock()
            guard playing else { return }
            let id = device ?? CoreAudioHAL.defaultOutputDeviceID()
            let rate = CoreAudioHAL.getNominalSampleRate(id).map { Int($0.rounded()) }
            let format = PlaybackFormat(source: source, output: output, deviceRate: rate,
                                        deviceID: id, exclusive: exclusive, viaPython: viaPython)
            DispatchQueue.main.async {
                guard self.isCurrent(gen), self.isPlaying else { return }
                self.onFormat?(format)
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
            DispatchQueue.main.async { self?.onRemotePlayback?(true) }
            return .success
        }
        center.pauseCommand.isEnabled = true
        center.pauseCommand.addTarget { [weak self] _ in
            DispatchQueue.main.async { self?.onRemotePlayback?(false) }
            return .success
        }
        center.togglePlayPauseCommand.isEnabled = true
        center.togglePlayPauseCommand.addTarget { [weak self] _ in
            guard let self else { return .commandFailed }
            DispatchQueue.main.async { self.onRemotePlayback?(!self.isPlaying) }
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
        guard systemMedia else { return }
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
