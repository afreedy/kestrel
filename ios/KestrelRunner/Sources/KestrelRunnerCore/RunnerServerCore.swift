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
}

public enum RunnerScope: String, Sendable {
    case readOnly = "read_only"
    case full = "full"

    public var allowedMethods: Set<String> {
        let base: Set<String> = ["device_info", "schema", "page_source", "find_element", "screenshot"]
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
    public let allowLanListener: Bool
    private var tokens: [String: RunnerPairingRecord] = [:]

    public init(allowLanListener: Bool = false) {
        self.allowLanListener = allowLanListener
    }

    public static func isLoopback(_ host: String) -> Bool {
        host == "127.0.0.1" || host == "::1" || host.lowercased() == "localhost"
    }

    public mutating func register(_ record: RunnerPairingRecord) {
        tokens[record.tokenId] = record
    }

    public mutating func revoke(tokenId: String) {
        tokens[tokenId]?.revoked = true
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
        if expected != signature {
            throw RunnerAuthError.invalidSignature
        }
        if !rec.scope.allowedMethods.contains(method) {
            throw RunnerAuthError.methodOutsideScope(method)
        }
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
