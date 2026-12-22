import Foundation

/// Universal harness protocol kinds so users can link Kestrel to any agent harness or model server.
public enum HarnessKind: String, Codable, Sendable, CaseIterable, Equatable {
    case kestrelBridge = "kestrel_bridge"
    case openAICompatible = "openai_compatible"
    case anthropicCompatible = "anthropic_compatible"

    public var displayName: String {
        switch self {
        case .kestrelBridge: return "Kestrel Harness Bridge"
        case .openAICompatible: return "OpenAI-Compatible API"
        case .anthropicCompatible: return "Anthropic-Compatible API"
        }
    }

    public var shortTag: String {
        switch self {
        case .kestrelBridge: return "BRIDGE"
        case .openAICompatible: return "OPENAI"
        case .anthropicCompatible: return "ANTHROPIC"
        }
    }

    public static func parse(_ raw: String) -> HarnessKind? {
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch lower {
        case "kestrel_bridge", "bridge", "kestrel", "harness":
            return .kestrelBridge
        case "openai_compatible", "openai", "oai":
            return .openAICompatible
        case "anthropic_compatible", "anthropic", "claude":
            return .anthropicCompatible
        default:
            return nil
        }
    }
}

public struct HarnessModelInfo: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let displayName: String
    public let provider: String?
    public let supportsVision: Bool
    public let reasoningEfforts: [String]

    public init(
        id: String,
        displayName: String? = nil,
        provider: String? = nil,
        supportsVision: Bool = false,
        reasoningEfforts: [String] = []
    ) {
        self.id = id
        self.displayName = displayName ?? id
        self.provider = provider
        self.supportsVision = supportsVision
        self.reasoningEfforts = reasoningEfforts
    }
}

/// Non-secret linked harness configuration. Auth tokens/API keys live in Keychain separately.
public struct HarnessProfile: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public var name: String
    public var kind: HarnessKind
    public var baseURL: String
    public var selectedModel: String
    public var selectedReasoningEffort: String
    public var disclosureAccepted: Bool

    public init(
        id: String = UUID().uuidString,
        name: String,
        kind: HarnessKind,
        baseURL: String,
        selectedModel: String = "",
        selectedReasoningEffort: String = "",
        disclosureAccepted: Bool = false
    ) {
        self.id = id
        self.name = name
        self.kind = kind
        self.baseURL = Self.normalizeBaseURL(baseURL)
        self.selectedModel = selectedModel
        self.selectedReasoningEffort = selectedReasoningEffort
        self.disclosureAccepted = disclosureAccepted
    }

    enum CodingKeys: String, CodingKey {
        case id, name, kind, baseURL, selectedModel, selectedReasoningEffort, disclosureAccepted
    }

    public init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        name = try c.decode(String.self, forKey: .name)
        kind = try c.decode(HarnessKind.self, forKey: .kind)
        baseURL = Self.normalizeBaseURL(try c.decode(String.self, forKey: .baseURL))
        selectedModel = try c.decodeIfPresent(String.self, forKey: .selectedModel) ?? ""
        selectedReasoningEffort = try c.decodeIfPresent(String.self, forKey: .selectedReasoningEffort) ?? ""
        disclosureAccepted = try c.decodeIfPresent(Bool.self, forKey: .disclosureAccepted) ?? false
    }

    public static func normalizeBaseURL(_ raw: String) -> String {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        while s.hasSuffix("/") {
            s.removeLast()
        }
        return s
    }
}

public struct HarnessPairingPayload: Sendable, Equatable {
    public let name: String
    public let kind: HarnessKind
    public let baseURL: String
    public let token: String?
    public let model: String?
    public let reasoningEffort: String?

    public init(
        name: String,
        kind: HarnessKind,
        baseURL: String,
        token: String? = nil,
        model: String? = nil,
        reasoningEffort: String? = nil
    ) {
        self.name = name
        self.kind = kind
        self.baseURL = HarnessProfile.normalizeBaseURL(baseURL)
        self.token = token
        self.model = model
        self.reasoningEffort = reasoningEffort
    }

