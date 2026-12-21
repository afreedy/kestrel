import CryptoKit
import Foundation

public struct PhoneElementRect: Codable, Sendable, Equatable {
    public let x: Double
    public let y: Double
    public let width: Double
    public let height: Double

    public init(x: Double, y: Double, width: Double, height: Double) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    public var centerX: Double { x + width / 2.0 }
    public var centerY: Double { y + height / 2.0 }
}

public struct PhoneScreenElement: Codable, Sendable, Equatable {
    public let role: String
    public let label: String
    public let identifier: String
    public let value: String?
    public let enabled: Bool
    public let selected: Bool
    public let focused: Bool
    public let secure: Bool
    public let frame: PhoneElementRect

    public init(
        role: String,
        label: String,
        identifier: String = "",
        value: String? = nil,
        enabled: Bool = true,
        selected: Bool = false,
        focused: Bool = false,
        secure: Bool = false,
        frame: PhoneElementRect = PhoneElementRect(x: 0, y: 0, width: 0, height: 0)
    ) {
        self.role = role
        self.label = label
        self.identifier = identifier
        self.value = secure ? nil : value
        self.enabled = enabled
        self.selected = selected
        self.focused = focused
        self.secure = secure
        self.frame = frame
    }

    public var compactLine: String {
        var parts = [role]
        if !label.isEmpty { parts.append("\"\(label)\"") }
        if !identifier.isEmpty { parts.append("id=\(identifier)") }
        if !secure, let value, !value.isEmpty { parts.append("val=\"\(String(value.prefix(40)))\"") }
        if focused { parts.append("focused") }
        if selected { parts.append("selected") }
        if !enabled { parts.append("disabled") }
        if secure { parts.append("secure") }
        parts.append("(\(Int(frame.centerX)),\(Int(frame.centerY)))")
        return parts.joined(separator: " ")
    }
}

public struct PhoneObservation: Sendable, Equatable {
    public let observationId: String
    public let activeBundleId: String?
    public let elements: [PhoneScreenElement]
    public let truncated: Bool

    public init(
        observationId: String,
        activeBundleId: String? = nil,
        elements: [PhoneScreenElement],
        truncated: Bool = false
    ) {
        self.observationId = observationId
        self.activeBundleId = activeBundleId
        self.elements = elements.map { el in
            PhoneScreenElement(
                role: el.role,
                label: el.label,
                identifier: el.identifier,
                value: el.secure ? nil : el.value,
                enabled: el.enabled,
                selected: el.selected,
                focused: el.focused,
                secure: el.secure,
                frame: el.frame
            )
        }
        self.truncated = truncated
    }

    public func compactSummary(maxElements: Int = 45) -> String {
        let header = "obs=\(observationId) app=\(activeBundleId ?? "unknown") controls=\(elements.count)"
        let lines = elements.prefix(maxElements).enumerated().map { idx, el in
            "\(idx + 1). \(el.compactLine)"
        }
        return ([header] + lines).joined(separator: "\n")
    }
}

public struct PhoneRunnerCredentials: Sendable, Equatable {
    public let host: String
    public let port: Int
    public let tokenId: String
    public let secret: String

    public init(
        host: String = "127.0.0.1",
        port: Int = 8200,
        tokenId: String = "rtok_local",
        secret: String = "kestrel-loopback-local-dev-secret"
    ) {
        self.host = host
        self.port = port
        self.tokenId = tokenId
        self.secret = secret
    }

    public static func isLoopback(_ host: String) -> Bool {
        let h = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return h == "127.0.0.1" || h == "::1" || h == "localhost"
    }

    public func sign(body: Data, timestamp: Int64) -> String {
        var payload = body
        payload.append(contentsOf: String(timestamp).utf8)
        let mac = HMAC<SHA256>.authenticationCode(for: payload, using: SymmetricKey(data: Data(secret.utf8)))
        return mac.map { String(format: "%02x", $0) }.joined()
    }
}

public enum PhoneRunnerClientError: Error, LocalizedError, Sendable {
    case nonLoopbackHostBlocked(String)
    case invalidURL
    case unreachable(String)
    case rpcError(code: String, message: String)
    case invalidResponse

    public var errorDescription: String? {
        switch self {
        case .nonLoopbackHostBlocked(let host):
            return "Refused non-loopback runner host '\(host)'. Kestrel runner is loopback-only by default."
        case .invalidURL:
            return "Invalid runner URL."
        case .unreachable(let msg):
            return "Local runner unreachable: \(msg)"
        case .rpcError(let code, let message):
            return "Runner error [\(code)]: \(message)"
        case .invalidResponse:
            return "Invalid JSON-RPC response from runner."
        }
    }
}

