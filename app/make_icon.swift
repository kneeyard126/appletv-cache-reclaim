#!/usr/bin/env swift
// Generates a clean tvOS Assets.xcassets catalog with layered parallax
// App Icon (Front + Back) and Top Shelf images using CoreGraphics only.

import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let fm = FileManager.default
let args = CommandLine.arguments
let outRoot = args.count > 1 ? args[1] : "Assets.xcassets"

func ensureDir(_ path: String) throws {
    try fm.createDirectory(atPath: path, withIntermediateDirectories: true)
}

func writeJSON(_ obj: Any, to path: String) throws {
    let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
    try data.write(to: URL(fileURLWithPath: path))
}

func savePNG(_ image: CGImage, to path: String) throws {
    let url = URL(fileURLWithPath: path)
    guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        throw NSError(domain: "make_icon", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to create PNG destination: \(path)"])
    }
    CGImageDestinationAddImage(dest, image, nil)
    if !CGImageDestinationFinalize(dest) {
        throw NSError(domain: "make_icon", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to write PNG: \(path)"])
    }
}

func renderBack(width: Int, height: Int) throws -> CGImage {
    let cs = CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipLast.rawValue)
    guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0, space: cs, bitmapInfo: bitmapInfo.rawValue) else {
        throw NSError(domain: "make_icon", code: 3)
    }
    let colors: [CGFloat] = [
        0.04, 0.08, 0.16, 1.0,
        0.06, 0.18, 0.28, 1.0,
        0.03, 0.10, 0.18, 1.0
    ]
    let locations: [CGFloat] = [0.0, 0.52, 1.0]
    if let grad = CGGradient(colorSpace: cs, colorComponents: colors, locations: locations, count: 3) {
        let center = CGPoint(x: CGFloat(width) * 0.5, y: CGFloat(height) * 0.52)
        let radius = hypot(CGFloat(width), CGFloat(height)) * 0.65
        ctx.drawRadialGradient(grad, startCenter: center, startRadius: 0, endCenter: center, endRadius: radius, options: [.drawsAfterEndLocation])
    }
    // Subtle concentric grid ring
    ctx.setStrokeColor(red: 0.22, green: 0.78, blue: 0.86, alpha: 0.16)
    ctx.setLineWidth(max(2.0, CGFloat(height) * 0.008))
    let rOuter = CGFloat(min(width, height)) * 0.42
    let cx = CGFloat(width) * 0.5
    let cy = CGFloat(height) * 0.5
    ctx.addEllipse(in: CGRect(x: cx - rOuter, y: cy - rOuter, width: rOuter * 2, height: rOuter * 2))
    ctx.strokePath()

    guard let img = ctx.makeImage() else { throw NSError(domain: "make_icon", code: 4) }
    return img
}

func renderFront(width: Int, height: Int, includeBackground: Bool) throws -> CGImage {
    let cs = CGColorSpaceCreateDeviceRGB()
    let alphaInfo: CGImageAlphaInfo = includeBackground ? .noneSkipLast : .premultipliedLast
    guard let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0, space: cs, bitmapInfo: alphaInfo.rawValue) else {
        throw NSError(domain: "make_icon", code: 5)
    }

    if includeBackground {
        let bg = try renderBack(width: width, height: height)
        ctx.draw(bg, in: CGRect(x: 0, y: 0, width: width, height: height))
    } else {
        ctx.clear(CGRect(x: 0, y: 0, width: width, height: height))
    }

    let w = CGFloat(width)
    let h = CGFloat(height)
    let cx = w * 0.5
    let cy = h * 0.5
    let unit = min(w, h)

    // Outer circular reclaim arc (270 deg)
    let r = unit * 0.28
    let strokeW = unit * 0.068
    ctx.setLineCap(.round)
    ctx.setLineWidth(strokeW)
    ctx.setStrokeColor(red: 0.24, green: 0.88, blue: 0.80, alpha: 1.0)
    ctx.addArc(center: CGPoint(x: cx, y: cy), radius: r, startAngle: .pi * 0.25, endAngle: .pi * 1.80, clockwise: false)
    ctx.strokePath()

    // Arrowhead at arc tip (angle = pi * 0.25)
    let tipAngle: CGFloat = .pi * 0.25
    let tipX = cx + cos(tipAngle) * r
    let tipY = cy + sin(tipAngle) * r
    let arrowSize = unit * 0.115
    ctx.setFillColor(red: 0.24, green: 0.88, blue: 0.80, alpha: 1.0)
    ctx.beginPath()
    ctx.move(to: CGPoint(x: tipX + arrowSize * 0.55, y: tipY + arrowSize * 0.10))
    ctx.addLine(to: CGPoint(x: tipX - arrowSize * 0.35, y: tipY + arrowSize * 0.65))
    ctx.addLine(to: CGPoint(x: tipX - arrowSize * 0.45, y: tipY - arrowSize * 0.35))
    ctx.closePath()
    ctx.fillPath()

    // Inner stylized storage cylinder bars (3 clean horizontal pills)
    ctx.setFillColor(red: 0.94, green: 0.98, blue: 1.0, alpha: 0.95)
    let barW = unit * 0.24
    let barH = unit * 0.045
    let gap = unit * 0.075
    for idx in -1...1 {
        let by = cy + CGFloat(idx) * gap - barH * 0.5
        let rect = CGRect(x: cx - barW * 0.5, y: by, width: barW, height: barH)
        let path = CGPath(roundedRect: rect, cornerWidth: barH * 0.5, cornerHeight: barH * 0.5, transform: nil)
        ctx.addPath(path)
        ctx.fillPath()
    }

    guard let img = ctx.makeImage() else { throw NSError(domain: "make_icon", code: 6) }
    return img
}

