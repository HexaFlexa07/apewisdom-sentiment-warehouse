// Draws the app icon (the cockpit's bar chart, as in cockpit/cockpit_static/icon.svg)
// as a 1024x1024 PNG. Used by build.sh: swift make_icon.swift <out.png>

import Cocoa

let size = 1024.0
let out = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "icon_1024.png"
guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size), pixelsHigh: Int(size),
                                 bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                 colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else {
    fatalError("no bitmap")
}
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)

func color(_ hex: Int) -> NSColor {
    NSColor(srgbRed: CGFloat((hex >> 16) & 0xff) / 255, green: CGFloat((hex >> 8) & 0xff) / 255,
            blue: CGFloat(hex & 0xff) / 255, alpha: 1)
}

// macOS icon grid: a rounded square inset from the canvas edge.
let inset = 100.0
let tile = NSRect(x: inset, y: inset, width: size - 2 * inset, height: size - 2 * inset)
color(0x1f3a5f).setFill()
NSBezierPath(roundedRect: tile, xRadius: 185, yRadius: 185).fill()

// Three bars (SVG viewBox 64: x 13/28/43, width 8, bottom 51; y grows downwards).
let scale = tile.width / 64
for (x, top, hex) in [(13.0, 34.0, 0x7fb3e8), (28.0, 24.0, 0xa9cdf2), (43.0, 14.0, 0xffffff)] {
    let rect = NSRect(x: tile.minX + x * scale, y: tile.minY + (64 - 51) * scale,
                      width: 8 * scale, height: (51 - top) * scale)
    color(hex).setFill()
    NSBezierPath(roundedRect: rect, xRadius: 2 * scale, yRadius: 2 * scale).fill()
}

NSGraphicsContext.restoreGraphicsState()
guard let png = rep.representation(using: .png, properties: [:]) else { fatalError("no png") }
try png.write(to: URL(fileURLWithPath: out))
