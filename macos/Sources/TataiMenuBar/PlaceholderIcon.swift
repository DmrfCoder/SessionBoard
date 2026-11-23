import AppKit
import TataiKit

/// Minimalist geometric Control Tower vector artwork shared by AppIcon.icns and the macOS menu bar template icon.
enum PlaceholderIcon {
    /// Convert top-down 24x24 design coordinates into AppKit bottom-up coordinates within `rect`.
    private static func pt(_ x: CGFloat, _ yTop: CGFloat, in rect: NSRect) -> NSPoint {
        let sx = rect.width / 24.0
        let sy = rect.height / 24.0
        return NSPoint(x: rect.minX + x * sx, y: rect.minY + (24.0 - yTop) * sy)
    }

    /// Build the minimalist geometric Control Tower stroke & fill paths inside `rect`.
    private static func drawControlTowerPaths(in rect: NSRect, strokeColor: NSColor, windowFill: NSColor?, beaconFill: NSColor?, lineWidthScale: CGFloat = 1.0) {
        let unit = min(rect.width, rect.height) / 24.0
        let stroke = max(1.15, 1.55 * unit * lineWidthScale)

        // 1. Optional glowing observation window fill inside the inverted-trapezoid cab
        let cabPath = NSBezierPath()
        cabPath.move(to: pt(5.5, 6.6, in: rect))
        cabPath.line(to: pt(18.5, 6.6, in: rect))
        cabPath.line(to: pt(16.3, 11.0, in: rect))
        cabPath.line(to: pt(7.7, 11.0, in: rect))
        cabPath.close()
        if let windowFill {
            windowFill.setFill()
            cabPath.fill()
        }

        strokeColor.setStroke()
        cabPath.lineWidth = stroke
        cabPath.lineJoinStyle = .round
        cabPath.stroke()

        // 2. Panoramic window mullions inside observation deck
        let mullions = NSBezierPath()
        mullions.move(to: pt(10.0, 6.6, in: rect))
        mullions.line(to: pt(10.5, 11.0, in: rect))
        mullions.move(to: pt(14.0, 6.6, in: rect))
        mullions.line(to: pt(13.5, 11.0, in: rect))
        mullions.lineWidth = max(1.0, stroke * 0.72)
        mullions.lineCapStyle = .round
        mullions.stroke()

        // 3. Roof overhang cap + slender spire
        let roofAndSpire = NSBezierPath()
        roofAndSpire.move(to: pt(4.3, 6.6, in: rect))
        roofAndSpire.line(to: pt(19.7, 6.6, in: rect))
        roofAndSpire.move(to: pt(12.0, 6.6, in: rect))
        roofAndSpire.line(to: pt(12.0, 3.6, in: rect))
        roofAndSpire.lineWidth = stroke
        roofAndSpire.lineCapStyle = .round
        roofAndSpire.stroke()

        // Beacon tip circle
        let beaconRadius = 1.0 * unit * lineWidthScale
        let beaconCenter = pt(12.0, 2.4, in: rect)
        let beaconRect = NSRect(
            x: beaconCenter.x - beaconRadius,
            y: beaconCenter.y - beaconRadius,
            width: beaconRadius * 2,
            height: beaconRadius * 2
        )
        let beaconDot = NSBezierPath(ovalIn: beaconRect)
        (beaconFill ?? strokeColor).setFill()
        beaconDot.fill()

        // 4. Tapered architectural tower shaft + mid gallery collar + solid base plinth
        let shaft = NSBezierPath()
        shaft.move(to: pt(9.0, 11.0, in: rect))
        shaft.line(to: pt(7.3, 20.4, in: rect))
        shaft.move(to: pt(15.0, 11.0, in: rect))
        shaft.line(to: pt(16.7, 20.4, in: rect))
        shaft.move(to: pt(8.3, 14.8, in: rect))
        shaft.line(to: pt(15.7, 14.8, in: rect))
        shaft.move(to: pt(5.2, 20.4, in: rect))
        shaft.line(to: pt(18.8, 20.4, in: rect))
        shaft.lineWidth = stroke
        shaft.lineCapStyle = .round
        shaft.lineJoinStyle = .round
        shaft.stroke()
    }

