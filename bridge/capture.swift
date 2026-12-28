// ScreenCaptureKit display capture for the FreeMilk web desktop.
//
// Writes JPEG frames straight to stdout (SOI..EOI, one after another), which
// bridge/server.py splits on the JPEG markers. Compared with ffmpeg's
// avfoundation screen input, frames leave the compositor sooner, idle frames
// carry no bytes (ScreenCaptureKit is change driven), and the queue is short.
//
// Build: swiftc -O capture.swift -o /tmp/fmcapture
// Run:   /tmp/fmcapture [fps] [jpeg quality 0.05..1] [max width]
import Foundation
import Dispatch
import CoreGraphics
import CoreImage
import CoreMedia
import ImageIO
import ScreenCaptureKit

let cli = CommandLine.arguments
let fps = cli.count > 1 ? (Int(cli[1]) ?? 20) : 20
let quality = cli.count > 2 ? (Double(cli[2]) ?? 0.55) : 0.55
let maxWidth = cli.count > 3 ? (Int(cli[3]) ?? 1800) : 1800

func logErr(_ s: String) {
    FileHandle.standardError.write(Data((s + "\n").utf8))
}

func fail(_ s: String) -> Never {
    logErr("fmcapture: " + s)
    exit(1)
}

final class Output: NSObject, SCStreamOutput, SCStreamDelegate {
    let ci = CIContext(options: [CIContextOption.useSoftwareRenderer: true,
                                 CIContextOption.cacheIntermediates: false])

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen, CMSampleBufferIsValid(sampleBuffer) else { return }
        // Complete frames only: idle frames repeat the last picture and carry
        // nothing new; blank or suspended frames mean the display is asleep.
        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
           let raw = attachments.first?[SCStreamFrameInfo.status] as? Int,
           let status = SCFrameStatus(rawValue: raw), status != .complete {
            return
        }
        guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        // Encode right here, on the capture queue: if encoding is slower than
        // the frame rate the capture skips frames instead of building a
        // backlog, so the age of each frame stays bounded.
        let img = CIImage(cvPixelBuffer: pb)
        guard let cg = ci.createCGImage(img, from: img.extent) else { return }
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data as CFMutableData, "public.jpeg" as CFString, 1, nil) else { return }
        let opts: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: quality]
        CGImageDestinationAddImage(dest, cg, opts as CFDictionary)
        if !CGImageDestinationFinalize(dest) { return }
        FileHandle.standardOutput.write(data as Data)
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fail("stream stopped: \(error.localizedDescription)")
    }
}

// Locate the main display through ScreenCaptureKit.
var shareable: SCShareableContent?
let findSem = DispatchSemaphore(value: 0)
SCShareableContent.getExcludingDesktopWindows(false, onScreenWindowsOnly: true) { content, error in
    if let e = error { fail("shareable content: \(e.localizedDescription)") }
    shareable = content
    findSem.signal()
}
if findSem.wait(timeout: .now() + 20) == .timedOut { fail("no answer from ScreenCaptureKit") }
guard let displays = shareable?.displays, !displays.isEmpty else {
    fail("no displays (screen recording permission missing?)")
}
let mainID = CGMainDisplayID()
let display = displays.first(where: { $0.displayID == mainID }) ?? displays[0]

var width = display.width
var height = display.height
if let mode = CGDisplayCopyDisplayMode(display.displayID) {
    width = mode.pixelWidth
    height = mode.pixelHeight
}
if width > maxWidth {
    let k = Double(maxWidth) / Double(width)
    width = Int(Double(width) * k)
    height = Int(Double(height) * k)
}
width -= width % 2
height -= height % 2

let filter = SCContentFilter(display: display, excludingWindows: [])
let config = SCStreamConfiguration()
config.width = width
config.height = height
config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
config.pixelFormat = kCVPixelFormatType_32BGRA
config.showsCursor = true
config.queueDepth = 3

let output = Output()
let stream = SCStream(filter: filter, configuration: config, delegate: output)
do {
    try stream.addStreamOutput(output, type: .screen,
                               sampleHandlerQueue: DispatchQueue(label: "fmcapture.frames", qos: .userInteractive))
} catch {
    fail("addStreamOutput: \(error.localizedDescription)")
}
var startError: Error?
let startSem = DispatchSemaphore(value: 0)
stream.startCapture { error in
    startError = error
    startSem.signal()
}
if startSem.wait(timeout: .now() + 20) == .timedOut { fail("startCapture timed out") }
if let e = startError { fail("startCapture: \(e.localizedDescription)") }
logErr("fmcapture: \(width)x\(height) at \(fps) fps, quality \(quality)")
dispatchMain()
