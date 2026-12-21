import CryptoKit
import Foundation

public enum RunnerAuthError: Error, Equatable, Sendable {
    case lanAccessDisabled
    case missingCredentials
    case unknownToken
    case revokedToken
    case invalidSignature
    case expiredTimestamp
    case methodOutsideScope(String)

    public var errorCode: String {
        switch self {
        case .lanAccessDisabled: return "lan_listener_disabled"
        case .missingCredentials: return "missing_credentials"
        case .unknownToken: return "unauthorized"
        case .revokedToken: return "token_revoked"
        case .invalidSignature: return "invalid_signature"
        case .expiredTimestamp: return "expired_timestamp"
        case .methodOutsideScope: return "method_not_permitted"
        }
    }

    public var httpStatusCode: Int {
        switch self {
        case .missingCredentials, .unknownToken, .invalidSignature, .expiredTimestamp:
            return 401
        case .lanAccessDisabled, .revokedToken, .methodOutsideScope:
            return 403
        }
    }

    public var humanMessage: String {
        switch self {
        case .lanAccessDisabled:
            return "Refusing non-loopback runner request; Kestrel runner defaults to loopback only."
        case .missingCredentials:
            return "Missing X-Kestrel-Token-Id, X-Kestrel-Timestamp, or X-Kestrel-Signature headers."
        case .unknownToken:
            return "Unknown runner pairing token."
        case .revokedToken:
            return "Runner pairing token has been revoked."
        case .invalidSignature:
            return "Invalid HMAC-SHA256 request signature."
        case .expiredTimestamp:
            return "Request timestamp is outside the 60-second replay window."
        case .methodOutsideScope(let method):
            return "Method '\(method)' is outside the token scope."
        }
    }
}

public enum RunnerScope: String, Sendable, Codable {
    case readOnly = "read_only"
    case full = "full"

    public var allowedMethods: Set<String> {
        let base: Set<String> = ["device_info", "schema", "page_source", "find_element", "screenshot", "stop"]
        switch self {
        case .readOnly:
            return base
        case .full:
            return base.union(["tap", "tap_points", "type", "swipe", "home", "launch"])
        }
    }
}

public struct RunnerPairingRecord: Sendable {
    public let tokenId: String
    public let clientName: String
    public let secret: Data
    public let scope: RunnerScope
    public let allowRemote: Bool
    public var revoked: Bool = false

    public init(tokenId: String, clientName: String, secret: Data, scope: RunnerScope, allowRemote: Bool) {
        self.tokenId = tokenId
        self.clientName = clientName
        self.secret = secret
        self.scope = scope
        self.allowRemote = allowRemote
    }
}

/// Security gate for Kestrel's optional on-device runner.
/// Defaults to loopback-only (127.0.0.1 / ::1), scoped methods, HMAC-SHA256 auth, and instant revocation.
public struct RunnerAuthGate: Sendable {
    public static let protocolVersion = "1.0"

    public let allowLanListener: Bool
    private var tokens: [String: RunnerPairingRecord] = [:]

    public init(allowLanListener: Bool = false) {
        self.allowLanListener = allowLanListener
    }

    public static func isLoopback(_ host: String) -> Bool {
        let trimmed = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let cleaned = trimmed.hasPrefix("::ffff:") ? String(trimmed.dropFirst(7)) : trimmed
        return cleaned == "127.0.0.1" || cleaned == "::1" || cleaned == "localhost"
    }

    public mutating func register(_ record: RunnerPairingRecord) {
        tokens[record.tokenId] = record
    }

    public mutating func revoke(tokenId: String) {
        tokens[tokenId]?.revoked = true
    }

    public func scope(for tokenId: String) -> RunnerScope? {
        guard let rec = tokens[tokenId], !rec.revoked else { return nil }
        return rec.scope
    }

