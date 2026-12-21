import Testing
@testable import KestrelControllerCore

@Test func kstrPreviewFrameRoundTrip() {
    let packet = PreviewFramePacket(seq: 42, width: 440, height: 956, droppedSinceLast: 1, tsMs: 1_760_000_000_000, jpeg: .init([0xFF, 0xD8, 0xFF, 0xD9]))
    let encoded = Array(EngineProtocol.encodePacket(packet))
    let res = EngineProtocol.decodePacket(from: encoded)
    #expect(res.packet == packet)
    #expect(res.remaining == 0)
}

@Test func engineProtocolNDJSONAndControllerState() throws {
    let stopBytes = try EngineProtocol.taskStop(requestId: "r1", reason: "ui")
    #expect(stopBytes.last == 0x0A)
    let obj = try #require(EngineProtocol.parseEventObject(stopBytes))
    #expect(obj["protocol_version"] as? String == "1.0")
    #expect(obj["type"] as? String == "task.stop")

    var st = ControllerState()
    st.applyEvent(["type": "engine.ready"])
    #expect(st.connected)
    st.applyEvent(["type": "session.state", "state": "ready", "session_id": "s1", "transport": "wifi"])
    #expect(st.controlOwner == "mac")

    st.applyEvent([
        "type": "approval.requested",
        "approval_id": "apr_1",
        "session_id": "s1",
        "frame_id": "f1",
        "action_fingerprint": "abc",
        "summary": "Send message",
        "recipient": "Sam",
        "requires_affirmative": true,
        "countdown_ms": 3000,
    ])
    #expect(st.pendingApproval?.recipient == "Sam")
    #expect(st.pendingApproval?.requiresAffirmative == true)

    st.setListening(true)
    st.applyEvent(["type": "task.stopped", "reason": "ui"])
    #expect(st.pendingApproval == nil)
    #expect(!st.listening)
    #expect(st.currentStep == "Stopped")
}
