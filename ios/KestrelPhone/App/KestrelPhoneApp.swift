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

/// Kestrel iPhone companion app built on Kestrel's living sky + meadow horizon shaders
/// (`KestrelSkyShader.metal` + `KestrelHorizonView`), with sky-pocket live voice transcripts
/// and Field Notebook paper sheets for approvals and harness configuration.
struct KestrelPhoneCompanionView: View {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var store = KestrelPhoneStore()
    @FocusState private var composerFocused: Bool

    private var bridgeReady: Bool {
        store.bridgeReady
    }

    private var headerSubtitle: String {
        if store.speech.isListening {
            return "Listening on iPhone mic"
        }
        if let profile = store.activeProfile {
            let model = profile.selectedModel.isEmpty ? "Pick model" : profile.selectedModel
            let effort = profile.selectedReasoningEffort.trimmingCharacters(in: .whitespacesAndNewlines)
            return effort.isEmpty ? model : "\(model) · \(effort)"
        }
        return store.runnerOnline ? "On-phone runner live" : "Offline commands"
    }

    private var statusPillColor: Color {
        if store.speech.isListening { return Color(hex: 0xAF2F28) }
        if store.pendingApproval != nil || store.isBusy { return Color(hex: 0xDFCCAA) }
        if store.lastErrorText != nil { return Color(hex: 0xAF2F28) }
        return Color(hex: (store.runnerOnline || bridgeReady) ? 0x7EA097 : 0xDFCCAA)
    }

    private var statusPillTitle: String {
        if store.pendingApproval != nil { return "Confirm" }
        if store.isBusy { return "In flight" }
        if let name = store.activeProfile?.name, !name.isEmpty { return name }
        return "Link"
    }

