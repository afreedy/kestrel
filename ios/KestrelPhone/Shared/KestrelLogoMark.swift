#if os(iOS)
import SwiftUI

/// Native vector Kestrel brand mark (48x48 coordinate space: sky gradient, 6-dot trail, geometric K).
public struct KestrelLogoMark: View {
    public var size: CGFloat
    public var showTile: Bool

    public init(size: CGFloat = 32, showTile: Bool = true) {
        self.size = size
        self.showTile = showTile
    }

    public var body: some View {
        Canvas { ctx, canvasSize in
            let s = min(canvasSize.width, canvasSize.height) / 48.0
            if showTile {
                let rect = CGRect(x: 0, y: 0, width: 48 * s, height: 48 * s)
                let tile = Path(roundedRect: rect, cornerRadius: 10 * s)
                let grad = Gradient(colors: [
                    Color(.sRGB, red: 6.0 / 255.0, green: 78.0 / 255.0, blue: 216.0 / 255.0, opacity: 1.0),
                    Color(.sRGB, red: 42.0 / 255.0, green: 147.0 / 255.0, blue: 243.0 / 255.0, opacity: 1.0),
                ])
                ctx.fill(
                    tile,
                    with: .linearGradient(grad, startPoint: .zero, endPoint: CGPoint(x: 0, y: 48 * s))
                )
            }

            let dots: [(CGFloat, CGFloat, CGFloat, Double)] = [
                (13.5, 15.0, 2.1, 1.0),
                (13.5, 24.0, 2.1, 1.0),
                (13.5, 33.0, 2.1, 1.0),
                (8.6, 19.5, 1.7, 0.62),
                (8.6, 28.5, 1.7, 0.62),
                (4.5, 24.0, 1.3, 0.34),
            ]
            for (cx, cy, r, op) in dots {
                let circle = Path(ellipseIn: CGRect(x: (cx - r) * s, y: (cy - r) * s, width: 2 * r * s, height: 2 * r * s))
                ctx.fill(circle, with: .color(.white.opacity(op)))
            }

            var k = Path()
            k.move(to: CGPoint(x: 18 * s, y: 9 * s))
            k.addLine(to: CGPoint(x: 25 * s, y: 9 * s))
            k.addLine(to: CGPoint(x: 25 * s, y: 22 * s))
            k.addLine(to: CGPoint(x: 35 * s, y: 9 * s))
            k.addLine(to: CGPoint(x: 43 * s, y: 9 * s))
            k.addLine(to: CGPoint(x: 30.5 * s, y: 23.5 * s))
            k.addLine(to: CGPoint(x: 43 * s, y: 39 * s))
            k.addLine(to: CGPoint(x: 34 * s, y: 39 * s))
            k.addLine(to: CGPoint(x: 25 * s, y: 27 * s))
            k.addLine(to: CGPoint(x: 25 * s, y: 39 * s))
            k.addLine(to: CGPoint(x: 18 * s, y: 39 * s))
            k.closeSubpath()
            ctx.fill(k, with: .color(.white))
        }
        .frame(width: size, height: size)
        .accessibilityLabel("Kestrel")
    }
}
#endif
