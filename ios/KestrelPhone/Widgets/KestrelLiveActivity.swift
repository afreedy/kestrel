#if os(iOS)
import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

struct KestrelLiveActivityWidget: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: KestrelActivityAttributes.self) { context in
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(context.attributes.taskTitle)
                        .font(.headline)
                    Text("\(context.state.currentStep) • Owner: \(context.state.controlOwner)\(context.state.macRequired ? " (Mac)" : " (On-Phone)")")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    if context.state.listening {
                        Text("Microphone active")
                            .font(.caption2.bold())
                            .foregroundStyle(.red)
                    }
                }
                Spacer()
                Button(intent: StopKestrelLiveActivityIntent()) {
                    Label("Stop", systemImage: "stop.fill")
                        .font(.caption.bold())
                }
                .tint(.red)
            }
            .padding(14)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Label(context.state.controlOwner.capitalized, systemImage: context.state.listening ? "mic.fill" : "bird")
                        .font(.caption.bold())
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Button(intent: StopKestrelLiveActivityIntent()) {
                        Label("Stop", systemImage: "stop.fill")
                    }
                    .tint(.red)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    Text(context.state.currentStep)
                        .font(.subheadline)
                        .lineLimit(2)
                }
            } compactLeading: {
                Image(systemName: context.state.listening ? "mic.fill" : "bird")
            } compactTrailing: {
                Text(context.state.phase)
                    .font(.caption2.weight(.semibold))
            } minimal: {
                Image(systemName: "bird")
            }
        }
    }
}
#endif
