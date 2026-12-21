// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "KestrelRunner",
    platforms: [
        .iOS(.v17),
        .macOS(.v14),
    ],
    products: [
        .library(name: "KestrelRunnerCore", targets: ["KestrelRunnerCore"]),
    ],
    targets: [
        .target(
            name: "KestrelRunnerCore",
            path: "Sources/KestrelRunnerCore"
        ),
        .testTarget(
            name: "KestrelRunnerCoreTests",
            dependencies: ["KestrelRunnerCore"],
            path: "Tests/KestrelRunnerCoreTests"
        ),
    ]
)
