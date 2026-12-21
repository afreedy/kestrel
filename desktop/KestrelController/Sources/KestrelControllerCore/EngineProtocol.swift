import Foundation

/// Typed NDJSON client commands and server events matching Kestrel engine protocol v1.0.
public enum EngineProtocol {
    public static let version = "1.0"

    public static func encodeCommand(_ dict: [String: Any]) throws -> Data {
        var payload = dict
        payload["protocol_version"] = version
        var data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        data.append(0x0A)
        return data
    }

    public static func hello(requestId: String) throws -> Data {
        try encodeCommand(["type": "hello", "request_id": requestId])
    }

    public static func sessionOpen(
        requestId: String,
        capture: String = "video",
        previewTransport: String = "socket",
        maxFps: Int = 15,
        quality: Int = 78
    ) throws -> Data {
        try encodeCommand([
            "type": "session.open",
            "request_id": requestId,
            "capture": capture,
            "preview": [
                "enabled": true,
                "max_fps": maxFps,
                "quality": quality,
                "transport": previewTransport,
            ],
        ])
    }

    public static func sessionClose(requestId: String) throws -> Data {
        try encodeCommand(["type": "session.close", "request_id": requestId])
    }

    public static func taskStop(requestId: String, reason: String = "desktop_stop") throws -> Data {
        try encodeCommand(["type": "task.stop", "request_id": requestId, "reason": reason])
    }

    public static func taskPause(requestId: String) throws -> Data {
        try encodeCommand(["type": "task.pause", "request_id": requestId])
    }

    public static func taskResume(requestId: String) throws -> Data {
        try encodeCommand(["type": "task.resume", "request_id": requestId])
    }

    public static func voiceTranscript(requestId: String, text: String, isFinal: Bool) throws -> Data {
        try encodeCommand([
            "type": "voice.transcript",
            "request_id": requestId,
            "text": text,
            "is_final": isFinal,
        ])
    }

    public static func actionExecute(
        requestId: String,
        turnId: String,
        action: [String: Any],
        approvalId: String? = nil
    ) throws -> Data {
        var cmd: [String: Any] = [
            "type": "action.execute",
            "request_id": requestId,
            "turn_id": turnId,
            "action": action,
        ]
        if let approvalId {
            cmd["approval_id"] = approvalId
        }
        return try encodeCommand(cmd)
    }

    public static func approvalDecide(
        requestId: String,
        approvalId: String,
        decision: String,
        sessionId: String,
        frameId: String
    ) throws -> Data {
        try encodeCommand([
            "type": "approval.decide",
            "request_id": requestId,
            "approval_id": approvalId,
            "decision": decision,
            "session_id": sessionId,
            "frame_id": frameId,
        ])
    }

    public static func encodePacket(_ packet: PreviewFramePacket) -> Data {
        packet.encode()
    }

    public static func decodePacket(from bytes: [UInt8]) -> (packet: PreviewFramePacket?, remaining: Int) {
        var buf = Data(bytes)
        let pkt = PreviewFramePacket.decodeNext(from: &buf)
        return (pkt, buf.count)
    }

    public static func parseEventObject(_ data: Data) -> [String: Any]? {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
}

/// 28-byte big-endian KSTR preview binary frame header (`>4sIHHIQI`) matching docs/PROTOCOL.md.
public struct PreviewFramePacket: Sendable, Equatable {
    public static let headerSize = 28
    public static let magic = Data("KSTR".utf8)

    public let seq: UInt32
    public let width: UInt16
    public let height: UInt16
    public let droppedSinceLast: UInt32
    public let tsMs: UInt64
    public let jpeg: Data

    public init(seq: UInt32, width: UInt16, height: UInt16, droppedSinceLast: UInt32, tsMs: UInt64, jpeg: Data) {
        self.seq = seq
        self.width = width
        self.height = height
        self.droppedSinceLast = droppedSinceLast
        self.tsMs = tsMs
        self.jpeg = jpeg
    }

    public func encode() -> Data {
        var out = Data(capacity: Self.headerSize + jpeg.count)
        out.append(Self.magic)
        out.append(contentsOf: withUnsafeBytes(of: seq.bigEndian, Array.init))
        out.append(contentsOf: withUnsafeBytes(of: width.bigEndian, Array.init))
        out.append(contentsOf: withUnsafeBytes(of: height.bigEndian, Array.init))
        out.append(contentsOf: withUnsafeBytes(of: droppedSinceLast.bigEndian, Array.init))
        out.append(contentsOf: withUnsafeBytes(of: tsMs.bigEndian, Array.init))
        out.append(contentsOf: withUnsafeBytes(of: UInt32(jpeg.count).bigEndian, Array.init))
        out.append(jpeg)
        return out
    }

    public static func decodeNext(from buffer: inout Data) -> PreviewFramePacket? {
        guard buffer.count >= headerSize else { return nil }
        let start = buffer.startIndex
        guard buffer[start ..< start + 4] == magic else {
            buffer.removeAll()
            return nil
        }
        func readU32(_ offset: Int) -> UInt32 {
            var v: UInt32 = 0
            _ = withUnsafeMutableBytes(of: &v) { dst in
                buffer.copyBytes(to: dst, from: (start + offset) ..< (start + offset + 4))
            }
            return UInt32(bigEndian: v)
        }
        func readU16(_ offset: Int) -> UInt16 {
            var v: UInt16 = 0
            _ = withUnsafeMutableBytes(of: &v) { dst in
                buffer.copyBytes(to: dst, from: (start + offset) ..< (start + offset + 2))
            }
            return UInt16(bigEndian: v)
        }
        func readU64(_ offset: Int) -> UInt64 {
            var v: UInt64 = 0
            _ = withUnsafeMutableBytes(of: &v) { dst in
                buffer.copyBytes(to: dst, from: (start + offset) ..< (start + offset + 8))
            }
            return UInt64(bigEndian: v)
        }

        let seq = readU32(4)
        let width = readU16(8)
        let height = readU16(10)
        let dropped = readU32(12)
        let tsMs = readU64(16)
        let length = Int(readU32(24))
        guard length >= 0, length <= 12 * 1024 * 1024 else {
            buffer.removeAll()
            return nil
        }
        let total = headerSize + length
        guard buffer.count >= total else { return nil }
        let jpeg = Data(buffer[(start + headerSize) ..< (start + total)])
        buffer.removeFirst(total)
        return PreviewFramePacket(seq: seq, width: width, height: height, droppedSinceLast: dropped, tsMs: tsMs, jpeg: jpeg)
    }
}