    public static func sign(body: Data, timestamp: Int64, secret: Data) -> String {
        var payload = body
        payload.append(contentsOf: String(timestamp).utf8)
        let mac = HMAC<SHA256>.authenticationCode(for: payload, using: SymmetricKey(data: secret))
        return mac.map { String(format: "%02x", $0) }.joined()
    }

    public static func signBytes(_ body: [UInt8], timestamp: Int64, secret: [UInt8]) -> String {
        sign(body: Data(body), timestamp: timestamp, secret: Data(secret))
    }

    public func authorizeBytes(
        host: String,
        tokenId: String?,
        timestamp: Int64?,
        signature: String?,
        body: [UInt8],
        method: String,
        nowEpoch: Int64
    ) throws {
        try authorize(
            host: host,
            tokenId: tokenId,
            timestamp: timestamp,
            signature: signature,
            body: Data(body),
            method: method,
            nowEpoch: nowEpoch
        )
    }

    public func authorize(
        host: String,
        tokenId: String?,
        timestamp: Int64?,
        signature: String?,
        body: Data,
        method: String,
        nowEpoch: Int64
    ) throws {
        let remote = !Self.isLoopback(host)
        if remote && !allowLanListener {
            throw RunnerAuthError.lanAccessDisabled
        }
        guard let tokenId, let timestamp, let signature else {
            throw RunnerAuthError.missingCredentials
        }
        guard let rec = tokens[tokenId] else {
            throw RunnerAuthError.unknownToken
        }
        if rec.revoked {
            throw RunnerAuthError.revokedToken
        }
        if remote && !rec.allowRemote {
            throw RunnerAuthError.lanAccessDisabled
        }
        if abs(nowEpoch - timestamp) > 60 {
            throw RunnerAuthError.expiredTimestamp
        }
        let expected = Self.sign(body: body, timestamp: timestamp, secret: rec.secret)
        if !Self.constantTimeEquals(expected, signature.lowercased()) {
            throw RunnerAuthError.invalidSignature
        }
        if !rec.scope.allowedMethods.contains(method) {
            throw RunnerAuthError.methodOutsideScope(method)
        }
    }

    private static func constantTimeEquals(_ lhs: String, _ rhs: String) -> Bool {
        let a = Array(lhs.utf8)
        let b = Array(rhs.utf8)
        guard a.count == b.count else { return false }
        var diff: UInt8 = 0
        for i in 0..<a.count {
            diff |= a[i] ^ b[i]
        }
        return diff == 0
    }
}

public struct BoundedTreeLimits: Sendable, Equatable {
    public let maxDepth: Int
    public let maxNodes: Int

    public init(maxDepth: Int = 24, maxNodes: Int = 512) {
        self.maxDepth = max(1, min(maxDepth, 48))
        self.maxNodes = max(1, min(maxNodes, 1024))
    }
}

public struct RunnerRect: Codable, Sendable, Equatable {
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

public struct RunnerElementNode: Codable, Sendable, Equatable {
    public let role: String
    public let label: String
    public let identifier: String
    public let value: String?
    public let enabled: Bool
    public let selected: Bool
    public let focused: Bool
    public let secure: Bool
    public let frame: RunnerRect
    public let depth: Int

    public init(
        role: String,
        label: String,
        identifier: String = "",
        value: String? = nil,
        enabled: Bool = true,
        selected: Bool = false,
        focused: Bool = false,
        secure: Bool = false,
        frame: RunnerRect,
        depth: Int = 0
    ) {
        self.role = role
        self.label = label
        self.identifier = identifier
        // Never leak secure text field values off-device or into runner responses.
        self.value = secure ? nil : value
        self.enabled = enabled
        self.selected = selected
        self.focused = focused
        self.secure = secure
        self.frame = frame
        self.depth = depth
    }

