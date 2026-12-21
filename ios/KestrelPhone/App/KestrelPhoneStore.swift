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
    @Published var controlOwner: ControlOwner = .idle
    @Published var macRequired = false
    @Published var isBusy = false
    @Published var isHoldingVoice = false
    @Published var statusText = "Hold the Voice button to speak, release to send and start. Link any harness in Setup to use any model."
    @Published var pendingApproval: OrchestratorApprovalRequest?
    @Published var recentCommands: [CommandEntry] = []
    @Published var showOnboardingSheet = false

    private var holdStartedAt: Date?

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
        if activeProfile != nil && discoveredModels.isEmpty {
            await refreshModelsForActiveProfile()
        }
    }

    func ensureLiveActivityReadyIfForeground() async {
        guard UIApplication.shared.applicationState == .active, !liveActivity.isActive else { return }
        await liveActivity.startOrUpdate(
            taskTitle: "Kestrel",
            phase: "READY",
            currentStep: runnerOnline ? "On-phone runner live" : (activeProfile?.kind == .kestrelBridge ? "Mac bridge ready" : "Ready for voice or text command"),
            controlOwner: controlOwner.rawValue,
            macRequired: macRequired,
            listening: false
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
        isLoadingModels = true
        harnessError = nil
        defer { isLoadingModels = false }

        do {
            let result = try await harnessClient.discoverModels(profile: profile, token: activeToken)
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
            // Tapping again while in toggle-listening mode finishes and submits.
            finishVoiceAndSubmit()
            return
        }
        isHoldingVoice = true
        holdStartedAt = Date()
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        taskInput = ""
        startSpeechCapture(instruction: "Listening... keep holding, release to send and start.")
    }

    func endHoldToTalk() {
        guard isHoldingVoice else { return }
        isHoldingVoice = false
        let heldSeconds = holdStartedAt.map { Date().timeIntervalSince($0) } ?? 0
        holdStartedAt = nil

        // A quick tap (< 0.28s) keeps hands-free listening active until tapped again.
        if heldSeconds < 0.28 {
            if speech.isListening {
                statusText = "Listening... speak now, then tap Done to send."
            }
            return
        }

        UIImpactFeedbackGenerator(style: .light).impactOccurred()
        statusText = "Finishing transcription..."
        Task {
            try? await Task.sleep(nanoseconds: 220_000_000)
            finishVoiceAndSubmit()
        }
    }

    func startVoiceFromShortcut() {
        guard !speech.isListening else { return }
        taskInput = ""
        UIImpactFeedbackGenerator(style: .medium).impactOccurred()
        startSpeechCapture(instruction: "Listening from shortcut... speak now, then tap Done.")
    }

    func toggleVoice() {
        if speech.isListening {
            finishVoiceAndSubmit()
            return
        }
        startSpeechCapture(instruction: "Listening... speak now, then tap Done.")
    }

    private func finishVoiceAndSubmit() {
        let captured = (taskInput.isEmpty ? speech.transcript : taskInput)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        speech.stopListening()
        if !captured.isEmpty {
            taskInput = captured
            submitCurrentCommand()
        } else {
            statusText = "Microphone released. No speech captured."
            Task {
                await liveActivity.startOrUpdate(
                    taskTitle: "Kestrel",
                    phase: "READY",
                    currentStep: "Microphone released",
                    controlOwner: controlOwner.rawValue,
                    macRequired: macRequired,
                    listening: false
                )
            }
        }
    }

    private func startSpeechCapture(instruction: String) {
        statusText = "Starting microphone..."
        Task {
            let started = await speech.startListening { [weak self] liveText in
                guard let self else { return }
                self.taskInput = liveText
                self.statusText = "Heard: \"\(liveText)\""
                Task {
                    await self.liveActivity.startOrUpdate(
                        taskTitle: "Kestrel Voice",
                        phase: "MIC",
                        currentStep: liveText,
                        controlOwner: "phone",
                        macRequired: self.macRequired,
                        listening: true
                    )
                }
            }
            if started {
                controlOwner = .phone
                statusText = instruction
                await liveActivity.startOrUpdate(
                    taskTitle: "Kestrel Voice",
                    phase: "MIC",
                    currentStep: "Listening for voice command...",
                    controlOwner: "phone",
                    macRequired: macRequired,
                    listening: true
                )
            } else {
                isHoldingVoice = false
                statusText = speech.errorMessage ?? "Could not start voice capture."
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
        statusText = "Running: \"\(command)\""
        await liveActivity.startOrUpdate(
            taskTitle: command,
            phase: "RUN",
            currentStep: command,
            controlOwner: "phone",
            macRequired: macRequired,
            listening: false
        )

        let outcome = await orchestrator.startGoal(
            command,
            profile: activeProfile,
            token: activeToken,
            macConnected: macRequired
        ) { [weak self] stepText in
            await MainActor.run {
                self?.statusText = stepText
            }
            if let self {
                await self.liveActivity.startOrUpdate(
                    taskTitle: command,
                    phase: "RUN",
                    currentStep: stepText,
                    controlOwner: "phone",
                    macRequired: self.macRequired,
                    listening: false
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
        controlOwner = .manual
        pendingApproval = nil
        isBusy = false
        statusText = "STOPPED immediately (\(source)). Manual control active."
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
            let line = "\(summary) (\(steps) step\(steps == 1 ? "" : "s"))"
            appendHistory(command: command, status: line)
            statusText = line
            await liveActivity.startOrUpdate(
                taskTitle: command,
                phase: "DONE",
                currentStep: summary,
                controlOwner: "phone",
                macRequired: macRequired,
                listening: false
            )
        case .awaitingApproval(let req):
            pendingApproval = req
            statusText = "Affirmative approval required before: \(req.step.action.summaryLabel)"
            await liveActivity.startOrUpdate(
                taskTitle: command,
                phase: "ASK",
                currentStep: "Waiting for your approval",
                controlOwner: "phone",
                macRequired: macRequired,
                listening: false
            )
        case .stopped(let reason):
            appendHistory(command: command, status: reason)
            statusText = reason
            await liveActivity.startOrUpdate(
                taskTitle: command,
                phase: "STOP",
                currentStep: reason,
                controlOwner: controlOwner.rawValue,
                macRequired: macRequired,
                listening: false
            )
        case .needsHarness(let msg):
            statusText = msg
            showOnboardingSheet = true
        case .failed(let err):
            appendHistory(command: command, status: err)
            statusText = err
            await liveActivity.startOrUpdate(
                taskTitle: command,
                phase: "ERR",
                currentStep: err,
                controlOwner: controlOwner.rawValue,
                macRequired: macRequired,
                listening: false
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
