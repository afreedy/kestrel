#if os(iOS)
import AVFoundation
import Foundation
import KestrelPhoneCore
import SwiftUI
import UIKit

struct CommandEntry: Identifiable, Equatable {
    let id = UUID()
    let text: String
    let status: String
    let timestamp: Date
}

/// Main-actor state store for the Kestrel iPhone app.
/// Bridges SwiftUI, KestrelPhoneCore (orchestrator + signed runner + universal harness linking),
/// live speech capture, Dynamic Island Live Activities, cross-process Stop, and iOS lifecycle interrupts.
@MainActor
final class KestrelPhoneStore: ObservableObject {
    private static let profilesKey = "kestrel.phone.harnessProfiles.v1"
    private static let activeProfileIdKey = "kestrel.phone.activeHarnessId.v1"
    private static let runnerHostKey = "kestrel.phone.runnerHost.v1"
    private static let runnerPortKey = "kestrel.phone.runnerPort.v1"
    private static let runnerTokenIdKey = "kestrel.phone.runnerTokenId.v1"
    private static let runnerSecretAccount = "kestrel.runner.secret"
    private static let onboardingSeenKey = "kestrel.phone.onboardingSeen.v1"

    @Published var profiles: [HarnessProfile] = []
    @Published var activeProfileId: String?
    @Published var discoveredModels: [HarnessModelInfo] = []
    private var discoveryID = UUID()
    @Published private var connectedProfileID: String?
    var bridgeReady: Bool {
        activeProfile?.kind == .kestrelBridge && connectedProfileID == activeProfile?.id
    }
    var connectionStatus: String {
        if runnerOnline { return "On-phone runner live" }
        guard let profile = activeProfile else { return "Link a harness to run any model" }
        if isLoadingModels { return "Checking connection…" }
        if profile.kind != .kestrelBridge { return harnessError == nil ? profile.name : "Check harness settings" }
        return bridgeReady ? "Mac bridge connected" : "Mac bridge unavailable"
    }
    @Published var isLoadingModels = false
    @Published var harnessError: String?

    @Published var runnerHost: String = "127.0.0.1"
    @Published var runnerPort: Int = 8200
    @Published var runnerTokenId: String = "rtok_local"
    @Published var runnerSecret: String = "kestrel-loopback-local-dev-secret"
    @Published var runnerOnline = false
    @Published var runnerLatencyMs: Int?
    @Published var lastControlCount: Int?

    @Published var taskInput = ""
    @Published var liveVoiceTranscript = ""
    @Published var activeGoalTitle = ""
    @Published var liveSteps: [String] = []
    @Published var lastCompletedSummary: String?
    @Published var lastErrorText: String?
    @Published var controlOwner: ControlOwner = .idle
    @Published var macRequired = false
    @Published var isBusy = false
    @Published var isHoldingVoice = false
    @Published var voiceCancelArmed = false
    @Published var statusText = "Ready when you are."
    @Published var pendingApproval: OrchestratorApprovalRequest?
    @Published var recentCommands: [CommandEntry] = []
    @Published var showOnboardingSheet = false

    private var holdStartedAt: Date?
    private var shortcutAutoSendTask: Task<Void, Never>?
    private var listeningFromShortcut = false

    var currentMood: KestrelHorizonMood {
        if pendingApproval != nil { return .approval }
        if speech.isListening || isHoldingVoice { return .listening }
        if isBusy { return .running }
        if lastErrorText != nil { return .error }
        if lastCompletedSummary != nil { return .done }
        return .idle
    }

    var activeModelSummary: String {
        guard let profile = activeProfile else { return "Offline fast-path" }
        let model = profile.selectedModel.isEmpty ? "Pick model" : profile.selectedModel
        let effort = profile.selectedReasoningEffort.trimmingCharacters(in: .whitespacesAndNewlines)
        return effort.isEmpty ? "\(profile.name) · \(model)" : "\(profile.name) · \(model) · \(effort)"
    }

    let speech = KestrelSpeechController()
    let liveActivity = KestrelLiveActivityManager()
    let bonjour = KestrelBonjourBrowser()

