import CoreAudio
import Foundation

enum CoreAudioHAL {
    static func defaultOutputDeviceID() -> AudioDeviceID {
        var deviceID = AudioDeviceID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        _ = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr, 0, nil, &size, &deviceID
        )
        return deviceID
    }

    static func listOutputDevices() -> [AudioOutputDevice] {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size
        ) == noErr, size > 0 else { return [] }

        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &ids
        ) == noErr else { return [] }

        return ids.compactMap { devID -> AudioOutputDevice? in
            guard hasOutputStreams(devID),
                  let name = stringProperty(devID, selector: kAudioObjectPropertyName),
                  let uid = stringProperty(devID, selector: kAudioDevicePropertyDeviceUID)
            else { return nil }
            let rate = getNominalSampleRate(devID) ?? 48000.0
            let rates = getAvailableSampleRates(devID)
            return AudioOutputDevice(
                id: devID,
                uid: uid,
                name: name,
                nominalSampleRate: rate,
                availableSampleRates: rates
            )
        }
    }

    static func findDevice(named name: String) -> AudioOutputDevice? {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size
        ) == noErr, size > 0 else { return nil }

        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &ids
        ) == noErr else { return nil }

        let lower = trimmed.lowercased()
        var partialMatch: AudioOutputDevice?
        for devID in ids {
            guard hasOutputStreams(devID),
                  let devName = stringProperty(devID, selector: kAudioObjectPropertyName),
                  let uid = stringProperty(devID, selector: kAudioDevicePropertyDeviceUID)
            else { continue }
            if devName == trimmed {
                return AudioOutputDevice(id: devID, uid: uid, name: devName, nominalSampleRate: 0, availableSampleRates: [])
            }
            if partialMatch == nil && devName.lowercased().contains(lower) {
                partialMatch = AudioOutputDevice(id: devID, uid: uid, name: devName, nominalSampleRate: 0, availableSampleRates: [])
            }
        }
        return partialMatch
    }

    static func getNominalSampleRate(_ deviceID: AudioDeviceID) -> Double? {
        var rate: Float64 = 0
        var size = UInt32(MemoryLayout<Float64>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let st = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &rate)
        return st == noErr ? rate : nil
    }

    static func getAvailableSampleRates(_ deviceID: AudioDeviceID) -> [Double] {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyAvailableNominalSampleRates,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &addr, 0, nil, &size) == noErr, size > 0 else {
            return []
        }
        let count = Int(size) / MemoryLayout<AudioValueRange>.size
        var ranges = [AudioValueRange](repeating: AudioValueRange(), count: count)
        guard AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &ranges) == noErr else {
            return []
        }
        var set = Set<Double>()
        for r in ranges {
            if r.mMinimum > 0 { set.insert(r.mMinimum) }
            if r.mMaximum > 0 { set.insert(r.mMaximum) }
        }
        return set.sorted()
    }

    @discardableResult
    static func setNominalSampleRate(_ deviceID: AudioDeviceID, rate: Double) -> Bool {
        guard deviceID != kAudioObjectUnknown, rate > 0 else { return false }
        if let cur = getNominalSampleRate(deviceID), abs(cur - rate) < 1.0 {
            return true
        }
        var newRate = Float64(rate)
        let size = UInt32(MemoryLayout<Float64>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        return AudioObjectSetPropertyData(deviceID, &addr, 0, nil, size, &newRate) == noErr
    }

    @discardableResult
    static func setHogMode(_ deviceID: AudioDeviceID, enable: Bool) -> Bool {
        guard deviceID != kAudioObjectUnknown else { return false }
        var pid: pid_t = enable ? getpid() : -1
        let size = UInt32(MemoryLayout<pid_t>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyHogMode,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        return AudioObjectSetPropertyData(deviceID, &addr, 0, nil, size, &pid) == noErr
    }

    private static func hasOutputStreams(_ deviceID: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreams,
            mScope: kAudioObjectPropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &addr, 0, nil, &size) == noErr else {
            return false
        }
        return size > 0
    }

    private static func stringProperty(_ deviceID: AudioDeviceID, selector: AudioObjectPropertySelector) -> String? {
        var cfStr: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let st = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &cfStr)
        guard st == noErr, let str = cfStr?.takeRetainedValue() else { return nil }
        return str as String
    }
}
