// Private stdout protocol. Each packet contains host uptime at frame callback,
// JPEG byte count (both UInt64 big endian), then the image. No audio output.
import AVFoundation
import CoreMediaIO
import CoreImage

func fail(_ reason: String) -> Never {
    FileHandle.standardError.write(Data((reason + "\n").utf8))
    exit(1)
}

guard isatty(STDOUT_FILENO) == 0 else {
    fail("Run via the local video reader.")
}

func parseTargetHeight() -> CGFloat {
    let args = CommandLine.arguments
    if let idx = args.firstIndex(of: "--max-height"), idx + 1 < args.count,
       let value = Double(args[idx + 1]), value >= 480, value <= 2000 {
        return CGFloat(value)
    }
    return 956
}

let targetHeight = parseTargetHeight()

var address = CMIOObjectPropertyAddress(
    mSelector: CMIOObjectPropertySelector(kCMIOHardwarePropertyAllowScreenCaptureDevices),
    mScope: CMIOObjectPropertyScope(kCMIOObjectPropertyScopeGlobal), mElement: 0)
var enabled: UInt32 = 1
guard CMIOObjectSetPropertyData(CMIOObjectID(kCMIOObjectSystemObject),
    &address, 0, nil, 4, &enabled) == noErr else { fail("USB screen discovery failed.") }
let discovery = AVCaptureDevice.DiscoverySession(
    deviceTypes: [.external], mediaType: .muxed, position: .unspecified)
// A screen released by the previous session can stay listed but disconnected,
// so wait for exactly one connected phone, not just a non-empty list.
func connectedPhones() -> [AVCaptureDevice] {
    discovery.devices.filter { $0.modelID == "iOS Device" && $0.isConnected }
}
let deadline = Date(timeIntervalSinceNow: 4)
while connectedPhones().count != 1 && Date() < deadline {
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.1))
}
let phones = connectedPhones()
guard phones.count == 1, let device = phones.first else {
    fail("Expected exactly one wired iOS screen.")
}

final class Sink: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    private let context = CIContext()
    private let rgb = CGColorSpaceCreateDeviceRGB()
    private let maxEdge: CGFloat
    init(maxEdge: CGFloat) {
        self.maxEdge = maxEdge
    }
    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        let arrival = DispatchTime.now().uptimeNanoseconds
        guard let buffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let source = CIImage(cvPixelBuffer: buffer)
        let factor = min(1, maxEdge / max(source.extent.width, source.extent.height))
        let image = source.transformed(by: CGAffineTransform(scaleX: factor, y: factor))
        guard let jpeg = context.jpegRepresentation(of: image, colorSpace: rgb) else { return }
        var packet = Data()
        withUnsafeBytes(of: arrival.bigEndian) { packet.append(contentsOf: $0) }
        withUnsafeBytes(of: UInt64(jpeg.count).bigEndian) { packet.append(contentsOf: $0) }
        packet.append(jpeg)
        do { try FileHandle.standardOutput.write(contentsOf: packet) }
        catch { exit(0) }
    }
}

let session = AVCaptureSession()
let sink = Sink(maxEdge: targetHeight)
let output = AVCaptureVideoDataOutput()
output.alwaysDiscardsLateVideoFrames = true
output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
output.setSampleBufferDelegate(sink, queue: DispatchQueue(label: "kestrel.phone.frames"))
guard let input = try? AVCaptureDeviceInput(device: device), session.canAddInput(input)
else { fail("Cannot open wired iOS screen. Check device trust and macOS capture permission.") }
session.addInput(input)
guard session.canAddOutput(output) else { fail("Cannot add video output.") }
session.addOutput(output)
session.startRunning()
guard session.isRunning else { fail("Screen capture did not start.") }
DispatchQueue.global().async {
    _ = FileHandle.standardInput.readDataToEndOfFile()
    session.stopRunning()
    exit(0)
}
RunLoop.main.run()