    private let harnessClient = HarnessClient()
    private let runnerClient: LoopbackRunnerClient
    private let orchestrator: PhoneTaskOrchestrator
    private var darwinStopObserver: KestrelDarwinStop.Observer?
    nonisolated(unsafe) private var lifecycleObservers: [NSObjectProtocol] = []

    var activeProfile: HarnessProfile? {
        guard let activeProfileId else { return profiles.first }
        return profiles.first(where: { $0.id == activeProfileId }) ?? profiles.first
    }

    var activeToken: String? {
        guard let id = activeProfile?.id else { return nil }
        return KestrelKeychainStore.load(account: "harness.token.\(id)")
    }

    var independenceStatus: IndependentOperationStatus {
        let offlineOnly = activeProfile == nil
        return IndependentOperationStatus(macIndependent: !macRequired, offlineInference: offlineOnly)
    }

    var runnerLaunchEnvSnippet: String {
        "KESTREL_RUNNER_TOKEN_ID=\(runnerTokenId) KESTREL_RUNNER_SECRET=\(runnerSecret) KESTREL_RUNNER_PORT=\(runnerPort)"
    }

    init() {
        let defaults = UserDefaults.standard
        let savedHost = defaults.string(forKey: Self.runnerHostKey) ?? "127.0.0.1"
        let savedPort = defaults.integer(forKey: Self.runnerPortKey)
        let port = savedPort > 0 ? savedPort : 8200
        let tokenId = defaults.string(forKey: Self.runnerTokenIdKey) ?? "rtok_local"
        let secret = KestrelKeychainStore.load(account: Self.runnerSecretAccount) ?? "kestrel-loopback-local-dev-secret"

        self.runnerHost = savedHost
        self.runnerPort = port
        self.runnerTokenId = tokenId
        self.runnerSecret = secret

        let creds = PhoneRunnerCredentials(host: savedHost, port: port, tokenId: tokenId, secret: secret)
        let client = LoopbackRunnerClient(credentials: creds)
        self.runnerClient = client
        self.orchestrator = PhoneTaskOrchestrator(runner: client, harnessClient: HarnessClient())

        loadSavedProfiles()
        if !defaults.bool(forKey: Self.onboardingSeenKey) && profiles.isEmpty {
            showOnboardingSheet = true
        }

        darwinStopObserver = KestrelDarwinStop.Observer { [weak self] in
            Task { @MainActor [weak self] in
                self?.stopImmediately(source: "Dynamic Island")
            }
        }
        installLifecycleObservers()
    }

    deinit {
        for obs in lifecycleObservers {
            NotificationCenter.default.removeObserver(obs)
        }
    }

    func onAppear() async {
        UIDevice.current.isBatteryMonitoringEnabled = true
        await probeRunner()
        if activeProfile != nil && !isLoadingModels && discoveredModels.isEmpty {
            await refreshModelsForActiveProfile()
        }
    }

    func ensureLiveActivityReadyIfForeground() async {
        guard UIApplication.shared.applicationState == .active, !liveActivity.isActive else { return }
        await liveActivity.startOrUpdate(
            taskTitle: activeProfile?.name ?? "Kestrel",
            phase: "READY",
            currentStep: connectionStatus,
            controlOwner: controlOwner.rawValue,
            macRequired: macRequired,
            listening: false,
            modelSummary: activeModelSummary,
            progress: 0.25
        )
    }

    func markOnboardingSeen() {
        UserDefaults.standard.set(true, forKey: Self.onboardingSeenKey)
    }

    // MARK: - Universal Harness Linking & Deep Links

    func handleIncomingURL(_ url: URL) {
        if applyPairingInput(url.absoluteString) {
            statusText = "Linked harness from link. Loading models..."
        }
    }

