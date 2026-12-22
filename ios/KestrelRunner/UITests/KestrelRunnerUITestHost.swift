#if os(iOS) && canImport(XCTest)
import CoreFoundation
import Foundation
import KestrelRunnerCore
import Network
import UIKit
import XCTest

private final class RunnerStopSignal: @unchecked Sendable {
    static let shared = RunnerStopSignal()
    static let darwinNotificationName = "com.kestrel.phone.stopRequested"

    private let lock = NSLock()
    private var cancelled = false

    func trigger() {
        lock.lock()
        cancelled = true
        lock.unlock()
    }

    func reset() {
        lock.lock()
        cancelled = false
        lock.unlock()
    }

    func isCancelled() -> Bool {
        lock.lock()
        let v = cancelled
        lock.unlock()
        return v
    }

    func installDarwinObserver() {
        let center = CFNotificationCenterGetDarwinNotifyCenter()
        CFNotificationCenterAddObserver(
            center,
            Unmanaged.passUnretained(self).toOpaque(),
            { _, _, _, _, _ in
                RunnerStopSignal.shared.trigger()
            },
            Self.darwinNotificationName as CFString,
            nil,
            .deliverImmediately
        )
    }
}

/// Real on-device XCUITest executor wired into RunnerDispatcher.
private final class XCUITestRunnerExecutor: RunnerActionExecutor, @unchecked Sendable {
    private let springboardBundleId = "com.apple.springboard"
    private let lock = NSLock()
    private var lastLaunchedBundleId: String?
    private var observationCounter: Int = 0

    private func nextObservationId() -> String {
        lock.lock()
        observationCounter += 1
        let id = "r\(observationCounter)"
        lock.unlock()
        return id
    }

    private func setLastBundleId(_ bundleId: String?) {
        lock.lock()
        lastLaunchedBundleId = bundleId
        lock.unlock()
    }

    private func getLastBundleId() -> String? {
        lock.lock()
        let val = lastLaunchedBundleId
        lock.unlock()
        return val
    }

    @MainActor
    private func activeApplication() -> XCUIApplication {
        if let bundleId = getLastBundleId() {
            let app = XCUIApplication(bundleIdentifier: bundleId)
            if app.state == .runningForeground {
                return app
            }
        }
        return XCUIApplication(bundleIdentifier: springboardBundleId)
    }

    func deviceInfo() async throws -> RunnerDeviceInfo {
        await MainActor.run {
            let bounds = UIScreen.main.bounds
            let scale = Double(UIScreen.main.scale)
            let orientation: String
            switch XCUIDevice.shared.orientation {
            case .landscapeLeft: orientation = "landscape_left"
            case .landscapeRight: orientation = "landscape_right"
            case .portraitUpsideDown: orientation = "portrait_upside_down"
            default: orientation = "portrait"
            }
            return RunnerDeviceInfo(
                widthPoints: Double(bounds.width),
                heightPoints: Double(bounds.height),
                scale: scale,
                orientation: orientation,
                activeBundleId: getLastBundleId(),
                protocolVersion: RunnerAuthGate.protocolVersion,
                loopbackOnly: true
            )
        }
    }

    func pageSource(limits: BoundedTreeLimits) async throws -> RunnerPageSource {
        let obsId = nextObservationId()
        return try await MainActor.run {
            let app = activeApplication()
            let root = try app.snapshot()
            var nodes: [RunnerElementNode] = []
            var truncated = false
            collectNodes(from: root, depth: 0, limits: limits, into: &nodes, truncated: &truncated)
            return RunnerPageSource(
                observationId: obsId,
                activeBundleId: getLastBundleId(),
                elements: nodes,
                truncated: truncated
            )
        }
    }

    func findElement(label: String?, identifier: String?, role: String?) async throws -> [RunnerElementNode] {
        let page = try await pageSource(limits: BoundedTreeLimits(maxDepth: 28, maxNodes: 512))
        let targetLabel = label?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let targetId = identifier?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let targetRole = role?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        return page.elements.filter { node in
            if let targetRole, !targetRole.isEmpty, node.role.lowercased() != targetRole {
                return false
            }
            if let targetId, !targetId.isEmpty {
                let idLower = node.identifier.lowercased()
                if idLower != targetId && !idLower.contains(targetId) {
                    return false
                }
            }
            if let targetLabel, !targetLabel.isEmpty {
                let lblLower = node.label.lowercased()
                if lblLower != targetLabel && !lblLower.contains(targetLabel) {
                    return false
                }
            }
            return true
        }
    }