    var body: some View {
        ZStack(alignment: .bottom) {
            // Living Metal Volumetric Cloud Sky + Wind-Blown Meadow Grass Canvas
            KestrelHorizonView(
                mood: store.currentMood,
                audioLevel: store.speech.audioLevel
            )

            VStack(alignment: .leading, spacing: 0) {
                // Quiet Top Bar (Echo K + Kestrel + Harness/Model/Reasoning pill)
                HStack(alignment: .center, spacing: 11) {
                    KestrelLogoMark(size: 32, showTile: true)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Kestrel")
                            .font(.system(size: 21, weight: .bold))
                            .tracking(-0.7)
                            .foregroundStyle(.white)
                            .shadow(color: Color(hex: 0x042252, opacity: 0.28), radius: 8, y: 1)
                        Text(headerSubtitle)
                            .font(.system(size: 12, design: .monospaced))
                            .foregroundStyle(Color(hex: 0xF7F4EA, opacity: 0.90))
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)
                    }
                    Spacer(minLength: 8)
                    Button {
                        composerFocused = false
                        store.showOnboardingSheet = true
                    } label: {
                        HStack(spacing: 6) {
                            Circle()
                                .fill(statusPillColor)
                                .frame(width: 8, height: 8)
                            Text(statusPillTitle)
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(.white)
                                .lineLimit(1)
                        }
                        .padding(.horizontal, 12)
                        .padding(.vertical, 7)
                        .background(Color(hex: 0x0C1F33, opacity: 0.36))
                        .overlay(Capsule().stroke(Color.white.opacity(0.24), lineWidth: 1))
                        .clipShape(Capsule())
                    }
                    .accessibilityLabel("Harness, model, and reasoning settings")
                }
                .padding(.horizontal, 22)
                .padding(.top, 12)

                // Open Sky Clearing Stage — holds status, live serif voice transcript, or goal
                skyStage
                    .padding(.horizontal, 26)
                    .padding(.top, 52)

                Spacer(minLength: 20)

                // Meadow Ground Stage — live steps / recent hairline / tactile controls
                if let approvalReq = store.pendingApproval {
                    FieldNotebookApprovalSheet(
                        request: approvalReq,
                        onApprove: { store.decideApproval(approve: true) },
                        onDeny: { store.decideApproval(approve: false) }
                    )
                    .transition(.move(edge: .bottom).combined(with: .opacity))
                } else {
                    meadowStage
                        .padding(.horizontal, 22)
                        .padding(.bottom, 14)
                }
            }
        }
        .animation(.spring(response: 0.34, dampingFraction: 0.86), value: store.currentMood)
        .sheet(isPresented: $store.showOnboardingSheet) {
            KestrelOnboardingSheet(store: store)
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

    // MARK: - Open Sky Clearing Stage

    @ViewBuilder
    private var skyStage: some View {
        switch store.currentMood {
        case .listening:
            VStack(alignment: .leading, spacing: 14) {
                let spoken = store.liveVoiceTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
                Text(spoken.isEmpty ? "Listening..." : "“\(spoken)”")
                    .font(.system(size: 30, weight: .regular, design: .serif))
                    .foregroundStyle(.white)
                    .shadow(color: Color(hex: 0x042252, opacity: 0.30), radius: 10, y: 2)
                    .fixedSize(horizontal: false, vertical: true)
                    .animation(.easeOut(duration: 0.12), value: spoken)
            }

        case .running:
            VStack(alignment: .leading, spacing: 8) {
                Text(store.activeGoalTitle.isEmpty ? "Running task..." : store.activeGoalTitle)
                    .font(.system(size: 25, weight: .regular, design: .serif))
                    .foregroundStyle(.white)
                    .shadow(color: Color(hex: 0x042252, opacity: 0.28), radius: 10, y: 2)
                    .lineLimit(3)
            }

        case .approval:
            Text("Waiting on your okay before acting.")
                .font(.system(size: 22, weight: .regular, design: .serif))
                .foregroundStyle(Color(hex: 0xF7F4EA, opacity: 0.94))

        case .done:
            VStack(alignment: .leading, spacing: 8) {
                Text("Done.")
                    .font(.system(size: 14, design: .monospaced))
                    .foregroundStyle(Color(hex: 0xDFCCAA))
                Text(store.lastCompletedSummary ?? "Task completed.")
                    .font(.system(size: 28, weight: .regular, design: .serif))
                    .foregroundStyle(.white)
                    .shadow(color: Color(hex: 0x042252, opacity: 0.26), radius: 10, y: 2)
                    .fixedSize(horizontal: false, vertical: true)
            }

        case .error:
            VStack(alignment: .leading, spacing: 10) {
                Text("Could not complete")
                    .font(.system(size: 27, weight: .regular, design: .serif))
                    .foregroundStyle(.white)
                Text(store.lastErrorText ?? "Check your harness connection and try again.")
                    .font(.system(size: 15))
                    .foregroundStyle(Color(hex: 0xF7F4EA, opacity: 0.92))
                    .fixedSize(horizontal: false, vertical: true)
            }

        case .idle:
            VStack(alignment: .leading, spacing: 8) {
                Text("Ready when you are.")
                    .font(.system(size: 30, weight: .regular, design: .serif))
                    .foregroundStyle(.white)
                    .shadow(color: Color(hex: 0x042252, opacity: 0.26), radius: 10, y: 2)
                Text(store.connectionStatus)
                .font(.system(size: 13, design: .monospaced))
                .foregroundStyle(Color(hex: 0xF7F4EA, opacity: 0.88))
            }
        }
    }

    // MARK: - Meadow Ground Stage

    @ViewBuilder
    private var meadowStage: some View {
        VStack(alignment: .leading, spacing: 14) {
            if store.currentMood == .listening {
                // Live horizon acoustic bars — composer stays completely hidden while speaking!
                HorizonVoiceWave(level: store.speech.audioLevel)
                    .frame(height: 36)
                    .padding(.bottom, 6)

                Text(store.voiceCancelArmed ? "Release to cancel" : "Slide left to cancel")
                    .font(.system(size: 13, design: .monospaced))
                    .foregroundStyle(Color(hex: store.voiceCancelArmed ? 0xF29B91 : 0xDFCCAA))
                    .frame(maxWidth: .infinity, alignment: .center)
            } else if store.currentMood == .running {
                // Real live step sequence in the deep meadow
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(Array(store.liveSteps.enumerated()), id: \.offset) { idx, step in
                        let isCurrent = idx == store.liveSteps.count - 1
                        HStack(spacing: 10) {
                            Text(isCurrent ? "●" : "✓")
                                .font(.system(size: 13, design: .monospaced))
                                .foregroundStyle(Color(hex: isCurrent ? 0xDFCCAA : 0x7EA097))
                            Text(step)
                                .font(.system(size: 15, weight: isCurrent ? .semibold : .regular))
                                .foregroundStyle(Color(hex: 0xF7F4EA, opacity: isCurrent ? 1.0 : 0.72))
                                .lineLimit(1)
                            Spacer()
                        }
                    }
                }
                .padding(.bottom, 6)
            } else if store.currentMood == .error {
                // Directional recovery actions
                Button {
                    Task {
                        store.lastErrorText = nil
                        await store.refreshModelsForActiveProfile()
                        await store.probeRunner()
                    }
                } label: {
                    Text("Reconnect \(store.activeProfile?.name ?? "harness")")
                        .font(.system(size: 16, weight: .semibold))
                        .foregroundStyle(Color(hex: 0x1E5279))
                        .frame(maxWidth: .infinity, minHeight: 54)
                        .background(Color(hex: 0xF7F4EA))
                        .clipShape(Capsule())
                }

                Button {
                    store.showOnboardingSheet = true
                } label: {
                    Text("Switch harness or link new URL")
                        .font(.system(size: 14, weight: .medium))
                        .foregroundStyle(Color(hex: 0xF7F4EA))
                        .frame(maxWidth: .infinity, minHeight: 48)
                        .background(Color(hex: 0x15191E, opacity: 0.56))
                        .overlay(Capsule().stroke(Color(hex: 0xF7F4EA, opacity: 0.24), lineWidth: 1))
                        .clipShape(Capsule())
                }
            } else {
                // Quiet single-line last run hairline (no SaaS card box!)
                if let last = store.recentCommands.first {
                    VStack(alignment: .leading, spacing: 4) {
                        Rectangle()
                            .fill(Color(hex: 0xF7F4EA, opacity: 0.20))
                            .frame(height: 1)
                            .padding(.bottom, 4)
                        Text(store.currentMood == .done ? last.status : last.text)
                            .font(.system(size: 13, design: .monospaced))
                            .foregroundStyle(Color(hex: 0xDFCCAA, opacity: 0.90))
                            .lineLimit(1)
                    }
                    .padding(.horizontal, 4)
                }

                // Quiet optional type bar (only for typed input — voice never dumps text here!)
                HStack(spacing: 10) {
                    TextField(
                        "Task",
                        text: $store.taskInput,
                        prompt: Text(store.currentMood == .done ? "Follow up on this task..." : "Type a task instead...")
                            .foregroundColor(.white.opacity(0.74))
                    )
                    .focused($composerFocused)
                    .submitLabel(.send)
                    .onSubmit {
                        composerFocused = false
                        store.submitCurrentCommand()
                    }
                    .font(.system(size: 15))
                    .foregroundStyle(Color(hex: 0xF7F4EA))
                    .tint(Color(hex: 0x82D3FA))

                    if !store.taskInput.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Button {
                            composerFocused = false
                            store.submitCurrentCommand()
                        } label: {
                            Image(systemName: "arrow.up")
                                .font(.system(size: 14, weight: .bold))
                                .foregroundStyle(.white)
                                .frame(width: 32, height: 32)
                                .background(Color(hex: 0x064ED8))
                                .clipShape(Circle())
                        }
                    }
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 12)
                .background(Color(hex: 0x15191E, opacity: 0.58))
                .overlay(Capsule().stroke(Color(hex: 0xF7F4EA, opacity: 0.20), lineWidth: 1))
                .clipShape(Capsule())
            }

            // Primary bottom meadow anchor: Stop when running, Hold-to-Talk otherwise
            if store.currentMood == .running {
                Button {
                    composerFocused = false
                    store.stopImmediately(source: "Stop button")
                } label: {
                    HStack(spacing: 10) {
                        Circle().fill(Color(hex: 0xF7F4EA)).frame(width: 11, height: 11)
                        Text("Stop immediately")
                            .font(.system(size: 16, weight: .semibold))
                        Spacer()
                        Text("Mac + phone")
                            .font(.system(size: 12, design: .monospaced))
                            .opacity(0.80)
                    }
                    .foregroundStyle(Color(hex: 0xF7F4EA))
                    .padding(.horizontal, 22)
                    .frame(maxWidth: .infinity, minHeight: 58)
                    .background(Color(hex: 0xAF2F28))
                    .clipShape(Capsule())
                }
            } else if store.currentMood != .error {
                holdToTalkButton
            }
        }
    }

    private var holdToTalkButton: some View {
        let listening = store.speech.isListening || store.isHoldingVoice
        return HStack(spacing: 12) {
            Circle()
                .fill(listening ? Color(hex: 0xF7F4EA) : Color(hex: 0x064ED8))
                .frame(width: 12, height: 12)
            Text(
                store.voiceCancelArmed
                    ? "Release to cancel"
                    : (store.isHoldingVoice ? "Release to send" : (store.speech.isListening ? "Tap to send" : "Hold to talk"))
            )
            .font(.system(size: 16, weight: .semibold))
            Spacer()
            Text(listening ? "Listening" : "Release to start")
                .font(.system(size: 12, design: .monospaced))
                .opacity(0.68)
        }
        .foregroundStyle(listening ? Color(hex: 0xF7F4EA) : Color(hex: 0x1E5279))
        .padding(.horizontal, 22)
        .frame(maxWidth: .infinity, minHeight: 58)
        .background(listening ? Color(hex: 0xAF2F28) : Color(hex: 0xF7F4EA))
        .overlay(
            Capsule().stroke(
                Color(hex: 0xF7F4EA, opacity: store.isHoldingVoice ? 0.85 : 0.0),
                lineWidth: 2
            )
        )
        .clipShape(Capsule())
        .scaleEffect(store.isHoldingVoice ? 0.98 : 1.0)
        .animation(.easeOut(duration: 0.12), value: store.isHoldingVoice)
        .contentShape(Capsule())
        .gesture(
            DragGesture(minimumDistance: 0)
                .onChanged { value in
                    composerFocused = false
                    if !store.isHoldingVoice {
                        store.beginHoldToTalk()
                    }
                    store.updateHoldDrag(translationX: value.translation.width)
                }
                .onEnded { _ in
                    store.endHoldToTalk()
                }
        )
        .accessibilityLabel("Hold to talk, release to start task, slide left to cancel")
    }
}