    /// Crisp 18x18pt template image for the macOS menu bar status item (adapts automatically to light/dark menu bar).
    static func menuBarImage(for indicator: StatusIndicator, accessibilityDescription: String) -> NSImage {
        if indicator == .error,
           let errImg = NSImage(systemSymbolName: "exclamationmark.triangle", accessibilityDescription: accessibilityDescription) {
            errImg.isTemplate = true
            return errImg
        }
        let canvasSize = NSSize(width: 18, height: 18)
        let img = NSImage(size: canvasSize, flipped: false) { bounds in
            let towerRect = bounds.insetBy(dx: 0.5, dy: 0.5)
            drawControlTowerPaths(
                in: towerRect,
                strokeColor: .black,
                windowFill: nil,
                beaconFill: .black,
                lineWidthScale: 1.05
            )
            // Subtle top-right notification dot for attention / unread states
            switch indicator {
            case .attention, .unread:
                let dotRect = NSRect(x: bounds.maxX - 4.4, y: bounds.maxY - 4.4, width: 3.8, height: 3.8)
                NSColor.black.setFill()
                NSBezierPath(ovalIn: dotRect).fill()
            default:
                break
            }
            return true
        }
        img.isTemplate = true
        img.accessibilityDescription = accessibilityDescription
        return img
    }

    /// Render 1024x1024 high-DPI macOS squircle application icon PNG.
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
        context.shouldAntialias = true
        context.imageInterpolation = .high

        let size = CGFloat(side)
        let inset = size * 0.095
        let rect = NSRect(x: inset, y: inset, width: size - 2 * inset, height: size - 2 * inset)
        let radius = rect.width * 0.225
        let shape = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)

        // Deep obsidian-slate to midnight-indigo gradient squircle
        NSGradient(starting: NSColor(calibratedRed: 0.11, green: 0.16, blue: 0.27, alpha: 1.0),
                   ending: NSColor(calibratedRed: 0.04, green: 0.07, blue: 0.14, alpha: 1.0))?
            .draw(in: shape, angle: -90)

        // Smooth seamless radial ambient glow behind the control cab (multi-stop to zero alpha)
        NSGraphicsContext.saveGraphicsState()
        shape.addClip()
        let glowRect = NSRect(x: size * 0.05, y: size * 0.25, width: size * 0.90, height: size * 0.85)
        let glowPath = NSBezierPath(ovalIn: glowRect)
        NSGradient(colorsAndLocations:
            (NSColor(calibratedRed: 0.16, green: 0.68, blue: 0.98, alpha: 0.22), 0.0),
            (NSColor(calibratedRed: 0.14, green: 0.52, blue: 0.88, alpha: 0.08), 0.45),
            (NSColor(calibratedRed: 0.10, green: 0.30, blue: 0.60, alpha: 0.0), 1.0)
        )?.draw(in: glowPath, relativeCenterPosition: .zero)
        NSGraphicsContext.restoreGraphicsState()

        // Crisp subtle inner border rim
        let borderRect = rect.insetBy(dx: size * 0.004, dy: size * 0.004)
        let borderPath = NSBezierPath(roundedRect: borderRect, xRadius: radius, yRadius: radius)
        borderPath.lineWidth = max(1.5, size * 0.007)
        NSColor(calibratedRed: 0.56, green: 0.78, blue: 0.98, alpha: 0.18).setStroke()
        borderPath.stroke()

        // Geometric Control Tower mark in the center
        let glyphInset = size * 0.205
        let glyphRect = NSRect(x: glyphInset, y: glyphInset, width: size - 2 * glyphInset, height: size - 2 * glyphInset)
        drawControlTowerPaths(
            in: glyphRect,
            strokeColor: NSColor(calibratedRed: 0.97, green: 0.98, blue: 1.0, alpha: 1.0),
            windowFill: NSColor(calibratedRed: 0.22, green: 0.76, blue: 0.98, alpha: 0.34),
            beaconFill: NSColor(calibratedRed: 0.34, green: 0.86, blue: 1.0, alpha: 1.0),
            lineWidthScale: 1.0
        )

        NSGraphicsContext.restoreGraphicsState()
        guard let data = bitmap.representation(using: .png, properties: [:]) else {
            throw CocoaError(.fileWriteUnknown)
        }
        try data.write(to: url)
    }
}
