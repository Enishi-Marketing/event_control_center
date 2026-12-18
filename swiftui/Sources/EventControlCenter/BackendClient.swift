import Foundation

enum BackendError: LocalizedError {
    case unavailable(String)
    case failed(String)
    case invalidResponse

    var errorDescription: String? {
        switch self {
        case .unavailable(let message), .failed(let message): message
        case .invalidResponse: "The Python backend returned an unreadable response."
        }
    }
}

struct BackendClient {
    private let rootURL: URL
    private let executableURL: URL
    private let arguments: [String]
    private let environmentOverrides: [String: String]

    init() throws {
        let environment = ProcessInfo.processInfo.environment
        let fileManager = FileManager.default
        environmentOverrides = Self.bundleEnvironment()
        if let bundledBackend = Bundle.main.resourceURL?
            .appendingPathComponent("backend/EventControlBackend"),
           fileManager.isExecutableFile(atPath: bundledBackend.path) {
            rootURL = bundledBackend.deletingLastPathComponent()
            executableURL = bundledBackend
            arguments = []
            return
        }
        let candidateRoots: [String] = [
            environment["ECC_BACKEND_ROOT"],
            fileManager.currentDirectoryPath,
            URL(fileURLWithPath: fileManager.currentDirectoryPath).deletingLastPathComponent().path,
        ].compactMap { $0 }

        guard let root = candidateRoots
            .map({ URL(fileURLWithPath: $0) })
            .first(where: { fileManager.fileExists(atPath: $0.appendingPathComponent("backend_bridge.py").path) })
        else {
            throw BackendError.unavailable("Could not find backend_bridge.py. Set ECC_BACKEND_ROOT to the Event Control Center folder.")
        }

        rootURL = root
        executableURL = try Self.findCompatiblePython(
            rootURL: rootURL,
            configuredPython: environment["ECC_PYTHON"],
            fileManager: fileManager
        )
        arguments = [root.appendingPathComponent("backend_bridge.py").path]
    }

