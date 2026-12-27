import Accelerate
import Foundation

/// Real-time stereo Float32 DSP processor:
/// 10-band biquad peaking EQ + Preamp + ReplayGain + safety-capped volume +
/// click-free fade-in/fade-out ramp + soft limiter.
final class DSPProcessor {
    private struct BiquadCoeffs {
        var b0: Float = 1
        var b1: Float = 0
        var b2: Float = 0
        var a1: Float = 0
        var a2: Float = 0
    }

    private struct BiquadState {
        var x1: Float = 0
        var x2: Float = 0
        var y1: Float = 0
        var y2: Float = 0
    }

    private let lock = NSLock()
    private var sampleRate: Double = 48000.0
    private var eqEnabled: Bool = false
    private var eqGains: [Double] = Array(repeating: 0.0, count: 10)
    private var eqPreampDb: Double = 0.0
    private var replayGainDb: Double = 0.0
    private var linearVolume: Float = 0.25
    private var muted: Bool = false

    // Smooth click-free fade envelope (15 ms ramp)
    private var fadeGain: Float = 1.0
    private var fadeTarget: Float = 1.0
    private var fadeStep: Float = 0.0

    private var coeffs: [BiquadCoeffs] = Array(repeating: BiquadCoeffs(), count: 10)
    private var stateL: [BiquadState] = Array(repeating: BiquadState(), count: 10)
    private var stateR: [BiquadState] = Array(repeating: BiquadState(), count: 10)
    private var activeBands: [Int] = []

    func configure(sampleRate: Double, settings: DSPSettings, replayGainDb: Double, startFadeIn: Bool = false) {
        lock.lock()
        defer { lock.unlock() }
        let srChanged = abs(self.sampleRate - sampleRate) > 1.0
        self.sampleRate = max(8000.0, sampleRate)
        self.eqEnabled = settings.directMode != true && settings.eqEnabled
        self.eqGains = settings.eqGains.count == 10 ? settings.eqGains : Array(repeating: 0.0, count: 10)
        self.eqPreampDb = settings.eqPreampDb
        self.replayGainDb = settings.directMode == true ? 0 : replayGainDb
        self.muted = settings.muted
        self.linearVolume = Float(settings.clampedVolume)
        rebuildCoefficientsLocked()
        if srChanged || startFadeIn {
            resetStateLocked()
        }
        if startFadeIn {
            triggerFadeInLocked(durationMs: 15.0)
        }
    }

    func updateLive(settings: DSPSettings, replayGainDb: Double? = nil) {
        lock.lock()
        defer { lock.unlock() }
        self.eqEnabled = settings.directMode != true && settings.eqEnabled
        self.eqGains = settings.eqGains.count == 10 ? settings.eqGains : Array(repeating: 0.0, count: 10)
        self.eqPreampDb = settings.eqPreampDb
        if settings.directMode == true { self.replayGainDb = 0 }
        else if let rg = replayGainDb {
            self.replayGainDb = rg
        }
        self.muted = settings.muted
        self.linearVolume = Float(settings.clampedVolume)
        rebuildCoefficientsLocked()
    }

    func triggerFadeIn(durationMs: Double = 15.0) {
        lock.lock()
        defer { lock.unlock() }
        triggerFadeInLocked(durationMs: durationMs)
    }

    func triggerFadeOut(durationMs: Double = 12.0) {
        lock.lock()
        defer { lock.unlock() }
        let frames = max(1.0, sampleRate * (durationMs / 1000.0))
        fadeTarget = 0.0
        fadeStep = -Float(1.0 / frames)
    }

    func resetStateAndFadeIn(durationMs: Double = 15.0) {
        lock.lock()
        defer { lock.unlock() }
        resetStateLocked()
        triggerFadeInLocked(durationMs: durationMs)
    }

    func resetState() {
        lock.lock()
        defer { lock.unlock() }
        resetStateLocked()
    }

    private func triggerFadeInLocked(durationMs: Double) {
        let frames = max(1.0, sampleRate * (durationMs / 1000.0))
        fadeGain = 0.0
        fadeTarget = 1.0
        fadeStep = Float(1.0 / frames)
    }