    /// Parses either a `kestrel://link?...` URI or a pasted JSON pairing object.
    public static func parse(_ input: String) -> HarnessPairingPayload? {
        let trimmed = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }

        if trimmed.hasPrefix("{") {
            return parseJSON(trimmed)
        }
        if let comps = URLComponents(string: trimmed),
           comps.scheme?.lowercased() == "kestrel"
        {
            var map: [String: String] = [:]
            for item in comps.queryItems ?? [] {
                if let val = item.value, !val.isEmpty {
                    map[item.name.lowercased()] = val
                }
            }
            guard let rawUrl = map["url"] ?? map["base_url"] ?? map["endpoint"],
                  !rawUrl.isEmpty
            else { return nil }
            let kind = map["kind"].flatMap(HarnessKind.parse) ?? .kestrelBridge
            let name = map["name"] ?? defaultName(for: kind, url: rawUrl)
            let token = map["token"] ?? map["api_key"] ?? map["key"]
            let model = map["model"]
            let reasoning = map["reasoning"] ?? map["reasoning_effort"] ?? map["effort"]
            return HarnessPairingPayload(
                name: name,
                kind: kind,
                baseURL: rawUrl,
                token: token,
                model: model,
                reasoningEffort: reasoning
            )
        }
        return nil
    }

    public func toURI() -> String {
        var comps = URLComponents()
        comps.scheme = "kestrel"
        comps.host = "link"
        var items: [URLQueryItem] = [
            URLQueryItem(name: "name", value: name),
            URLQueryItem(name: "kind", value: kind.rawValue),
            URLQueryItem(name: "url", value: baseURL),
        ]
        if let model, !model.isEmpty {
            items.append(URLQueryItem(name: "model", value: model))
        }
        if let reasoningEffort, !reasoningEffort.isEmpty {
            items.append(URLQueryItem(name: "reasoning", value: reasoningEffort))
        }
        if let token, !token.isEmpty {
            items.append(URLQueryItem(name: "token", value: token))
        }
        comps.queryItems = items
        return comps.string ?? ""
    }

    private static func parseJSON(_ raw: String) -> HarnessPairingPayload? {
        guard let data = raw.data(using: .utf8),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        else { return nil }
        guard let url = (obj["url"] as? String) ?? (obj["base_url"] as? String) ?? (obj["endpoint"] as? String),
              !url.isEmpty
        else { return nil }
        let kind = (obj["kind"] as? String).flatMap(HarnessKind.parse) ?? .kestrelBridge
        let name = (obj["name"] as? String) ?? defaultName(for: kind, url: url)
        let token = (obj["token"] as? String) ?? (obj["api_key"] as? String)
        let model = obj["model"] as? String
        let reasoning = (obj["reasoning"] as? String) ?? (obj["reasoning_effort"] as? String) ?? (obj["effort"] as? String)
        return HarnessPairingPayload(name: name, kind: kind, baseURL: url, token: token, model: model, reasoningEffort: reasoning)
    }

    private static func defaultName(for kind: HarnessKind, url: String) -> String {
        if let host = URL(string: url)?.host, !host.isEmpty {
            return "\(kind.displayName) (\(host))"
        }
        return kind.displayName
    }
}

public struct HarnessDiscoveryResult: Sendable, Equatable {
    public let harnessName: String
    public let protocolVersion: String?
    public let models: [HarnessModelInfo]

    public init(harnessName: String, protocolVersion: String? = nil, models: [HarnessModelInfo]) {
        self.harnessName = harnessName
        self.protocolVersion = protocolVersion
        self.models = models
    }
}

public struct HarnessRunResult: Sendable, Equatable {
    public let ok: Bool
    public let summary: String
    public let stepsCompleted: Int

