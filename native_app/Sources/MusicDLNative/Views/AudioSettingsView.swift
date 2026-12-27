import AppKit
import SwiftUI

// MARK: - DSP & Audio Settings View

private struct PlaybackDetails: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        Section("当前播放链路") {
            if let track = app.currentTrack {
                LabeledContent("音源", value: track.formatBadge)
                if let format = app.playbackFormat {
                    let device = app.outputDevices.first { $0.id == format.deviceID }
                    LabeledContent("解码", value: (format.viaPython ? "PyAV" : "CoreAudio") + " · \(format.source) Hz")
                    LabeledContent("播放器输出", value: "\(format.output) Hz · Float32 双声道")
                    LabeledContent(device?.name ?? "输出设备", value: format.deviceRate.map { "\($0) Hz" } ?? "采样率未知")
                    LabeledContent("设备访问", value: format.exclusive ? "独占" : "共享")
                    if format.source != format.output {
                        Text("播放器正在重采样").foregroundStyle(.orange)
                    }
                    if let rate = format.deviceRate, rate != format.output {
                        Text("设备与播放器采样率不同，系统可能再次转换").foregroundStyle(.orange)
                    } else if format.source == format.output && format.deviceRate == format.output {
                        Text("音源、播放器和设备采样率一致").foregroundStyle(.secondary)
                    }
                } else {
                    Text("开始播放后显示输出设备和采样率").foregroundStyle(.secondary)
                }
            } else {
                Text("暂无播放曲目").foregroundStyle(.secondary)
            }
            Toggle("原采样率直通", isOn: Binding(
                get: { app.dsp.directMode == true },
                set: { app.dsp.directMode = $0; app.applyDeviceOrRateChange() }
            ))
            Text("直通时跳过均衡器、ReplayGain 和软件重采样，保留音量上限、静音和淡入淡出。系统仍可能转换音频。")
                .font(.caption).foregroundStyle(.secondary)
            LabeledContent("均衡器", value: app.dsp.effective.eqEnabled ? "开启" : "关闭")
            LabeledContent("ReplayGain", value: app.dsp.effective.parsedReplayGainMode.label)
        }
    }
}

struct DSPSettingsView: View {
    @EnvironmentObject var app: AppState