func makeLayer(at stackDir: String, name: String, sizes: [(scale: String, w: Int, h: Int)], isFront: Bool) throws {
    let layerDir = "\(stackDir)/\(name).imagestacklayer"
    let imgSetDir = "\(layerDir)/Content.imageset"
    try ensureDir(imgSetDir)
    try writeJSON(["info": ["author": "xcode", "version": 1]], to: "\(layerDir)/Contents.json")

    var images: [[String: Any]] = []
    for (scale, w, h) in sizes {
        let fname = "\(name.lowercased())_\(scale).png"
        let img = isFront ? try renderFront(width: w, height: h, includeBackground: false) : try renderBack(width: w, height: h)
        try savePNG(img, to: "\(imgSetDir)/\(fname)")
        images.append(["filename": fname, "idiom": "tv", "scale": scale])
    }
    try writeJSON(["images": images, "info": ["author": "xcode", "version": 1]], to: "\(imgSetDir)/Contents.json")
}

func makeImageStack(at brandDir: String, name: String, sizes: [(scale: String, w: Int, h: Int)]) throws {
    let stackDir = "\(brandDir)/\(name).imagestack"
    try ensureDir(stackDir)
    try writeJSON([
        "info": ["author": "xcode", "version": 1],
        "layers": [
            ["filename": "Front.imagestacklayer"],
            ["filename": "Back.imagestacklayer"]
        ]
    ], to: "\(stackDir)/Contents.json")
    try makeLayer(at: stackDir, name: "Front", sizes: sizes, isFront: true)
    try makeLayer(at: stackDir, name: "Back", sizes: sizes, isFront: false)
}

func makeTopShelf(at brandDir: String, name: String, sizes: [(scale: String, w: Int, h: Int)]) throws {
    let dir = "\(brandDir)/\(name).imageset"
    try ensureDir(dir)
    var images: [[String: Any]] = []
    for (scale, w, h) in sizes {
        let fname = "topshelf_\(w)x\(h).png"
        let img = try renderFront(width: w, height: h, includeBackground: true)
        try savePNG(img, to: "\(dir)/\(fname)")
        images.append(["filename": fname, "idiom": "tv", "scale": scale])
    }
    try writeJSON(["images": images, "info": ["author": "xcode", "version": 1]], to: "\(dir)/Contents.json")
}

try ensureDir(outRoot)
try writeJSON(["info": ["author": "xcode", "version": 1]], to: "\(outRoot)/Contents.json")

let brandDir = "\(outRoot)/AppIcon.brandassets"
try ensureDir(brandDir)
try writeJSON([
    "assets": [
        ["filename": "App Icon.imagestack", "idiom": "tv", "role": "primary-app-icon", "size": "400x240"],
        ["filename": "App Icon - App Store.imagestack", "idiom": "tv", "role": "primary-app-icon", "size": "1280x768"],
        ["filename": "Top Shelf Image.imageset", "idiom": "tv", "role": "top-shelf-image", "size": "1920x720"],
        ["filename": "Top Shelf Image Wide.imageset", "idiom": "tv", "role": "top-shelf-image-wide", "size": "2320x720"]
    ],
    "info": ["author": "xcode", "version": 1]
], to: "\(brandDir)/Contents.json")

try makeImageStack(at: brandDir, name: "App Icon", sizes: [("1x", 400, 240), ("2x", 800, 480)])
try makeImageStack(at: brandDir, name: "App Icon - App Store", sizes: [("1x", 1280, 768)])
try makeTopShelf(at: brandDir, name: "Top Shelf Image", sizes: [("1x", 1920, 720)])
try makeTopShelf(at: brandDir, name: "Top Shelf Image Wide", sizes: [("1x", 2320, 720)])

print("GENERATED_ASSETS_CATALOG \(outRoot)")