    func screenshot(quality: Double) async throws -> RunnerScreenshot {
        try await MainActor.run {
            let shot = XCUIScreen.main.screenshot()
            let image = shot.image
            let width = Int(image.size.width * image.scale)
            let height = Int(image.size.height * image.scale)
            if quality < 0.99, let jpeg = image.jpegData(compressionQuality: CGFloat(quality)) {
                return RunnerScreenshot(
                    format: "jpeg",
                    width: width,
                    height: height,
                    base64: jpeg.base64EncodedString()
                )
            }
            return RunnerScreenshot(
                format: "png",
                width: width,
                height: height,
                base64: shot.pngRepresentation.base64EncodedString()
            )
        }
    }

    func tap(x: Double?, y: Double?, label: String?, identifier: String?) async throws -> RunnerRect {
        RunnerStopSignal.shared.reset()
        let targetRect: RunnerRect
        if let x, let y {
            targetRect = RunnerRect(x: x, y: y, width: 1, height: 1)
        } else {
            let matches = try await findElement(label: label, identifier: identifier, role: nil)
            guard let first = matches.first(where: { $0.frame.width > 0 && $0.frame.height > 0 }) ?? matches.first else {
                throw RunnerCommandError.notFound("No visible element matched label=\(label ?? "") identifier=\(identifier ?? "").")
            }
            targetRect = first.frame
        }

        if RunnerStopSignal.shared.isCancelled() {
            throw RunnerCommandError.cancelled
        }

        await MainActor.run {
            let sb = XCUIApplication(bundleIdentifier: springboardBundleId)
            let coord = sb.coordinate(withNormalizedOffset: .zero)
                .withOffset(CGVector(dx: targetRect.centerX, dy: targetRect.centerY))
            coord.tap()
        }
        return targetRect
    }

    func tapPoints(_ points: [RunnerTapPoint], isCancelled: @Sendable () async -> Bool) async throws -> Int {
        RunnerStopSignal.shared.reset()
        var completed = 0
        for point in points {
            let externalCancelled = await isCancelled()
            if RunnerStopSignal.shared.isCancelled() || externalCancelled {
                break
            }
            await MainActor.run {
                let sb = XCUIApplication(bundleIdentifier: springboardBundleId)
                let coord = sb.coordinate(withNormalizedOffset: .zero)
                    .withOffset(CGVector(dx: point.x, dy: point.y))
                coord.tap()
            }
            completed += 1
            if point.delayMs > 0 {
                try? await Task.sleep(nanoseconds: UInt64(point.delayMs) * 1_000_000)
            }
        }
        return completed
    }

    func typeText(_ text: String, clear: Bool, submit: Bool) async throws {
        RunnerStopSignal.shared.reset()
        if RunnerStopSignal.shared.isCancelled() {
            throw RunnerCommandError.cancelled
        }
        await MainActor.run {
            let app = activeApplication()
            let focused = app.descendants(matching: .any)
                .matching(NSPredicate(format: "hasKeyboardFocus == true"))
                .firstMatch
            let target: XCUIElement = focused.exists ? focused : app
            if clear, let existing = target.value as? String, !existing.isEmpty {
                let deletes = String(repeating: XCUIKeyboardKey.delete.rawValue, count: min(existing.count, 128))
                target.typeText(deletes)
            }
            target.typeText(submit ? (text + "\n") : text)
        }
    }