    public init(ok: Bool, summary: String, stepsCompleted: Int) {
        self.ok = ok
        self.summary = summary
        self.stepsCompleted = stepsCompleted
    }
}

public enum HarnessClientError: Error, LocalizedError, Sendable, Equatable {
    case disclosureRequired
    case invalidEndpoint(String)
    case modelNotSelected
    case httpFailure(Int, String)
    case networkFailure(String)
    case invalidResponse(String)

    public var errorDescription: String? {
        switch self {
        case .disclosureRequired:
            return "Accept the screen-sharing disclosure in Harness Settings before sending screen context off-device."
        case .invalidEndpoint(let url):
            return "Invalid harness URL: \(url)"
        case .modelNotSelected:
            return "Select a model from your linked harness first."
        case .httpFailure(let code, let msg):
            return "Harness returned HTTP \(code): \(msg)"
        case .networkFailure(let msg):
            return "Could not reach harness: \(msg)"
        case .invalidResponse(let msg):
            return "Could not parse harness response: \(msg)"
        }
    }
}

/// Abstract transport so HarnessClient can be tested offline without live network access.
public protocol HarnessHTTPTransport: Sendable {
    func send(_ request: URLRequest) async throws -> (Data, Int)
}

public struct URLSessionHarnessTransport: HarnessHTTPTransport {
    private let session: URLSession

    public init(session: URLSession = .shared) {
        self.session = session
    }

    public func send(_ request: URLRequest) async throws -> (Data, Int) {
        let (data, resp) = try await session.data(for: request)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        return (data, code)
    }
}

/// Universal harness client supporting Kestrel Harness Bridge, OpenAI-compatible, and Anthropic-compatible APIs.
public struct HarnessClient: Sendable {
    private let transport: HarnessHTTPTransport

    public init(transport: HarnessHTTPTransport = URLSessionHarnessTransport()) {
        self.transport = transport
    }

    /// Queries the linked harness to discover all models it exposes so the user can pick any model.
    public func discoverModels(profile: HarnessProfile, token: String?) async throws -> HarnessDiscoveryResult {
        let base = HarnessProfile.normalizeBaseURL(profile.baseURL)
        let endpoint: String
        switch profile.kind {
        case .kestrelBridge:
            endpoint = "\(base)/v1/harness/info"
        case .openAICompatible:
            endpoint = base.hasSuffix("/v1") ? "\(base)/models" : "\(base)/v1/models"
        case .anthropicCompatible:
            endpoint = base.hasSuffix("/v1") ? "\(base)/models" : "\(base)/v1/models"
        }
        guard let url = URL(string: endpoint) else {
            throw HarnessClientError.invalidEndpoint(endpoint)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "GET"
        req.timeoutInterval = 8.0
        applyAuth(to: &req, kind: profile.kind, token: token)

        let (data, status) = try await perform(req)
        guard (200..<300).contains(status) else {
            let preview = String(data: data.prefix(240), encoding: .utf8) ?? ""
            throw HarnessClientError.httpFailure(status, preview)
        }
        return try Self.parseDiscoveryResponse(data: data, fallbackName: profile.name, kind: profile.kind)
    }

    /// Requests the next planned phone action from the linked harness using the user's selected model.
    public func planNextStep(
        profile: HarnessProfile,
        token: String?,
        goal: String,
        observation: PhoneObservation,
        completedSteps: [String]
    ) async throws -> PhonePlanStep {
        guard profile.disclosureAccepted else {
            throw HarnessClientError.disclosureRequired
        }
        let model = profile.selectedModel.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !model.isEmpty else {
            throw HarnessClientError.modelNotSelected
        }

        let req = try buildPlanRequest(
            profile: profile,
            token: token,
            model: model,
            goal: goal,
            observation: observation,
            completedSteps: completedSteps
        )
        let (data, status) = try await perform(req)
        guard (200..<300).contains(status) else {
            let preview = String(data: data.prefix(240), encoding: .utf8) ?? ""
            throw HarnessClientError.httpFailure(status, preview)
        }
        return try Self.parsePlanResponse(data: data, kind: profile.kind)
    }

    /// Delegates a full goal to a linked Kestrel Harness Bridge (Mac-controlled Wi-Fi/USB execution)
    /// using async job submission + live status polling so iOS backgrounding when another app opens
    /// never kills the run or turns Dynamic Island red.
    public func runRemoteGoal(
        profile: HarnessProfile,
        token: String?,
        goal: String,
        onProgress: @Sendable (String) async -> Void = { _ in }
    ) async throws -> HarnessRunResult {
        guard profile.disclosureAccepted else {
            throw HarnessClientError.disclosureRequired
        }
        let model = profile.selectedModel.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !model.isEmpty else {
            throw HarnessClientError.modelNotSelected
        }
        let base = HarnessProfile.normalizeBaseURL(profile.baseURL)
        guard let url = URL(string: "\(base)/v1/harness/run") else {
            throw HarnessClientError.invalidEndpoint("\(base)/v1/harness/run")
        }
        var bodyObj: [String: Any] = [
            "goal": goal,
            "model": model,
            "async": true,
        ]
        let effort = profile.selectedReasoningEffort.trimmingCharacters(in: .whitespacesAndNewlines)
        if !effort.isEmpty && effort != "default" {
            bodyObj["reasoning_effort"] = effort
        }

        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 30.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: bodyObj, options: [.sortedKeys])
        applyAuth(to: &req, kind: profile.kind, token: token)

        let (data, status) = try await perform(req)
        guard (200..<300).contains(status) else {
            let preview = String(data: data.prefix(240), encoding: .utf8) ?? ""
            throw HarnessClientError.httpFailure(status, preview)
        }
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw HarnessClientError.invalidResponse("Expected JSON object from /v1/harness/run.")
        }