    var body: some View {
        Form {
            PlaybackDetails()
            Section("设备与采样率") {
                HStack {
                    Picker("输出设备", selection: $app.dsp.deviceName) {
                        Text("跟随系统默认").tag("")
                        ForEach(app.outputDevices) { dev in
                            Text("\(dev.name) (\(Int(dev.nominalSampleRate)) Hz)").tag(dev.name)
                        }
                    }
                    .onChange(of: app.dsp.deviceName) { _, _ in app.applyDeviceOrRateChange() }

                    Button("刷新设备") { app.refreshAudioDevices() }
                }

                Toggle("无缝播放", isOn: $app.dsp.gaplessEnabled)
                    .onChange(of: app.dsp.gaplessEnabled) { _, _ in app.applyLiveDSP() }

                Toggle("设备采样率跟随音源", isOn: $app.dsp.autoSwitchRate)
                    .onChange(of: app.dsp.autoSwitchRate) { _, _ in app.applyDeviceOrRateChange() }

                Toggle("独占输出设备", isOn: $app.dsp.exclusiveMode)
                    .onChange(of: app.dsp.exclusiveMode) { _, _ in app.applyDeviceOrRateChange() }

                Toggle("软件重采样", isOn: $app.dsp.resampleEnabled)
                    .disabled(app.dsp.autoSwitchRate || app.dsp.directMode == true)
                    .onChange(of: app.dsp.resampleEnabled) { _, _ in app.applyDeviceOrRateChange() }

                if app.dsp.effective.resampleEnabled && !app.dsp.autoSwitchRate {
                    Picker("目标采样率", selection: $app.dsp.targetSampleRate) {
                        ForEach(DSPSettings.sampleRateOptions, id: \.self) { sr in
                            Text("\(sr / 1000 == 44 ? "44.1" : (sr / 1000 == 88 ? "88.2" : (sr / 1000 == 176 ? "176.4" : "\(sr / 1000)"))) kHz").tag(sr)
                        }
                    }
                    .onChange(of: app.dsp.targetSampleRate) { _, _ in app.applyDeviceOrRateChange() }
                }

                Picker("输出缓冲", selection: $app.dsp.bufferMs) {
                    ForEach(DSPSettings.bufferMsOptions, id: \.self) { ms in
                        Text("\(ms) ms" + (ms <= 100 ? "（低延迟）" : "")).tag(ms)
                    }
                }
                .onChange(of: app.dsp.bufferMs) { _, _ in app.applyDeviceOrRateChange() }
            }

            Section("响度与耳机安全保护") {
                Picker("ReplayGain 响度均衡（含 Opus R128）", selection: $app.dsp.replaygainMode) {
                    ForEach(ReplayGainMode.allCases, id: \.rawValue) { m in
                        Text(m.label).tag(m.rawValue)
                    }
                }
                .disabled(app.dsp.directMode == true)
                .onChange(of: app.dsp.replaygainMode) { _, _ in app.applyDeviceOrRateChange() }

                HStack {
                    Text("软件音量安全上限")
                    Slider(value: $app.dsp.maxVolume, in: 0.1...1.0, step: 0.05)
                        .onChange(of: app.dsp.maxVolume) { _, _ in app.applyLiveDSP() }
                    Text("\(Int((app.dsp.maxVolume * 100).rounded()))%")
                        .monospacedDigit()
                        .frame(width: 44, alignment: .trailing)
                }
            }

            Section("均衡器") {
                HStack {
                    Toggle("启用 10 段均衡器", isOn: $app.dsp.eqEnabled)
                        .onChange(of: app.dsp.eqEnabled) { _, _ in app.applyLiveDSP() }
                    Spacer()
                    Menu("加载预设") {
                        ForEach(DSPSettings.eqPresets, id: \.id) { preset in
                            Button(preset.name) { app.applyEQPreset(preset.gains) }
                        }
                    }
                    Button("全部归零") {
                        app.dsp.eqGains = Array(repeating: 0.0, count: 10)
                        app.dsp.eqPreampDb = 0.0
                        app.applyLiveDSP()
                    }
                }

                HStack {
                    Text("前级增益 (Preamp)")
                    Slider(value: $app.dsp.eqPreampDb, in: -12...6, step: 0.5)
                        .onChange(of: app.dsp.eqPreampDb) { _, _ in app.applyLiveDSP() }
                    Text(String(format: "%+.1f dB", app.dsp.eqPreampDb))
                        .monospacedDigit()
                        .frame(width: 64, alignment: .trailing)
                }
                .disabled(!app.dsp.eqEnabled)

                HStack(spacing: 10) {
                    ForEach(0..<10, id: \.self) { idx in
                        VStack(spacing: 6) {
                            Text(String(format: "%+.0f", app.dsp.eqGains[idx]))
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                            Slider(
                                value: Binding(
                                    get: { app.dsp.eqGains[idx] },
                                    set: {
                                        app.dsp.eqGains[idx] = $0
                                        app.applyLiveDSP()
                                    }
                                ),
                                in: -12...12,
                                step: 0.5
                            )
                            .rotationEffect(.degrees(-90))
                            .frame(width: 90, height: 24)
                            .frame(width: 28, height: 96)
                            Text(DSPSettings.eqBandLabels[idx])
                                .font(.caption2)
                        }
                        .frame(maxWidth: .infinity)
                    }
                }
                .padding(.vertical, 6)
                .disabled(!app.dsp.eqEnabled)
            }
            .disabled(app.dsp.directMode == true)
        }
        .formStyle(.grouped)
    }
}
