import Foundation

/// Context-bound pending approval displayed in the desktop controller (Item 42).
/// A countdown provides extra cancellation time ONLY and never auto-approves.
public struct PendingApproval: Sendable, Equatable, Identifiable {
    public var id: String { approvalId }
    public let approvalId: String
    public let sessionId: String
    public let frameId: String
    public let actionFingerprint: String
    public let reason: String
    public let summary: String
    public let target: String
    public let recipient: String?
    public let content: String?
    public let requiresAffirmative: Bool
    public let countdownMs: Int

    public init(
        approvalId: String,
        sessionId: String,
        frameId: String,
        actionFingerprint: String,
        reason: String,
        summary: String,
        target: String,
        recipient: String? = nil,
        content: String? = nil,
        requiresAffirmative: Bool = true,
        countdownMs: Int = 0
    ) {
        self.approvalId = approvalId
        self.sessionId = sessionId
        self.frameId = frameId
        self.actionFingerprint = actionFingerprint
        self.reason = reason
        self.summary = summary
        self.target = target
        self.recipient = recipient
        self.content = content
        self.requiresAffirmative = requiresAffirmative
        self.countdownMs = countdownMs
    }

    public func matches(sessionId: String, frameId: String, actionFingerprint: String) -> Bool {
        self.sessionId == sessionId
            && self.frameId == frameId
            && self.actionFingerprint == actionFingerprint
    }
}

/// Pure controller state machine for the floating Mac desktop controller (Item 29).
public struct ControllerState: Sendable, Equatable {
    public var connected: Bool = false
    public var sessionId: String?
    public var transport: String?
    public var captureMode: String = "video"
    public var controlOwner: String = "idle"
    public var macRequired: Bool = true
    public var paused: Bool = false
    public var listening: Bool = false
    public var currentStep: String = "Idle"
    public var lastFrameId: String?
    public var lastPreviewSeq: UInt32 = 0
    public var pendingApproval: PendingApproval?
    public var recentLog: [String] = []

    public init() {}

    public mutating func applyEvent(_ event: [String: Any]) {
        guard let type = event["type"] as? String else { return }
        switch type {
        case "engine.ready":
            connected = true
            appendLog("Engine ready")
        case "session.state":
            let st = (event["state"] as? String) ?? "closed"
            sessionId = event["session_id"] as? String
            transport = event["transport"] as? String
            if let cap = event["capture"] as? String { captureMode = cap }
            if st == "ready" {
                controlOwner = "mac"
                currentStep = "Connected (\(transport ?? "auto"))"
            } else if st == "closed" {
                sessionId = nil
                pendingApproval = nil
                paused = false
                listening = false
                controlOwner = "idle"
                currentStep = "Released"
            }
            appendLog("Session: \(st)")
        case "step.started":
            let op = (event["op"] as? String) ?? "action"
            currentStep = "Running \(op)..."
        case "step.finished":
            let op = (event["op"] as? String) ?? "action"
            let outcome = (event["outcome"] as? String) ?? "done"
            currentStep = "\(op): \(outcome)"
            appendLog("\(op) -> \(outcome)")
        case "approval.requested":
            pendingApproval = PendingApproval(
                approvalId: (event["approval_id"] as? String) ?? "",
                sessionId: (event["session_id"] as? String) ?? "",
                frameId: (event["frame_id"] as? String) ?? "",
                actionFingerprint: (event["action_fingerprint"] as? String) ?? "",
                reason: (event["reason"] as? String) ?? "consequential",
                summary: (event["summary"] as? String) ?? "Approve action",
                target: (event["target"] as? String) ?? "",
                recipient: event["recipient"] as? String,
                content: event["content"] as? String,
                requiresAffirmative: (event["requires_affirmative"] as? Bool) ?? true,
                countdownMs: (event["countdown_ms"] as? Int) ?? 0
            )
            currentStep = "Approval required"
        case "approval.resolved":
            if let aid = event["approval_id"] as? String, pendingApproval?.approvalId == aid {
                pendingApproval = nil
            }
        case "task.stopped":
            paused = false
            pendingApproval = nil
            listening = false
            currentStep = "Stopped"
            appendLog("STOP (\(event["reason"] as? String ?? "user"))")
        case "task.paused":
            paused = true
            currentStep = "Paused"
        case "task.resumed":
            paused = false
            currentStep = "Resumed"
        case "handoff.state":
            if let owner = event["owner"] as? String { controlOwner = owner }
            if let req = event["mac_required"] as? Bool { macRequired = req }
            appendLog("Control owner: \(controlOwner)")
        case "observation":
            lastFrameId = event["frame_id"] as? String
        default:
            break
        }
    }

    public mutating func setListening(_ active: Bool) {
        listening = active
    }

    public mutating func releaseAll() {
        listening = false
        paused = false
        pendingApproval = nil
        sessionId = nil
        controlOwner = "idle"
        currentStep = "Released"
    }

    private mutating func appendLog(_ line: String) {
        recentLog.append(line)
        if recentLog.count > 25 {
            recentLog.removeFirst(recentLog.count - 25)
        }
    }
}