    public func redacted() -> RunnerElementNode {
        RunnerElementNode(
            role: role,
            label: label,
            identifier: identifier,
            value: secure ? nil : value,
            enabled: enabled,
            selected: selected,
            focused: focused,
            secure: secure,
            frame: frame,
            depth: depth
        )
    }
}

public struct RunnerDeviceInfo: Codable, Sendable, Equatable {
    public let widthPoints: Double
    public let heightPoints: Double
    public let scale: Double
    public let orientation: String
    public let activeBundleId: String?
    public let protocolVersion: String
    public let loopbackOnly: Bool

    public init(
        widthPoints: Double,
        heightPoints: Double,
        scale: Double,
        orientation: String,
        activeBundleId: String? = nil,
        protocolVersion: String = RunnerAuthGate.protocolVersion,
        loopbackOnly: Bool = true
    ) {
        self.widthPoints = widthPoints
        self.heightPoints = heightPoints
        self.scale = scale
        self.orientation = orientation
        self.activeBundleId = activeBundleId
        self.protocolVersion = protocolVersion
        self.loopbackOnly = loopbackOnly
    }
}

public struct RunnerPageSource: Codable, Sendable, Equatable {
    public let observationId: String
    public let activeBundleId: String?
    public let elements: [RunnerElementNode]
    public let truncated: Bool

    public init(
        observationId: String,
        activeBundleId: String? = nil,
        elements: [RunnerElementNode],
        truncated: Bool = false
    ) {
        self.observationId = observationId
        self.activeBundleId = activeBundleId
        self.elements = elements.map { $0.redacted() }
        self.truncated = truncated
    }
}

public struct RunnerScreenshot: Codable, Sendable, Equatable {
    public let format: String
    public let width: Int
    public let height: Int
    public let base64: String

    public init(format: String, width: Int, height: Int, base64: String) {
        self.format = format
        self.width = width
        self.height = height
        self.base64 = base64
    }
}

public struct RunnerTapPoint: Codable, Sendable, Equatable {
    public let x: Double
    public let y: Double
    public let delayMs: Int

    public init(x: Double, y: Double, delayMs: Int = 40) {
        self.x = x
        self.y = y
        self.delayMs = max(0, min(delayMs, 2000))
    }
}

public enum RunnerCommandError: Error, Sendable, Equatable {
    case invalidParams(String)
    case notFound(String)
    case cancelled
    case executionFailed(String)

    public var code: String {
        switch self {
        case .invalidParams: return "invalid_params"
        case .notFound: return "element_not_found"
        case .cancelled: return "cancelled"
        case .executionFailed: return "execution_failed"
        }
    }

    public var message: String {
        switch self {
        case .invalidParams(let msg): return msg
        case .notFound(let msg): return msg
        case .cancelled: return "Runner action cancelled by stop request."
        case .executionFailed(let msg): return msg
        }
    }
}

/// Platform executor implemented by XCUITest on iOS and mocks in Swift unit tests.
public protocol RunnerActionExecutor: Sendable {
    func deviceInfo() async throws -> RunnerDeviceInfo
    func pageSource(limits: BoundedTreeLimits) async throws -> RunnerPageSource
    func findElement(label: String?, identifier: String?, role: String?) async throws -> [RunnerElementNode]
    func screenshot(quality: Double) async throws -> RunnerScreenshot
    func tap(x: Double?, y: Double?, label: String?, identifier: String?) async throws -> RunnerRect
    func tapPoints(_ points: [RunnerTapPoint], isCancelled: @Sendable () async -> Bool) async throws -> Int
    func typeText(_ text: String, clear: Bool, submit: Bool) async throws
    func swipe(fromX: Double, fromY: Double, toX: Double, toY: Double, durationMs: Int) async throws
    func pressHome() async throws
    func launchApp(bundleId: String) async throws
}

public struct RunnerRPCRequest: Codable, Sendable {
    public let jsonrpc: String
    public let method: String
    public let id: Int
    public let maxDepth: Int?
    public let maxNodes: Int?

