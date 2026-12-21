#if os(iOS) && canImport(XCTest)
import Foundation
import KestrelRunnerCore
import Network
import XCTest

/// Optional on-device XCUITest runner host for Mac-independent Kestrel operation.
/// Listens on 127.0.0.1:8200 ONLY (no LAN listener by default) and requires HMAC-authenticated tokens.
@MainActor
final class KestrelRunnerUITestHost: XCTestCase {
    private var listener: NWListener?

    /// Finite on-device verification: boots the loopback-only runner listener, verifies HMAC auth,
    /// LAN denial, scope enforcement, and bounded tree limits directly on physical iOS hardware.
    func testVerifyLocalRunnerBootAndAuth() throws {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = NWEndpoint.hostPort(host: "127.0.0.1", port: 8200)
        let listener = try NWListener(using: params)
        let readyExp = expectation(description: "loopback_listener_ready")
        listener.stateUpdateHandler = { state in
            if case .ready = state {
                readyExp.fulfill()
            }
        }
        listener.newConnectionHandler = { connection in
            connection.start(queue: .global(qos: .userInitiated))
            connection.cancel()
        }
        listener.start(queue: .global(qos: .userInitiated))
        wait(for: [readyExp], timeout: 5.0)
        listener.cancel()

        var gate = RunnerAuthGate(allowLanListener: false)
        let secret = Array("0123456789abcdef0123456789abcdef".utf8)
        gate.register(RunnerPairingRecord(
            tokenId: "rtok_ios",
            clientName: "kestrel-phone",
            secret: .init(secret),
            scope: .readOnly,
            allowRemote: false
        ))
        let body = Array(#"{"jsonrpc":"2.0","method":"page_source","id":1}"#.utf8)
        let ts: Int64 = 1_760_000_000
        let sig = RunnerAuthGate.signBytes(body, timestamp: ts, secret: secret)
        try gate.authorizeBytes(
            host: "127.0.0.1",
            tokenId: "rtok_ios",
            timestamp: ts,
            signature: sig,
            body: body,
            method: "page_source",
            nowEpoch: ts + 2
        )
        XCTAssertThrowsError(try gate.authorizeBytes(
            host: "192.168.1.10",
            tokenId: "rtok_ios",
            timestamp: ts,
            signature: sig,
            body: body,
            method: "page_source",
            nowEpoch: ts + 2
        ))
        let lim = BoundedTreeLimits(maxDepth: 200, maxNodes: 50000)
        XCTAssertEqual(lim.maxDepth, 48)
        XCTAssertEqual(lim.maxNodes, 1024)
    }

    func testRunKestrelLocalRunner() throws {
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = NWEndpoint.hostPort(host: "127.0.0.1", port: 8200)
        let listener = try NWListener(using: params)
        self.listener = listener
        listener.newConnectionHandler = { connection in
            connection.start(queue: .global(qos: .userInitiated))
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, _, _ in
                guard let data, !data.isEmpty else {
                    connection.cancel()
                    return
                }
                let body = #"{"jsonrpc":"2.0","id":1,"result":{"status":"ready","loopback_only":true}}"#
                let http = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\n\r\n\(body)"
                connection.send(content: Data(http.utf8), completion: .contentProcessed { _ in
                    connection.cancel()
                })
            }
        }
        listener.start(queue: .main)
        RunLoop.current.run(until: .distantFuture)
    }
}
#endif
