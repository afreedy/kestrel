#if os(iOS)
import KestrelPhoneCore
import SwiftUI

private extension Color {
    init(hex: UInt32, opacity: Double = 1.0) {
        let r = Double((hex >> 16) & 0xFF) / 255.0
        let g = Double((hex >> 8) & 0xFF) / 255.0
        let b = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: r, green: g, blue: b, opacity: opacity)
    }
}

/// Native SwiftUI iPhone companion app styled with Kestrel meadow/paper/sky design tokens.
struct KestrelPhoneCompanionView: View {
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var store = KestrelPhoneStore()
    @FocusState private var composerFocused: Bool

    private var palette: KestrelTokens.Palette {
        colorScheme == .dark ? KestrelTokens.dark : KestrelTokens.light
    }

    private var ruleColor: Color {
        Color(hex: palette.ruleHex, opacity: palette.ruleAlpha)
    }

    private var subtitleText: String {
        if let profile = store.activeProfile {
            let model = profile.selectedModel.isEmpty ? "PICK MODEL" : profile.selectedModel
            let effort = profile.selectedReasoningEffort.trimmingCharacters(in: .whitespacesAndNewlines)
            if !effort.isEmpty {
                return "\(profile.name.uppercased()) · \(model) · \(effort.uppercased())"
            }
            return "\(profile.name.uppercased()) · \(model)"
        }
        return store.runnerOnline ? "ON-PHONE RUNNER LIVE · OFFLINE FAST-PATH" : "ON-PHONE COMPANION"
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: KestrelTokens.space4) {
                // Brand + status strip
                HStack(alignment: .center, spacing: KestrelTokens.space3) {
                    KestrelLogoMark(size: 38, showTile: true)
                    VStack(alignment: .leading, spacing: KestrelTokens.space1) {
                        Text("Kestrel")
                            .font(.system(size: KestrelTokens.textXl, weight: .regular, design: .serif))
                            .tracking(-0.9)
                            .foregroundStyle(Color(hex: palette.textHex))
                        Text(subtitleText)
                            .font(.system(size: KestrelTokens.textMicro, weight: .medium, design: .monospaced))
                            .tracking(0.4)
                            .foregroundStyle(Color(hex: palette.secondaryHex))
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)
                    }
                    Spacer()

                    Button {
                        store.showOnboardingSheet = true
                    } label: {
                        Image(systemName: "slider.horizontal.3")
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(Color(hex: palette.textHex))
                            .frame(width: 34, height: 34)
                            .background(Color(hex: palette.controlHex))
                            .overlay(Circle().stroke(ruleColor, lineWidth: 1))
                            .clipShape(Circle())
                    }
                    .accessibilityLabel("Harness and runner settings")

                    if store.speech.isListening {
                        Text("MIC ON")
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .padding(.vertical, 5)
                            .background(Color(hex: palette.dangerHex))
                            .clipShape(Capsule())
                    } else {
                        Text(store.controlOwner.rawValue.uppercased())
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .padding(.vertical, 5)
                            .background(Color(hex: store.controlOwner == .idle ? palette.accentHex : palette.warmHex))
                            .clipShape(Capsule())
                    }
                }
                .padding(.bottom, KestrelTokens.space2)
                .overlay(alignment: .bottom) {
                    Rectangle().fill(ruleColor).frame(height: 1)
                }

