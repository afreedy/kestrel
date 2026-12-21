import AppKit
import Foundation
import KestrelControllerCore
import SwiftUI

@MainActor
final class EngineBridgeModel: ObservableObject {
    @Published var state = ControllerState()
    @Published var previewImage: NSImage?
    @Published var commandText: String = ""

    private var process: Process?
    private var stdinPipe: Pipe?
    private var stdoutPipe: Pipe?
    private var reqCounter = 0

    func startEngine() {
        guard process == nil else { return }
        let proc = Process()
        let inPipe = Pipe()
        let outPipe = Pipe()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        proc.arguments = ["kestrel", "engine"]
        proc.standardInput = inPipe
        proc.standardOutput = outPipe
        proc.standardError = FileHandle.nullDevice

        outPipe.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let chunk = handle.availableData
            guard !chunk.isEmpty, let text = String(data: chunk, encoding: .utf8) else { return }
            for line in text.split(separator: "\n") {
                guard let data = line.data(using: .utf8),
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
                else { continue }
                let previewB64 = obj["jpeg_b64"] as? String
                let safeData = data
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let parsed = try? JSONSerialization.jsonObject(with: safeData) as? [String: Any] {
                        self.state.applyEvent(parsed)
                    }
                    if let b64 = previewB64, let imgData = Data(base64Encoded: b64), let img = NSImage(data: imgData) {
                        self.previewImage = img
                    }
                }
            }
        }

        do {
            try proc.run()
            self.process = proc
            self.stdinPipe = inPipe
            self.stdoutPipe = outPipe
            send(try EngineProtocol.hello(requestId: nextId()))
            send(try EngineProtocol.sessionOpen(requestId: nextId(), capture: "video", previewTransport: "ndjson"))
        } catch {
            state.currentStep = "Engine launch failed"
        }
    }

    func sendTypedCommand() {
        let trimmed = commandText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        commandText = ""
        if let data = try? EngineProtocol.voiceTranscript(requestId: nextId(), text: trimmed, isFinal: true) {
            send(data)
        }
    }

    func togglePushToTalk() {
        let next = !state.listening
        state.setListening(next)
        if !next {
            // Mic always released when push-to-talk stops.
            state.currentStep = "Listening ended"
        } else {
            state.currentStep = "Listening (push-to-talk)..."
        }
    }

    func togglePause() {
        if state.paused {
            if let d = try? EngineProtocol.taskResume(requestId: nextId()) { send(d) }
        } else {
            if let d = try? EngineProtocol.taskPause(requestId: nextId()) { send(d) }
        }
    }

    func stopImmediately() {
        state.setListening(false)
        if let d = try? EngineProtocol.taskStop(requestId: nextId(), reason: "desktop_ui_stop") {
            send(d)
        }
    }

    func releasePhone() {
        state.releaseAll()
        if let d = try? EngineProtocol.sessionClose(requestId: nextId()) {
            send(d)
        }
        stdoutPipe?.fileHandleForReading.readabilityHandler = nil
        process?.terminate()
        process = nil
        previewImage = nil
    }

    func decideApproval(_ approve: Bool) {
        guard let pending = state.pendingApproval else { return }
        if let d = try? EngineProtocol.approvalDecide(
            requestId: nextId(),
            approvalId: pending.approvalId,
            decision: approve ? "approve" : "deny",
            sessionId: pending.sessionId,
            frameId: pending.frameId
        ) {
            send(d)
        }
    }

    private func nextId() -> String {
        reqCounter += 1
        return "mac_\(reqCounter)"
    }

    private func send(_ data: Data) {
        stdinPipe?.fileHandleForWriting.write(data)
    }
}

private extension Color {
    init(hex: UInt32, opacity: Double = 1.0) {
        let r = Double((hex >> 16) & 0xFF) / 255.0
        let g = Double((hex >> 8) & 0xFF) / 255.0
        let b = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: r, green: g, blue: b, opacity: opacity)
    }
}

struct FloatingControllerView: View {
    @Environment(\.colorScheme) private var colorScheme
    @StateObject private var model = EngineBridgeModel()

    private var p: KestrelDesktopTokens.Palette {
        colorScheme == .dark ? KestrelDesktopTokens.dark : KestrelDesktopTokens.light
    }

    private var ruleColor: Color {
        Color(hex: p.ruleHex, opacity: p.ruleAlpha)
    }

