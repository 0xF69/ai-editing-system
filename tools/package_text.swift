import Foundation
import AVFoundation
import Vision

struct Line: Encodable {
    let text: String
    let x, y, w, h: Double
}
struct Frame: Encodable {
    let time: Double
    let flipped: Bool
    let lines: [Line]
}
do {
    let video = AVURLAsset(url: URL(fileURLWithPath: CommandLine.arguments[1]))
    let duration = try await video.load(.duration).seconds
    let images = AVAssetImageGenerator(asset: video)
    images.appliesPreferredTrackTransform = true
    images.maximumSize = CGSize(width: 900,height: 1280)
    images.requestedTimeToleranceBefore = .zero
    images.requestedTimeToleranceAfter = CMTime(seconds: 0.1, preferredTimescale: 600)
    var frames: [Frame] = []
    let selection = CommandLine.arguments.dropFirst(2).first == "--edit"
    let interval = selection ? 0.25 : 0.75
    for t in stride(from: selection ? 0.0 : 0.25, to: duration - (selection ? 0.02 : 0.15), by: interval) {
        let image = try await images.image(at: CMTime(seconds: t, preferredTimescale: 600)).image
        for flipped in (selection ? [false] : [false,true]) {
            let request = VNRecognizeTextRequest()
            request.recognitionLevel = .accurate
            request.recognitionLanguages = ["zh-Hans", "en-US"]
            request.usesLanguageCorrection = false
            try VNImageRequestHandler(cgImage: image, orientation: flipped ? .upMirrored : .up).perform([request])
            let lines = (request.results ?? []).compactMap { obs -> Line? in
                guard let s = obs.topCandidates(1).first, s.confidence >= 0.35 else { return nil }
                let box = obs.boundingBox
                return Line(text: s.string,x: box.minX,y: 1-box.maxY,w: box.width,h: box.height)
            }
            frames.append(Frame(time:t,flipped:flipped,lines:lines))
        }
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(frames))
} catch {
    FileHandle.standardError.write(Data(error.localizedDescription.utf8))
    exit(1)
}
