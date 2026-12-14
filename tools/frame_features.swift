import Foundation
import AVFoundation
import Vision
import Darwin

struct Observation: Encodable {
    let time: Double
    let vector: [Float]
    let regions: [Region]
}
struct Region: Encodable {
    let center: Double
    let vector: [Float]
}

func descriptor(_ image: CGImage) throws -> [Float] {
    let scale = 320.0 / Double(max(image.width, image.height))
    let w = max(1, Int((Double(image.width) * scale).rounded()))
    let h = max(1, Int((Double(image.height) * scale).rounded()))
    guard let context = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
            bytesPerRow: w * 4, space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
        throw NSError(domain: "Image normalization", code: 1)
    }
    context.interpolationQuality = .high
    context.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
    guard let normalized = context.makeImage() else { throw NSError(domain: "Image normalization", code: 2) }
    let request = VNGenerateImageFeaturePrintRequest()
    request.revision = VNGenerateImageFeaturePrintRequestRevision2
    try VNImageRequestHandler(cgImage: normalized).perform([request])
    guard let observation = request.results?.first as? VNFeaturePrintObservation,
          observation.elementType == .float else { throw NSError(domain: "Vision feature", code: 1) }
    let embedding = observation.data.withUnsafeBytes { Array($0.bindMemory(to: Float.self)) }
    // A low-resolution colour layout supplements the learned embedding.
    let side = 8
    var pixels = [UInt8](repeating: 0, count: side*side*4)
    try pixels.withUnsafeMutableBytes { buffer in
        guard let tiny = CGContext(data: buffer.baseAddress, width: side, height: side,
                bitsPerComponent: 8, bytesPerRow: side*4, space: CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else {
            throw NSError(domain: "Colour layout", code: 1)
        }
        tiny.interpolationQuality = .high
        tiny.draw(normalized, in: CGRect(x: 0, y: 0, width: side, height: side))
    }
    // Weight both distances in one Euclidean descriptor; similar colour alone is insufficient.
    let layout = pixels.enumerated().compactMap { i, value in
        i % 4 == 3 ? nil : Float(value)/255.0 * 0.20
    }
    return embedding.map { $0 * 0.72 } + layout
}
do {
    let asset = AVURLAsset(url: URL(fileURLWithPath: CommandLine.arguments[1]))
    let duration = try await asset.load(.duration).seconds
    let frames = AVAssetImageGenerator(asset: asset)
    frames.appliesPreferredTrackTransform = true
    frames.maximumSize = CGSize(width: 896, height: 896)
    frames.requestedTimeToleranceBefore = .zero
    frames.requestedTimeToleranceAfter = CMTime(seconds: 0.05, preferredTimescale: 600)
    var result: [Observation] = []
    for time in stride(from: 0.125, to: duration - 0.05, by: 0.25) {
        let image = try await frames.image(at: CMTime(seconds: time, preferredTimescale: 600)).image
        var regions: [Region] = []
        let side = image.height
        if image.width > side * 5 / 4 {
            for left in [0, (image.width-side)/2, image.width-side] {
                let rect = CGRect(x: left, y: 0, width: side, height: side)
                if let crop = image.cropping(to: rect) {
                    regions.append(Region(center: Double(left + side/2)/Double(image.width),
                                          vector: try descriptor(crop)))
                }
            }
        }
        result.append(Observation(time: time, vector: try descriptor(image), regions: regions))
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(result))
} catch {
    FileHandle.standardError.write(Data(error.localizedDescription.utf8))
    exit(1)
}
