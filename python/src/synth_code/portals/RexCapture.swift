import AppKit
import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit

// A capture is accepted only when both frame-specific guard bands are present.
// The desktop and the rest of the Rex window never leave this process.
struct Band: Equatable {
    let left: Int
    let right: Int
    var top: Int
    var bottom: Int
}

func guardBands(_ image: CGImage, rgb: [Int]) -> [Band] {
    let w = image.width, h = image.height
    guard (240...8192).contains(w), (100...8192).contains(h), w*h <= 24_000_000,
          let space = CGColorSpace(name: CGColorSpace.sRGB),
          let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8,
                              bytesPerRow: w*4, space: space,
                              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue),
          let data = ctx.data else { return [] }
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
    let pixels = data.assumingMemoryBound(to: UInt8.self)
    func matches(_ offset: Int) -> Bool {
        abs(Int(pixels[offset])-rgb[0]) <= 8 &&
        abs(Int(pixels[offset+1])-rgb[1]) <= 8 &&
        abs(Int(pixels[offset+2])-rgb[2]) <= 8
    }
    var bands = [Band]()
    for y in 0..<h {
        var start = 0
        for x in 0...w {
            if x < w && matches(4*(y*w+x)) { continue }
            if x-start >= 220 {
                if let last = bands.last, last.bottom == y,
                   last.left == start, last.right == x {
                    bands[bands.count-1].bottom = y+1
                } else {
                    bands.append(Band(left:start,right:x,top:y,bottom:y+1))
                    if bands.count > 2 { return [] }
                }
            }
            start=x+1
        }
    }
    return bands
}

@main
struct RexCapture {
    static func main() async throws {
        _ = NSApplication.shared
        let args = CommandLine.arguments
        guard args.count == 4, args[1].hasPrefix("Portal-"),
              args[1].count == 19, CGPreflightScreenCaptureAccess() else { exit(2) }
        let rgb = args[2].split(separator: ",").compactMap { UInt8($0).map(Int.init) }
        guard rgb.count == 3 else { exit(3) }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly:true)
        let windows = content.windows.filter {
            $0.owningApplication?.bundleIdentifier == "com.superlogical.rex" &&
            $0.windowLayer == 0 && $0.title?.hasSuffix(" - " + args[1]) == true
        }
        guard windows.count == 1 else { exit(4) }
        let filter = SCContentFilter(desktopIndependentWindow: windows[0])
        let config = SCStreamConfiguration()
        config.showsCursor = false
        config.ignoreShadowsSingleWindow = true
        config.width = Int(filter.contentRect.width * CGFloat(filter.pointPixelScale))
        config.height = Int(filter.contentRect.height * CGFloat(filter.pointPixelScale))
        guard config.width > 0, config.height > 0, config.width <= 8192,
              config.height <= 8192, config.width*config.height <= 24_000_000 else { exit(5) }
        for _ in 0..<10 {
            let image = try await SCScreenshotManager.captureImage(contentFilter:filter, configuration:config)
            let bands = guardBands(image, rgb:rgb)
            if bands.count == 2 {
                let a = bands[0], b = bands[1]
                guard a.left == b.left, a.right == b.right, b.top > a.bottom,
                      a.bottom-a.top >= 5, b.bottom-b.top >= 5,
                      let pane = image.cropping(to: CGRect(x:a.left, y:a.bottom,
                          width:a.right-a.left,height:b.top-a.bottom)),
                      let dest = CGImageDestinationCreateWithURL(
                          URL(fileURLWithPath: args[3]) as CFURL, "public.png" as CFString, 1, nil)
                else { exit(6) }
                CGImageDestinationAddImage(dest,pane,nil)
                guard CGImageDestinationFinalize(dest) else { exit(7) }
                return
            }
            try await Task.sleep(for:.milliseconds(100))
        }
        exit(8)
    }
}