/// Signed loopback HTTP/JSON-RPC 2.0 client for Kestrel's optional on-device runner.
public actor LoopbackRunnerClient: LocalRunnerTransport {
    public private(set) var credentials: PhoneRunnerCredentials
    private let session: URLSession
    private var nextId: Int = 1

    public init(credentials: PhoneRunnerCredentials = PhoneRunnerCredentials(), session: URLSession = .shared) {
        self.credentials = credentials
        self.session = session
    }

    public func updateCredentials(_ newCreds: PhoneRunnerCredentials) {
        credentials = newCreds
    }

    public func healthCheck() async -> Bool {
        guard PhoneRunnerCredentials.isLoopback(credentials.host),
              let url = URL(string: "http://\(credentials.host):\(credentials.port)/health")
        else { return false }
        var req = URLRequest(url: url)
        req.timeoutInterval = 0.8
        do {
            let (_, resp) = try await session.data(for: req)
            if let http = resp as? HTTPURLResponse {
                return (200..<300).contains(http.statusCode)
            }
        } catch {}
        return false
    }

    public func observe(maxDepth: Int) async throws -> String {
        let obs = try await observeScreen(maxDepth: maxDepth, maxNodes: 256)
        return obs.observationId
    }

    public func execute(op: String, target: String) async throws -> Bool {
        switch op {
        case "launch":
            try await launch(bundleId: target)
            return true
        case "home":
            try await home()
            return true
        case "tap":
            try await tap(label: target)
            return true
        case "type":
            try await typeText(target, clear: false, submit: false)
            return true
        case "stop":
            try await stop()
            return true
        default:
            return false
        }
    }

    public func deviceInfo() async throws -> [String: String] {
        let res = try await rpc(method: "device_info", params: [:], timeout: 2.0)
        var out: [String: String] = [:]
        for (k, v) in res {
            out[k] = "\(v)"
        }
        return out
    }

    public func observeScreen(maxDepth: Int = 24, maxNodes: Int = 256) async throws -> PhoneObservation {
        let res = try await rpc(
            method: "page_source",
            params: ["max_depth": maxDepth, "max_nodes": maxNodes],
            timeout: 8.0
        )
        let obsId = (res["observation_id"] as? String) ?? "r_\(Int(Date().timeIntervalSince1970))"
        let activeBundle = res["active_bundle_id"] as? String
        let truncated = (res["truncated"] as? Bool) ?? false
        let rawElements = (res["elements"] as? [[String: Any]]) ?? []
        let elements: [PhoneScreenElement] = rawElements.map { item in
            let f = (item["frame"] as? [String: Any]) ?? [:]
            let rect = PhoneElementRect(
                x: (f["x"] as? NSNumber)?.doubleValue ?? 0,
                y: (f["y"] as? NSNumber)?.doubleValue ?? 0,
                width: (f["width"] as? NSNumber)?.doubleValue ?? 0,
                height: (f["height"] as? NSNumber)?.doubleValue ?? 0
            )
            return PhoneScreenElement(
                role: (item["role"] as? String) ?? "element",
                label: (item["label"] as? String) ?? "",
                identifier: (item["identifier"] as? String) ?? "",
                value: item["value"] as? String,
                enabled: (item["enabled"] as? Bool) ?? true,
                selected: (item["selected"] as? Bool) ?? false,
                focused: (item["focused"] as? Bool) ?? false,
                secure: (item["secure"] as? Bool) ?? false,
                frame: rect
            )
        }
        return PhoneObservation(
            observationId: obsId,
            activeBundleId: activeBundle,
            elements: elements,
            truncated: truncated
        )
    }

    public func tap(x: Double? = nil, y: Double? = nil, label: String? = nil, identifier: String? = nil) async throws {
        var params: [String: Any] = [:]
        if let x, let y {
            params["x"] = x
            params["y"] = y
        }
        if let label, !label.isEmpty { params["label"] = label }
        if let identifier, !identifier.isEmpty { params["identifier"] = identifier }
        _ = try await rpc(method: "tap", params: params, timeout: 6.0)
    }

    public func typeText(_ text: String, clear: Bool = false, submit: Bool = false) async throws {
        _ = try await rpc(
            method: "type",
            params: ["text": text, "clear": clear, "submit": submit],
            timeout: 6.0
        )
    }

    public func swipe(fromX: Double, fromY: Double, toX: Double, toY: Double, durationMs: Int = 250) async throws {
        _ = try await rpc(
            method: "swipe",
            params: ["x": fromX, "y": fromY, "to_x": toX, "to_y": toY, "duration_ms": durationMs],
            timeout: 6.0
        )
    }

    public func home() async throws {
        _ = try await rpc(method: "home", params: [:], timeout: 4.0)
    }

    public func launch(bundleId: String) async throws {
        _ = try await rpc(method: "launch", params: ["bundle_id": bundleId], timeout: 6.0)
    }

    public func stop() async throws {
        _ = try await rpc(method: "stop", params: [:], timeout: 2.0)
    }

    private func rpc(method: String, params: [String: Any], timeout: TimeInterval) async throws -> [String: Any] {
        guard PhoneRunnerCredentials.isLoopback(credentials.host) else {
            throw PhoneRunnerClientError.nonLoopbackHostBlocked(credentials.host)
        }
        guard let url = URL(string: "http://\(credentials.host):\(credentials.port)/rpc") else {
            throw PhoneRunnerClientError.invalidURL
        }
        let reqId = nextId
        nextId += 1

        let payload: [String: Any] = [
            "jsonrpc": "2.0",
            "id": reqId,
            "method": method,
            "params": params,
        ]
        let body = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        let ts = Int64(Date().timeIntervalSince1970)
        let sig = credentials.sign(body: body, timestamp: ts)

        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = timeout
        req.httpBody = body
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue(credentials.tokenId, forHTTPHeaderField: "X-Kestrel-Token-Id")
        req.setValue(String(ts), forHTTPHeaderField: "X-Kestrel-Timestamp")
        req.setValue(sig, forHTTPHeaderField: "X-Kestrel-Signature")

        let data: Data
        do {
            let (d, _) = try await session.data(for: req)
            data = d
        } catch {
            throw PhoneRunnerClientError.unreachable(error.localizedDescription)
        }

        guard let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            throw PhoneRunnerClientError.invalidResponse
        }
        if let err = obj["error"] as? [String: Any] {
            let code = (err["code"] as? String) ?? "rpc_error"
            let message = (err["message"] as? String) ?? "Runner RPC failed."
            throw PhoneRunnerClientError.rpcError(code: code, message: message)
        }
        return (obj["result"] as? [String: Any]) ?? [:]
    }
}
