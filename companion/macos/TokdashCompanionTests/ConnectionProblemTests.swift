import SwiftUI
import XCTest
@testable import TokdashCompanion

/// contract/expected/connection-problems.json, end to end: each failure token is produced
/// the way URLSession produces it (a URLError with CFNetwork's errno, an HTTP answer, a body
/// that is not JSON), goes through the real ``TokdashClient`` and ``CompanionStore``, and
/// the store's label, banner and actions are asserted. Mirrors the Windows
/// ConnectionProblemTests.
final class ConnectionProblemTests: XCTestCase {
    override class func setUp() {
        super.setUp()
        TestSettings.install()
    }

    override func setUp() {
        super.setUp()
        L10n.current = .english
        FailureURLProtocol.reset()
    }

    override func tearDown() {
        CompanionStore.clockOverride = nil
        super.tearDown()
    }

    @MainActor
    func testEveryFailureRowClassifiesAndRendersItsBanner() async throws {
        let doc = try expected()
        let rows = try XCTUnwrap(doc["cases"] as? [[String: Any]])
        XCTAssertEqual(rows.count, 13, "a new failure row needs a token in FailureURLProtocol")
        for row in rows {
            let failure = try XCTUnwrap(row["failure"] as? String)
            FailureURLProtocol.set(failure: failure, body: row["body"] as? String)
            let store = try await refreshedStore()
            try assertRow(store, try XCTUnwrap(row["expected"] as? [String: Any]), failure)
        }
    }

    @MainActor
    func testAServerBeingUpdatedReadsAsRestartingNeverOffline() async throws {
        let restarting = try XCTUnwrap(try expected()["restarting"] as? [String: Any])
        let target = try XCTUnwrap(restarting["target"] as? String)
        for failure in try XCTUnwrap(restarting["failures"] as? [String]) {
            FailureURLProtocol.set(failure: failure, body: nil)
            let store = makeStore()
            store.markServerUpdating(try XCTUnwrap(store.settings.servers.first(where: \.enabled)).id, target: target)
            try await refresh(store)
            XCTAssertEqual(store.connectionState, .restarting, failure)
            try assertRow(store, try XCTUnwrap(restarting["expected"] as? [String: Any]), failure)
        }
    }

    @MainActor
    func testARealFailureClassIsNotHiddenByAnUpdate() async throws {
        FailureURLProtocol.set(failure: "tls", body: nil)
        let store = makeStore()
        store.markServerUpdating(try XCTUnwrap(store.settings.servers.first(where: \.enabled)).id, target: "2.7.9")
        try await refresh(store)
        XCTAssertEqual(store.problem?.kind, .tls)
        XCTAssertEqual(store.connectionState, .offline)
    }

    @MainActor
    func testBusyRightAfterAVersionChangeReadsAsRebuilding() async throws {
        let rebuilding = try XCTUnwrap(try expected()["rebuilding"] as? [String: Any])
        let want = try XCTUnwrap(rebuilding["expected"] as? [String: Any])
        FailureURLProtocol.set(failure: nil, body: nil, version: "2.7.8")
        let store = makeStore()
        try await refresh(store)
        XCTAssertEqual(store.connectionState, .connected)

        // The new version answers /health and is still re-reading its data.
        FailureURLProtocol.set(failure: nil, body: nil, version: "2.7.9", dataStatus: 503)
        try await refresh(store)
        try assertRow(store, want, "rebuilding (data 503)")

        // Fifteen minutes on, a 503 is plain busy again.
        CompanionStore.clockOverride = Date().addingTimeInterval(CompanionStore.rebuildWindow + 60)
        FailureURLProtocol.set(failure: "http_503", body: nil)
        try await refresh(store)
        XCTAssertEqual(store.bannerTitle, "Tokdash is busy - retrying")
    }