        // Synchronous bridge fallback (HTTP 200 without job_id)
        guard let jobId = obj["job_id"] as? String, !jobId.isEmpty else {
            let ok = (obj["ok"] as? Bool) ?? true
            let summary = (obj["summary"] as? String) ?? (obj["error"] as? String) ?? "Completed via \(profile.name)"
            let steps = (obj["steps_completed"] as? NSNumber)?.intValue ?? 0
            return HarnessRunResult(ok: ok, summary: summary, stepsCompleted: steps)
        }

        guard let pollURL = URL(string: "\(base)/v1/harness/jobs/\(jobId)") else {
            throw HarnessClientError.invalidEndpoint("\(base)/v1/harness/jobs/\(jobId)")
        }
        var lastStep = ""
        var transientErrors = 0
        for _ in 0..<240 {
            if Task.isCancelled {
                return HarnessRunResult(ok: false, summary: "Stopped.", stepsCompleted: 0)
            }
            try? await Task.sleep(nanoseconds: 650_000_000)

            var pollReq = URLRequest(url: pollURL)
            pollReq.httpMethod = "GET"
            pollReq.timeoutInterval = 8.0
            applyAuth(to: &pollReq, kind: profile.kind, token: token)

            let pollData: Data
            let pollStatus: Int
            do {
                (pollData, pollStatus) = try await transport.send(pollReq)
                transientErrors = 0
            } catch {
                // iOS can transiently drop background sockets when switching apps; retry before giving up.
                transientErrors += 1
                if transientErrors >= 8 {
                    return HarnessRunResult(
                        ok: true,
                        summary: "Running on \(profile.name) in background.",
                        stepsCompleted: 0
                    )
                }
                continue
            }

            guard (200..<300).contains(pollStatus),
                  let job = (try? JSONSerialization.jsonObject(with: pollData)) as? [String: Any]
            else { continue }

            let stepText = (job["current_step"] as? String) ?? ""
            if !stepText.isEmpty && stepText != lastStep {
                lastStep = stepText
                await onProgress(stepText)
            }
            let jobState = (job["status"] as? String) ?? "running"
            if jobState != "running" {
                let ok = (job["ok"] as? Bool) ?? (jobState == "completed")
                let summary = (job["summary"] as? String) ?? (stepText.isEmpty ? "Completed via \(profile.name)" : stepText)
                let steps = (job["steps_completed"] as? NSNumber)?.intValue ?? 0
                return HarnessRunResult(ok: ok, summary: summary, stepsCompleted: steps)
            }
        }
        return HarnessRunResult(ok: true, summary: "Continuing on \(profile.name).", stepsCompleted: 0)
    }

    public func notifyStop(profile: HarnessProfile, token: String?) async {
        guard profile.kind == .kestrelBridge else { return }
        let base = HarnessProfile.normalizeBaseURL(profile.baseURL)
        guard let url = URL(string: "\(base)/v1/harness/stop") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 2.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = Data("{}".utf8)
        applyAuth(to: &req, kind: profile.kind, token: token)
        _ = try? await transport.send(req)
    }

    public func buildPlanRequest(
        profile: HarnessProfile,
        token: String?,
        model: String,
        goal: String,
        observation: PhoneObservation,
        completedSteps: [String]
    ) throws -> URLRequest {
        let base = HarnessProfile.normalizeBaseURL(profile.baseURL)
        let summary = observation.compactSummary(maxElements: 45)
        let historyText = completedSteps.isEmpty ? "none" : completedSteps.suffix(8).joined(separator: " -> ")

        let systemPrompt = """
        You control an iPhone through Kestrel. Return ONLY one strict JSON object with no markdown fences:
        {"op":"launch|home|tap|type|swipe|inspect|finish|stop","target":"label or bundle_id","x":null,"y":null,"text":null,"direction":"up|down|left|right","clear":false,"submit":false,"consequential":false,"recipient":null,"content":null,"rationale":"short reason"}
        Rules:
        - Mark consequential=true for any send, purchase, pay, delete, submit, or irreversible action.
        - Never invent hidden passwords; secure fields are redacted.
        - Use op="finish" with rationale when the goal is complete.
        """
        let userPrompt = "Goal: \(goal)\nCompleted steps: \(historyText)\nCurrent screen:\n\(summary)"

        let effort = profile.selectedReasoningEffort.trimmingCharacters(in: .whitespacesAndNewlines)

        let endpoint: String
        var bodyObj: [String: Any]

        switch profile.kind {
        case .kestrelBridge:
            endpoint = "\(base)/v1/harness/plan"
            let elemList: [[String: Any]] = observation.elements.prefix(60).map { el in
                var d: [String: Any] = [
                    "role": el.role,
                    "label": el.label,
                    "identifier": el.identifier,
                    "enabled": el.enabled,
                    "selected": el.selected,
                    "focused": el.focused,
                    "secure": el.secure,
                    "x": el.frame.centerX,
                    "y": el.frame.centerY,
                ]
                if !el.secure, let val = el.value { d["value"] = val }
                return d
            }
            bodyObj = [
                "goal": goal,
                "model": model,
                "observation_id": observation.observationId,
                "active_bundle_id": observation.activeBundleId as Any,
                "screen_summary": summary,
                "elements": elemList,
                "history": Array(completedSteps.suffix(12)),
            ].compactMapValues { ($0 is NSNull) ? nil : $0 }
            if !effort.isEmpty && effort != "default" {
                bodyObj["reasoning_effort"] = effort
            }

        case .openAICompatible:
            endpoint = base.hasSuffix("/v1") ? "\(base)/chat/completions" : "\(base)/v1/chat/completions"
            bodyObj = [
                "model": model,
                "temperature": 0.1,
                "messages": [
                    ["role": "system", "content": systemPrompt],
                    ["role": "user", "content": userPrompt],
                ],
            ]
            if !effort.isEmpty && effort != "default" {
                bodyObj["reasoning_effort"] = effort
            }

        case .anthropicCompatible:
            endpoint = base.hasSuffix("/v1") ? "\(base)/messages" : "\(base)/v1/messages"
            bodyObj = [
                "model": model,
                "max_tokens": 512,
                "system": systemPrompt,
                "messages": [
                    ["role": "user", "content": userPrompt],
                ],
            ]
            if !effort.isEmpty && effort != "default" {
                bodyObj["output_config"] = ["effort": effort]
            }
        }

        guard let url = URL(string: endpoint) else {
            throw HarnessClientError.invalidEndpoint(endpoint)
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 25.0
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: bodyObj, options: [.sortedKeys])
        applyAuth(to: &req, kind: profile.kind, token: token)
        return req
    }

    private func applyAuth(to req: inout URLRequest, kind: HarnessKind, token: String?) {
        guard let token, !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            if kind == .anthropicCompatible {
                req.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
            }
            return
        }
        switch kind {
        case .kestrelBridge, .openAICompatible:
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        case .anthropicCompatible:
            req.setValue(token, forHTTPHeaderField: "x-api-key")
            req.setValue("2023-06-01", forHTTPHeaderField: "anthropic-version")
        }
    }

    private func perform(_ req: URLRequest) async throws -> (Data, Int) {
        do {
            return try await transport.send(req)
        } catch {
            throw HarnessClientError.networkFailure(error.localizedDescription)
        }
    }

    public static func parseDiscoveryResponse(
        data: Data,
        fallbackName: String,
        kind: HarnessKind
    ) throws -> HarnessDiscoveryResult {
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw HarnessClientError.invalidResponse("Expected JSON object.")
        }
        let name = (obj["harness_name"] as? String) ?? (obj["name"] as? String) ?? fallbackName
        let version = obj["protocol_version"] as? String

        var models: [HarnessModelInfo] = []
        if let list = (obj["models"] as? [[String: Any]]) ?? (obj["data"] as? [[String: Any]]) {
            for item in list {
                guard let id = (item["id"] as? String) ?? (item["model"] as? String), !id.isEmpty else { continue }
                let label = (item["display_name"] as? String) ?? (item["label"] as? String) ?? (item["name"] as? String) ?? id
                let provider = (item["provider"] as? String) ?? (item["owned_by"] as? String)
                let vision = (item["supports_vision"] as? Bool) ?? false
                var efforts: [String] = []
                if let strArr = (item["reasoning_efforts"] as? [String]) ?? (item["supported_reasoning_efforts"] as? [String]) {
                    efforts = strArr.filter { !$0.isEmpty }
                } else if let objArr = (item["supportedReasoningEfforts"] as? [[String: Any]]) ?? (item["reasoning_efforts"] as? [[String: Any]]) {
                    efforts = objArr.compactMap { ($0["reasoningEffort"] as? String) ?? ($0["id"] as? String) }.filter { !$0.isEmpty }
                }
                models.append(HarnessModelInfo(
                    id: id,
                    displayName: label,
                    provider: provider,
                    supportsVision: vision,
                    reasoningEfforts: efforts
                ))
            }
        } else if let strList = obj["models"] as? [String] {
            models = strList.filter { !$0.isEmpty }.map { HarnessModelInfo(id: $0) }
        }

        // Keep deterministic ordering when list came from OpenAI/Anthropic /v1/models
        if kind != .kestrelBridge {
            models.sort { $0.id.localizedCaseInsensitiveCompare($1.id) == .orderedAscending }
        }
        return HarnessDiscoveryResult(harnessName: name, protocolVersion: version, models: models)
    }

    public static func parsePlanResponse(data: Data, kind: HarnessKind) throws -> PhonePlanStep {
        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw HarnessClientError.invalidResponse("Expected JSON object.")
        }
        switch kind {
        case .kestrelBridge:
            if let stepObj = obj["step"] as? [String: Any] {
                return try parseStepObject(stepObj)
            }
            if let steps = obj["steps"] as? [[String: Any]], let first = steps.first {
                return try parseStepObject(first)
            }
            return try parseStepObject(obj)

        case .openAICompatible:
            guard let choices = obj["choices"] as? [[String: Any]],
                  let first = choices.first,
                  let message = first["message"] as? [String: Any],
                  let content = message["content"] as? String
            else {
                throw HarnessClientError.invalidResponse("Missing choices[0].message.content.")
            }
            return try parseStepJSONText(content)

        case .anthropicCompatible:
            guard let contentArr = obj["content"] as? [[String: Any]],
                  let textBlock = contentArr.first(where: { ($0["type"] as? String) == "text" }),
                  let text = textBlock["text"] as? String
            else {
                throw HarnessClientError.invalidResponse("Missing content[].text block.")
            }
            return try parseStepJSONText(text)
        }
    }

    private static func parseStepJSONText(_ raw: String) throws -> PhonePlanStep {
        let stripped = extractFirstJSONObject(from: raw)
        guard let data = stripped.data(using: .utf8),
              let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        else {
            throw HarnessClientError.invalidResponse("Model did not return a JSON action object.")
        }
        return try parseStepObject(obj)
    }

    private static func extractFirstJSONObject(from raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let start = trimmed.firstIndex(of: "{"),
              let end = trimmed.lastIndex(of: "}")
        else { return trimmed }
        return String(trimmed[start...end])
    }

    private static func parseStepObject(_ obj: [String: Any]) throws -> PhonePlanStep {
        let op = ((obj["op"] as? String) ?? (obj["action"] as? String) ?? "").lowercased()
        let target = (obj["target"] as? String) ?? (obj["label"] as? String) ?? (obj["bundle_id"] as? String) ?? ""
        let x = (obj["x"] as? NSNumber)?.doubleValue
        let y = (obj["y"] as? NSNumber)?.doubleValue
        let text = (obj["text"] as? String) ?? ""
        let direction = (obj["direction"] as? String) ?? "up"
        let clear = (obj["clear"] as? Bool) ?? false
        let submit = (obj["submit"] as? Bool) ?? false
        let rationale = (obj["rationale"] as? String) ?? (obj["summary"] as? String) ?? op
        let recipient = obj["recipient"] as? String
        let content = obj["content"] as? String
        let explicitConsequential = (obj["consequential"] as? Bool) ?? false

        let action: PlannedPhoneAction
        switch op {
        case "launch", "open":
            let bundle = LocalCommandPlanner.resolveBundleId(target) ?? target
            guard !bundle.isEmpty else { throw HarnessClientError.invalidResponse("launch requires target/bundle_id.") }
            action = .launch(bundleId: bundle)
        case "home":
            action = .home
        case "tap":
            if let x, let y {
                action = .tapPoint(x: x, y: y)
            } else if !target.isEmpty {
                action = .tapLabel(target)
            } else {
                throw HarnessClientError.invalidResponse("tap requires target or (x, y).")
            }
        case "type":
            action = .typeText(text, clear: clear, submit: submit)
        case "swipe", "scroll":
            action = .swipe(direction: direction)
        case "inspect", "observe":
            action = .inspect
        case "stop", "cancel":
            action = .stop
        case "finish", "done":
            action = .finish(summary: rationale)
        default:
            throw HarnessClientError.invalidResponse("Unsupported action op '\(op)'.")
        }

        let inferredConsequential = explicitConsequential
            || submit
            || LocalCommandPlanner.looksConsequential(target)
            || LocalCommandPlanner.looksConsequential(rationale)
        return PhonePlanStep(
            action: action,
            consequential: inferredConsequential,
            recipient: recipient,
            content: content ?? (text.isEmpty ? rationale : text),
            rationale: rationale
        )
    }
}
