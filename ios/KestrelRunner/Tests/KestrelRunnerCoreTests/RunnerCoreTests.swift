import Foundation
import Testing
@testable import KestrelRunnerCore

actor MockRunnerExecutor: RunnerActionExecutor {
    var tappedCoords: [(Double, Double)] = []
    var typedTexts: [(String, Bool, Bool)] = []
    var launchedBundles: [String] = []
    var homePressed = 0
    var swipes = 0

    func deviceInfo() async throws -> RunnerDeviceInfo {
        RunnerDeviceInfo(
            widthPoints: 393,
            heightPoints: 852,
            scale: 3.0,
            orientation: "portrait",
            activeBundleId: "com.apple.mobiletimer"
        )
    }

    func pageSource(limits: BoundedTreeLimits) async throws -> RunnerPageSource {
        let elements: [RunnerElementNode] = [
            RunnerElementNode(
                role: "button",
                label: "Stopwatch",
                identifier: "tab.stopwatch",
                frame: RunnerRect(x: 100, y: 780, width: 80, height: 48),
                depth: 2
            ),
            RunnerElementNode(
                role: "secureTextField",
                label: "Password",
                identifier: "auth.password",
                value: "super-secret-should-redact",
                focused: true,
                secure: true,
                frame: RunnerRect(x: 20, y: 200, width: 350, height: 44),
                depth: 3
            ),
            RunnerElementNode(
                role: "textField",
                label: "Message",
                identifier: "composer.input",
                value: "Hello world",
                focused: true,
                secure: false,
                frame: RunnerRect(x: 20, y: 720, width: 260, height: 40),
                depth: 3
            ),
        ]
        return RunnerPageSource(
            observationId: "r42",
            activeBundleId: "com.apple.mobiletimer",
            elements: elements,
            truncated: false
        )
    }

    func findElement(label: String?, identifier: String?, role: String?) async throws -> [RunnerElementNode] {
        let page = try await pageSource(limits: BoundedTreeLimits())
        return page.elements.filter { el in
            if let label, !el.label.localizedCaseInsensitiveContains(label) { return false }
            if let identifier, !el.identifier.localizedCaseInsensitiveContains(identifier) { return false }
            if let role, el.role != role { return false }
            return true
        }
    }

    func screenshot(quality: Double) async throws -> RunnerScreenshot {
        RunnerScreenshot(format: "jpeg", width: 393, height: 852, base64: "AAAA")
    }

    func tap(x: Double?, y: Double?, label: String?, identifier: String?) async throws -> RunnerRect {
        if let x, let y {
            tappedCoords.append((x, y))
            return RunnerRect(x: x, y: y, width: 1, height: 1)
        }
        let matches = try await findElement(label: label, identifier: identifier, role: nil)
        guard let first = matches.first else {
            throw RunnerCommandError.notFound("missing")
        }
        tappedCoords.append((first.frame.centerX, first.frame.centerY))
        return first.frame
    }

    func tapPoints(_ points: [RunnerTapPoint], isCancelled: @Sendable () async -> Bool) async throws -> Int {
        var count = 0
        for p in points {
            if await isCancelled() { break }
            tappedCoords.append((p.x, p.y))
            count += 1
        }
        return count
    }

    func typeText(_ text: String, clear: Bool, submit: Bool) async throws {
        typedTexts.append((text, clear, submit))
    }

    func swipe(fromX: Double, fromY: Double, toX: Double, toY: Double, durationMs: Int) async throws {
        swipes += 1
    }

    func pressHome() async throws {
        homePressed += 1
    }

    func launchApp(bundleId: String) async throws {
        launchedBundles.append(bundleId)
    }
}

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

@Test func httpCodecHandlesIncrementalBuffersAndCaseInsensitiveHeaders() {
    let body = #"{"jsonrpc":"2.0","method":"device_info","id":1}"#
    let raw = "POST /rpc HTTP/1.1\r\nHost: 127.0.0.1:8200\r\nContent-Length: \(body.utf8.count)\r\nX-Kestrel-Token-Id: rtok_1\r\n\r\n\(body)"
    let partial = Data(raw.utf8.prefix(raw.utf8.count - 5))
    #expect(RunnerHTTPCodec.parse(buffer: partial) == .incomplete)

    if case .complete(let req) = RunnerHTTPCodec.parse(buffer: Data(raw.utf8)) {
        #expect(req.method == "POST")
        #expect(req.path == "/rpc")
        #expect(req.header("X-Kestrel-Token-Id") == "rtok_1")
        #expect(req.body == Data(body.utf8))
    } else {
        Issue.record("Expected complete HTTP request")
    }
}

