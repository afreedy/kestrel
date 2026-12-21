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
    @State private var taskInput = ""
    @State private var controlOwner: ControlOwner = .idle
    @State private var macRequired = false
    @State private var isListening = false
    @State private var statusText = "Ready on this iPhone. Mac stays optional when the local runner is active."
    @State private var pendingApproval: PhoneApprovalBinding?

    private var palette: KestrelTokens.Palette {
        colorScheme == .dark ? KestrelTokens.dark : KestrelTokens.light
    }

    private var ruleColor: Color {
        Color(hex: palette.ruleHex, opacity: palette.ruleAlpha)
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
                        Text(macRequired ? "MAC TETHERED SESSION" : "ON-PHONE RUNNER MODE")
                            .font(.system(size: KestrelTokens.textMicro, weight: .medium, design: .monospaced))
                            .tracking(0.8)
                            .foregroundStyle(Color(hex: palette.secondaryHex))
                    }
                    Spacer()
                    if isListening {
                        Text("MIC ON")
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .padding(.vertical, 5)
                            .background(Color(hex: palette.dangerHex))
                            .clipShape(Capsule())
                    } else {
                        Text(controlOwner.rawValue.uppercased())
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .padding(.vertical, 5)
                            .background(Color(hex: controlOwner == .idle ? palette.accentHex : palette.warmHex))
                            .clipShape(Capsule())
                    }
                }
                .padding(.bottom, KestrelTokens.space2)
                .overlay(alignment: .bottom) {
                    Rectangle().fill(ruleColor).frame(height: 1)
                }

                // Telemetry status panel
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
                        Circle()
                            .fill(Color(hex: controlOwner == .idle ? palette.successHex : palette.skyHex))
                            .frame(width: 8, height: 8)
                    }
                    Text(statusText)
                        .font(.system(size: KestrelTokens.textMd, weight: .regular))
                        .foregroundStyle(Color(hex: palette.textHex))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(KestrelTokens.space4)
                .background(Color(hex: palette.surfaceHex))
                .overlay(
                    RoundedRectangle(cornerRadius: KestrelTokens.radiusLg)
                        .stroke(ruleColor, lineWidth: 1)
                )
                .clipShape(RoundedRectangle(cornerRadius: KestrelTokens.radiusLg))

                // Bound affirmative approval card
                if var approval = pendingApproval {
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
                            Text("Content: \(content)")
                                .font(.system(size: KestrelTokens.textXs))
                                .foregroundStyle(Color(hex: palette.mutedHex))
                                .lineLimit(3)
                        }
                        Text("Bound to screen \(approval.observationId). Countdown never auto-approves.")
                            .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                            .foregroundStyle(Color(hex: palette.mutedHex))
                        HStack(spacing: KestrelTokens.space3) {
                            Button {
                                approval.decide(approve: false)
                                pendingApproval = nil
                                statusText = "Action denied."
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
                                approval.decide(approve: true)
                                pendingApproval = nil
                                statusText = "Approved once for \(approval.observationId)."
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
                    TextField("Ask Kestrel on this iPhone...", text: $taskInput)
                        .font(.system(size: KestrelTokens.textBase))
                        .foregroundStyle(Color(hex: palette.textHex))
                    Button {
                        isListening.toggle()
                        statusText = isListening ? "Listening for voice command..." : "Microphone released."
                    } label: {
                        Text(isListening ? "Release Mic" : "Voice")
                            .font(.system(size: KestrelTokens.textXs, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: KestrelTokens.paperHex))
                            .padding(.horizontal, KestrelTokens.space3)
                            .frame(minHeight: 36)
                            .background(Color(hex: isListening ? palette.dangerHex : palette.accentHex))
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

                Spacer()

                // Always-available immediate Stop button (pill shape matching Kestrel CTA)
                Button {
                    isListening = false
                    controlOwner = .manual
                    pendingApproval = nil
                    statusText = "STOPPED immediately. Manual control active."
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