                // Telemetry status panel + live Dynamic Island & Harness pills
                VStack(alignment: .leading, spacing: KestrelTokens.space2) {
                    HStack {
                        Text("01")
                            .font(.system(size: KestrelTokens.textXs, weight: .medium, design: .monospaced))
                            .foregroundStyle(Color(hex: palette.creamHex))
                        Text("CURRENT STATE")
                            .font(.system(size: KestrelTokens.textMicro, weight: .medium, design: .monospaced))
                            .tracking(0.9)
                            .foregroundStyle(Color(hex: palette.creamHex))
                        Spacer()

                        Button {
                            store.showOnboardingSheet = true
                        } label: {
                            HStack(spacing: 5) {
                                Circle()
                                    .fill(Color(hex: store.activeProfile != nil ? palette.skyHex : palette.mutedHex))
                                    .frame(width: 7, height: 7)
                                Text(store.activeProfile == nil ? "LINK HARNESS" : "HARNESS")
                                    .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                                    .foregroundStyle(Color(hex: palette.textHex))
                            }
                            .padding(.horizontal, 9)
                            .padding(.vertical, 4)
                            .background(Color(hex: palette.controlHex))
                            .overlay(Capsule().stroke(ruleColor, lineWidth: 1))
                            .clipShape(Capsule())
                        }

                        Button {
                            Task {
                                if store.liveActivity.isActive {
                                    await store.liveActivity.endAll(finalStep: "Dynamic Island paused")
                                    store.statusText = "Dynamic Island paused."
                                } else {
                                    await store.liveActivity.startOrUpdate(
                                        taskTitle: "Kestrel",
                                        phase: store.speech.isListening ? "MIC" : "READY",
                                        currentStep: store.statusText,
                                        controlOwner: store.controlOwner.rawValue,
                                        macRequired: store.macRequired,
                                        listening: store.speech.isListening
                                    )
                                    if let err = store.liveActivity.lastError {
                                        store.statusText = err
                                    } else {
                                        store.statusText = "Dynamic Island active."
                                    }
                                }
                            }
                        } label: {
                            HStack(spacing: 5) {
                                Circle()
                                    .fill(Color(hex: store.liveActivity.isActive ? palette.successHex : palette.mutedHex))
                                    .frame(width: 7, height: 7)
                                Text(store.liveActivity.isActive ? "ISLAND" : "START")
                                    .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                                    .foregroundStyle(Color(hex: palette.textHex))
                            }
                            .padding(.horizontal, 9)
                            .padding(.vertical, 4)
                            .background(Color(hex: palette.controlHex))
                            .overlay(Capsule().stroke(ruleColor, lineWidth: 1))
                            .clipShape(Capsule())
                        }
                    }

                    Text(store.speech.errorMessage ?? store.liveActivity.lastError ?? store.statusText)
                        .font(.system(size: KestrelTokens.textMd, weight: .regular))
                        .foregroundStyle(Color(hex: palette.textHex))
                        .frame(maxWidth: .infinity, alignment: .leading)

                    HStack(spacing: KestrelTokens.space3) {
                        let bridgeReady = store.activeProfile?.kind == .kestrelBridge
                        let statusIcon = store.runnerOnline ? "checkmark.circle.fill" : (bridgeReady ? "wifi" : "circle.dashed")
                        let statusLabel = store.runnerOnline ? "Runner live" : (bridgeReady ? "Mac bridge ready" : "Runner offline")
                        Label(statusLabel, systemImage: statusIcon)
                            .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                            .foregroundStyle(Color(hex: (store.runnerOnline || bridgeReady) ? palette.successHex : palette.secondaryHex))
                        if let ms = store.runnerLatencyMs {
                            Text("\(ms) ms")
                                .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                                .foregroundStyle(Color(hex: palette.secondaryHex))
                        }
                        Spacer()
                        Button("Refresh") {
                            Task { await store.probeRunner() }
                        }
                        .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Color(hex: palette.skyHex))
                    }