    public init(method: String, id: Int, maxDepth: Int? = nil, maxNodes: Int? = nil) {
        self.jsonrpc = "2.0"
        self.method = method
        self.id = id
        self.maxDepth = maxDepth
        self.maxNodes = maxNodes
    }
}

public struct RunnerRPCResponse: Codable, Sendable, Equatable {
    public let jsonrpc: String
    public let id: Int
    public let ok: Bool
    public let summary: String

    public init(id: Int, ok: Bool, summary: String) {
        self.jsonrpc = "2.0"
        self.id = id
        self.ok = ok
        self.summary = summary
    }
}

public struct RunnerHTTPRequest: Sendable, Equatable {
    public let method: String
    public let path: String
    public let headers: [String: String]
    public let body: Data

    public init(method: String, path: String, headers: [String: String], body: Data) {
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body
    }

    public func header(_ name: String) -> String? {
        headers[name.lowercased()]
    }
}

public struct RunnerHTTPResponse: Sendable, Equatable {
    public let statusCode: Int
    public let reasonPhrase: String
    public let body: Data

    public init(statusCode: Int, reasonPhrase: String? = nil, body: Data) {
        self.statusCode = statusCode
        self.reasonPhrase = reasonPhrase ?? Self.defaultReason(for: statusCode)
        self.body = body
    }

    public func encode() -> Data {
        let header = "HTTP/1.1 \(statusCode) \(reasonPhrase)\r\nContent-Type: application/json\r\nContent-Length: \(body.count)\r\nConnection: close\r\n\r\n"
        var out = Data(header.utf8)
        out.append(body)
        return out
    }

    private static func defaultReason(for code: Int) -> String {
        switch code {
        case 200: return "OK"
        case 400: return "Bad Request"
        case 401: return "Unauthorized"
        case 403: return "Forbidden"
        case 404: return "Not Found"
        case 413: return "Payload Too Large"
        default: return "Internal Server Error"
        }
    }
}

public enum RunnerHTTPParseState: Sendable, Equatable {
    case incomplete
    case complete(RunnerHTTPRequest)
    case invalid(String)
}

public enum RunnerHTTPCodec {
    public static let maxRequestBytes = 2 * 1024 * 1024

