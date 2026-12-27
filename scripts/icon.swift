import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

// Render at each native size so even the smallest Dock glyph stays crisp.
let destination = URL(fileURLWithPath: CommandLine.arguments[1])
let space = CGColorSpace(name: CGColorSpace.sRGB)!
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let pixels = size * scale
        let ctx = CGContext(data: nil, width: pixels, height: pixels, bitsPerComponent: 8,
                            bytesPerRow: 0, space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        ctx.scaleBy(x: CGFloat(pixels) / 1024, y: CGFloat(pixels) / 1024)
        let box = CGRect(x: 100, y: 100, width: 824, height: 824)
        let tile = CGPath(roundedRect: box, cornerWidth: 186, cornerHeight: 186, transform: nil)
        ctx.addPath(tile)
        ctx.clip()
        let colors = [CGColor(red: 0.03, green: 0.51, blue: 0.56, alpha: 1),
                      CGColor(red: 0.035, green: 0.17, blue: 0.32, alpha: 1)] as CFArray
        let fill = CGGradient(colorsSpace: space, colors: colors, locations: [0, 1])!
        ctx.drawLinearGradient(fill, start: CGPoint(x: 220, y: 916), end: CGPoint(x: 800, y: 90),
                               options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
        if pixels >= 64 {
            ctx.setStrokeColor(CGColor(gray: 1, alpha: 0.11))
            ctx.setLineWidth(5)
            for radius in stride(from: 326, through: 490, by: 30) {
                ctx.strokeEllipse(in: CGRect(x: 512-radius, y: 512-radius, width: radius*2, height: radius*2))
            }
        }
        ctx.setLineCap(.round)
        ctx.setLineWidth(70)
        for (i, h) in [53, 139, 218, 105, 177, 64].enumerated() {
            ctx.setStrokeColor(i < 3 ? CGColor(gray: 1, alpha: 1) : CGColor(red: 0.39, green: 0.97, blue: 0.82, alpha: 1))
            let x = 247 + i * 106
            ctx.move(to: CGPoint(x: x, y: 512-h))
            ctx.addLine(to: CGPoint(x: x, y: 512+h))
            ctx.strokePath()
        }
        let name = "icon_\(size)x\(size)" + (scale == 2 ? "@2x" : "") + ".png"
        let url = destination.appendingPathComponent(name)
        let out = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil)!
        CGImageDestinationAddImage(out, ctx.makeImage()!, nil)
        guard CGImageDestinationFinalize(out) else { exit(1) }
    }
}
