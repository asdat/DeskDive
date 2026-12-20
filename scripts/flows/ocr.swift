// One JPEG on stdin, normalized top-left text boxes on stdout. No files or network.
import Foundation
import Vision
import CoreText

struct Line: Encodable {
    let text: String
    let confidence: Float
    let box: [Double]
}

func recognize(_ requestHandler: VNImageRequestHandler) throws -> [Line] {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = false
    let supported = try request.supportedRecognitionLanguages()
    request.recognitionLanguages = ["en-US", "ru-RU", "uk-UA"].filter(supported.contains)
    try requestHandler.perform([request])
    return (request.results ?? []).compactMap { observation in
        guard let best = observation.topCandidates(1).first else { return nil }
        let box = observation.boundingBox
        return Line(text: best.string, confidence: best.confidence,
                    box: [box.minX, 1 - box.maxY, box.width, box.height])
    }
}

func fixture() -> CGImage {
    let context = CGContext(data: nil, width: 640, height: 240, bitsPerComponent: 8,
                            bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
    context.setFillColor(CGColor.white)
    context.fill(CGRect(x: 0, y: 0, width: 640, height: 240))
    let label = NSAttributedString(string: "Continue", attributes: [
        NSAttributedString.Key(kCTFontAttributeName as String): CTFontCreateWithName("Helvetica" as CFString, 48, nil)
    ])
    context.textPosition = CGPoint(x: 210, y: 100)
    CTLineDraw(CTLineCreateWithAttributedString(label), context)
    return context.makeImage()!
}

do {
    let test = CommandLine.arguments.dropFirst().first == "--self-test"
    let handler = test ? VNImageRequestHandler(cgImage: fixture()) :
        VNImageRequestHandler(data: FileHandle.standardInput.readDataToEndOfFile())
    let lines = try recognize(handler)
    if test && !(lines.count == 1 && lines[0].text == "Continue" && lines[0].confidence >= 0.8) {
        fputs("Unexpected OCR result\n", stderr)
        exit(1)
    }
    FileHandle.standardOutput.write(try JSONEncoder().encode(lines))
} catch {
    fputs("Vision OCR failed: \(error)\n", stderr)
    exit(1)
}