    /// Process interleaved stereo Float32 samples in-place (`frameCount * 2` floats).
    func processInterleavedStereo(_ buffer: UnsafeMutablePointer<Float>, frameCount: Int) {
        guard frameCount > 0 else { return }
        lock.lock()
        defer { lock.unlock() }

        let totalSamples = frameCount * 2
        if muted || linearVolume <= 0.0001 || (fadeGain <= 0.00001 && fadeTarget == 0.0) {
            memset(buffer, 0, totalSamples * MemoryLayout<Float>.size)
            fadeGain = fadeTarget == 0.0 ? 0.0 : fadeGain
            return
        }

        // Combined linear gain: volume * ReplayGain * (EQ preamp when EQ is enabled)
        let totalDb = replayGainDb + (eqEnabled ? eqPreampDb : 0.0)
        let dbLinear = Float(pow(10.0, totalDb / 20.0))
        let gain = linearVolume * dbLinear
        let isRamping = (fadeStep != 0.0) && (fadeGain != fadeTarget)

        if eqEnabled && !activeBands.isEmpty {
            for f in 0..<frameCount {
                let idx = f * 2
                var l = buffer[idx]
                var r = buffer[idx + 1]
                for b in activeBands {
                    let c = coeffs[b]
                    var sL = stateL[b]
                    let yL = c.b0 * l + c.b1 * sL.x1 + c.b2 * sL.x2 - c.a1 * sL.y1 - c.a2 * sL.y2
                    sL.x2 = sL.x1; sL.x1 = l; sL.y2 = sL.y1; sL.y1 = yL
                    stateL[b] = sL
                    l = yL

                    var sR = stateR[b]
                    let yR = c.b0 * r + c.b1 * sR.x1 + c.b2 * sR.x2 - c.a1 * sR.y1 - c.a2 * sR.y2
                    sR.x2 = sR.x1; sR.x1 = r; sR.y2 = sR.y1; sR.y1 = yR
                    stateR[b] = sR
                    r = yR
                }
                let effGain = gain * nextFadeGainLocked()
                buffer[idx] = Self.softClip(l * effGain)
                buffer[idx + 1] = Self.softClip(r * effGain)
            }
        } else if isRamping {
            for f in 0..<frameCount {
                let effGain = gain * nextFadeGainLocked()
                let idx = f * 2
                buffer[idx] = Self.softClip(buffer[idx] * effGain)
                buffer[idx + 1] = Self.softClip(buffer[idx + 1] * effGain)
            }
        } else {
            // Fast vDSP vectorized path when EQ is flat/disabled and not ramping
            var g = gain * fadeGain
            vDSP_vsmul(buffer, 1, &g, buffer, 1, vDSP_Length(totalSamples))
            var lo: Float = -1.0
            var hi: Float = 1.0
            vDSP_vclip(buffer, 1, &lo, &hi, buffer, 1, vDSP_Length(totalSamples))
        }
    }

    @inline(__always)
    private func nextFadeGainLocked() -> Float {
        if fadeGain == fadeTarget || fadeStep == 0.0 { return fadeGain }
        let g = fadeGain
        let next = fadeGain + fadeStep
        if (fadeStep > 0 && next >= fadeTarget) || (fadeStep < 0 && next <= fadeTarget) {
            fadeGain = fadeTarget
            fadeStep = 0.0
        } else {
            fadeGain = next
        }
        return g
    }

    @inline(__always)
    private static func softClip(_ x: Float) -> Float {
        if x > 0.98 { return 0.98 + 0.02 * tanhf((x - 0.98) / 0.02) }
        if x < -0.98 { return -0.98 + 0.02 * tanhf((x + 0.98) / 0.02) }
        return x
    }

    private func resetStateLocked() {
        for i in 0..<10 {
            stateL[i] = BiquadState()
            stateR[i] = BiquadState()
        }
    }

    private func rebuildCoefficientsLocked() {
        activeBands.removeAll(keepingCapacity: true)
        let q: Double = 1.41421356237
        let nyquist = sampleRate * 0.49
        for i in 0..<10 {
            let db = eqGains[i]
            let fc = DSPSettings.eqBands[i]
            if abs(db) < 0.05 || fc >= nyquist {
                coeffs[i] = BiquadCoeffs()
                continue
            }
            let A = pow(10.0, db / 40.0)
            let w0 = 2.0 * Double.pi * fc / sampleRate
            let cosW0 = cos(w0)
            let alpha = sin(w0) / (2.0 * q)

            let b0 = 1.0 + alpha * A
            let b1 = -2.0 * cosW0
            let b2 = 1.0 - alpha * A
            let a0 = 1.0 + alpha / A
            let a1 = -2.0 * cosW0
            let a2 = 1.0 - alpha / A

            coeffs[i] = BiquadCoeffs(
                b0: Float(b0 / a0),
                b1: Float(b1 / a0),
                b2: Float(b2 / a0),
                a1: Float(a1 / a0),
                a2: Float(a2 / a0)
            )
            activeBands.append(i)
        }
    }
}
