import XCTest
@testable import TokdashCompanion

/// contract/expected/server-update.json against the real ``BackendUpdater`` and
/// ``BackendUpdateClient`` over a scripted server: the inspection, start and progress
/// cases, the request shapes (GET-only inspection, the one POST, no Origin, the session
/// cookie only where it belongs), attach-to-running and the restart handling. Mirrors the
/// Windows ServerUpdateTests.
final class ServerUpdateTests: XCTestCase {
    override class func setUp() {
        super.setUp()
        TestSettings.install()
    }

    override func setUp() {
        super.setUp()
        L10n.current = .english
        ScriptedServer.reset()
    }

    // MARK: - the contract cases

    @MainActor
    func testInspectionCases() async throws {
        let doc = try document()
        let label = try XCTUnwrap(doc["server_label"] as? String)
        let expected = try XCTUnwrap(doc["expected"] as? [String: Any])
        let wantRequests = try XCTUnwrap((expected["requests"] as? [String: Any])?["inspect"] as? [String])
        for c in try XCTUnwrap(expected["inspect"] as? [[String: Any]]) {
            let name = try XCTUnwrap(c["name"] as? String)
            ScriptedServer.reset()
            if let cap = c["capability"] as? String { ScriptedServer.capability = try fixture(cap) }
            if let status = c["capability_status"] as? Int {
                ScriptedServer.capabilityStatus = status
                ScriptedServer.capability = try (c["capability_body"] as? String).map(fixture) ?? Data(#"{"detail":"Not Found"}"#.utf8)
            }
            let updater = makeUpdater()
            defer { updater.cancel() }
            await updater.select(server(try XCTUnwrap(c["base_url"] as? String), label: label), activeRoute: nil)
            if c["paired"] as? Bool == true {
                let status = try await XCTUnwrap(updater.client).enroll(code: "ABCD-EFGH")
                XCTAssertEqual(status, 200, name)
                ScriptedServer.clearRequests()
                await updater.recheck()
            }
            try assertView(updater.state, updater.view, try XCTUnwrap(c["expected"] as? [String: Any]), name)
            XCTAssertEqual(ScriptedServer.seen.map(\.line), wantRequests, "\(name): inspection is GETs only")
            XCTAssertTrue(ScriptedServer.seen.allSatisfy { $0.headers["Origin"] == nil }, "\(name): no Origin")
        }
    }

    @MainActor
    func testStartCases() async throws {
        let doc = try document()
        let label = try XCTUnwrap(doc["server_label"] as? String)
        let expected = try XCTUnwrap(doc["expected"] as? [String: Any])
        let requests = try XCTUnwrap(expected["requests"] as? [String: Any])
        for c in try XCTUnwrap(expected["start"] as? [[String: Any]]) {
            let name = try XCTUnwrap(c["name"] as? String)
            let remote = c["plane"] as? String == "remote"
            ScriptedServer.reset()
            ScriptedServer.capability = try fixture(remote ? "update-capability-remote-enrolled.json" : "update-capability-available.json")
            if let failure = c["failure"] as? String {
                ScriptedServer.startFailure = failure
            } else {
                ScriptedServer.startStatus = try XCTUnwrap(c["status"] as? Int)
                ScriptedServer.startBody = try (c["body"] as? String).map(fixture) ?? Data(#"{"detail":"Forbidden"}"#.utf8)
            }
            let url = remote ? "https://wsl.tail76535.ts.net/tokdash" : "http://127.0.0.1:55423"
            let updater = makeUpdater()
            defer { updater.cancel() }
            await updater.select(server(url, label: label), activeRoute: nil)
            if remote {
                let status = try await XCTUnwrap(updater.client).enroll(code: "ABCD-EFGH")
                XCTAssertEqual(status, 200, name)
                await updater.recheck()
            }
            XCTAssertEqual(updater.state.kind, .available, name)
            ScriptedServer.clearRequests()

            await updater.start()
            try assertView(updater.state, updater.view, try XCTUnwrap(c["expected"] as? [String: Any]), name)

            let want = try XCTUnwrap(requests[remote ? "start_remote" : "start_local"] as? [String])
            XCTAssertEqual(Array(ScriptedServer.seen.map(\.line).prefix(want.count)), want, name)
            let posts = ScriptedServer.seen.filter { $0.line.hasPrefix("POST ") }
            XCTAssertEqual(posts.count, 1, "\(name): one POST, never a retry")
            let post = try XCTUnwrap(posts.first)
            XCTAssertTrue(ScriptedServer.seen.allSatisfy { $0.headers["Origin"] == nil }, "\(name): no Origin")
            let body = try XCTUnwrap(JSONSerialization.jsonObject(with: try XCTUnwrap(post.body)) as? [String: String])
            XCTAssertEqual(body, try XCTUnwrap(requests["start_body"] as? [String: String]), name)
            if remote {
                XCTAssertEqual(post.headers[try XCTUnwrap(requests["remote_write_header"] as? String)], ScriptedServer.csrf, name)
                XCTAssertEqual(post.headers["Cookie"], "\(try XCTUnwrap(requests["remote_cookie"] as? String))=\(ScriptedServer.session)", name)
                XCTAssertNil(post.headers[try XCTUnwrap(requests["local_write_header"] as? String)], name)
            } else {
                XCTAssertEqual(post.headers[try XCTUnwrap(requests["local_write_header"] as? String)], ScriptedServer.token, name)
                XCTAssertNil(post.headers["Cookie"], "\(name): no session on the local plane")
            }
        }
    }

    func testProgressCases() throws {
        let doc = try document()
        let label = try XCTUnwrap(doc["server_label"] as? String)
        let expected = try XCTUnwrap(doc["expected"] as? [String: Any])
        let accepted = try JSONDecoder().decode(Envelope.self, from: try fixture("update-start-accepted.json"))
        let available = ServerUpdateState(kind: .available, current: "2.7.8", target: "2.7.9")
        let started = ServerUpdateRules.fromStart(
            StartAnswer(status: 202, job: accepted.job, attached: false, detail: nil, manualCommand: nil), prior: available)
        for c in try XCTUnwrap(expected["status"] as? [[String: Any]]) {
            let name = try XCTUnwrap(c["name"] as? String)
            let next: ServerUpdateState
            if let failure = c["failure"] as? String {
                // The error the real client throws for that answer.
                let error: TokdashError
                switch FailureURLProtocol.respond(failure, body: nil) {
                case .failure(let urlError): error = TokdashClient.classify(urlError)
                case .success(let (status, data)): error = try XCTUnwrap(TokdashClient.statusError(status, body: data))
                }
                XCTAssertTrue(ConnectionProblem.classify(error).isOutage, name)
                next = ServerUpdateRules.fromPollFailure(error, prior: started)
            } else {
                let job = try XCTUnwrap(try JSONDecoder().decode(Envelope.self, from: try fixture(try XCTUnwrap(c["body"] as? String))).job)
                next = ServerUpdateRules.fromJob(job, attached: false, prior: started)
            }
            try assertView(next, ServerUpdateRules.present(next, label: label), try XCTUnwrap(c["expected"] as? [String: Any]), name)
        }
    }

    func testStepLabelsMatchTheContract() throws {
        let expected = try XCTUnwrap(try document()["expected"] as? [String: Any])
        let labels = try XCTUnwrap((expected["steps"] as? [String: Any])?["labels"] as? [String])
        XCTAssertEqual(ServerUpdateRules.stepLabels("2.7.9"), labels)
        XCTAssertEqual(ServerUpdateRules.steps("ready"), ["done", "done", "done", "now"], "ready counts as starting")
        XCTAssertEqual(ServerUpdateRules.steps("preflight"), [])
    }

    // MARK: - behavior

    @MainActor
    func testWatchingFollowsTheJobThroughTheRestartToSuccess() async throws {
        ScriptedServer.capability = try fixture("update-capability-available.json")
        ScriptedServer.startStatus = 202
        ScriptedServer.startBody = try fixture("update-start-accepted.json")
        ScriptedServer.statusScript = [.answer(200, try fixture("update-status-installing.json")),
                                       .failure("connection_refused"), .failure("http_503"),
                                       .answer(200, try fixture("update-status-succeeded.json"))]
        let store = CompanionStore(clientFactory: { TokdashClient(server: $0, session: ScriptedServer.urlSession()) })
        store.settings.automaticUpdateChecks = false
        L10n.current = .english
        let updater = BackendUpdater(store: store, makeClient: { BackendUpdateClient(baseURL: $0, session: ScriptedServer.urlSession()) },
                                     delay: { _ in try await Task.sleep(nanoseconds: 20_000_000) })
        defer { updater.cancel() }
        let target = server("http://127.0.0.1:55423", label: "wsl")
        await updater.select(target, activeRoute: nil)
        await updater.start()
        XCTAssertEqual(updater.state.kind, .running)
        XCTAssertTrue(store.isServerUpdating(target.id), "the flyout reads restarting while the job runs")
        var sawRestarting = false
        let deadline = Date().addingTimeInterval(5)
        while updater.state.kind == .running && Date() < deadline {
            if updater.state.isRestarting { sawRestarting = true }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTAssertTrue(sawRestarting, "refused and cold-start reads are the restart, not a failure")
        XCTAssertEqual(updater.state.kind, .succeeded)
        XCTAssertEqual(updater.view.headline, "wsl updated to v2.7.9.")
        XCTAssertFalse(store.isServerUpdating(target.id))
        XCTAssertEqual(ScriptedServer.seen.filter { $0.line.hasPrefix("POST ") }.count, 1)
        XCTAssertTrue(ScriptedServer.seen.filter { $0.line.hasPrefix("GET /api/update/status") }
            .allSatisfy { $0.line == "GET /api/update/status?job=20261210091500-a1b2c3" })
    }

    @MainActor
    func testALostStartAnswerRecoversTheJobWithoutPostingAgain() async throws {
        ScriptedServer.capability = try fixture("update-capability-available.json")
        ScriptedServer.startFailure = "connection_refused"
        let updater = makeUpdater(delay: { _ in try await Task.sleep(nanoseconds: 20_000_000) })
        defer { updater.cancel() }
        await updater.select(server("http://127.0.0.1:55423", label: "wsl"), activeRoute: nil)
        await updater.start()
        XCTAssertEqual(updater.state.kind, .recovering)
        // The service comes back with the job the lost POST started.
        let running = String(decoding: try fixture("update-capability-running.json"), as: UTF8.self)
            .replacingOccurrences(of: "\"cli\"", with: "\"companion\"")
        ScriptedServer.capability = Data(running.utf8)
        let deadline = Date().addingTimeInterval(5)
        while updater.state.kind == .recovering && Date() < deadline { try await Task.sleep(nanoseconds: 5_000_000) }
        XCTAssertEqual(updater.state.kind, .running)
        XCTAssertFalse(updater.state.attached, "the recovered job is the companion's own")
        XCTAssertEqual(ScriptedServer.seen.filter { $0.line.hasPrefix("POST ") }.count, 1, "never POSTs again on its own")
    }

    @MainActor
    func testNothingIsSentWhenTheAddressNowReachesAnotherServer() async throws {
        ScriptedServer.capability = try fixture("update-capability-available.json")
        ScriptedServer.instanceID = "daemon-a"
        let updater = makeUpdater()
        defer { updater.cancel() }
        var target = server("http://127.0.0.1:55423", label: "wsl")
        target.instanceId = "daemon-a"
        await updater.select(target, activeRoute: nil)
        XCTAssertEqual(updater.state.kind, .available)
        ScriptedServer.instanceID = "daemon-b"
        await updater.start()
        XCTAssertEqual(updater.state.kind, .wrongServer)
        XCTAssertFalse(ScriptedServer.seen.contains { $0.line.hasPrefix("POST ") || $0.line.contains("csrf-token") })
    }

    @MainActor
    func testPairingKeepsTheSessionInMemoryAndOnlyForItsHttpsOrigin() async throws {
        ScriptedServer.capability = try fixture("update-capability-remote.json")
        let updater = makeUpdater()
        defer { updater.cancel() }
        await updater.select(server("https://wsl.tail76535.ts.net/tokdash", label: "wsl"), activeRoute: nil)
        XCTAssertEqual(updater.state.kind, .needsPairing)
        XCTAssertTrue(updater.view.showsPairing)

        ScriptedServer.enrollStatus = 403
        await updater.pair(code: "WRONG")
        XCTAssertEqual(updater.state.kind, .needsPairing)
        XCTAssertEqual(updater.view.note, "The code was wrong or expired. Ask for a new one on the host.")

        ScriptedServer.enrollStatus = 200
        ScriptedServer.capability = try fixture("update-capability-remote-enrolled.json")
        ScriptedServer.clearRequests()
        await updater.pair(code: "ABCD-EFGH")
        XCTAssertEqual(updater.state.kind, .available)
        let seen = ScriptedServer.seen
        XCTAssertEqual(seen.first?.line, "POST /api/update/enroll")
        XCTAssertNil(seen.first?.headers["Origin"])
        XCTAssertTrue(seen.dropFirst().allSatisfy { $0.headers["Cookie"] == "tokdash_update_session=\(ScriptedServer.session)" },
                      "the session rides along to the origin that issued it")

        // Over plain http nothing is paired: the code is never sent and no session exists.
        // (Foundation would also drop the Secure cookie from an http answer.)
        let plain = BackendUpdateClient(baseURL: URL(string: "http://wsl.tail76535.ts.net/tokdash")!, session: ScriptedServer.urlSession())
        ScriptedServer.clearRequests()
        do {
            _ = try await plain.enroll(code: "ABCD-EFGH")
            XCTFail("pairing over plain http must be refused")
        } catch {
            XCTAssertEqual(error as? TokdashError, .tls)
        }
        XCTAssertTrue(ScriptedServer.seen.isEmpty, "the pairing code never leaves over http")
        let plainHasSession = await plain.hasSession
        XCTAssertFalse(plainHasSession)
    }

    func testRoutePrefersTheSameDaemonsLoopbackAddress() {
        var host = server("https://wsl.tail76535.ts.net/tokdash", label: "wsl")
        host.routes = ["http://127.0.0.1:55423"]
        XCTAssertEqual(BackendUpdater.route(for: host, activeRoute: "https://wsl.tail76535.ts.net/tokdash"), "http://127.0.0.1:55423")
        let remoteOnly = server("https://wsl.tail76535.ts.net/tokdash", label: "wsl")
        XCTAssertEqual(BackendUpdater.route(for: remoteOnly, activeRoute: "http://10.0.0.9:55423"),
                       "https://wsl.tail76535.ts.net/tokdash", "never an address outside this server")
    }

    func testServerUpdateStringsExistInBothLanguages() {
        defer { L10n.current = .english }
        for language in [AppLanguage.english, .zhHans] {
            L10n.current = language
            for kind in UpdateStateKind.allCases {
                var state = ServerUpdateState(kind: kind, current: "2.7.8", target: "2.7.9")
                state.status = 401
                state.job = UpdateJob(id: "j", trigger: "cli", toVersion: "2.7.9", phase: "installing")
                let view = ServerUpdateRules.present(state, label: "wsl")
                for text in [view.headline, view.detail, view.note, view.action, view.manualLabel].compactMap({ $0 }) {
                    XCTAssertFalse(text.hasPrefix("srvupd_"), "\(language) \(kind): \(text)")
                }
            }
        }
    }

    // MARK: - helpers

    private struct Envelope: Decodable { var job: UpdateJob? }

    private func document() throws -> [String: Any] {
        let data = try Data(contentsOf: ConnectionProblemTests.contractURL("expected/server-update.json"))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func fixture(_ name: String) throws -> Data {
        try Data(contentsOf: ConnectionProblemTests.contractURL("fixtures/\(name)"))
    }

    private func server(_ baseURL: String, label: String) -> CompanionServerSettings {
        CompanionServerSettings(id: "srv-\(label)", label: label, baseURL: baseURL, enabled: true)
    }

    /// Delays never elapse on their own unless the test passes one that does.
    @MainActor
    private func makeUpdater(delay: @escaping (TimeInterval) async throws -> Void = { _ in
        try await Task.sleep(nanoseconds: 3_600_000_000_000)
    }) -> BackendUpdater {
        BackendUpdater(store: nil, makeClient: { BackendUpdateClient(baseURL: $0, session: ScriptedServer.urlSession()) },
                       delay: delay)
    }

    private func assertView(_ state: ServerUpdateState, _ view: ServerUpdateView, _ want: [String: Any], _ name: String) throws {
        for (key, value) in want {
            switch key {
            case "state": XCTAssertEqual(state.kind.rawValue, value as? String, name)
            case "plane": XCTAssertEqual(state.plane.rawValue, value as? String, name)
            case "headline": XCTAssertEqual(view.headline, value as? String, name)
            case "action": XCTAssertEqual(view.action, value as? String, name)
            case "detail": XCTAssertEqual(view.detail, value as? String, name)
            case "detail_contains":
                let text = [view.detail, view.note].compactMap { $0 }.joined(separator: " ")
                XCTAssertTrue(text.contains(try XCTUnwrap(value as? String)), "\(name): \(text)")
            case "manual_command": XCTAssertEqual(view.manualCommand, value as? String, name)
            case "attached": XCTAssertEqual(state.attached, value as? Bool, name)
            case "restarting": XCTAssertEqual(state.isRestarting, value as? Bool, name)
            case "status": XCTAssertEqual(state.status, value as? Int, name)
            case "code": XCTAssertEqual(state.code, value as? String, name)
            case "steps": XCTAssertEqual(view.steps, value as? [String], name)
            default: XCTFail("\(name): unasserted key \(key)")
            }
        }
    }
}

/// A Tokdash server's update API, scripted per test.
final class ScriptedServer: URLProtocol, @unchecked Sendable {
    struct Seen { var line: String; var headers: [String: String]; var body: Data? }
    enum Step { case answer(Int, Data), failure(String) }

    static let token = "local-write-token"
    static let session = "s3ss10n"
    static let csrf = "pVb1kq0f8m2Zr7xN3cY6tQwE"

    private static let lock = NSLock()
    private static var _seen: [Seen] = []
    static var instanceID: String?
    static var capability = Data("{}".utf8)
    static var capabilityStatus = 200
    static var startStatus = 202
    static var startBody = Data("{}".utf8)
    static var startFailure: String?
    static var enrollStatus = 200
    static var statusScript: [Step] = []

    static var seen: [Seen] { lock.lock(); defer { lock.unlock() }; return _seen }
    static func clearRequests() { lock.lock(); _seen = []; lock.unlock() }

    static func reset() {
        clearRequests()
        instanceID = nil; capability = Data("{}".utf8); capabilityStatus = 200
        startStatus = 202; startBody = Data("{}".utf8); startFailure = nil
        enrollStatus = 200; statusScript = []
    }

    static func urlSession() -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [ScriptedServer.self]
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        return URLSession(configuration: config)
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        let path = url.path
        let local = path.range(of: "/health").map { String(path[$0.lowerBound...]) }
            ?? path.range(of: "/api/").map { String(path[$0.lowerBound...]) } ?? path
        let line = "\(request.httpMethod ?? "GET") \(local)\(url.query.map { "?\($0)" } ?? "")"
        var body = request.httpBody
        if body == nil, let stream = request.httpBodyStream {
            stream.open()
            var data = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            while stream.hasBytesAvailable {
                let read = stream.read(&buffer, maxLength: buffer.count)
                if read <= 0 { break }
                data.append(buffer, count: read)
            }
            stream.close()
            body = data
        }
        Self.lock.lock()
        Self._seen.append(Seen(line: line, headers: request.allHTTPHeaderFields ?? [:], body: body))
        Self.lock.unlock()

        switch local {
        case "/health":
            let id = Self.instanceID.map { #","instance_id":"\#($0)""# } ?? ""
            answer(url, 200, Data(#"{"status":"ok","service":"tokdash","version":"2.7.8"\#(id)}"#.utf8))
        case "/api/update/capability":
            answer(url, Self.capabilityStatus, Self.capability)
        case "/api/csrf-token":
            answer(url, 200, Data(#"{"token":"\#(Self.token)"}"#.utf8))
        case "/api/update/enroll":
            guard Self.enrollStatus == 200 else {
                answer(url, Self.enrollStatus, Data(#"{"detail":"Invalid or expired pairing code."}"#.utf8)); return
            }
            let data = (try? Data(contentsOf: ConnectionProblemTests.contractURL("fixtures/update-enroll.json"))) ?? Data()
            answer(url, 200, data, cookie: "tokdash_update_session=\(Self.session); Path=/; Max-Age=43200; HttpOnly; Secure; SameSite=Lax")
        case "/api/update/start":
            if let failure = Self.startFailure { play(url, .failure(failure)) } else { answer(url, Self.startStatus, Self.startBody) }
        case "/api/update/status":
            Self.lock.lock()
            let step = Self.statusScript.isEmpty ? Step.failure("connection_refused") : Self.statusScript.removeFirst()
            Self.lock.unlock()
            play(url, step)
        default:
            answer(url, 404, Data(#"{"detail":"Not Found"}"#.utf8))
        }
    }

    private func play(_ url: URL, _ step: Step) {
        switch step {
        case .answer(let status, let data): answer(url, status, data)
        case .failure(let token):
            switch FailureURLProtocol.respond(token, body: nil) {
            case .failure(let error): client?.urlProtocol(self, didFailWithError: error)
            case .success(let (status, data)): answer(url, status, data)
            }
        }
    }

    private func answer(_ url: URL, _ status: Int, _ data: Data, cookie: String? = nil) {
        var headers = ["Content-Type": "application/json"]
        if let cookie { headers["Set-Cookie"] = cookie }
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!,
                            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }
}
