import Foundation

/// Shared Kestrel UI design tokens aligned with Kestrel's visual identity
/// (meadow green, sky blue, warm paper, cream, earth accents, serif display, and mono telemetry).
public enum KestrelTokens {
    public struct Palette: Sendable, Equatable {
        public let canvasHex: UInt32
        public let surfaceHex: UInt32
        public let controlHex: UInt32
        public let textHex: UInt32
        public let secondaryHex: UInt32
        public let mutedHex: UInt32
        public let ruleHex: UInt32
        public let ruleAlpha: Double
        public let accentHex: UInt32
        public let skyHex: UInt32
        public let creamHex: UInt32
        public let warmHex: UInt32
        public let successHex: UInt32
        public let dangerHex: UInt32
    }

    // Core brand tokens
    public static let greenHex: UInt32 = 0x343C1C
    public static let surfaceGreenHex: UInt32 = 0x40471F
    public static let slateHex: UInt32 = 0x15191E
    public static let blueHex: UInt32 = 0x1E5279
    public static let skyHex: UInt32 = 0x255A82
    public static let paperHex: UInt32 = 0xF7F4EA
    public static let creamHex: UInt32 = 0xDFCCAA
    public static let warmHex: UInt32 = 0x754019
    public static let sageHex: UInt32 = 0x7EA097

    /// Meadow dark palette (paper & cream ink on meadow green).
    public static let dark = Palette(
        canvasHex: greenHex,
        surfaceHex: surfaceGreenHex,
        controlHex: slateHex,
        textHex: paperHex,
        secondaryHex: creamHex,
        mutedHex: 0xC6BDA4,
        ruleHex: paperHex,
        ruleAlpha: 0.20,
        accentHex: skyHex,
        skyHex: 0x3F8CAC,
        creamHex: creamHex,
        warmHex: warmHex,
        successHex: sageHex,
        dangerHex: 0xC23B2B
    )

    /// Paper light palette (deep sky blue & meadow green ink on warm paper).
    public static let light = Palette(
        canvasHex: paperHex,
        surfaceHex: 0xFFFFFF,
        controlHex: 0xEFEAD9,
        textHex: blueHex,
        secondaryHex: greenHex,
        mutedHex: 0x4D6C82,
        ruleHex: blueHex,
        ruleAlpha: 0.24,
        accentHex: blueHex,
        skyHex: skyHex,
        creamHex: warmHex,
        warmHex: warmHex,
        successHex: greenHex,
        dangerHex: 0xA62C1E
    )

    // Spacing scale (pt)
    public static let space1: Double = 4
    public static let space2: Double = 8
    public static let space3: Double = 12
    public static let space4: Double = 16
    public static let space5: Double = 20
    public static let space6: Double = 24
    public static let space8: Double = 32

    // Radii (pt)
    public static let radiusSm: Double = 6
    public static let radiusMd: Double = 10
    public static let radiusLg: Double = 14
    public static let radiusXl: Double = 20
    public static let radiusPill: Double = 100

    // Type scale (pt)
    public static let textMicro: Double = 11
    public static let textXs: Double = 12
    public static let textSm: Double = 13
    public static let textMd: Double = 15
    public static let textBase: Double = 16
    public static let textLg: Double = 20
    public static let textXl: Double = 26
    public static let textHero: Double = 32
}