    var body: some View {
        VStack(spacing: KestrelDesktopTokens.space3) {
            HStack {
                Circle()
                    .fill(model.state.sessionId != nil ? Color(hex: p.successHex) : Color(hex: p.mutedHex))
                    .frame(width: 8, height: 8)
                Text("Kestrel")
                    .font(.system(size: KestrelDesktopTokens.textMd, weight: .regular, design: .serif))
                    .foregroundStyle(Color(hex: p.textHex))
                Spacer()
                Text(model.state.controlOwner.uppercased())
                    .font(.system(size: KestrelDesktopTokens.textMicro, weight: .semibold, design: .monospaced))
                    .foregroundStyle(Color(hex: p.secondaryHex))
                    .padding(.horizontal, KestrelDesktopTokens.space2)
                    .padding(.vertical, 3)
                    .background(Color(hex: p.controlHex))
                    .overlay(Capsule().stroke(ruleColor, lineWidth: 1))
                    .clipShape(Capsule())
            }

            ZStack {
                RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusLg)
                    .fill(Color(hex: KestrelDesktopTokens.slateHex))
                    .overlay(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusLg).stroke(ruleColor, lineWidth: 1))
                if let img = model.previewImage {
                    Image(nsImage: img)
                        .resizable()
                        .scaledToFit()
                        .clipShape(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusMd))
                        .padding(KestrelDesktopTokens.space1)
                } else {
                    Text(model.state.currentStep)
                        .font(.system(size: KestrelDesktopTokens.textXs, design: .monospaced))
                        .foregroundStyle(Color(hex: KestrelDesktopTokens.creamHex))
                }
            }
            .frame(height: 360)

            HStack {
                Text(model.state.currentStep)
                    .font(.system(size: KestrelDesktopTokens.textXs, design: .monospaced))
                    .foregroundStyle(Color(hex: p.secondaryHex))
                    .lineLimit(1)
                Spacer()
                if model.state.listening {
                    Text("MIC ON")
                        .font(.system(size: KestrelDesktopTokens.textMicro, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Color(hex: KestrelDesktopTokens.paperHex))
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(Color(hex: p.dangerHex))
                        .clipShape(Capsule())
                }
            }

            if let pending = model.state.pendingApproval {
                VStack(alignment: .leading, spacing: KestrelDesktopTokens.space2) {
                    Text("APPROVAL REQUIRED")
                        .font(.system(size: KestrelDesktopTokens.textMicro, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Color(hex: p.creamHex))
                    Text(pending.summary)
                        .font(.system(size: KestrelDesktopTokens.textSm, weight: .semibold))
                        .foregroundStyle(Color(hex: p.textHex))
                    if let recipient = pending.recipient {
                        Text("Recipient: \(recipient)")
                            .font(.system(size: KestrelDesktopTokens.textXs))
                            .foregroundStyle(Color(hex: p.secondaryHex))
                    }
                    if let content = pending.content {
                        Text("Content: \(content)")
                            .font(.system(size: KestrelDesktopTokens.textXs))
                            .foregroundStyle(Color(hex: p.mutedHex))
                            .lineLimit(2)
                    }
                    HStack {
                        Button("Deny", role: .destructive) { model.decideApproval(false) }
                        Spacer()
                        Button("Approve") { model.decideApproval(true) }
                            .buttonStyle(.borderedProminent)
                            .tint(Color(hex: p.accentHex))
                    }
                }
                .padding(KestrelDesktopTokens.space3)
                .background(Color(hex: p.surfaceHex))
                .overlay(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusLg).stroke(Color(hex: p.warmHex), lineWidth: 1.5))
                .clipShape(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusLg))
            }

            HStack(spacing: KestrelDesktopTokens.space2) {
                TextField("Command for iPhone...", text: $model.commandText)
                    .textFieldStyle(.plain)
                    .font(.system(size: KestrelDesktopTokens.textSm))
                    .foregroundStyle(Color(hex: p.textHex))
                    .padding(.horizontal, KestrelDesktopTokens.space3)
                    .padding(.vertical, KestrelDesktopTokens.space2)
                    .background(Color(hex: p.controlHex))
                    .overlay(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusXl).stroke(ruleColor, lineWidth: 1))
                    .clipShape(RoundedRectangle(cornerRadius: KestrelDesktopTokens.radiusXl))
                    .onSubmit { model.sendTypedCommand() }
                Button(model.state.listening ? "End Mic" : "PTT") {
                    model.togglePushToTalk()
                }
                .tint(Color(hex: p.accentHex))
            }

            HStack(spacing: KestrelDesktopTokens.space2) {
                Button(model.state.sessionId == nil ? "Connect" : "Release") {
                    if model.state.sessionId == nil {
                        model.startEngine()
                    } else {
                        model.releasePhone()
                    }
                }
                .buttonStyle(.borderedProminent)
                .tint(Color(hex: p.accentHex))
                Button(model.state.paused ? "Resume" : "Pause") {
                    model.togglePause()
                }
                .disabled(model.state.sessionId == nil)
                Spacer()
                Button("STOP") {
                    model.stopImmediately()
                }
                .buttonStyle(.borderedProminent)
                .tint(Color(hex: p.dangerHex))
            }
        }
        .padding(KestrelDesktopTokens.space3)
        .frame(width: 312)
        .background(Color(hex: p.canvasHex))
    }
}

@main
struct KestrelControllerApp: App {
    var body: some Scene {
        WindowGroup("Kestrel") {
            FloatingControllerView()
        }
        .windowResizability(.contentSize)
    }
}
