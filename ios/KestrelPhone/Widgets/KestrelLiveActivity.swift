#if os(iOS)
import ActivityKit
import AppIntents
import KestrelPhoneCore
import SwiftUI
import WidgetKit

private extension Color {
    init(hex: UInt32, opacity: Double = 1.0) {
        let r = Double((hex >> 16) & 0xFF) / 255.0
        let g = Double((hex >> 8) & 0xFF) / 255.0
        let b = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: r, green: g, blue: b, opacity: opacity)
    }
}

struct KestrelLiveActivityWidget: Widget {
    private let p = KestrelTokens.dark

    var body: some WidgetConfiguration {
        ActivityConfiguration(for: KestrelActivityAttributes.self) { context in
            HStack(spacing: KestrelTokens.space3) {
                KestrelLogoMark(size: 32, showTile: true)
                VStack(alignment: .leading, spacing: KestrelTokens.space1) {
                    Text(context.attributes.taskTitle)
                        .font(.system(size: KestrelTokens.textMd, weight: .regular, design: .serif))
                        .foregroundStyle(Color(hex: p.textHex))
                    Text("\(context.state.currentStep) · \(context.state.controlOwner.uppercased())\(context.state.macRequired ? " (MAC)" : " (ON-PHONE)")")
                        .font(.system(size: KestrelTokens.textMicro, design: .monospaced))
                        .foregroundStyle(Color(hex: p.secondaryHex))
                    if context.state.listening {
                        Text("MIC ON")
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                            .foregroundStyle(Color(hex: p.dangerHex))
                    }
                }
                Spacer()
                Button(intent: StopKestrelLiveActivityIntent()) {
                    Label("Stop", systemImage: "stop.fill")
                        .font(.system(size: KestrelTokens.textXs, weight: .semibold, design: .monospaced))
                }
                .tint(Color(hex: p.dangerHex))
            }
            .padding(KestrelTokens.space4)
            .activityBackgroundTint(Color(hex: p.canvasHex))
            .activitySystemActionForegroundColor(Color(hex: p.textHex))
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label(context.state.controlOwner.uppercased(), systemImage: context.state.listening ? "mic.fill" : "bird")
                        .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Color(hex: context.state.listening ? p.dangerHex : p.creamHex))
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Button(intent: StopKestrelLiveActivityIntent()) {
                        Label("Stop", systemImage: "stop.fill")
                            .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                    }
                    .tint(Color(hex: p.dangerHex))
                }
                DynamicIslandExpandedRegion(.bottom) {
                    Text(context.state.currentStep)
                        .font(.system(size: KestrelTokens.textSm))
                        .foregroundStyle(Color(hex: p.textHex))
                        .lineLimit(2)
                }
            } compactLeading: {
                if context.state.listening {
                    Image(systemName: "mic.fill")
                        .foregroundStyle(Color(hex: p.dangerHex))
                } else {
                    KestrelLogoMark(size: 16, showTile: true)
                }
            } compactTrailing: {
                Text(context.state.phase.uppercased())
                    .font(.system(size: KestrelTokens.textMicro, weight: .semibold, design: .monospaced))
                    .foregroundStyle(Color(hex: p.textHex))
            } minimal: {
                KestrelLogoMark(size: 16, showTile: true)
            }
            .keylineTint(Color(hex: p.skyHex))
        }
    }
}

@main
struct KestrelWidgetsBundle: WidgetBundle {
    var body: some Widget {
        KestrelLiveActivityWidget()
    }
}
#endif
