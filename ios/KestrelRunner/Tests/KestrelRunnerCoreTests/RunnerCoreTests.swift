import Testing
@testable import KestrelRunnerCore

@Test func runnerAuthBlocksLanAndEnforcesScopeAndRevocation() throws {
    var gate = RunnerAuthGate(allowLanListener: false)
    let secret = Array("0123456789abcdef0123456789abcdef".utf8)
    gate.register(RunnerPairingRecord(
        tokenId: "rtok_1",
        clientName: "kestrel-phone",
        secret: .init(secret),
        scope: .readOnly,
        allowRemote: false
    ))

    let body = Array(#"{"jsonrpc":"2.0","method":"page_source","id":1}"#.utf8)
    let ts: Int64 = 1_760_000_000
    let sig = RunnerAuthGate.signBytes(body, timestamp: ts, secret: secret)

    try gate.authorizeBytes(host: "127.0.0.1", tokenId: "rtok_1", timestamp: ts, signature: sig, body: body, method: "page_source", nowEpoch: ts + 5)

    #expect(throws: RunnerAuthError.lanAccessDisabled) {
        try gate.authorizeBytes(host: "192.168.1.25", tokenId: "rtok_1", timestamp: ts, signature: sig, body: body, method: "page_source", nowEpoch: ts + 5)
    }

    #expect(throws: RunnerAuthError.methodOutsideScope("tap")) {
        try gate.authorizeBytes(host: "127.0.0.1", tokenId: "rtok_1", timestamp: ts, signature: sig, body: body, method: "tap", nowEpoch: ts + 5)
    }

    gate.revoke(tokenId: "rtok_1")
    #expect(throws: RunnerAuthError.revokedToken) {
        try gate.authorizeBytes(host: "127.0.0.1", tokenId: "rtok_1", timestamp: ts, signature: sig, body: body, method: "page_source", nowEpoch: ts + 5)
    }
}

@Test func boundedTreeLimitsClampExtremeRequests() {
    let lim = BoundedTreeLimits(maxDepth: 500, maxNodes: 99999)
    #expect(lim.maxDepth == 48)
    #expect(lim.maxNodes == 1024)
}
