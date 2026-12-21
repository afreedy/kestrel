#if os(iOS)
import KestrelPhoneCore
import SwiftUI

/// Native SwiftUI iPhone companion app (Items 38, 39, 41, 42).
struct KestrelPhoneCompanionView: View {
    @State private var taskInput = ""
    @State private var controlOwner: ControlOwner = .idle
    @State private var macRequired = false
    @State private var isListening = false
    @State private var statusText = "Ready (Mac not required when local runner is active)"
    @State private var pendingApproval: PhoneApprovalBinding?

    var body: some View {
        NavigationStack {
            VStack(spacing: 16) {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Control Owner: \(controlOwner.rawValue.capitalized)")
                            .font(.subheadline.bold())
                        Text(macRequired ? "Mac tethered session required" : "On-phone runner mode (Mac optional)")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer()
                    if isListening {
                        Label("Listening", systemImage: "mic.fill")
                            .font(.caption.bold())
                            .foregroundStyle(.red)
                    }
                }
                .padding()
                .background(Color.secondary.opacity(0.12))
                .clipShape(RoundedRectangle(cornerRadius: 12))

                Text(statusText)
                    .font(.footnote)
                    .frame(maxWidth: .infinity, alignment: .leading)

                if var approval = pendingApproval {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("Affirmative Approval Required")
                            .font(.headline)
                        if let recipient = approval.recipient {
                            Text("Recipient: \(recipient)").font(.subheadline)
                        }
                        if let content = approval.content {
                            Text("Content: \(content)").font(.caption)
                        }
                        Text("Bound to screen \(approval.observationId). Countdown never auto-approves.")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                        HStack {
                            Button("Deny", role: .destructive) {
                                approval.decide(approve: false)
                                pendingApproval = nil
                                statusText = "Action denied"
                            }
                            Spacer()
                            Button("Approve") {
                                approval.decide(approve: true)
                                pendingApproval = nil
                                statusText = "Approved once for \(approval.observationId)"
                            }
                            .buttonStyle(.borderedProminent)
                        }
                    }
                    .padding()
                    .background(Color.orange.opacity(0.15))
                    .clipShape(RoundedRectangle(cornerRadius: 12))
                }

                HStack {
                    TextField("Ask Kestrel on this iPhone...", text: $taskInput)
                        .textFieldStyle(.roundedBorder)
                    Button(isListening ? "Release Mic" : "Voice") {
                        isListening.toggle()
                        statusText = isListening ? "Listening for voice command..." : "Microphone released"
                    }
                }

                Spacer()

                Button {
                    isListening = false
                    controlOwner = .manual
                    pendingApproval = nil
                    statusText = "STOPPED immediately. Manual control active."
                } label: {
                    Label("STOP IMMEDIATELY", systemImage: "stop.circle.fill")
                        .font(.headline)
                        .frame(maxWidth: .infinity)
                        .padding(.vertical, 12)
                }
                .buttonStyle(.borderedProminent)
                .tint(.red)
            }
            .padding()
            .navigationTitle("Kestrel")
        }
    }
}
#endif
