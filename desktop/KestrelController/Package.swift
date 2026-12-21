// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "KestrelController",
    platforms: [
        .macOS(.v14),
    ],
    products: [
        .library(name: "KestrelControllerCore", targets: ["KestrelControllerCore"]),
        .executable(name: "KestrelControllerApp", targets: ["KestrelControllerApp"]),
    ],
    targets: [
        .target(
            name: "KestrelControllerCore",
            path: "Sources/KestrelControllerCore"
        ),
        .executableTarget(
            name: "KestrelControllerApp",
            dependencies: ["KestrelControllerCore"],
            path: "Sources/KestrelControllerApp"
        ),
        .testTarget(
            name: "KestrelControllerCoreTests",
            dependencies: ["KestrelControllerCore"],
            path: "Tests/KestrelControllerCoreTests"
        ),
    ]
)
