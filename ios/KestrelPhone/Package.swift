// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "KestrelPhone",
    platforms: [
        .iOS(.v17),
        .macOS(.v14),
    ],
    products: [
        .library(name: "KestrelPhoneCore", targets: ["KestrelPhoneCore"]),
    ],
    targets: [
        .target(
            name: "KestrelPhoneCore",
            path: "Sources/KestrelPhoneCore"
        ),
        .testTarget(
            name: "KestrelPhoneCoreTests",
            dependencies: ["KestrelPhoneCore"],
            path: "Tests/KestrelPhoneCoreTests"
        ),
    ]
)