@Test func dispatcherRedactsSecureFieldsAndExecutesSignedActions() async throws {
    let secret = Data("0123456789abcdef0123456789abcdef".utf8)
    let now: Int64 = 1_760_000_100
    var gate = RunnerAuthGate(allowLanListener: false)
    gate.register(RunnerPairingRecord(
        tokenId: "rtok_full",
        clientName: "kestrel-phone",
        secret: secret,
        scope: .full,
        allowRemote: false
    ))
    let exec = MockRunnerExecutor()
    let dispatcher = RunnerDispatcher(gate: gate, executor: exec, nowProvider: { now })

    func signedPost(_ json: String, host: String = "127.0.0.1") async -> RunnerHTTPResponse {
        let body = Data(json.utf8)
        let sig = RunnerAuthGate.sign(body: body, timestamp: now, secret: secret)
        let req = RunnerHTTPRequest(
            method: "POST",
            path: "/rpc",
            headers: [
                "x-kestrel-token-id": "rtok_full",
                "x-kestrel-timestamp": String(now),
                "x-kestrel-signature": sig,
            ],
            body: body
        )
        return await dispatcher.handleHTTPRequest(remoteHost: host, request: req)
    }

    // 1. Health check on loopback succeeds without credentials, blocked on LAN
    let healthOk = await dispatcher.handleHTTPRequest(
        remoteHost: "127.0.0.1",
        request: RunnerHTTPRequest(method: "GET", path: "/health", headers: [:], body: Data())
    )
    #expect(healthOk.statusCode == 200)
    let healthLan = await dispatcher.handleHTTPRequest(
        remoteHost: "192.168.1.99",
        request: RunnerHTTPRequest(method: "GET", path: "/health", headers: [:], body: Data())
    )
    #expect(healthLan.statusCode == 403)

    // 2. page_source redacts secureTextField value completely
    let psResp = await signedPost(#"{"jsonrpc":"2.0","id":1,"method":"page_source","params":{"max_depth":16,"max_nodes":20}}"#)
    #expect(psResp.statusCode == 200)
    let psStr = String(data: psResp.body, encoding: .utf8) ?? ""
    #expect(!psStr.contains("super-secret-should-redact"))
    #expect(psStr.contains("Hello world"))
    #expect(psStr.contains("Stopwatch"))

    // 3. tap by label resolves center coordinate
    let tapResp = await signedPost(#"{"jsonrpc":"2.0","id":2,"method":"tap","params":{"label":"Stopwatch"}}"#)
    #expect(tapResp.statusCode == 200)
    let coords = await exec.tappedCoords
    #expect(coords.count == 1)
    #expect(coords[0].0 == 140.0)
    #expect(coords[0].1 == 804.0)

    // 4. launch + type + swipe + home execute cleanly
    _ = await signedPost(#"{"jsonrpc":"2.0","id":3,"method":"launch","params":{"bundle_id":"com.apple.Preferences"}}"#)
    _ = await signedPost(#"{"jsonrpc":"2.0","id":4,"method":"type","params":{"text":"hello","clear":true,"submit":false}}"#)
    _ = await signedPost(#"{"jsonrpc":"2.0","id":5,"method":"swipe","params":{"x":200,"y":600,"to_x":200,"to_y":200}}"#)
    _ = await signedPost(#"{"jsonrpc":"2.0","id":6,"method":"home","params":{}}"#)
    #expect(await exec.launchedBundles == ["com.apple.Preferences"])
    #expect(await exec.typedTexts.count == 1)
    #expect(await exec.swipes == 1)
    #expect(await exec.homePressed == 1)

    // 5. tap_points rejects batches over 32 points
    let tooMany = Array(repeating: #"{"x":10,"y":10}"#, count: 33).joined(separator: ",")
    let boundResp = await signedPost(#"{"jsonrpc":"2.0","id":7,"method":"tap_points","params":{"points":[\#(tooMany)]}}"#)
    let boundStr = String(data: boundResp.body, encoding: .utf8) ?? ""
    #expect(boundStr.contains("invalid_params"))
}