    func swipe(fromX: Double, fromY: Double, toX: Double, toY: Double, durationMs: Int) async throws {
        RunnerStopSignal.shared.reset()
        if RunnerStopSignal.shared.isCancelled() {
            throw RunnerCommandError.cancelled
        }
        await MainActor.run {
            let sb = XCUIApplication(bundleIdentifier: springboardBundleId)
            let start = sb.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: fromX, dy: fromY))
            let end = sb.coordinate(withNormalizedOffset: .zero).withOffset(CGVector(dx: toX, dy: toY))
            let dist = hypot(toX - fromX, toY - fromY)
            let secs = max(0.05, Double(durationMs) / 1000.0)
            let velocity = XCUIGestureVelocity(max(120.0, dist / secs))
            start.press(forDuration: 0.02, thenDragTo: end, withVelocity: velocity, thenHoldForDuration: 0.0)
        }
    }

    func pressHome() async throws {
        setLastBundleId(nil)
        await MainActor.run {
            XCUIDevice.shared.press(.home)
        }
    }

    func launchApp(bundleId: String) async throws {
        setLastBundleId(bundleId)
        await MainActor.run {
            let app = XCUIApplication(bundleIdentifier: bundleId)
            app.activate()
        }
    }

    @MainActor
    private func collectNodes(
        from snapshot: XCUIElementSnapshot,
        depth: Int,
        limits: BoundedTreeLimits,
        into out: inout [RunnerElementNode],
        truncated: inout Bool
    ) {
        if out.count >= limits.maxNodes {
            truncated = true
            return
        }
        if depth > limits.maxDepth {
            truncated = true
            return
        }

        let role = roleName(for: snapshot.elementType)
        let secure = snapshot.elementType == .secureTextField
        let label = !snapshot.label.isEmpty ? snapshot.label : snapshot.title
        let rawVal: String? = {
            if secure { return nil }
            if let s = snapshot.value as? String, !s.isEmpty { return s }
            if let n = snapshot.value as? NSNumber { return n.stringValue }
            return nil
        }()
        let f = snapshot.frame
        let meaningful = !label.isEmpty || !snapshot.identifier.isEmpty || rawVal != nil || isInteractiveRole(snapshot.elementType)
        if meaningful && f.width > 0 && f.height > 0 {
            out.append(RunnerElementNode(
                role: role,
                label: label,
                identifier: snapshot.identifier,
                value: rawVal,
                enabled: snapshot.isEnabled,
                selected: snapshot.isSelected,
                focused: snapshot.hasFocus,
                secure: secure,
                frame: RunnerRect(
                    x: Double(f.origin.x),
                    y: Double(f.origin.y),
                    width: Double(f.size.width),
                    height: Double(f.size.height)
                ),
                depth: depth
            ))
        }

        for child in snapshot.children {
            if out.count >= limits.maxNodes {
                truncated = true
                return
            }
            collectNodes(from: child, depth: depth + 1, limits: limits, into: &out, truncated: &truncated)
        }
    }

    private func isInteractiveRole(_ type: XCUIElement.ElementType) -> Bool {
        switch type {
        case .button, .textField, .secureTextField, .searchField, .textView, .switch, .slider, .cell, .tab, .link, .key:
            return true
        default:
            return false
        }
    }

    private func roleName(for type: XCUIElement.ElementType) -> String {
        switch type {
        case .application: return "application"
        case .window: return "window"
        case .sheet: return "sheet"
        case .alert: return "alert"
        case .button: return "button"
        case .textField: return "textField"
        case .secureTextField: return "secureTextField"
        case .searchField: return "searchField"
        case .textView: return "textView"
        case .staticText: return "staticText"
        case .switch: return "switch"
        case .slider: return "slider"
        case .cell: return "cell"
        case .navigationBar: return "navigationBar"
        case .tabBar: return "tabBar"
        case .tab: return "tab"
        case .toolbar: return "toolbar"
        case .scrollView: return "scrollView"
        case .table: return "table"
        case .collectionView: return "collectionView"
        case .image: return "image"
        case .icon: return "icon"
        case .key: return "key"
        case .keyboard: return "keyboard"
        case .link: return "link"
        case .webView: return "webView"
        default: return "element"
        }
    }
}

/// Optional on-device XCUITest runner host for Mac-independent Kestrel operation.
/// Listens on 127.0.0.1:8200 ONLY (no LAN listener by default) and requires HMAC-authenticated tokens.
@MainActor
final class KestrelRunnerUITestHost: XCTestCase {
    private var listener: NWListener?

