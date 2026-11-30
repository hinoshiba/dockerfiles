import Containerization
import ContainerizationOCI
import Foundation

@main
struct ColdOCI {
    struct Timing: Encodable {
        let reference: String
        let fetchSeconds: Double
        let unpackSeconds: Double
        let snapshotAllocatedBytes: Int
    }

    static func elapsed(since start: ContinuousClock.Instant) -> Double {
        let duration = start.duration(to: .now).components
        return Double(duration.seconds) + Double(duration.attoseconds) / 1e18
    }

    static func main() async throws {
        let arguments = Array(CommandLine.arguments.dropFirst())
        guard arguments.count == 2,
              arguments[1].hasPrefix("127.0.0.1:") && arguments[1].contains("@sha256:") else {
            throw CocoaError(.fileReadInvalidFileName)
        }
        let destination = URL(fileURLWithPath: arguments[0], isDirectory: true)
        let reference = arguments[1]
        let platform = try Platform(from: "linux/arm64")
        let store = try ImageStore(path: destination.appendingPathComponent("images"))
        let start = ContinuousClock.now
        let image = try await store.pull(reference: reference, platform: platform, insecure: true, auth: nil,
                                         maxConcurrentDownloads: 3)
        let fetched = elapsed(since: start)
        let unpackStart = ContinuousClock.now
        let snapshot = destination.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: snapshot) }
        let unpacker = EXT4Unpacker(blockSizeInBytes: 512 * 1024 * 1024 * 1024)
        _ = try await unpacker.unpack(image, for: platform, at: snapshot, progress: { _ in })
        let unpacked = elapsed(since: unpackStart)
        let allocation = try snapshot.resourceValues(forKeys: [.fileAllocatedSizeKey]).fileAllocatedSize ?? 0
        let result = Timing(reference: reference, fetchSeconds: fetched, unpackSeconds: unpacked,
                            snapshotAllocatedBytes: allocation)
        print(String(decoding: try JSONEncoder().encode(result), as: UTF8.self))
    }
}
