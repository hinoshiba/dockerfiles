// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "ColdOCI",
    platforms: [.macOS(.v15)],
    dependencies: [.package(url: "https://github.com/apple/containerization", exact: "0.33.3")],
    targets: [.executableTarget(name: "ColdOCI", dependencies: [
        .product(name: "Containerization", package: "containerization"),
        .product(name: "ContainerizationOCI", package: "containerization")
    ])]
)