                    if store.speech.isListening {
                        VoiceLevelBars(level: store.speech.audioLevel, barColor: Color(hex: palette.dangerHex))
                            .frame(height: 18)
                            .padding(.top, 2)
                    }
                }
                .padding(KestrelTokens.space4)
                .background(Color(hex: palette.surfaceHex))
                .overlay(
                    RoundedRectangle(cornerRadius: KestrelTokens.radiusLg)
                        .stroke(ruleColor, lineWidth: 1)
                )
                .clipShape(RoundedRectangle(cornerRadius: KestrelTokens.radiusLg))

                // Bound affirmative approval card
                if let approvalReq = store.pendingApproval {
                    let approval = approvalReq.binding
                    VStack(alignment: .leading, spacing: KestrelTokens.space2) {
                        Text("AFFIRMATIVE APPROVAL")
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .tracking(0.9)
                            .foregroundStyle(Color(hex: palette.creamHex))
                        Text("Confirm before Kestrel acts")
                            .font(.system(size: KestrelTokens.textLg, weight: .regular, design: .serif))
                            .foregroundStyle(Color(hex: palette.textHex))
                        if let recipient = approval.recipient {
                            Text("Recipient: \(recipient)")
                                .font(.system(size: KestrelTokens.textSm))
                                .foregroundStyle(Color(hex: palette.secondaryHex))
                        }
                        if let content = approval.content {
                            Text("Action: \(content)")
                                .font(.system(size: KestrelTokens.textXs))
                                .foregroundStyle(Color(hex: palette.mutedHex))
                                .lineLimit(3)
                        }
                        Text("Bound to screen \(approval.observationId). Countdown never auto-approves.")
                            .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                            .foregroundStyle(Color(hex: palette.mutedHex))
                        HStack(spacing: KestrelTokens.space3) {
                            Button {
                                store.decideApproval(approve: false)
                            } label: {
                                Text("Deny")
                                    .font(.system(size: KestrelTokens.textSm, weight: .semibold))
                                    .foregroundStyle(Color(hex: palette.textHex))
                                    .frame(maxWidth: .infinity, minHeight: 40)
                                    .background(Color(hex: palette.controlHex))
                                    .overlay(Capsule().stroke(ruleColor, lineWidth: 1))
                                    .clipShape(Capsule())
                            }
                            Button {
                                store.decideApproval(approve: true)
                            } label: {
                                Text("Approve")
                                    .font(.system(size: KestrelTokens.textSm, weight: .semibold))
                                    .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                                    .frame(maxWidth: .infinity, minHeight: 40)
                                    .background(Color(hex: palette.accentHex))
                                    .clipShape(Capsule())
                            }
                        }
                        .padding(.top, KestrelTokens.space1)
                    }
                    .padding(KestrelTokens.space4)
                    .background(Color(hex: palette.surfaceHex))
                    .overlay(
                        RoundedRectangle(cornerRadius: KestrelTokens.radiusLg)
                            .stroke(Color(hex: palette.warmHex), lineWidth: 1.5)
                    )
                    .clipShape(RoundedRectangle(cornerRadius: KestrelTokens.radiusLg))
                }

                // Composer bar
                HStack(spacing: KestrelTokens.space2) {
                    TextField("Ask Kestrel on this iPhone...", text: $store.taskInput)
                        .focused($composerFocused)
                        .submitLabel(.send)
                        .onSubmit {
                            composerFocused = false
                            store.submitCurrentCommand()
                        }
                        .font(.system(size: KestrelTokens.textBase))
                        .foregroundStyle(Color(hex: palette.textHex))

                    if !store.taskInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !store.speech.isListening {
                        Button {
                            composerFocused = false
                            store.submitCurrentCommand()
                        } label: {
                            Image(systemName: "arrow.up")
                                .font(.system(size: 14, weight: .bold))
                                .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                                .frame(width: 34, height: 34)
                                .background(Color(hex: palette.skyHex))
                                .clipShape(Circle())
                        }
                    }

                    Button {
                        composerFocused = false
                        store.toggleVoice()
                    } label: {
                        Text(store.speech.isListening ? "Done" : "Voice")
                            .font(.system(size: KestrelTokens.textXs, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .frame(minHeight: 36)
                            .background(Color(hex: store.speech.isListening ? palette.dangerHex : palette.accentHex))
                            .clipShape(Capsule())
                    }
                }
                .padding(.horizontal, KestrelTokens.space4)
                .padding(.vertical, KestrelTokens.space3)
                .background(Color(hex: palette.controlHex))
                .overlay(
                    RoundedRectangle(cornerRadius: KestrelTokens.radiusXl)
                        .stroke(ruleColor, lineWidth: 1)
                )
                .clipShape(RoundedRectangle(cornerRadius: KestrelTokens.radiusXl))

                // Recent commands log
                if !store.recentCommands.isEmpty {
                    VStack(alignment: .leading, spacing: KestrelTokens.space2) {
                        Text("02 RECENT COMMANDS")
                            .font(.system(size: KestrelTokens.textMicro, weight: .medium, design: .monospaced))
                            .tracking(0.9)
                            .foregroundStyle(Color(hex: palette.creamHex))
                        ForEach(store.recentCommands.prefix(4)) { entry in
                            VStack(alignment: .leading, spacing: 2) {
                                Text(entry.text)
                                    .font(.system(size: KestrelTokens.textSm, weight: .medium))
                                    .foregroundStyle(Color(hex: palette.textHex))
                                    .lineLimit(2)
                                Text(entry.status)
                                    .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                                    .foregroundStyle(Color(hex: palette.secondaryHex))
                                    .lineLimit(2)
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.vertical, 4)
                        }
                    }
                    .padding(KestrelTokens.space4)
                    .background(Color(hex: palette.surfaceHex))
                    .overlay(
                        RoundedRectangle(cornerRadius: KestrelTokens.radiusLg)
                            .stroke(ruleColor, lineWidth: 1)
                    )
                    .clipShape(RoundedRectangle(cornerRadius: KestrelTokens.radiusLg))
                }

                Spacer()

                // Dedicated Hold-to-Talk primary button (hold to transcribe, release to send & start; quick tap toggles)
                HStack(spacing: KestrelTokens.space2) {
                    Image(systemName: store.speech.isListening ? "waveform" : "mic.fill")
                        .font(.system(size: 16, weight: .semibold))
                    Text(
                        store.isHoldingVoice
                            ? "LISTENING · RELEASE TO SEND"
                            : (store.speech.isListening ? "TAP TO SEND VOICE TASK" : "HOLD TO TALK · RELEASE TO START")
                    )
                    .font(.system(size: KestrelTokens.textXs, weight: .semibold, design: .monospaced))
                    .tracking(0.6)
                }
                .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                .frame(maxWidth: .infinity, minHeight: 54)
                .background(Color(hex: store.speech.isListening ? palette.dangerHex : palette.accentHex))
                .overlay(
                    Capsule().stroke(
                        Color(hex: store.isHoldingVoice ? KestrelTokens.paperHex : palette.accentHex, opacity: store.isHoldingVoice ? 0.65 : 0.0),
                        lineWidth: 2
                    )
                )
                .clipShape(Capsule())
                .scaleEffect(store.isHoldingVoice ? 0.98 : 1.0)
                .animation(.easeOut(duration: 0.12), value: store.isHoldingVoice)
                .contentShape(Capsule())
                .gesture(
                    DragGesture(minimumDistance: 0)
                        .onChanged { _ in
                            composerFocused = false
                            if !store.isHoldingVoice {
                                store.beginHoldToTalk()
                            }
                        }
                        .onEnded { _ in
                            store.endHoldToTalk()
                        }
                )
                .accessibilityLabel("Hold to talk, release to send and start task")

                // Always-available immediate Stop button
                Button {
                    composerFocused = false
                    store.stopImmediately(source: "Stop button")
                } label: {
                    Label("STOP IMMEDIATELY", systemImage: "stop.circle.fill")
                        .font(.system(size: KestrelTokens.textSm, weight: .semibold, design: .monospaced))
                        .tracking(0.6)
                        .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                        .frame(maxWidth: .infinity, minHeight: 48)
                        .background(Color(hex: palette.dangerHex))
                        .clipShape(Capsule())
                }
            }
            .padding(KestrelTokens.space4)
            .background(Color(hex: palette.canvasHex).ignoresSafeArea())
            .toolbar(.hidden, for: .navigationBar)
            .sheet(isPresented: $store.showOnboardingSheet) {
                KestrelOnboardingSheet(store: store)
            }
        }
        .task {
            await store.onAppear()
        }
        .onOpenURL { url in
            store.handleIncomingURL(url)
        }
        .onChange(of: scenePhase) { _, newPhase in
            store.handleScenePhase(newPhase)
        }
        .onReceive(NotificationCenter.default.publisher(for: .kestrelPhoneStopRequested)) { _ in
            store.stopImmediately(source: "Dynamic Island")
        }
        .onReceive(NotificationCenter.default.publisher(for: .kestrelStartVoiceShortcut)) { _ in
            store.startVoiceFromShortcut()
        }
    }
}

private struct VoiceLevelBars: View {
    let level: CGFloat
    let barColor: Color

    var body: some View {
        HStack(spacing: 4) {
            ForEach(0..<12, id: \.self) { idx in
                let threshold = CGFloat(idx + 1) / 12.0
                let active = level >= threshold * 0.85
                Capsule()
                    .fill(active ? barColor : barColor.opacity(0.22))
                    .frame(maxWidth: .infinity)
                    .frame(height: active ? 16 : 6)
                    .animation(.easeOut(duration: 0.08), value: level)
            }
        }
    }
}

@main
struct KestrelPhoneApp: App {
    var body: some Scene {
        WindowGroup {
            KestrelPhoneCompanionView()
        }
    }
}
#endif
