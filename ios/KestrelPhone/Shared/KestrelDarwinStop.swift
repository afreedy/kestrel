#if os(iOS)
import CoreFoundation
import Foundation

/// Cross-process Darwin notification helper so Dynamic Island Stop reaches both KestrelPhoneApp
/// and the optional on-device runner across extension/process boundaries.
public enum KestrelDarwinStop {
    public static let notificationName = "com.kestrel.phone.stopRequested"

    public static func post() {
        let center = CFNotificationCenterGetDarwinNotifyCenter()
        CFNotificationCenterPostNotification(
            center,
            CFNotificationName(notificationName as CFString),
            nil,
            nil,
            true
        )
    }

    public final class Observer: @unchecked Sendable {
        private let onStop: @Sendable () -> Void

        public init(onStop: @escaping @Sendable () -> Void) {
            self.onStop = onStop
            let center = CFNotificationCenterGetDarwinNotifyCenter()
            CFNotificationCenterAddObserver(
                center,
                Unmanaged.passUnretained(self).toOpaque(),
                { _, observerPtr, _, _, _ in
                    guard let observerPtr else { return }
                    let inst = Unmanaged<Observer>.fromOpaque(observerPtr).takeUnretainedValue()
                    inst.onStop()
                },
                KestrelDarwinStop.notificationName as CFString,
                nil,
                .deliverImmediately
            )
        }

        deinit {
            let center = CFNotificationCenterGetDarwinNotifyCenter()
            CFNotificationCenterRemoveObserver(center, Unmanaged.passUnretained(self).toOpaque(), nil, nil)
        }
    }
}
#endif
