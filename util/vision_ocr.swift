// Copyright 2026 Google FDE Systems Authors. All rights reserved.
// util/vision_ocr.swift
// Hardware-accelerated Apple Vision OCR engine for macOS.
// Runs VNRecognizeTextRequest on Apple Silicon Neural Engine (ANE).

import Foundation
import Vision
import AppKit

struct OCRResult: Codable {
    let status: String
    let image_path: String
    let lines: [String]
    let execution_ms: Double
    let error: String?
}

func emitJSON(_ result: OCRResult) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .prettyPrinted
    if let data = try? encoder.encode(result),
       let jsonString = String(data: data, encoding: .utf8) {
        print(jsonString)
    }
}

let args = CommandLine.arguments
if args.count < 2 {
    let res = OCRResult(status: "ERROR", image_path: "", lines: [], execution_ms: 0, error: "Usage: vision_ocr <image_path>")
    emitJSON(res)
    exit(1)
}

let imagePath = args[1]
let startTime = DispatchTime.now()

guard FileManager.default.fileExists(atPath: imagePath) else {
    let res = OCRResult(status: "ERROR", image_path: imagePath, lines: [], execution_ms: 0, error: "File not found: \(imagePath)")
    emitJSON(res)
    exit(1)
}

guard let image = NSImage(contentsOfFile: imagePath),
      let cgImage = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    let res = OCRResult(status: "ERROR", image_path: imagePath, lines: [], execution_ms: 0, error: "Failed to decode image format")
    emitJSON(res)
    exit(1)
}

var extractedLines: [String] = []

let request = VNRecognizeTextRequest { request, error in
    if let error = error {
        let elapsed = Double(DispatchTime.now().uptimeNanoseconds - startTime.uptimeNanoseconds) / 1_000_000.0
        let res = OCRResult(status: "ERROR", image_path: imagePath, lines: [], execution_ms: elapsed, error: error.localizedDescription)
        emitJSON(res)
        exit(1)
    }
    
    guard let observations = request.results as? [VNRecognizedTextObservation] else { return }
    for obs in observations {
        if let top = obs.topCandidates(1).first {
            let line = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if !line.isEmpty {
                extractedLines.append(line)
            }
        }
    }
}

request.recognitionLevel = .accurate
request.usesLanguageCorrection = true

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
    let elapsed = Double(DispatchTime.now().uptimeNanoseconds - startTime.uptimeNanoseconds) / 1_000_000.0
    let res = OCRResult(status: "OK", image_path: imagePath, lines: extractedLines, execution_ms: elapsed, error: nil)
    emitJSON(res)
    exit(0)
} catch {
    let elapsed = Double(DispatchTime.now().uptimeNanoseconds - startTime.uptimeNanoseconds) / 1_000_000.0
    let res = OCRResult(status: "ERROR", image_path: imagePath, lines: [], execution_ms: elapsed, error: error.localizedDescription)
    emitJSON(res)
    exit(1)
}