/// Tactile Field Notebook paper approval sheet (#f7f4ea + #1e5279 ink).
private struct FieldNotebookApprovalSheet: View {
    let request: OrchestratorApprovalRequest
    let onApprove: () -> Void
    let onDeny: () -> Void

    var body: some View {
        let approval = request.binding
        VStack(alignment: .leading, spacing: 14) {
            Capsule()
                .fill(Color(hex: 0x1E5279, opacity: 0.22))
                .frame(width: 44, height: 5)
                .frame(maxWidth: .infinity)
                .padding(.top, 10)

            Text("Confirm before Kestrel acts")
                .font(.system(size: 24, weight: .regular, design: .serif))
                .foregroundStyle(Color(hex: 0x1E5279))

            Rectangle().fill(Color(hex: 0x1E5279, opacity: 0.16)).frame(height: 1)

            if let recipient = approval.recipient, !recipient.isEmpty {
                HStack {
                    Text("Recipient")
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(Color(hex: 0x4D6C82))
                        .frame(width: 86, alignment: .leading)
                    Text(recipient)
                        .font(.system(size: 15, weight: .semibold))
                        .foregroundStyle(Color(hex: 0x1E5279))
                }
            }

            if let content = approval.content, !content.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Action")
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(Color(hex: 0x4D6C82))
                    Text("“\(content)”")
                        .font(.system(size: 18, weight: .regular, design: .serif))
                        .foregroundStyle(Color(hex: 0x343C1C))
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            Text("Bound to screen \(approval.observationId) · Single-use · Never auto-approves")
                .font(.system(size: 11, design: .monospaced))
                .foregroundStyle(Color(hex: 0x754019))

            VStack(spacing: 10) {
                Button(action: onApprove) {
                    Text("Confirm and continue")
                        .font(.system(size: 16, weight: .semibold))
                        .foregroundStyle(Color(hex: 0xF7F4EA))
                        .frame(maxWidth: .infinity, minHeight: 52)
                        .background(Color(hex: 0x1E5279))
                        .clipShape(Capsule())
                }
                Button(action: onDeny) {
                    Text("Cancel and keep draft")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundStyle(Color(hex: 0x1E5279))
                        .frame(maxWidth: .infinity, minHeight: 46)
                        .overlay(Capsule().stroke(Color(hex: 0x1E5279, opacity: 0.28), lineWidth: 1.5))
                        .clipShape(Capsule())
                }
            }
            .padding(.top, 4)
        }
        .padding(.horizontal, 24)
        .padding(.bottom, 26)
        .background(Color(hex: 0xF7F4EA))
        .clipShape(RoundedRectangle(cornerRadius: 32, style: .continuous))
        .ignoresSafeArea(edges: .bottom)
    }
}

private struct HorizonVoiceWave: View {
    let level: CGFloat
    private let weights: [CGFloat] = [0.22, 0.38, 0.60, 0.85, 0.72, 1.0, 0.92, 0.78, 0.88, 0.65, 0.48, 0.70, 0.52, 0.34, 0.26, 0.40, 0.28, 0.18]

    var body: some View {
        HStack(spacing: 8) {
            ForEach(0..<weights.count, id: \.self) { idx in
                let h = max(5, (0.22 + level * 0.95) * weights[idx] * 34)
                Capsule()
                    .fill(Color(hex: 0xF7F4EA, opacity: 0.88))
                    .frame(width: 4, height: h)
                    .animation(.easeOut(duration: 0.08), value: level)
            }
        }
        .frame(maxWidth: .infinity, alignment: .center)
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
