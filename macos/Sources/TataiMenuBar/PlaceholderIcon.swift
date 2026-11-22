import AppKit

/// Placeholder application icon until a designed one exists: a rounded square
/// with the tower glyph. The build script turns the PNG into AppIcon.icns.
enum PlaceholderIcon {
    static func writePNG(to url: URL, side: Int) throws {
        guard let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: side, pixelsHigh: side, bitsPerSample: 8,
            samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0),
            let context = NSGraphicsContext(bitmapImageRep: bitmap) else {
            throw CocoaError(.fileWriteUnknown)
        }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = context
        let size = CGFloat(side)
        let inset = size * 0.1
        let rect = NSRect(x: inset, y: inset, width: size - 2 * inset, height: size - 2 * inset)
        let shape = NSBezierPath(roundedRect: rect, xRadius: size * 0.18, yRadius: size * 0.18)
        NSGradient(starting: NSColor(calibratedRed: 0.13, green: 0.36, blue: 0.75, alpha: 1),
                   ending: NSColor(calibratedRed: 0.05, green: 0.16, blue: 0.40, alpha: 1))?
            .draw(in: shape, angle: -90)
        if let symbol = NSImage(systemSymbolName: "antenna.radiowaves.left.and.right", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: size * 0.42, weight: .semibold)) {
            let tinted = NSImage(size: symbol.size, flipped: false) { bounds in
                symbol.draw(in: bounds)
                NSColor.white.set()
                bounds.fill(using: .sourceAtop)
                return true
            }
            let origin = NSPoint(x: (size - tinted.size.width) / 2, y: (size - tinted.size.height) / 2)
            tinted.draw(at: origin, from: .zero, operation: .sourceOver, fraction: 1)
        }
        NSGraphicsContext.restoreGraphicsState()
        guard let data = bitmap.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: url)
    }
}