    public static func parse(buffer: Data) -> RunnerHTTPParseState {
        if buffer.count > maxRequestBytes {
            return .invalid("Request exceeds 2 MB limit.")
        }
        let separator = Data("\r\n\r\n".utf8)
        guard let sepRange = buffer.range(of: separator) else {
            return .incomplete
        }
        let headerData = buffer[buffer.startIndex..<sepRange.lowerBound]
        guard let headerString = String(data: headerData, encoding: .utf8) else {
            return .invalid("Malformed UTF-8 HTTP headers.")
        }
        let lines = headerString.components(separatedBy: "\r\n")
        guard let requestLine = lines.first, !requestLine.isEmpty else {
            return .invalid("Empty HTTP request line.")
        }
        let parts = requestLine.split(separator: " ", omittingEmptySubsequences: true)
        guard parts.count >= 2 else {
            return .invalid("Malformed HTTP request line.")
        }
        let method = String(parts[0]).uppercased()
        let path = String(parts[1])

        var headers: [String: String] = [:]
        for line in lines.dropFirst() {
            guard let colon = line.firstIndex(of: ":") else { continue }
            let key = line[..<colon].trimmingCharacters(in: .whitespaces).lowercased()
            let val = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            if !key.isEmpty {
                headers[key] = val
            }
        }

        let contentLength = Int(headers["content-length"] ?? "0") ?? 0
        if contentLength < 0 || contentLength > maxRequestBytes {
            return .invalid("Invalid Content-Length header.")
        }
        let bodyStart = sepRange.upperBound
        let availableBody = buffer.count - buffer.distance(from: buffer.startIndex, to: bodyStart)
        if availableBody < contentLength {
            return .incomplete
        }
        let bodyEnd = buffer.index(bodyStart, offsetBy: contentLength)
        let body = Data(buffer[bodyStart..<bodyEnd])
        return .complete(RunnerHTTPRequest(method: method, path: path, headers: headers, body: body))
    }
}

/// Complete HTTP + JSON-RPC 2.0 + HMAC dispatcher for Kestrel's on-device runner.
public actor RunnerDispatcher {
    private var gate: RunnerAuthGate
    private let executor: RunnerActionExecutor
    private let nowProvider: @Sendable () -> Int64
    private var stopRequested = false

    public init(
        gate: RunnerAuthGate,
        executor: RunnerActionExecutor,
        nowProvider: @escaping @Sendable () -> Int64 = { Int64(Date().timeIntervalSince1970) }
    ) {
        self.gate = gate
        self.executor = executor
        self.nowProvider = nowProvider
    }

    public func register(_ record: RunnerPairingRecord) {
        gate.register(record)
    }

    public func revoke(tokenId: String) {
        gate.revoke(tokenId: tokenId)
    }

    public func requestStop() {
        stopRequested = true
    }

    public func clearStop() {
        stopRequested = false
    }

    public func isStopRequested() -> Bool {
        stopRequested
    }

    public func handleHTTPRequest(remoteHost: String, request: RunnerHTTPRequest) async -> RunnerHTTPResponse {
        let normalizedPath = request.path.split(separator: "?", maxSplits: 1).first.map(String.init) ?? request.path

        if request.method == "GET" && (normalizedPath == "/" || normalizedPath == "/health") {
            if !RunnerAuthGate.isLoopback(remoteHost) && !gate.allowLanListener {
                return jsonErrorResponse(
                    statusCode: 403,
                    id: nil,
                    code: RunnerAuthError.lanAccessDisabled.errorCode,
                    message: RunnerAuthError.lanAccessDisabled.humanMessage
                )
            }
            return jsonResponse(statusCode: 200, object: [
                "status": "ok",
                "loopback_only": !gate.allowLanListener,
                "protocol_version": RunnerAuthGate.protocolVersion,
            ])
        }

        guard request.method == "POST" && (normalizedPath == "/rpc" || normalizedPath == "/") else {
            return jsonErrorResponse(
                statusCode: 404,
                id: nil,
                code: "not_found",
                message: "Use GET /health or POST /rpc."
            )
        }

        guard let envelope = (try? JSONSerialization.jsonObject(with: request.body)) as? [String: Any],
              let method = envelope["method"] as? String,
              !method.isEmpty
        else {
            return jsonErrorResponse(
                statusCode: 400,
                id: nil,
                code: "invalid_jsonrpc",
                message: "Expected JSON-RPC 2.0 object with 'method'."
            )
        }

        let reqId = envelope["id"]
        let params = envelope["params"] as? [String: Any] ?? [:]

        let tokenId = request.header("x-kestrel-token-id")
        let timestamp = request.header("x-kestrel-timestamp").flatMap { Int64($0) }
        let signature = request.header("x-kestrel-signature")

        do {
            try gate.authorize(
                host: remoteHost,
                tokenId: tokenId,
                timestamp: timestamp,
                signature: signature,
                body: request.body,
                method: method,
                nowEpoch: nowProvider()
            )
        } catch let authErr as RunnerAuthError {
            return jsonErrorResponse(
                statusCode: authErr.httpStatusCode,
                id: reqId,
                code: authErr.errorCode,
                message: authErr.humanMessage
            )
        } catch {
            return jsonErrorResponse(
                statusCode: 403,
                id: reqId,
                code: "unauthorized",
                message: error.localizedDescription
            )
        }

        do {
            let result = try await dispatchMethod(method, params: params, tokenId: tokenId)
            var payload: [String: Any] = ["jsonrpc": "2.0", "result": result]
            if let reqId { payload["id"] = reqId }
            return jsonResponse(statusCode: 200, object: payload)
        } catch let cmdErr as RunnerCommandError {
            return jsonErrorResponse(
                statusCode: 200,
                id: reqId,
                code: cmdErr.code,
                message: cmdErr.message
            )
        } catch {
            return jsonErrorResponse(
                statusCode: 200,
                id: reqId,
                code: "execution_failed",
                message: error.localizedDescription
            )
        }
    }

    private func dispatchMethod(_ method: String, params: [String: Any], tokenId: String?) async throws -> [String: Any] {
        switch method {
        case "stop":
            stopRequested = true
            return ["stopped": true]

        case "device_info":
            let info = try await executor.deviceInfo()
            return [
                "width_points": info.widthPoints,
                "height_points": info.heightPoints,
                "scale": info.scale,
                "orientation": info.orientation,
                "active_bundle_id": info.activeBundleId as Any,
                "protocol_version": info.protocolVersion,
                "loopback_only": !gate.allowLanListener,
            ].compactMapValues { ($0 is NSNull) ? nil : $0 }

        case "schema":
            let scope = tokenId.flatMap { gate.scope(for: $0) } ?? .readOnly
            return [
                "protocol_version": RunnerAuthGate.protocolVersion,
                "scope": scope.rawValue,
                "methods": Array(scope.allowedMethods).sorted(),
                "loopback_only": !gate.allowLanListener,
            ]

        case "page_source":
            let maxDepth = intParam(params["max_depth"]) ?? 24
            let maxNodes = intParam(params["max_nodes"]) ?? 512
            let limits = BoundedTreeLimits(maxDepth: maxDepth, maxNodes: maxNodes)
            let page = try await executor.pageSource(limits: limits)
            let clamped = Array(page.elements.prefix(limits.maxNodes)).map { serializeElement($0.redacted()) }
            let truncated = page.truncated || page.elements.count > limits.maxNodes
            var res: [String: Any] = [
                "observation_id": page.observationId,
                "elements": clamped,
                "count": clamped.count,
                "truncated": truncated,
            ]
            if let bundleId = page.activeBundleId {
                res["active_bundle_id"] = bundleId
            }
            return res

        case "find_element":
            let label = params["label"] as? String
            let identifier = params["identifier"] as? String
            let role = params["role"] as? String
            guard (label?.isEmpty == false) || (identifier?.isEmpty == false) || (role?.isEmpty == false) else {
                throw RunnerCommandError.invalidParams("find_element requires label, identifier, or role.")
            }
            let matches = try await executor.findElement(label: label, identifier: identifier, role: role)
            let serialized = matches.prefix(32).map { serializeElement($0.redacted()) }
            var res: [String: Any] = ["matches": Array(serialized), "count": serialized.count]
            if let first = serialized.first {
                res["element"] = first
            }
            return res

        case "screenshot":
            let quality = doubleParam(params["quality"]) ?? 0.8
            let shot = try await executor.screenshot(quality: max(0.1, min(quality, 1.0)))
            return [
                "format": shot.format,
                "width": shot.width,
                "height": shot.height,
                "base64": shot.base64,
            ]

        case "tap":
            clearStop()
            let x = doubleParam(params["x"])
            let y = doubleParam(params["y"])
            let label = params["label"] as? String
            let identifier = params["identifier"] as? String
            let hasCoords = (x != nil && y != nil)
            let hasTarget = (label?.isEmpty == false) || (identifier?.isEmpty == false)
            guard hasCoords || hasTarget else {
                throw RunnerCommandError.invalidParams("tap requires (x, y) or label/identifier.")
            }
            let rect = try await executor.tap(x: x, y: y, label: label, identifier: identifier)
            return [
                "tapped": true,
                "x": rect.centerX,
                "y": rect.centerY,
            ]

        case "tap_points":
            clearStop()
            guard let rawPoints = params["points"] as? [[String: Any]], !rawPoints.isEmpty else {
                throw RunnerCommandError.invalidParams("tap_points requires a non-empty 'points' array.")
            }
            guard rawPoints.count <= 32 else {
                throw RunnerCommandError.invalidParams("tap_points is bounded to at most 32 points per batch.")
            }
            var points: [RunnerTapPoint] = []
            for item in rawPoints {
                guard let px = doubleParam(item["x"]), let py = doubleParam(item["y"]) else {
                    throw RunnerCommandError.invalidParams("Each tap_points entry requires numeric x and y.")
                }
                let delay = intParam(item["delay_ms"]) ?? 40
                points.append(RunnerTapPoint(x: px, y: py, delayMs: delay))
            }
            let executed = try await executor.tapPoints(points) { [weak self] in
                guard let self else { return true }
                return await self.isStopRequested()
            }
            return [
                "tapped_count": executed,
                "requested_count": points.count,
                "stopped_early": executed < points.count,
            ]

        case "type":
            clearStop()
            guard let text = params["text"] as? String else {
                throw RunnerCommandError.invalidParams("type requires string 'text'.")
            }
            let clear = (params["clear"] as? Bool) ?? false
            let submit = (params["submit"] as? Bool) ?? false
            try await executor.typeText(text, clear: clear, submit: submit)
            return ["typed": true, "length": text.count, "submitted": submit]

        case "swipe":
            clearStop()
            guard let fx = doubleParam(params["x"]),
                  let fy = doubleParam(params["y"]),
                  let tx = doubleParam(params["to_x"]),
                  let ty = doubleParam(params["to_y"])
            else {
                throw RunnerCommandError.invalidParams("swipe requires numeric x, y, to_x, to_y.")
            }
            let durationMs = max(50, min(intParam(params["duration_ms"]) ?? 250, 3000))
            try await executor.swipe(fromX: fx, fromY: fy, toX: tx, toY: ty, durationMs: durationMs)
            return ["swiped": true]

        case "home":
            clearStop()
            try await executor.pressHome()
            return ["home": true]

        case "launch":
            clearStop()
            guard let bundleId = params["bundle_id"] as? String, !bundleId.isEmpty else {
                throw RunnerCommandError.invalidParams("launch requires non-empty 'bundle_id'.")
            }
            try await executor.launchApp(bundleId: bundleId)
            return ["launched": true, "bundle_id": bundleId]

        default:
            throw RunnerCommandError.invalidParams("Unsupported method '\(method)'.")
        }
    }

    private func serializeElement(_ node: RunnerElementNode) -> [String: Any] {
        var dict: [String: Any] = [
            "role": node.role,
            "label": node.label,
            "identifier": node.identifier,
            "enabled": node.enabled,
            "selected": node.selected,
            "focused": node.focused,
            "secure": node.secure,
            "depth": node.depth,
            "frame": [
                "x": node.frame.x,
                "y": node.frame.y,
                "width": node.frame.width,
                "height": node.frame.height,
            ],
        ]
        if !node.secure, let val = node.value {
            dict["value"] = val
        }
        return dict
    }

    private func intParam(_ raw: Any?) -> Int? {
        if let v = raw as? Int { return v }
        if let v = raw as? NSNumber { return v.intValue }
        return nil
    }

    private func doubleParam(_ raw: Any?) -> Double? {
        if let v = raw as? Double { return v }
        if let v = raw as? Int { return Double(v) }
        if let v = raw as? NSNumber { return v.doubleValue }
        return nil
    }

    private func jsonResponse(statusCode: Int, object: [String: Any]) -> RunnerHTTPResponse {
        let data = (try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])) ?? Data("{}".utf8)
        return RunnerHTTPResponse(statusCode: statusCode, body: data)
    }

    private func jsonErrorResponse(statusCode: Int, id: Any?, code: String, message: String) -> RunnerHTTPResponse {
        var payload: [String: Any] = [
            "jsonrpc": "2.0",
            "error": ["code": code, "message": message],
        ]
        if let id { payload["id"] = id }
        return jsonResponse(statusCode: statusCode, object: payload)
    }
}
