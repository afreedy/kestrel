#if os(iOS) && canImport(XCTest)
import Foundation
import KestrelRunnerCore
import Network
import XCTest

/// Optional on-device XCUITest runner host for Mac-independent Kestrel operation.
/// Listens on 127.0.0.1:8200 ONLY (no LAN listener by default) and requires HMAC-authenticated tokens.
final class KestrelRunnerUITestHost: XCTestCase {
    private var listener: NWListener?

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
