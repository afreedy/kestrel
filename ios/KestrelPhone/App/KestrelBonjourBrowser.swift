#if os(iOS)
import Foundation
import Network

struct DiscoveredHarnessService: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let host: String
    let port: Int

    var baseURL: String { "http://\(host):\(port)" }
}

/// Discovers nearby `_kestrel-harness._tcp` bridges on the local network via Bonjour.
@MainActor
final class KestrelBonjourBrowser: ObservableObject {
    @Published private(set) var services: [DiscoveredHarnessService] = []
    @Published private(set) var isScanning = false

    private var browser: NWBrowser?
    private let queue = DispatchQueue(label: "kestrel.phone.bonjour", qos: .userInitiated)

    func start() {
        stop()
        let descriptor = NWBrowser.Descriptor.bonjour(type: "_kestrel-harness._tcp", domain: nil)
        let params = NWParameters.tcp
        params.includePeerToPeer = true
        let nwBrowser = NWBrowser(for: descriptor, using: params)
        browser = nwBrowser
        isScanning = true

        nwBrowser.browseResultsChangedHandler = { [weak self] results, _ in
            for result in results {
                if case .service(let name, _, _, _) = result.endpoint {
                    self?.resolve(endpoint: result.endpoint, serviceName: name)
                }
            }
        }
        nwBrowser.stateUpdateHandler = { [weak self] state in
            Task { @MainActor [weak self] in
                if case .failed = state {
                    self?.isScanning = false
                }
            }
        }
        nwBrowser.start(queue: queue)
    }

    func stop() {
        browser?.cancel()
        browser = nil
        isScanning = false
    }

    private nonisolated func resolve(endpoint: NWEndpoint, serviceName: String) {
        let connection = NWConnection(to: endpoint, using: .tcp)
        connection.stateUpdateHandler = { [weak self] state in
            if case .ready = state {
                if let inner = connection.currentPath?.remoteEndpoint,
                   case .hostPort(let host, let port) = inner
                {
                    let hostStr = "\(host)".split(separator: "%").first.map(String.init) ?? ""
                    let portInt = Int(port.rawValue)
                    if !hostStr.isEmpty && portInt > 0 {
                        let item = DiscoveredHarnessService(
                            id: "\(serviceName)@\(hostStr):\(portInt)",
                            name: serviceName,
                            host: hostStr.contains(":") ? "[\(hostStr)]" : hostStr,
                            port: portInt
                        )
                        Task { @MainActor [weak self] in
                            guard let self else { return }
                            if !self.services.contains(item) {
                                self.services.append(item)
                            }
                        }
                    }
                }
                connection.cancel()
            } else if case .failed = state {
                connection.cancel()
            }
        }
        connection.start(queue: queue)
    }
}
#endif
