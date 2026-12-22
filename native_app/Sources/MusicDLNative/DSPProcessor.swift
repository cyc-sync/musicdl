import Accelerate
import Foundation

/// Real-time stereo Float32 DSP processor:
/// 10-band biquad peaking EQ + Preamp + ReplayGain + safety-capped volume + soft limiter.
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

    private var coeffs: [BiquadCoeffs] = Array(repeating: BiquadCoeffs(), count: 10)
    private var stateL: [BiquadState] = Array(repeating: BiquadState(), count: 10)
    private var stateR: [BiquadState] = Array(repeating: BiquadState(), count: 10)
    private var activeBands: [Int] = []

    func configure(sampleRate: Double, settings: DSPSettings, replayGainDb: Double) {
        lock.lock()
        defer { lock.unlock() }
        let srChanged = abs(self.sampleRate - sampleRate) > 1.0
        self.sampleRate = max(8000.0, sampleRate)
        self.eqEnabled = settings.eqEnabled
        self.eqGains = settings.eqGains.count == 10 ? settings.eqGains : Array(repeating: 0.0, count: 10)
        self.eqPreampDb = settings.eqPreampDb
        self.replayGainDb = replayGainDb
        self.muted = settings.muted
        self.linearVolume = Float(settings.clampedVolume)
        rebuildCoefficientsLocked()
        if srChanged {
            resetStateLocked()
        }
    }

    func updateLive(settings: DSPSettings, replayGainDb: Double? = nil) {
        lock.lock()
        defer { lock.unlock() }
        self.eqEnabled = settings.eqEnabled
        self.eqGains = settings.eqGains.count == 10 ? settings.eqGains : Array(repeating: 0.0, count: 10)
        self.eqPreampDb = settings.eqPreampDb
        if let rg = replayGainDb {
            self.replayGainDb = rg
        }
        self.muted = settings.muted
        self.linearVolume = Float(settings.clampedVolume)
        rebuildCoefficientsLocked()
    }

    func resetState() {
        lock.lock()
        defer { lock.unlock() }
        resetStateLocked()
    }

    /// Process interleaved stereo Float32 samples in-place (`frameCount * 2` floats).
    func processInterleavedStereo(_ buffer: UnsafeMutablePointer<Float>, frameCount: Int) {
        guard frameCount > 0 else { return }
        lock.lock()
        defer { lock.unlock() }

        let totalSamples = frameCount * 2
        if muted || linearVolume <= 0.0001 {
            memset(buffer, 0, totalSamples * MemoryLayout<Float>.size)
            return
        }

        // Combined linear gain: volume * ReplayGain * (EQ preamp when EQ is enabled)
        let totalDb = replayGainDb + (eqEnabled ? eqPreampDb : 0.0)
        let dbLinear = Float(pow(10.0, totalDb / 20.0))
        let gain = linearVolume * dbLinear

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
                buffer[idx] = Self.softClip(l * gain)
                buffer[idx + 1] = Self.softClip(r * gain)
            }
        } else {
            // Fast vDSP vectorized path when EQ is flat or disabled
            var g = gain
            vDSP_vsmul(buffer, 1, &g, buffer, 1, vDSP_Length(totalSamples))
            var lo: Float = -1.0
            var hi: Float = 1.0
            vDSP_vclip(buffer, 1, &lo, &hi, buffer, 1, vDSP_Length(totalSamples))
        }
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
