import Testing
@testable import KestrelPhoneCore

struct MockLocalRunner: LocalRunnerTransport {
    let healthy: Bool
    func healthCheck() async -> Bool { healthy }
    func observe(maxDepth: Int) async throws -> String { "s101" }
    func execute(op: String, target: String) async throws -> Bool { true }
}

@Test func independentCrossAppRunAndMicRelease() async throws {
    let loop = PhoneExecutionLoop(runner: MockLocalRunner(healthy: true), macConnected: false)
    try await loop.startListening()
    #expect(await loop.microphoneActive)

    let result = try await loop.runReversibleTask(
        goal: "Open Clock then Settings",
        steps: [("launch", "com.apple.mobiletimer"), ("launch", "com.apple.Preferences")],
        offlineInference: false
    )
    #expect(result.record.stepsCompleted == 2)
    #expect(result.independence.macIndependent)
    #expect(!result.independence.offlineInference)
    #expect(!result.independence.survivesReboot)
    #expect(!result.independence.restartRequiredAfterReboot.isEmpty)
    // Microphone guaranteed released at session end!
    #expect(!(await loop.microphoneActive))
    #expect(!(await loop.isListening))
}

@Test func lifecycleInterruptsStopAndReleaseMic() async throws {
    let loop = PhoneExecutionLoop(runner: MockLocalRunner(healthy: true), macConnected: false)
    try await loop.startListening()
    await loop.handleLifecycleEvent(.phoneCallActive)
    #expect(!(await loop.microphoneActive))
    #expect(!(await loop.isRunning))

    await loop.handleLifecycleEvent(.thermalCritical, thermal: .critical)
    #expect(!(await loop.microphoneActive))
}

@Test func handoffMutualExclusionAndApprovalCountdownNonBypass() throws {
    var handoff = PhoneHandoffManager()
    try handoff.assertCanAct(as: .mac)
    #expect(throws: HandoffRejection.concurrentControlBlocked(current: .mac)) {
        try handoff.assertCanAct(as: .phone)
    }
    handoff.markManualTakeover()
    #expect(throws: HandoffRejection.manualTakeoverActive) {
        try handoff.transfer(to: .phone, freshObservationId: "s2", explicitHandback: false)
    }
    try handoff.transfer(to: .phone, freshObservationId: "s2", explicitHandback: true)
    #expect(handoff.owner == .phone)
    #expect(!handoff.macRequired)

    var approval = PhoneApprovalBinding(
        approvalId: "apr_1",
        observationId: "s2",
        actionFingerprint: "fp123",
        recipient: "Sam",
        content: "Hello",
        countdownMs: 3000
    )
    // Countdown NEVER replaces affirmative approval
    #expect(throws: ApprovalRejection.affirmativeDecisionRequired) {
        try approval.verifyAndConsume(
            currentObservationId: "s2",
            actionFingerprint: "fp123",
            recipient: "Sam",
            content: "Hello"
        )
    }
    approval.decide(approve: true)
    // Stale screen rejected
    #expect(throws: ApprovalRejection.staleScreen) {
        try approval.verifyAndConsume(
            currentObservationId: "s3",
            actionFingerprint: "fp123",
            recipient: "Sam",
            content: "Hello"
        )
    }
    try approval.verifyAndConsume(
        currentObservationId: "s2",
        actionFingerprint: "fp123",
        recipient: "Sam",
        content: "Hello"
    )
    // Single-use replay rejected
    #expect(throws: ApprovalRejection.alreadyConsumed) {
        try approval.verifyAndConsume(
            currentObservationId: "s2",
            actionFingerprint: "fp123",
            recipient: "Sam",
            content: "Hello"
        )
    }
}
