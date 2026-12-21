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

struct FloatingControllerView: View {
    @StateObject private var model = EngineBridgeModel()

    var body: some View {
        VStack(spacing: 10) {
            HStack {
                Circle()
                    .fill(model.state.sessionId != nil ? Color.green : Color.secondary)
                    .frame(width: 8, height: 8)
                Text("Kestrel Controller")
                    .font(.headline)
                Spacer()
                Text("Owner: \(model.state.controlOwner)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

            ZStack {
                RoundedRectangle(cornerRadius: 12)
                    .fill(Color.black.opacity(0.88))
                if let img = model.previewImage {
                    Image(nsImage: img)
                        .resizable()
                        .scaledToFit()
                        .clipShape(RoundedRectangle(cornerRadius: 10))
                } else {
                    Text(model.state.currentStep)
                        .font(.caption)
                        .foregroundStyle(.white.opacity(0.8))
                }
            }
            .frame(height: 360)

            HStack {
                Text(model.state.currentStep)
                    .font(.caption)
                    .lineLimit(1)
                Spacer()
                if model.state.listening {
                    Text("MIC ON")
                        .font(.caption2.bold())
                        .foregroundStyle(.red)
                }
            }

            if let pending = model.state.pendingApproval {
                VStack(alignment: .leading, spacing: 6) {
                    Text("Approval Required: \(pending.summary)")
                        .font(.subheadline.bold())
                    if let recipient = pending.recipient {
                        Text("Recipient: \(recipient)").font(.caption)
                    }
                    if let content = pending.content {
                        Text("Content: \(content)").font(.caption).lineLimit(2)
                    }
                    HStack {
                        Button("Deny", role: .destructive) { model.decideApproval(false) }
                        Spacer()
                        Button("Approve") { model.decideApproval(true) }
                            .buttonStyle(.borderedProminent)
                    }
                }
                .padding(8)
                .background(Color.orange.opacity(0.15))
                .clipShape(RoundedRectangle(cornerRadius: 8))
            }

            HStack(spacing: 6) {
                TextField("Command for iPhone...", text: $model.commandText)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { model.sendTypedCommand() }
                Button(model.state.listening ? "End Mic" : "PTT") {
                    model.togglePushToTalk()
                }
            }

            HStack(spacing: 8) {
                Button(model.state.sessionId == nil ? "Connect" : "Release") {
                    if model.state.sessionId == nil {
                        model.startEngine()
                    } else {
                        model.releasePhone()
                    }
                }
                Button(model.state.paused ? "Resume" : "Pause") {
                    model.togglePause()
                }
                .disabled(model.state.sessionId == nil)
                Spacer()
                Button("STOP") {
                    model.stopImmediately()
                }
                .buttonStyle(.borderedProminent)
                .tint(.red)
            }
        }
        .padding(12)
        .frame(width: 300)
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