    @discardableResult
    func applyPairingInput(_ raw: String) -> Bool {
        guard let payload = HarnessPairingPayload.parse(raw) else {
            harnessError = "Expected a kestrel://link?... URI or JSON pairing object."
            return false
        }
        harnessError = nil
        let existingIdx = profiles.firstIndex(where: {
            $0.baseURL.caseInsensitiveCompare(payload.baseURL) == .orderedSame && $0.kind == payload.kind
        })
        let profileId: String
        if let idx = existingIdx {
            profiles[idx].name = payload.name
            if let model = payload.model, !model.isEmpty {
                profiles[idx].selectedModel = model
            }
            if let effort = payload.reasoningEffort, !effort.isEmpty {
                profiles[idx].selectedReasoningEffort = effort
            }
            profiles[idx].disclosureAccepted = true
            profileId = profiles[idx].id
        } else {
            let profile = HarnessProfile(
                name: payload.name,
                kind: payload.kind,
                baseURL: payload.baseURL,
                selectedModel: payload.model ?? "",
                selectedReasoningEffort: payload.reasoningEffort ?? "",
                disclosureAccepted: true
            )
            profiles.insert(profile, at: 0)
            profileId = profile.id
        }
        if let token = payload.token, !token.isEmpty {
            KestrelKeychainStore.save(token, account: "harness.token.\(profileId)")
        }
        activeProfileId = profileId
        persistProfiles()
        markOnboardingSeen()
        Task {
            await refreshModelsForActiveProfile()
        }
        return true
    }

