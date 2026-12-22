import Foundation
import Testing
@testable import KestrelPhoneCore

struct MockLocalRunner: LocalRunnerTransport {
    let healthy: Bool
    func healthCheck() async -> Bool { healthy }
    func observe(maxDepth: Int) async throws -> String { "s101" }
    func execute(op: String, target: String) async throws -> Bool { true }
}

actor MockOrchestratorRunner: PhoneRunnerExecuting {
    var healthy = true
    var obsCounter = 0
    var executedActions: [PlannedPhoneAction] = []
    var stopCalls = 0
    var freezeObservation = false

    func healthCheck() async -> Bool { healthy }
    func setHealthy(_ val: Bool) { healthy = val }

    func observeScreen(maxDepth: Int, maxNodes: Int) async throws -> PhoneObservation {
        if !freezeObservation {
            obsCounter += 1
        }
        return PhoneObservation(
            observationId: "r\(max(1, obsCounter))",
            activeBundleId: "com.apple.mobiletimer",
            elements: [
                PhoneScreenElement(role: "button", label: "Stopwatch", frame: PhoneElementRect(x: 100, y: 780, width: 80, height: 48)),
                PhoneScreenElement(role: "secureTextField", label: "Passcode", value: "9999", secure: true),
            ]
        )
    }

    func execute(action: PlannedPhoneAction) async throws {
        executedActions.append(action)
    }

    func stopRunner() async {
        stopCalls += 1
    }
}

actor MockHarnessTransport: HarnessHTTPTransport {
    var responses: [(Data, Int)]
    var capturedRequests: [URLRequest] = []

    init(responses: [(Data, Int)]) {
        self.responses = responses
    }

    func send(_ request: URLRequest) async throws -> (Data, Int) {
        capturedRequests.append(request)
        if responses.isEmpty {
            return (Data("{}".utf8), 200)
        }
        return responses.removeFirst()
    }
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
    #expect(throws: ApprovalRejection.affirmativeDecisionRequired) {
        try approval.verifyAndConsume(
            currentObservationId: "s2",
            actionFingerprint: "fp123",
            recipient: "Sam",
            content: "Hello"
        )
    }
    approval.decide(approve: true)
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
    #expect(throws: ApprovalRejection.alreadyConsumed) {
        try approval.verifyAndConsume(
            currentObservationId: "s2",
            actionFingerprint: "fp123",
            recipient: "Sam",
            content: "Hello"
        )
    }
}