    func testErrorCodeReadsTheDocumentedKeysOnly() {
        XCTAssertEqual(ConnectionProblem.errorCode(Data(#"{"code":"access_token_required"}"#.utf8)), "access_token_required")
        XCTAssertEqual(ConnectionProblem.errorCode(Data(#"{"error":"bad_token"}"#.utf8)), "bad_token")
        XCTAssertEqual(ConnectionProblem.errorCode(Data(#"{"detail":{"code":"x"}}"#.utf8)), "x")
        XCTAssertEqual(ConnectionProblem.errorCode(Data(#"{"detail":{"error":"y"}}"#.utf8)), "y")
        XCTAssertNil(ConnectionProblem.errorCode(Data(#"{"detail":"Forbidden"}"#.utf8)))
        XCTAssertNil(ConnectionProblem.errorCode(Data("<html>Sign in</html>".utf8)))
        XCTAssertNil(ConnectionProblem.errorCode(nil))
    }

    func testEveryRouteFailingTheSameWayKeepsThatClass() {
        let refused = [RouteProbe(address: "https://a.test", health: nil, milliseconds: 0, failure: .refused),
                       RouteProbe(address: "https://b.test", health: nil, milliseconds: 0, failure: .refused)]
        XCTAssertEqual(TokdashClient.aggregateProbeFailure(refused), .refused)
        let mixed = [refused[0], RouteProbe(address: "https://b.test", health: nil, milliseconds: 0, failure: .tls)]
        XCTAssertEqual(TokdashClient.aggregateProbeFailure(mixed), .offline, "mixed classes fall back to the generic class")
        XCTAssertEqual(ConnectionProblem.common([ConnectionProblem(kind: .notRunning), ConnectionProblem(kind: .tls)]).kind, .timedOut)
    }

    func testEveryClassHasItsStringsInBothLanguages() {
        defer { L10n.current = .english }
        for language in [AppLanguage.english, .zhHans] {
            L10n.current = language
            for kind in ProblemKind.allCases {
                let problem = ConnectionProblem(kind: kind, status: 500, target: "2.7.9")
                for text in [problem.connectionLabel, problem.title, problem.body] {
                    XCTAssertFalse(text.hasPrefix("banner_") || text.hasPrefix("conn_"), "\(language) \(kind): \(text)")
                }
            }
        }
    }

    // MARK: - helpers

    private func expected() throws -> [String: Any] {
        let data = try Data(contentsOf: Self.contractURL("expected/connection-problems.json"))
        let root = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        return try XCTUnwrap(root["expected"] as? [String: Any])
    }

    static func contractURL(_ relativePath: String) -> URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent("contract")
            .appendingPathComponent(relativePath)
    }

    @MainActor
    private func makeStore() -> CompanionStore {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [FailureURLProtocol.self]
        let session = URLSession(configuration: config)
        let store = CompanionStore(clientFactory: { TokdashClient(server: $0, session: session) })
        store.settings.servers = [.make(baseURL: "http://127.0.0.1:56123")]
        store.settings.automaticUpdateChecks = false
        L10n.current = .english
        return store
    }

    @MainActor
    private func refreshedStore() async throws -> CompanionStore {
        let store = makeStore()
        try await refresh(store)
        return store
    }

    /// One refresh cycle, waited on by its outcome counter rather than by a fixed sleep.
    @MainActor
    private func refresh(_ store: CompanionStore) async throws {
        let before = FailureURLProtocol.healthCalls
        store.refresh()
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            try await Task.sleep(nanoseconds: 50_000_000)
            if FailureURLProtocol.healthCalls > before && store.connectionState != .connecting
                && (store.connectionState != .connected || store.snapshot != nil) {
                try await Task.sleep(nanoseconds: 150_000_000) // let the cycle's last writes land
                return
            }
        }
        XCTFail("refresh did not settle")
    }

    @MainActor
    private func assertRow(_ store: CompanionStore, _ want: [String: Any], _ label: String) throws {
        let problem = try XCTUnwrap(store.problem, label)
        XCTAssertEqual(problem.kind.rawValue, want["kind"] as? String, label)
        XCTAssertEqual(store.connectionLabel, want["connection"] as? String, label)
        XCTAssertEqual(store.dotColor, (want["dot"] as? String) == "err" ? Color.red : Color.orange, label)
        XCTAssertTrue(store.showsBanner, label)
        XCTAssertEqual(store.bannerTitle, want["title"] as? String, label)
        XCTAssertTrue(store.bannerBody.contains(try XCTUnwrap(want["body_contains"] as? String)), "\(label): \(store.bannerBody)")
        XCTAssertEqual(store.bannerActions.map { L10n.t($0) }, want["actions"] as? [String], label)
        if let status = want["status"] as? Int { XCTAssertEqual(problem.status, status, label) }
        if want.keys.contains("code") { XCTAssertEqual(problem.code, want["code"] as? String, label) }
    }
}

/// Every request fails with one failure token from connection-problems.json, or - with no
/// token - answers like a healthy server whose data endpoints return `dataStatus`.
final class FailureURLProtocol: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    private static var failure: String?
    private static var bodyFixture: String?
    private static var version = "1"
    private static var dataStatus = 200
    private static var _healthCalls = 0

    static var healthCalls: Int { lock.lock(); defer { lock.unlock() }; return _healthCalls }

    static func reset() { set(failure: nil, body: nil) }

    static func set(failure: String?, body: String?, version: String = "1", dataStatus: Int = 200) {
        lock.lock(); defer { lock.unlock() }
        self.failure = failure; bodyFixture = body; self.version = version; self.dataStatus = dataStatus
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        Self.lock.lock()
        let failure = Self.failure, body = Self.bodyFixture, version = Self.version, dataStatus = Self.dataStatus
        if url.path.hasSuffix("/health") { Self._healthCalls += 1 }
        Self.lock.unlock()

        if let failure {
            switch Self.respond(failure, body: body) {
            case .failure(let error): client?.urlProtocol(self, didFailWithError: error)
            case .success(let (status, data)): answer(url, status, data)
            }
            return
        }
        if url.path.hasSuffix("/health") {
            answer(url, 200, Data(#"{"status":"ok","service":"tokdash","version":"\#(version)"}"#.utf8))
        } else if dataStatus != 200 {
            answer(url, dataStatus, Data("{}".utf8))
        } else if url.path.hasSuffix("/api/quota") {
            answer(url, 200, Data(#"{"enabled":false,"providers":{}}"#.utf8))
        } else if url.path.hasSuffix("/api/usage") {
            answer(url, 200, Data(#"{"period":"today","total_tokens":1,"total_cost":0,"total_messages":1}"#.utf8))
        } else {
            answer(url, 200, Data("{}".utf8))
        }
    }

    private func answer(_ url: URL, _ status: Int, _ data: Data) {
        client?.urlProtocol(self, didReceive: HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1",
                                                              headerFields: ["Content-Type": "application/json"])!,
                            cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    /// The URLSession shape of each failure token.
    static func respond(_ failure: String, body: String?) -> Result<(Int, Data), URLError> {
        func cfNetwork(_ code: URLError.Code, errno: Int) -> URLError {
            URLError(code, userInfo: ["_kCFStreamErrorCodeKey": errno, "_kCFStreamErrorDomainKey": 1])
        }
        switch failure {
        case "connection_refused": return .failure(cfNetwork(.cannotConnectToHost, errno: 61))
        case "host_unreachable": return .failure(cfNetwork(.cannotConnectToHost, errno: 65))
        case "dns": return .failure(URLError(.cannotFindHost))
        case "timeout": return .failure(URLError(.timedOut))
        case "tls": return .failure(URLError(.serverCertificateUntrusted))
        case "malformed_json": return .success((200, Data(#"{"status": "ok", "serv"#.utf8)))
        case "html_page": return .success((200, Data("<!doctype html><html><body>Sign in to continue</body></html>".utf8)))
        default: break
        }
        guard failure.hasPrefix("http_"), let status = Int(failure.dropFirst(5)) else {
            return .failure(URLError(.unknown))
        }
        if let body, let data = try? Data(contentsOf: ConnectionProblemTests.contractURL("fixtures/\(body)")) {
            return .success((status, data))
        }
        return .success((status, Data(status == 502 ? "<html>502 Bad Gateway</html>".utf8 : #"{"detail":"error"}"#.utf8)))
    }
}