    func saveManualHarness(
        name: String,
        kind: HarnessKind,
        baseURL: String,
        token: String,
        selectedModel: String,
        disclosureAccepted: Bool
    ) {
        let normalized = HarnessProfile.normalizeBaseURL(baseURL)
        guard !normalized.isEmpty else {
            harnessError = "Enter a harness base URL first."
            return
        }
        harnessError = nil
        let displayName = name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? kind.displayName
            : name.trimmingCharacters(in: .whitespacesAndNewlines)

        let id: String
        if let idx = profiles.firstIndex(where: { $0.id == activeProfileId }) {
            profiles[idx].name = displayName
            profiles[idx].kind = kind
            profiles[idx].baseURL = normalized
            profiles[idx].selectedModel = selectedModel.trimmingCharacters(in: .whitespacesAndNewlines)
            profiles[idx].disclosureAccepted = disclosureAccepted
            id = profiles[idx].id
        } else {
            let created = HarnessProfile(
                name: displayName,
                kind: kind,
                baseURL: normalized,
                selectedModel: selectedModel.trimmingCharacters(in: .whitespacesAndNewlines),
                disclosureAccepted: disclosureAccepted
            )
            profiles.insert(created, at: 0)
            id = created.id
        }

        if !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            KestrelKeychainStore.save(token, account: "harness.token.\(id)")
        }
        activeProfileId = id
        persistProfiles()
        markOnboardingSeen()
    }

    func selectHarness(_ id: String) {
        activeProfileId = id
        persistProfiles()
        Task {
            await refreshModelsForActiveProfile()
        }
    }

    func removeHarness(_ id: String) {
        profiles.removeAll { $0.id == id }
        KestrelKeychainStore.delete(account: "harness.token.\(id)")
        if activeProfileId == id {
            activeProfileId = profiles.first?.id
        }
        persistProfiles()
    }

    func selectModel(_ modelId: String) {
        guard let idx = profiles.firstIndex(where: { $0.id == activeProfileId }) else { return }
        profiles[idx].selectedModel = modelId.trimmingCharacters(in: .whitespacesAndNewlines)
        persistProfiles()
    }

    func selectReasoningEffort(_ effort: String) {
        guard let idx = profiles.firstIndex(where: { $0.id == activeProfileId }) else { return }
        let cleaned = effort.trimmingCharacters(in: .whitespacesAndNewlines)
        profiles[idx].selectedReasoningEffort = cleaned == "default" ? "" : cleaned
        persistProfiles()
    }

    func refreshModelsForActiveProfile() async {
        guard let profile = activeProfile else {
            discoveredModels = []
            return
        }
        let request = UUID()
        discoveryID = request
        connectedProfileID = nil
        isLoadingModels = true
        harnessError = nil
        defer { if discoveryID == request { isLoadingModels = false } }

        do {
            let result = try await harnessClient.discoverModels(profile: profile, token: activeToken)
            guard discoveryID == request, activeProfile?.id == profile.id else { return }
            connectedProfileID = profile.id
            discoveredModels = result.models
            if let idx = profiles.firstIndex(where: { $0.id == profile.id }) {
                if profiles[idx].name == profile.kind.displayName && !result.harnessName.isEmpty {
                    profiles[idx].name = result.harnessName
                }
                if profiles[idx].selectedModel.isEmpty, let first = result.models.first {
                    profiles[idx].selectedModel = first.id
                }
                persistProfiles()
            }
            statusText = "Linked to \(result.harnessName) (\(result.models.count) models available)."
        } catch {
            guard discoveryID == request, activeProfile?.id == profile.id else { return }
            discoveredModels = []
            harnessError = error.localizedDescription
        }
    }

    // MARK: - Runner Pairing & Probes

    func saveRunnerCredentials(host: String, port: Int, tokenId: String, secret: String) {
        let cleanHost = host.trimmingCharacters(in: .whitespacesAndNewlines)
        runnerHost = PhoneRunnerCredentials.isLoopback(cleanHost) ? cleanHost : "127.0.0.1"
        runnerPort = max(1, min(port, 65535))
        runnerTokenId = tokenId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "rtok_local" : tokenId
        runnerSecret = secret.trimmingCharacters(in: .whitespacesAndNewlines)

        let defaults = UserDefaults.standard
        defaults.set(runnerHost, forKey: Self.runnerHostKey)
        defaults.set(runnerPort, forKey: Self.runnerPortKey)
        defaults.set(runnerTokenId, forKey: Self.runnerTokenIdKey)
        KestrelKeychainStore.save(runnerSecret, account: Self.runnerSecretAccount)

        let creds = PhoneRunnerCredentials(host: runnerHost, port: runnerPort, tokenId: runnerTokenId, secret: runnerSecret)
        Task {
            await runnerClient.updateCredentials(creds)
            await probeRunner()
        }
    }

    func rotateRunnerCredentials() {
        let newTokenId = "rtok_\(UUID().uuidString.prefix(8).lowercased())"
        let newSecret = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
            + UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        saveRunnerCredentials(host: "127.0.0.1", port: runnerPort, tokenId: newTokenId, secret: newSecret)
    }

    func probeRunner() async {
        let start = Date()
        let ok = await runnerClient.healthCheck()
        runnerOnline = ok
        runnerLatencyMs = ok ? Int(Date().timeIntervalSince(start) * 1000) : nil
        if ok, let obs = try? await runnerClient.observeScreen(maxDepth: 16, maxNodes: 128) {
            lastControlCount = obs.elements.count
        }
    }

    // MARK: - Voice, Commands, Approvals, Stop

    func beginHoldToTalk() {
        guard !isHoldingVoice else { return }
        if speech.isListening {
            finishVoiceAndSubmit()
            return
        }
        isHoldingVoice = true
        voiceCancelArmed = false
        holdStartedAt = Date()
        lastErrorText = nil
        lastCompletedSummary = nil
        liveVoiceTranscript = ""
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        startSpeechCapture(instruction: "Listening...")
    }

    func updateHoldDrag(translationX: CGFloat) {
        guard isHoldingVoice else { return }
        let shouldCancel = translationX < -72
        if shouldCancel != voiceCancelArmed {
            voiceCancelArmed = shouldCancel
            UIImpactFeedbackGenerator(style: .light).impactOccurred()
        }
    }

    func endHoldToTalk() {
        guard isHoldingVoice else { return }
        let cancelled = voiceCancelArmed
        isHoldingVoice = false
        voiceCancelArmed = false
        let heldSeconds = holdStartedAt.map { Date().timeIntervalSince($0) } ?? 0
        holdStartedAt = nil

        if cancelled {
            speech.stopListening()
            liveVoiceTranscript = ""
            statusText = "Cancelled."
            Task {
                await liveActivity.startOrUpdate(
                    taskTitle: activeProfile?.name ?? "Kestrel",
                    phase: "READY",
                    currentStep: "Ready for voice or text",
                    controlOwner: controlOwner.rawValue,
                    macRequired: macRequired,
                    listening: false,
                    modelSummary: activeModelSummary,
                    progress: 0.25
                )
            }
            return
        }

        // A quick tap (< 0.28s) keeps hands-free listening active until tapped again.
        if heldSeconds < 0.28 {
            if speech.isListening {
                statusText = "Listening... tap again to send."
            }
            return
        }

        UIImpactFeedbackGenerator(style: .light).impactOccurred()
        Task {
            try? await Task.sleep(nanoseconds: 220_000_000)
            finishVoiceAndSubmit()
        }
    }

    func startVoiceFromShortcut() {
        guard !speech.isListening else { return }
        liveVoiceTranscript = ""
        lastErrorText = nil
        lastCompletedSummary = nil
        listeningFromShortcut = true
        shortcutAutoSendTask?.cancel()
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        startSpeechCapture(instruction: "Listening from Action Button...")
    }

    func toggleVoice() {
        if speech.isListening {
            finishVoiceAndSubmit()
            return
        }
        liveVoiceTranscript = ""
        listeningFromShortcut = false
        startSpeechCapture(instruction: "Listening...")
    }

    private func finishVoiceAndSubmit() {
        shortcutAutoSendTask?.cancel()
        shortcutAutoSendTask = nil
        listeningFromShortcut = false
        let captured = (liveVoiceTranscript.isEmpty ? speech.transcript : liveVoiceTranscript)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        speech.stopListening()
        liveVoiceTranscript = ""
        if !captured.isEmpty {
            Task {
                await runCommand(captured)
            }
        } else {
            statusText = "Ready when you are."
            Task {
                await liveActivity.startOrUpdate(
                    taskTitle: activeProfile?.name ?? "Kestrel",
                    phase: "READY",
                    currentStep: "Microphone released",
                    controlOwner: controlOwner.rawValue,
                    macRequired: macRequired,
                    listening: false,
                    modelSummary: activeModelSummary,
                    progress: 0.25
                )
            }
        }
    }

    private func startSpeechCapture(instruction: String) {
        statusText = instruction
        Task {
            let started = await speech.startListening { [weak self] liveText in
                guard let self else { return }
                // Keep live voice transcript strictly in the sky clearing, NEVER in the text composer.
                self.liveVoiceTranscript = liveText
                if self.listeningFromShortcut && !self.isHoldingVoice {
                    self.shortcutAutoSendTask?.cancel()
                    self.shortcutAutoSendTask = Task { @MainActor [weak self] in
                        try? await Task.sleep(nanoseconds: 1_350_000_000)
                        guard let self, !Task.isCancelled, self.speech.isListening else { return }
                        self.finishVoiceAndSubmit()
                    }
                }
                Task {
                    await self.liveActivity.startOrUpdate(
                        taskTitle: "Listening...",
                        phase: "MIC",
                        currentStep: "“\(liveText)”",
                        controlOwner: "phone",
                        macRequired: self.macRequired,
                        listening: true,
                        modelSummary: self.activeModelSummary,
                        progress: 0.62
                    )
                }
            }
            if started {
                controlOwner = .phone
                statusText = instruction
                await liveActivity.startOrUpdate(
                    taskTitle: "Listening...",
                    phase: "MIC",
                    currentStep: "Speak your task...",
                    controlOwner: "phone",
                    macRequired: macRequired,
                    listening: true,
                    modelSummary: activeModelSummary,
                    progress: 0.48
                )
            } else {
                isHoldingVoice = false
                lastErrorText = speech.errorMessage ?? "Could not start microphone."
                statusText = lastErrorText ?? "Could not start microphone."
            }
        }
    }

    func submitCurrentCommand() {
        let trimmed = taskInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        speech.stopListening()
        taskInput = ""
        Task {
            await runCommand(trimmed)
        }
    }

    func runCommand(_ command: String) async {
        let bgTask = UIApplication.shared.beginBackgroundTask(withName: "kestrel.harness.run")
        defer {
            if bgTask != .invalid {
                UIApplication.shared.endBackgroundTask(bgTask)
            }
        }
        isBusy = true
        controlOwner = .phone
        pendingApproval = nil
        lastErrorText = nil
        lastCompletedSummary = nil
        activeGoalTitle = command
        liveSteps = ["Starting..."]
        statusText = command
        await liveActivity.startOrUpdate(
            taskTitle: command,
            phase: "RUN",
            currentStep: "Starting...",
            controlOwner: "phone",
            macRequired: activeProfile?.kind == .kestrelBridge && !runnerOnline,
            listening: false,
            modelSummary: activeModelSummary,
            progress: 0.25
        )

        let outcome = await orchestrator.startGoal(
            command,
            profile: activeProfile,
            token: activeToken,
            macConnected: macRequired
        ) { [weak self] stepText in
            let progressInfo: (Int, Bool, String)? = await MainActor.run {
                guard let self else { return nil }
                self.statusText = stepText
                if self.liveSteps.last != stepText {
                    self.liveSteps.append(stepText)
                    if self.liveSteps.count > 4 {
                        self.liveSteps.removeFirst(self.liveSteps.count - 4)
                    }
                }
                let needsMac = (self.activeProfile?.kind == .kestrelBridge) && !self.runnerOnline
                return (self.liveSteps.count, needsMac, self.activeModelSummary)
            }
            if let self, let (stepCount, needsMac, modelSummary) = progressInfo {
                let pct = min(0.92, 0.25 + Double(stepCount) * 0.16)
                await self.liveActivity.startOrUpdate(
                    taskTitle: stepText,
                    phase: "RUN",
                    currentStep: command,
                    controlOwner: "phone",
                    macRequired: needsMac,
                    listening: false,
                    modelSummary: modelSummary,
                    progress: pct
                )
            }
        }
        await handleOutcome(outcome, command: command)
        isBusy = false
    }

    func decideApproval(approve: Bool) {
        guard let req = pendingApproval else { return }
        pendingApproval = nil
        Task {
            isBusy = true
            let outcome = await orchestrator.decideApproval(
                approvalId: req.binding.approvalId,
                approve: approve,
                profile: activeProfile,
                token: activeToken,
                macConnected: macRequired
            ) { [weak self] stepText in
                await MainActor.run {
                    self?.statusText = stepText
                }
            }
            await handleOutcome(outcome, command: req.goal)
            isBusy = false
        }
    }

    func stopImmediately(source: String) {
        speech.stopListening()
        liveVoiceTranscript = ""
        isHoldingVoice = false
        voiceCancelArmed = false
        controlOwner = .manual
        pendingApproval = nil
        isBusy = false
        lastErrorText = nil
        statusText = "Stopped (\(source)). Manual control active."
        KestrelDarwinStop.post()
        let profile = activeProfile
        let token = activeToken
        Task {
            await orchestrator.stopImmediately(reason: source, profile: profile, token: token)
            await liveActivity.endAll(finalStep: "Stopped from \(source)")
        }
    }

    func handleScenePhase(_ phase: ScenePhase) {
        if phase == .active {
            Task {
                if !isBusy, !isLoadingModels, activeProfile?.kind == .kestrelBridge {
                    await refreshModelsForActiveProfile()
                }
                await ensureLiveActivityReadyIfForeground()
            }
        } else if phase == .background {
            let thermal = currentThermalLevel()
            let battery = currentBatteryPercent()
            Task {
                await orchestrator.handleLifecycleEvent(.appSwitched, thermal: thermal, batteryPercent: battery)
            }
        }
    }

    private func handleOutcome(_ outcome: OrchestratorOutcome, command: String) async {
        switch outcome {
        case .completed(let summary, let steps, _):
            let line = steps > 0 ? "\(summary) · \(steps) step\(steps == 1 ? "" : "s")" : summary
            appendHistory(command: command, status: line)
            lastCompletedSummary = summary
            lastErrorText = nil
            statusText = line
            await liveActivity.startOrUpdate(
                taskTitle: summary,
                phase: "DONE",
                currentStep: line,
                controlOwner: "phone",
                macRequired: false,
                listening: false,
                modelSummary: activeModelSummary,
                progress: 1.0
            )
        case .awaitingApproval(let req):
            pendingApproval = req
            lastErrorText = nil
            statusText = "Confirm before Kestrel acts"
            await liveActivity.startOrUpdate(
                taskTitle: "Confirm \(req.step.action.summaryLabel)?",
                phase: "CHECK",
                currentStep: req.binding.content ?? req.step.action.summaryLabel,
                controlOwner: "phone",
                macRequired: macRequired,
                listening: false,
                modelSummary: "Screen \(req.binding.observationId) · never auto-approves",
                progress: 0.85
            )
        case .stopped(let reason):
            appendHistory(command: command, status: reason)
            lastErrorText = nil
            statusText = reason
            await liveActivity.startOrUpdate(
                taskTitle: "Stopped",
                phase: "PAUSED",
                currentStep: reason,
                controlOwner: controlOwner.rawValue,
                macRequired: false,
                listening: false,
                modelSummary: activeModelSummary,
                progress: 0.12
            )
        case .needsHarness(let msg):
            lastErrorText = msg
            statusText = msg
            showOnboardingSheet = true
        case .failed(let err):
            appendHistory(command: command, status: err)
            lastErrorText = err
            statusText = err
            await liveActivity.startOrUpdate(
                taskTitle: "Paused",
                phase: "PAUSED",
                currentStep: err,
                controlOwner: controlOwner.rawValue,
                macRequired: false,
                listening: false,
                modelSummary: activeModelSummary,
                progress: 0.12
            )
        }
    }

    private func appendHistory(command: String, status: String) {
        recentCommands.insert(CommandEntry(text: command, status: status, timestamp: Date()), at: 0)
        if recentCommands.count > 10 {
            recentCommands.removeLast(recentCommands.count - 10)
        }
    }

    private func loadSavedProfiles() {
        let defaults = UserDefaults.standard
        if let data = defaults.data(forKey: Self.profilesKey),
           let decoded = try? JSONDecoder().decode([HarnessProfile].self, from: data)
        {
            profiles = decoded
        }
        activeProfileId = defaults.string(forKey: Self.activeProfileIdKey) ?? profiles.first?.id
    }

    private func persistProfiles() {
        let defaults = UserDefaults.standard
        if let data = try? JSONEncoder().encode(profiles) {
            defaults.set(data, forKey: Self.profilesKey)
        }
        defaults.set(activeProfileId, forKey: Self.activeProfileIdKey)
    }

    private func installLifecycleObservers() {
        let nc = NotificationCenter.default
        lifecycleObservers.append(
            nc.addObserver(forName: UIApplication.protectedDataWillBecomeUnavailableNotification, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in
                    self?.speech.stopListening()
                    await self?.orchestrator.handleLifecycleEvent(.screenLocked)
                }
            }
        )
        lifecycleObservers.append(
            nc.addObserver(forName: ProcessInfo.thermalStateDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let thermal = self.currentThermalLevel()
                    if thermal == .critical {
                        self.speech.stopListening()
                        await self.orchestrator.handleLifecycleEvent(.thermalCritical, thermal: thermal)
                    }
                }
            }
        )
        lifecycleObservers.append(
            nc.addObserver(forName: UIDevice.batteryLevelDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let pct = self.currentBatteryPercent()
                    if pct >= 0 && pct < 5 {
                        self.speech.stopListening()
                        await self.orchestrator.handleLifecycleEvent(.batteryCritical, batteryPercent: pct)
                    }
                }
            }
        )
    }

    private func currentThermalLevel() -> ThermalLevel {
        switch ProcessInfo.processInfo.thermalState {
        case .nominal: return .nominal
        case .fair: return .fair
        case .serious: return .serious
        case .critical: return .critical
        @unknown default: return .nominal
        }
    }

    private func currentBatteryPercent() -> Int {
        let level = UIDevice.current.batteryLevel
        return level < 0 ? 100 : Int(level * 100)
    }
}
#endif
