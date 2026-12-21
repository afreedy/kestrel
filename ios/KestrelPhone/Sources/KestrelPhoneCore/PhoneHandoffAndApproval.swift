import Foundation

/// Control ownership shared between Mac, Phone companion, and manual user (Item 41).
public enum ControlOwner: String, Sendable, Codable {
    case idle
    case mac
    case phone
    case manual
}

public enum HandoffRejection: Error, Equatable, Sendable {
    case manualTakeoverActive
    case concurrentControlBlocked(current: ControlOwner)
    case pendingInputUnreconciled
    case freshObservationRequired
    case staleObservation
}

/// Mutual-exclusion handoff coordinator mirroring Kestrel's Python HandoffCoordinator (Item 41).
public struct PhoneHandoffManager: Sendable {
    public private(set) var owner: ControlOwner = .idle
    public private(set) var manualTakeover: Bool = false
    public private(set) var lastObservationId: String?
    public private(set) var pendingInputUncertain: Bool = false
    public private(set) var generation: Int = 0

    public var macRequired: Bool { owner == .mac }

    public init(initialOwner: ControlOwner = .idle) {
        self.owner = initialOwner
    }

    public mutating func markUncertainInput() {
        pendingInputUncertain = true
    }

    public mutating func markManualTakeover() {
        owner = .manual
        manualTakeover = true
        generation += 1
    }

    public mutating func assertCanAct(as actor: ControlOwner) throws {
        if manualTakeover || owner == .manual {
            throw HandoffRejection.manualTakeoverActive
        }
        if owner != .idle && owner != actor {
            throw HandoffRejection.concurrentControlBlocked(current: owner)
        }
        if owner == .idle {
            owner = actor
        }
    }

    public mutating func transfer(
        to target: ControlOwner,
        freshObservationId: String?,
        inputReconciled: Bool = true,
        explicitHandback: Bool = false
    ) throws {
        if manualTakeover && target != .idle && !explicitHandback {
            throw HandoffRejection.manualTakeoverActive
        }
        if pendingInputUncertain && !inputReconciled {
            throw HandoffRejection.pendingInputUnreconciled
        }
        if target != .idle {
            guard let obs = freshObservationId, !obs.isEmpty else {
                throw HandoffRejection.freshObservationRequired
            }
            if obs == lastObservationId {
                throw HandoffRejection.staleObservation
            }
            lastObservationId = obs
        }
        if inputReconciled {
            pendingInputUncertain = false
        }
        owner = target
        manualTakeover = false
        generation += 1
    }
}

public enum ApprovalRejection: Error, Equatable, Sendable {
    case affirmativeDecisionRequired
    case denied
    case staleScreen
    case recipientMismatch
    case contentMismatch
    case actionMismatch
    case alreadyConsumed
}

/// Context-bound approval matching Kestrel's Mac/MCP semantics (Item 42).
/// Countdown provides extra cancellation time ONLY and never replaces affirmative approval.
public struct PhoneApprovalBinding: Sendable, Equatable {
    public let approvalId: String
    public let observationId: String
    public let actionFingerprint: String
    public let recipient: String?
    public let content: String?
    public let countdownMs: Int
    public private(set) var affirmativelyApproved: Bool = false
    public private(set) var denied: Bool = false
    public private(set) var consumed: Bool = false

    public init(
        approvalId: String,
        observationId: String,
        actionFingerprint: String,
        recipient: String? = nil,
        content: String? = nil,
        countdownMs: Int = 0
    ) {
        self.approvalId = approvalId
        self.observationId = observationId
        self.actionFingerprint = actionFingerprint
        self.recipient = recipient
        self.content = content
        self.countdownMs = max(0, countdownMs)
    }

    public mutating func decide(approve: Bool) {
        if approve {
            affirmativelyApproved = true
        } else {
            denied = true
        }
    }

    public mutating func verifyAndConsume(
        currentObservationId: String,
        actionFingerprint: String,
        recipient: String?,
        content: String?
    ) throws {
        if consumed { throw ApprovalRejection.alreadyConsumed }
        if denied { throw ApprovalRejection.denied }
        if !affirmativelyApproved { throw ApprovalRejection.affirmativeDecisionRequired }
        if currentObservationId != self.observationId { throw ApprovalRejection.staleScreen }
        if actionFingerprint != self.actionFingerprint { throw ApprovalRejection.actionMismatch }
        if self.recipient != nil && recipient != self.recipient { throw ApprovalRejection.recipientMismatch }
        if self.content != nil && content != self.content { throw ApprovalRejection.contentMismatch }
        consumed = true
    }
}
