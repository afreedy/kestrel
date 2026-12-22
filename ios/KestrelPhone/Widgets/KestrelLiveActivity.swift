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

private enum IslandVisualState {
    case ready, listening, running, approval, done, paused

    init(state: KestrelActivityAttributes.ContentState) {
        if state.listening || state.phase.uppercased() == "MIC" {
            self = .listening
            return
        }
        switch state.phase.uppercased() {
        case "RUN", "LIVE": self = .running
        case "ASK", "CHECK": self = .approval
        case "DONE": self = .done
        case "STOP", "PAUSED", "ERR": self = .paused
        default: self = .ready
        }
    }

    var keylineHex: UInt32 {
        switch self {
        case .ready: return 0x2A93F3
        case .listening: return 0xAF2F28
        case .running: return 0x3F8CAC
        case .approval: return 0xDFCCAA
        case .done: return 0x7EA097
        case .paused: return 0xAF2F28
        }
    }

    var compactLabel: String {
        switch self {
        case .ready: return "Ready"
        case .listening: return "Mic"
        case .running: return "Live"
        case .approval: return "Check"
        case .done: return "Done"
        case .paused: return "Paused"
        }
    }

    var ribbonColors: [Color] {
        switch self {
        case .ready: return [Color(hex: 0x064ED8), Color(hex: 0x82D3FA)]
        case .listening: return [Color(hex: 0xAF2F28), Color(hex: 0xDFCCAA)]
        case .running: return [Color(hex: 0x064ED8), Color(hex: 0x3F8CAC), Color(hex: 0x7EA097)]
        case .approval: return [Color(hex: 0x754019), Color(hex: 0xDFCCAA)]
        case .done: return [Color(hex: 0x343C1C), Color(hex: 0x7EA097)]
        case .paused: return [Color(hex: 0xAF2F28), Color(hex: 0x754019)]
        }
    }

    var usesSerifStep: Bool {
        self == .listening || self == .approval
    }
}

private struct HorizonProgressRibbon: View {
    let progress: Double
    let colors: [Color]

    var body: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(Color.white.opacity(0.14))
                Capsule()
                    .fill(LinearGradient(colors: colors, startPoint: .leading, endPoint: .trailing))
                    .frame(width: max(18, geo.size.width * CGFloat(max(0.06, min(progress, 1.0)))))
            }
        }
        .frame(height: 5)
    }
}

struct KestrelLiveActivityWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: KestrelActivityAttributes.self) { context in
            let visual = IslandVisualState(state: context.state)
            HStack(spacing: 12) {
                KestrelLogoMark(size: 34, showTile: true)
                VStack(alignment: .leading, spacing: 4) {
                    Text(context.attributes.taskTitle)
                        .font(.system(size: 15, weight: .regular, design: .serif))
                        .foregroundStyle(Color(hex: 0xF7F4EA))
                        .lineLimit(1)
                    Text(context.state.currentStep)
                        .font(.system(size: 12, design: .monospaced))
                        .foregroundStyle(Color(hex: 0xDFCCAA))
                        .lineLimit(1)
                    HorizonProgressRibbon(progress: context.state.progress, colors: visual.ribbonColors)
                        .padding(.top, 3)
                }
                Spacer(minLength: 8)
                Button(intent: StopKestrelLiveActivityIntent()) {
                    Text("Stop")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(Color(hex: 0xF7F4EA))
                        .padding(.horizontal, 12)
                        .padding(.vertical, 7)
                        .background(Color(hex: 0xAF2F28))
                        .clipShape(Capsule())
                }
                .buttonStyle(.plain)
            }
            .padding(.horizontal, 16)
            .padding(.vertical, 14)
            .activityBackgroundTint(Color(hex: 0x242B16))
            .activitySystemActionForegroundColor(Color(hex: 0xF7F4EA))
        } dynamicIsland: { context in
            let visual = IslandVisualState(state: context.state)
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    HStack(spacing: 8) {
                        KestrelLogoMark(size: 24, showTile: true)
                        Text(context.attributes.taskTitle)
                            .font(.system(size: 14, weight: .semibold))
                            .foregroundStyle(Color(hex: 0xF7F4EA))
                            .lineLimit(1)
                    }
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Button(intent: StopKestrelLiveActivityIntent()) {
                        Text("Stop")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(Color(hex: 0xF7F4EA))
                            .padding(.horizontal, 11)
                            .padding(.vertical, 5)
                            .background(Color(hex: 0xAF2F28))
                            .clipShape(Capsule())
                    }
                    .buttonStyle(.plain)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(context.state.currentStep)
                            .font(
                                visual.usesSerifStep
                                    ? .system(size: 15, weight: .regular, design: .serif)
                                    : .system(size: 13, weight: .regular)
                            )
                            .foregroundStyle(Color(hex: 0xF7F4EA).opacity(0.94))
                            .lineLimit(2)
                        if !context.state.modelSummary.isEmpty {
                            Text(context.state.modelSummary)
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(Color(hex: 0xDFCCAA).opacity(0.85))
                                .lineLimit(1)
                        }
                        HorizonProgressRibbon(progress: context.state.progress, colors: visual.ribbonColors)
                    }
                    .padding(.top, 2)
                }
            } compactLeading: {
                switch visual {
                case .listening:
                    HStack(spacing: 2) {
                        ForEach([6.0, 13.0, 9.0, 14.0], id: \.self) { h in
                            Capsule()
                                .fill(Color(hex: 0xAF2F28))
                                .frame(width: 2.5, height: h)
                        }
                    }
                case .approval:
                    Circle().fill(Color(hex: 0xDFCCAA)).frame(width: 11, height: 11)
                case .done:
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 14))
                        .foregroundStyle(Color(hex: 0x7EA097))
                case .paused:
                    Circle().fill(Color(hex: 0xAF2F28)).frame(width: 11, height: 11)
                case .ready, .running:
                    KestrelLogoMark(size: 18, showTile: true)
                }
            } compactTrailing: {
                Text(visual.compactLabel)
                    .font(.system(size: 11, weight: .medium, design: .monospaced))
                    .foregroundStyle(Color(hex: visual.keylineHex))
            } minimal: {
                switch visual {
                case .ready, .running:
                    KestrelLogoMark(size: 18, showTile: true)
                default:
                    Circle()
                        .fill(Color(hex: visual.keylineHex))
                        .frame(width: 12, height: 12)
                }
            }
            .keylineTint(Color(hex: visual.keylineHex))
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