    func request<Payload: Encodable, Result: Decodable>(
        _ command: String,
        payload: Payload
    ) async throws -> Result {
        let request = Request(command: command, payload: payload)
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let body = try encoder.encode(request)
        return try await Task.detached(priority: .userInitiated) {
            let process = Process()
            process.executableURL = executableURL
            process.arguments = arguments
            process.currentDirectoryURL = rootURL
            process.environment = ProcessInfo.processInfo.environment.merging(environmentOverrides) { _, value in value }

            let input = Pipe()
            let output = Pipe()
            let errors = Pipe()
            process.standardInput = input
            process.standardOutput = output
            process.standardError = errors

            do {
                try process.run()
            } catch {
                throw BackendError.unavailable("Could not start the backend at \(executableURL.path): \(error.localizedDescription)")
            }
            input.fileHandleForWriting.write(body)
            try? input.fileHandleForWriting.close()
            let responseData = output.fileHandleForReading.readDataToEndOfFile()
            let errorData = errors.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()

            guard !responseData.isEmpty else {
                let detail = String(data: errorData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                throw BackendError.failed(detail.isEmpty ? "The Python backend did not return a result." : detail)
            }
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            guard let response = try? decoder.decode(BackendEnvelope<Result>.self, from: responseData) else {
                throw BackendError.invalidResponse
            }
            guard response.ok, let value = response.data else {
                throw BackendError.failed(response.error ?? "The Python backend could not complete this action.")
            }
            return value
        }.value
    }

    func importEvents(
        payload: ImportMediaPayload
    ) throws -> AsyncThrowingStream<ImportStreamEvent, Error> {
        try streamEvents("import_media_stream", payload: payload)
    }

    func cleanupEvents(payload: SourceCleanupPayload) throws -> AsyncThrowingStream<SourceCleanupStreamEvent, Error> {
        try streamEvents("cleanup_imported_media_stream", payload: payload)
    }

    func jpgEvents<Payload: Encodable>(
        payload: Payload
    ) throws -> AsyncThrowingStream<JPGStreamEvent, Error> {
        try streamEvents("generate_jpgs_stream", payload: payload)
    }

    func socialVideoEvents<Payload: Encodable>(
        payload: Payload
    ) throws -> AsyncThrowingStream<SocialVideoStreamEvent, Error> {
        try streamEvents("generate_social_videos_stream", payload: payload)
    }

    func filmcraftEvents<Payload: Encodable>(payload: Payload) throws -> AsyncThrowingStream<FilmcraftStreamEvent, Error> {
        try streamEvents("prepare_filmcraft_stream", payload: payload)
    }

    private func streamEvents<Payload: Encodable, StreamEvent: Decodable>(
        _ command: String,
        payload: Payload
    ) throws -> AsyncThrowingStream<StreamEvent, Error> {
        let request = Request(command: command, payload: payload)
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let body = try encoder.encode(request)

        return AsyncThrowingStream { continuation in
            // Keep pipe handling on a blocking worker and use the process's
            // termination callback instead of waiting on a run loop after
            // an async pipe read.
            DispatchQueue.global(qos: .userInitiated).async {
                let process = Process()
                process.executableURL = executableURL
                process.arguments = arguments
                process.currentDirectoryURL = rootURL
                process.environment = ProcessInfo.processInfo.environment.merging(environmentOverrides) { _, value in value }

                let input = Pipe()
                let output = Pipe()
                let errors = Pipe()
                process.standardInput = input
                process.standardOutput = output
                process.standardError = errors
                let exited = DispatchSemaphore(value: 0)
                process.terminationHandler = { _ in exited.signal() }

                do {
                    try process.run()
                } catch {
                    continuation.finish(throwing: BackendError.unavailable(
                        "Could not start the backend at \(executableURL.path): \(error.localizedDescription)"
                    ))
                    return
                }

                // Drain diagnostics while reading stdout so a full stderr
                // pipe cannot block the backend from sending progress.
                let diagnostics = BackendDiagnostics(errors.fileHandleForReading)
                defer {
                    try? input.fileHandleForWriting.close()
                    try? output.fileHandleForReading.close()
                    try? errors.fileHandleForReading.close()
                }
                do {
                    input.fileHandleForWriting.write(body)
                    try? input.fileHandleForWriting.close()

                    let decoder = JSONDecoder()
                    decoder.keyDecodingStrategy = .convertFromSnakeCase
                    var pending = Data()
                    while true {
                        let chunk = output.fileHandleForReading.availableData
                        if chunk.isEmpty { break }
                        pending.append(chunk)
                        while let newline = pending.firstIndex(of: 0x0A) {
                            let line = Data(pending[..<newline])
                            pending.removeSubrange(...newline)
                            if !line.isEmpty {
                                continuation.yield(try decoder.decode(StreamEvent.self, from: line))
                            }
                        }
                    }
                    if !pending.isEmpty {
                        continuation.yield(try decoder.decode(StreamEvent.self, from: pending))
                    }
                    exited.wait()
                    let errorData = diagnostics.read()
                    if process.terminationStatus != 0 {
                        let message = String(data: errorData, encoding: .utf8)?
                            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                        continuation.finish(throwing: BackendError.failed(
                            message.isEmpty ? "Backend process stopped unexpectedly." : message
                        ))
                    } else {
                        continuation.finish()
                    }
                } catch {
                    if process.isRunning { process.terminate() }
                    exited.wait()
                    _ = diagnostics.read()
                    continuation.finish(throwing: error)
                }
            }
        }
    }

    private final class BackendDiagnostics: @unchecked Sendable {
        private let finished = DispatchGroup()
        private var data = Data()

        init(_ handle: FileHandle) {
            finished.enter()
            DispatchQueue.global(qos: .utility).async {
                self.data = handle.readDataToEndOfFile()
                self.finished.leave()
            }
        }

        func read() -> Data {
            finished.wait()
            return data
        }
    }

    private struct Request<Payload: Encodable>: Encodable {
        let command: String
        let payload: Payload
    }

    private static func bundleEnvironment() -> [String: String] {
        guard let url = Bundle.main.resourceURL?.appendingPathComponent("backend/environment.json"),
              let data = try? Data(contentsOf: url),
              let values = try? JSONDecoder().decode([String: String].self, from: data) else {
            return [:]
        }
        let allowed = Set(["ECC_LOCAL_SETTINGS_PATH", "HERO_CATALOG_PATH"])
        return values.filter { allowed.contains($0.key) }
    }

    private static func findCompatiblePython(
        rootURL: URL,
        configuredPython: String?,
        fileManager: FileManager
    ) throws -> URL {
        let candidates = [
            configuredPython,
            rootURL.appendingPathComponent(".venv/bin/python").path,
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ].compactMap { $0 }

        var checked: Set<String> = []
        for path in candidates where checked.insert(path).inserted {
            guard fileManager.isExecutableFile(atPath: path) else { continue }
            if isPython310OrNewer(at: URL(fileURLWithPath: path)) {
                return URL(fileURLWithPath: path)
            }
        }

        throw BackendError.unavailable(
            "A compatible Python 3.10 or newer installation was not found. " +
            "Install the project requirements in .venv, or set ECC_PYTHON to that interpreter."
        )
    }

    private static func isPython310OrNewer(at pythonURL: URL) -> Bool {
        let process = Process()
        let output = Pipe()
        process.executableURL = pythonURL
        process.arguments = ["-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"]
        process.standardOutput = output
        process.standardError = Pipe()

        do {
            try process.run()
            process.waitUntilExit()
            guard process.terminationStatus == 0,
                  let version = String(
                    data: output.fileHandleForReading.readDataToEndOfFile(),
                    encoding: .utf8
                  )?.trimmingCharacters(in: .whitespacesAndNewlines)
            else { return false }

            let components = version.split(separator: ".").compactMap { Int($0) }
            guard components.count == 2 else { return false }
            return components[0] > 3 || (components[0] == 3 && components[1] >= 10)
        } catch {
            return false
        }
    }
}

struct EmptyPayload: Codable {}