@Test func harnessPairingLinkRoundTripAndModelDiscoveryAcrossAllKinds() async throws {
    let payload = HarnessPairingPayload(
        name: "My Mac Harness",
        kind: .kestrelBridge,
        baseURL: "http://192.168.1.10:8787/",
        token: "tok_abc123",
        model: "any-custom-model",
        reasoningEffort: "high"
    )
    let uri = payload.toURI()
    let parsed = HarnessPairingPayload.parse(uri)
    #expect(parsed == payload)

    // Discover models from Kestrel Harness Bridge (including per-model reasoning efforts)
    let bridgeJSON = Data(#"{"harness_name":"Local Bridge","protocol_version":"1.0","models":[{"id":"model-a","display_name":"Model A","supports_vision":true,"reasoning_efforts":["low","medium","high"]},{"id":"model-b","display_name":"Model B"}]}"#.utf8)
    let openAIJSON = Data(#"{"data":[{"id":"gpt-custom","owned_by":"proxy"},{"id":"llama-local","owned_by":"ollama"}]}"#.utf8)
    let transport = MockHarnessTransport(responses: [(bridgeJSON, 200), (openAIJSON, 200)])
    let client = HarnessClient(transport: transport)

    let bridgeProfile = HarnessProfile(name: "Bridge", kind: .kestrelBridge, baseURL: "http://127.0.0.1:8787", selectedModel: "model-a", selectedReasoningEffort: "high", disclosureAccepted: true)
    let disc1 = try await client.discoverModels(profile: bridgeProfile, token: "tok_abc123")
    #expect(disc1.harnessName == "Local Bridge")
    #expect(disc1.models.map(\.id) == ["model-a", "model-b"])
    #expect(disc1.models.first?.reasoningEfforts == ["low", "medium", "high"])

    let oaiProfile = HarnessProfile(name: "Proxy", kind: .openAICompatible, baseURL: "http://127.0.0.1:11434", selectedModel: "llama-local", disclosureAccepted: true)
    let disc2 = try await client.discoverModels(profile: oaiProfile, token: "sk-test")
    #expect(disc2.models.map(\.id) == ["gpt-custom", "llama-local"])
}

@Test func localCommandPlannerHandlesOfflineCommandsAndConsequentialFlags() {
    #expect(LocalCommandPlanner.parse("open Clock")?.action == .launch(bundleId: "com.apple.mobiletimer"))
    #expect(LocalCommandPlanner.parse("go home")?.action == .home)
    #expect(LocalCommandPlanner.parse("swipe up")?.action == .swipe(direction: "up"))
    #expect(LocalCommandPlanner.parse("stop")?.action == .stop)

    let tapSend = LocalCommandPlanner.parse("tap Send")
    #expect(tapSend?.action == .tapLabel("Send"))
    #expect(tapSend?.consequential == true)

    // Open-ended multi-step goal defers to linked harness
    #expect(LocalCommandPlanner.parse("find my flight confirmation in Mail") == nil)
}

@Test func orchestratorEnforcesDisclosureApprovalAndRedaction() async throws {
    let runner = MockOrchestratorRunner()
    let step1JSON = Data(#"{"step":{"op":"tap","target":"Send","consequential":true,"recipient":"Alex","content":"On my way","rationale":"Send message"}}"#.utf8)
    let step2JSON = Data(#"{"step":{"op":"finish","rationale":"Message sent"}}"#.utf8)
    let transport = MockHarnessTransport(responses: [(step1JSON, 200), (step2JSON, 200)])
    let client = HarnessClient(transport: transport)
    let orch = PhoneTaskOrchestrator(runner: runner, harnessClient: client)

    // 1. Offline command runs without any harness
    let offlineOutcome = await orch.startGoal("open Clock", profile: nil, token: nil, macConnected: false)
    if case .completed(_, let steps, let ind) = offlineOutcome {
        #expect(steps == 1)
        #expect(ind.macIndependent)
        #expect(ind.offlineInference)
    } else {
        Issue.record("Expected offline completion, got \(offlineOutcome)")
    }

    // 2. Disclosure required before sending screen context to a remote harness
    var profile = HarnessProfile(name: "Harness", kind: .kestrelBridge, baseURL: "http://127.0.0.1:8787", selectedModel: "custom-model", disclosureAccepted: false)
    let blocked = await orch.startGoal("message Alex", profile: profile, token: "secret")
    if case .failed(let msg) = blocked {
        #expect(msg.localizedCaseInsensitiveContains("disclosure"))
    } else {
        Issue.record("Expected disclosure failure, got \(blocked)")
    }

    // 3. With disclosure accepted, consequential action pauses for affirmative approval & redacts secure fields
    profile.disclosureAccepted = true
    let paused = await orch.startGoal("message Alex", profile: profile, token: "secret")
    let sentBody = String(data: (await transport.capturedRequests.first?.httpBody) ?? Data(), encoding: .utf8) ?? ""
    #expect(!sentBody.contains("9999"))

    guard case .awaitingApproval(let req) = paused else {
        Issue.record("Expected awaitingApproval, got \(paused)")
        return
    }
    #expect(req.binding.recipient == "Alex")

    // Approving executes the bound step and continues to finish
    let resumed = await orch.decideApproval(approvalId: req.binding.approvalId, approve: true, profile: profile, token: "secret")
    if case .completed(let summary, _, _) = resumed {
        #expect(summary == "Message sent")
    } else {
        Issue.record("Expected completion after approval, got \(resumed)")
    }
    let actions = await runner.executedActions
    #expect(actions.contains(.tapLabel("Send")))
}

@Test func orchestratorDelegatesToMacBridgeWhenLocalRunnerIsOffline() async throws {
    let offlineRunner = MockOrchestratorRunner()
    await offlineRunner.setHealthy(false)
    let runJSON = Data(#"{"ok":true,"summary":"Opened Instagram and tapped first story","steps_completed":2}"#.utf8)
    let transport = MockHarnessTransport(responses: [(runJSON, 200)])
    let client = HarnessClient(transport: transport)
    let orch = PhoneTaskOrchestrator(runner: offlineRunner, harnessClient: client)

    let profile = HarnessProfile(
        name: "Dispatch",
        kind: .kestrelBridge,
        baseURL: "http://127.0.0.1:8787",
        selectedModel: "Codex:gpt-6.3-astra",
        selectedReasoningEffort: "medium",
        disclosureAccepted: true
    )
    let outcome = await orch.startGoal("open Instagram and tap first story", profile: profile, token: "tok")
    if case .completed(let summary, let steps, let ind) = outcome {
        #expect(summary == "Opened Instagram and tapped first story")
        #expect(steps == 2)
        #expect(!ind.macIndependent)
    } else {
        Issue.record("Expected remote bridge completion, got \(outcome)")
    }
    let reqPath = await transport.capturedRequests.first?.url?.path
    #expect(reqPath == "/v1/harness/run")
}
