// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "MusicDLNative",
    platforms: [
        .macOS(.v14)
    ],
    products: [
        .executable(name: "MusicDLNative", targets: ["MusicDLNative"])
    ],
    targets: [
        .executableTarget(
            name: "MusicDLNative",
            linkerSettings: [
                .linkedLibrary("sqlite3"),
                .linkedFramework("AppKit"),
                .linkedFramework("SwiftUI"),
                .linkedFramework("CoreAudio"),
                .linkedFramework("AudioToolbox"),
                .linkedFramework("Accelerate"),
                .linkedFramework("MediaPlayer"),
                .linkedFramework("AVFoundation"),
            ]
        )
    ]
)