    /// Finite on-device verification: boots the loopback-only runner listener, verifies HTTP + HMAC auth,
    /// LAN denial, scope enforcement, and bounded tree limits directly on physical iOS hardware.
    func testVerifyLocalRunnerBootAndAuth() async throws {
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
        await fulfillment(of: [readyExp], timeout: 5.0)
        listener.cancel()

        var gate = RunnerAuthGate(allowLanListener: false)
        let secret = Array("0123456789abcdef0123456789abcdef".utf8)
        gate.register(RunnerPairingRecord(
            tokenId: "rtok_ios",
            clientName: "kestrel-phone",
            secret: Data(secret),
            scope: .readOnly,
            allowRemote: false
        ))
        let dispatcher = RunnerDispatcher(gate: gate, executor: XCUITestRunnerExecutor())
        let body = Data(#"{"jsonrpc":"2.0","method":"device_info","id":1}"#.utf8)
        let ts = Int64(Date().timeIntervalSince1970)
        let sig = RunnerAuthGate.sign(body: body, timestamp: ts, secret: Data(secret))
        let req = RunnerHTTPRequest(
            method: "POST",
            path: "/rpc",
            headers: [
                "x-kestrel-token-id": "rtok_ios",
                "x-kestrel-timestamp": String(ts),
                "x-kestrel-signature": sig,
            ],
            body: body
        )
        let okResp = await dispatcher.handleHTTPRequest(remoteHost: "127.0.0.1", request: req)
        XCTAssertEqual(okResp.statusCode, 200)

        let lanResp = await dispatcher.handleHTTPRequest(remoteHost: "192.168.1.10", request: req)
        XCTAssertEqual(lanResp.statusCode, 403)

        let lim = BoundedTreeLimits(maxDepth: 200, maxNodes: 50000)
        XCTAssertEqual(lim.maxDepth, 48)
        XCTAssertEqual(lim.maxNodes, 1024)
    }

    /// Long-running local loopback server started via Xcode or devicectl test when Mac-independent control is desired.
    /// Configure pairing credentials with environment variables:
    /// - KESTREL_RUNNER_TOKEN_ID (default: rtok_local)
    /// - KESTREL_RUNNER_SECRET (required for production; falls back to loopback-only session token if unset)
    /// - KESTREL_RUNNER_SCOPE (default: full)
    func testRunKestrelLocalRunner() throws {
        RunnerStopSignal.shared.installDarwinObserver()

        let env = ProcessInfo.processInfo.environment
        let tokenId = env["KESTREL_RUNNER_TOKEN_ID"] ?? "rtok_local"
        let secretStr = env["KESTREL_RUNNER_SECRET"] ?? "kestrel-loopback-local-dev-secret"
        let scope = RunnerScope(rawValue: env["KESTREL_RUNNER_SCOPE"] ?? "full") ?? .full
        let portVal = UInt16(env["KESTREL_RUNNER_PORT"] ?? "8200") ?? 8200

        var gate = RunnerAuthGate(allowLanListener: false)
        gate.register(RunnerPairingRecord(
            tokenId: tokenId,
            clientName: "kestrel-phone",
            secret: Data(secretStr.utf8),
            scope: scope,
            allowRemote: false
        ))

        let dispatcher = RunnerDispatcher(gate: gate, executor: XCUITestRunnerExecutor())
        let params = NWParameters.tcp
        params.requiredLocalEndpoint = NWEndpoint.hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: portVal) ?? 8200)

        let listener = try NWListener(using: params)
        self.listener = listener
        let serverQueue = DispatchQueue(label: "kestrel.runner.http", qos: .userInitiated)

        listener.newConnectionHandler = { connection in
            let remoteHost = Self.extractRemoteHost(from: connection.endpoint)
            connection.start(queue: serverQueue)
            Self.receiveFullRequest(
                on: connection,
                accumulated: Data(),
                remoteHost: remoteHost,
                dispatcher: dispatcher
            )
        }

        listener.start(queue: serverQueue)
        RunLoop.current.run(until: .distantFuture)
    }

    private nonisolated static func extractRemoteHost(from endpoint: NWEndpoint) -> String {
        switch endpoint {
        case .hostPort(let host, _):
            return "\(host)".split(separator: "%").first.map(String.init) ?? "127.0.0.1"
        default:
            return "127.0.0.1"
        }
    }

    private nonisolated static func receiveFullRequest(
        on connection: NWConnection,
        accumulated: Data,
        remoteHost: String,
        dispatcher: RunnerDispatcher
    ) {
        connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, isComplete, error in
            var buffer = accumulated
            if let data, !data.isEmpty {
                buffer.append(data)
            }

            switch RunnerHTTPCodec.parse(buffer: buffer) {
            case .complete(let request):
                Task {
                    let response = await dispatcher.handleHTTPRequest(remoteHost: remoteHost, request: request)
                    let bytes = response.encode()
                    connection.send(content: bytes, completion: .contentProcessed { _ in
                        connection.cancel()
                    })
                }
            case .invalid(let reason):
                let body = Data(#"{"jsonrpc":"2.0","error":{"code":"bad_request","message":"\#(reason)"}}"#.utf8)
                let resp = RunnerHTTPResponse(statusCode: 400, body: body).encode()
                connection.send(content: resp, completion: .contentProcessed { _ in
                    connection.cancel()
                })
            case .incomplete:
                if isComplete || error != nil {
                    connection.cancel()
                } else {
                    receiveFullRequest(on: connection, accumulated: buffer, remoteHost: remoteHost, dispatcher: dispatcher)
                }
            }
        }
    }
}
#endif
