import Combine
import Foundation

// Settings -> Server update (contract §Server update, the companion's one write).
//
// The companion drives the server's own click-to-update API for exactly one configured
// server. It installs nothing and builds no command: eligibility, the shared update lock,
// the isolated helper and the job journal are the server's. Inspection is GET-only; the
// one POST happens on the user's click. Mirrors the Windows BackendUpdate.cs.

/// The sanitized job record (`update_jobs.public_view`).
struct UpdateJob: Decodable, Equatable, Sendable {
    var id: String
    var host: String? = nil
    var trigger: String? = nil
    var fromVersion: String? = nil
    var toVersion: String? = nil
    var phase: String
    var failedPhase: String? = nil
    var message: String? = nil
    var resultVersion: String? = nil
    var terminal: Bool? = nil

    var isTerminal: Bool { terminal ?? (phase == "succeeded" || phase == "failed") }

    private enum CodingKeys: String, CodingKey {
        case id, host, trigger, phase, message, terminal
        case fromVersion = "from_version", toVersion = "to_version"
        case failedPhase = "failed_phase", resultVersion = "result_version"
    }
}

/// `GET /api/update/capability`. `plane` is absent on servers that predate it.
struct UpdateCapability: Decodable, Sendable {
    var eligible: Bool
    var reason: String? = nil
    var method: String? = nil
    var current: String? = nil
    var target: String? = nil
    var updateCheckEnabled: Bool? = nil
    var remoteUpdatesEnabled: Bool? = nil
    var manualCommand: String? = nil
    var latestJob: UpdateJob? = nil
    var plane: String? = nil
    var enrolled: Bool? = nil

    private enum CodingKeys: String, CodingKey {
        case eligible, reason, method, current, target, plane, enrolled
        case updateCheckEnabled = "update_check_enabled", remoteUpdatesEnabled = "remote_updates_enabled"
        case manualCommand = "manual_command", latestJob = "latest_job"
    }
}

enum UpdatePlane: String, Sendable { case local, remote }

/// The answer to `POST /api/update/start`, whatever its status.
struct StartAnswer: Sendable {
    var status: Int
    var job: UpdateJob?
    var attached: Bool
    var detail: String?
    var manualCommand: String?
}

/// Refuses every redirect: a write, a token or the pairing session never follows one.
private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest) async -> URLRequest? {
        nil
    }
}

/// HTTP for the server-update flow, bound to one server address. Its own session has no
/// cookie storage: the pairing session is attached explicitly, kept in memory only and
/// sent only over https to the origin that issued it. Never sends an Origin header.
actor BackendUpdateClient {
    static let sessionCookie = "tokdash_update_session"
    static let csrfHeader = "X-Tokdash-Csrf"
    static let tokenHeader = "X-Tokdash-Token"

    let baseURL: URL
    private let session: URLSession
    private let noRedirects = NoRedirects()
    /// Requests in call order ("GET /health"), for the contract's request-shape cases.
    private(set) var requests: [String] = []
    private var sessionValue: String?
    private var csrf: String?
    private var sessionAuthority: String?

    init(baseURL: URL, session: URLSession? = nil) {
        self.baseURL = baseURL
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.httpShouldSetCookies = false
            config.httpCookieAcceptPolicy = .never
            config.httpCookieStorage = nil
            config.urlCache = nil
            config.waitsForConnectivity = false
            self.session = URLSession(configuration: config)
        }
    }

    /// A remote-plane pairing session is held (cookie value and CSRF token).
    var hasSession: Bool { sessionValue != nil && csrf != nil }

    func forgetSession() {
        sessionValue = nil; csrf = nil; sessionAuthority = nil
    }

    func health() async throws -> HealthResponse {
        let (data, http) = try await send("GET", "/health", timeout: 5)
        if let failure = TokdashClient.statusError(http.statusCode, body: data) { throw failure }
        return try decode(HealthResponse.self, data)
    }

    func capability() async throws -> UpdateCapability {
        // Never ?want_csrf: it rotates server state, and inspection is read-only.
        let (data, http) = try await send("GET", "/api/update/capability", timeout: 45)
        if let failure = TokdashClient.statusError(http.statusCode, body: data) { throw failure }
        return try decode(UpdateCapability.self, data)
    }

    /// The local plane's per-process write token, fetched right before the click.
    func csrfToken() async throws -> String {
        let (data, http) = try await send("GET", "/api/csrf-token", timeout: 10)
        if let failure = TokdashClient.statusError(http.statusCode, body: data) { throw failure }
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let token = root["token"] as? String, !token.isEmpty else { throw TokdashError.badResponse }
        return token
    }

    /// The user's click: `{"version", "client": "companion"}` with the local token or the
    /// remote session. HTTP answers come back as a ``StartAnswer``; a lost answer throws,
    /// because the update may already be running and stopping this very server.
    func start(version: String, plane: UpdatePlane, token: String?) async throws -> StartAnswer {
        let body = try JSONSerialization.data(withJSONObject: ["version": version, "client": "companion"])
        var headers: [String: String] = [:]
        if plane == .local, let token { headers[Self.tokenHeader] = token }
        if plane == .remote, let csrf { headers[Self.csrfHeader] = csrf }
        let (data, http) = try await send("POST", "/api/update/start", body: body, timeout: 75, headers: headers)
        let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if root == nil && (200..<300).contains(http.statusCode) { throw TokdashError.badResponse }
        var job: UpdateJob?
        if let jobObject = root?["job"] as? [String: Any],
           let jobData = try? JSONSerialization.data(withJSONObject: jobObject) {
            job = try? JSONDecoder().decode(UpdateJob.self, from: jobData)
        }
        return StartAnswer(status: http.statusCode, job: job, attached: root?["attached"] as? Bool ?? false,
                           detail: root?["detail"] as? String, manualCommand: root?["manual_command"] as? String)
    }

    /// One progress read. Nil when the server has no record of the job.
    func status(jobID: String) async throws -> UpdateJob? {
        let query = jobID.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? jobID
        let (data, http) = try await send("GET", "/api/update/status?job=\(query)", timeout: 10)
        if let failure = TokdashClient.statusError(http.statusCode, body: data) { throw failure }
        struct Envelope: Decodable { var job: UpdateJob? }
        return try decode(Envelope.self, data).job
    }

    /// Redeem a pairing code from `tokdash update-enroll`. Returns the HTTP status; on 200
    /// the session cookie value and CSRF token are kept in memory for this server.
    func enroll(code: String) async throws -> Int {
        // The code and the session it buys never travel over plain http: the server only
        // pairs its https TOKDASH_UPDATE_ORIGIN, and Foundation (rightly) drops a Secure
        // cookie from an http answer. Refused before anything is sent.
        guard ServerUpdateRules.isHTTPSURL(baseURL.absoluteString) else { throw TokdashError.tls }
        let body = try JSONSerialization.data(withJSONObject: ["code": code])
        let (data, http) = try await send("POST", "/api/update/enroll", body: body, timeout: 20)
        guard http.statusCode == 200 else { return http.statusCode }
        var fields: [String: String] = [:]
        for (key, value) in http.allHeaderFields {
            if let key = key as? String, let value = value as? String { fields[key] = value }
        }
        let cookie = HTTPCookie.cookies(withResponseHeaderFields: fields, for: baseURL)
            .first { $0.name == Self.sessionCookie }?.value
        let root = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        guard let cookie, !cookie.isEmpty, let token = root?["csrf"] as? String, !token.isEmpty else {
            throw TokdashError.badResponse
        }
        sessionValue = cookie
        csrf = token
        sessionAuthority = Self.authority(of: baseURL)
        return http.statusCode
    }

    nonisolated static func authority(of url: URL) -> String {
        "\(url.scheme?.lowercased() ?? "")://\(url.host?.lowercased() ?? "")\(url.port.map { ":\($0)" } ?? "")"
    }

    private func send(_ method: String, _ path: String, body: Data? = nil, timeout: TimeInterval,
                      headers: [String: String] = [:]) async throws -> (Data, HTTPURLResponse) {
        requests.append("\(method) \(path)")
        guard let url = TokdashClient.buildURL(baseURL: baseURL, path: path) else { throw TokdashError.badBaseURL }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        request.httpMethod = method
        request.httpShouldHandleCookies = false
        if let body {
            request.httpBody = body
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        for (key, value) in headers { request.setValue(value, forHTTPHeaderField: key) }
        // The pairing session goes only to the https origin that issued it.
        if let sessionValue, baseURL.scheme?.lowercased() == "https", Self.authority(of: baseURL) == sessionAuthority {
            request.setValue("\(Self.sessionCookie)=\(sessionValue)", forHTTPHeaderField: "Cookie")
        }
        do {
            let (data, response) = try await session.data(for: request, delegate: noRedirects)
            guard let http = response as? HTTPURLResponse else { throw TokdashError.badResponse }
            return (data, http)
        } catch let error as TokdashError {
            throw error
        } catch let error as URLError {
            throw TokdashClient.classify(error)
        }
    }

    private func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
        do { return try JSONDecoder().decode(type, from: data) } catch { throw TokdashError.decode(error) }
    }
}

enum UpdateStateKind: String, CaseIterable, Sendable {
    case idle, checking, unavailable
    case wrongServer = "wrong_server"
    case unsupported
    case notAllowed = "not_allowed"
    case unauthorized, ineligible
    case checksOff = "checks_off"
    case upToDate = "up_to_date"
    case needsPairing = "needs_pairing"
    case available, starting, running, recovering, succeeded, failed
    case outcomeUnknown = "outcome_unknown"
}

/// Where the server-update flow stands for the picked server.
struct ServerUpdateState: Equatable, Sendable {
    var kind: UpdateStateKind
    var current: String? = nil
    var target: String? = nil
    var plane: UpdatePlane = .local
    var reason: String? = nil
    var manualCommand: String = ServerUpdateRules.defaultManualCommand
    var job: UpdateJob? = nil
    var lastFailure: UpdateJob? = nil
    var attached = false
    /// The last progress read failed the way a restarting server fails.
    var outage = false
    var status: Int? = nil
    var code: String? = nil
    var failedPhase: String? = nil
    var message: String? = nil
    var problem: ConnectionProblem? = nil
    /// Why the last pairing attempt failed (wrong/expired code, locked).
    var pairMessage: String? = nil
    /// Remote plane on a plain-http address: pairing is impossible from here.
    var pairingNeedsHTTPS = false

    /// The service is down for the update: an outage read, or a stop/start phase.
    var isRestarting: Bool {
        guard kind == .running else { return false }
        return outage || ["stopping", "starting", "ready"].contains(job?.phase ?? "")
    }

    var isActive: Bool { kind == .starting || kind == .running || kind == .recovering }

    func with(_ change: (inout ServerUpdateState) -> Void) -> ServerUpdateState {
        var copy = self
        change(&copy)
        return copy
    }
}

/// What the Settings section shows for a state (all strings localized).
struct ServerUpdateView: Equatable {
    var headline: String
    var detail: String? = nil
    var note: String? = nil
    var action: String? = nil
    var manualLabel: String? = nil
    var manualCommand: String? = nil
    var steps: [String] = []
    var stepLabels: [String] = []
    var showsPairing = false
    var canRecheck = true
    var busy = false
}

/// The documented rules, pure so both the contract cases and the UI use them.
enum ServerUpdateRules {
    static let defaultManualCommand = "tokdash update"
    static let stepPhases = ["stopping", "backing_up", "installing", "starting"]

    static func isHTTPSURL(_ url: String?) -> Bool {
        URL(string: (url ?? "").trimmingCharacters(in: .whitespaces))?.scheme?.lowercased() == "https"
    }

    static func isLoopbackURL(_ url: String?) -> Bool {
        guard let host = URL(string: (url ?? "").trimmingCharacters(in: .whitespaces))?.host?.lowercased() else { return false }
        let bare = host.trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
        return bare == "localhost" || bare == "::1" || bare.hasPrefix("127.")
    }

    /// The write plane: the server's own answer, or - for a server that predates `plane` -
    /// local on a loopback address and remote anywhere else.
    static func plane(of capability: UpdateCapability, baseURL: String) -> UpdatePlane {
        switch capability.plane {
        case "local": return .local
        case "remote": return .remote
        default: return isLoopbackURL(baseURL) ? .local : .remote
        }
    }

    static func evaluate(_ cap: UpdateCapability, baseURL: String, paired: Bool) -> ServerUpdateState {
        let plane = Self.plane(of: cap, baseURL: baseURL)
        let manual = (cap.manualCommand?.isEmpty == false ? cap.manualCommand : nil) ?? defaultManualCommand
        if let job = cap.latestJob, !job.isTerminal {
            return ServerUpdateState(kind: .running, current: cap.current, target: job.toVersion ?? cap.target,
                                     plane: plane, manualCommand: manual, job: job, attached: true)
        }
        if !cap.eligible {
            return ServerUpdateState(kind: .ineligible, current: cap.current, plane: plane, reason: cap.reason,
                                     manualCommand: manual)
        }
        guard let target = cap.target, !target.isEmpty else {
            return ServerUpdateState(kind: cap.updateCheckEnabled == false ? .checksOff : .upToDate,
                                     current: cap.current, plane: plane, manualCommand: manual)
        }
        let needsPairing = plane == .remote && !(paired && cap.enrolled == true)
        var lastFailure: UpdateJob?
        if let job = cap.latestJob, job.phase == "failed", job.toVersion == target { lastFailure = job }
        var state = ServerUpdateState(kind: needsPairing ? .needsPairing : .available, current: cap.current, target: target,
                                      plane: plane, manualCommand: manual, lastFailure: lastFailure)
        state.pairingNeedsHTTPS = needsPairing && !isHTTPSURL(baseURL)
        return state
    }

    /// The capability read failed: too old, refused, unauthorized, or unreachable.
    static func fromCapabilityFailure(_ error: Error) -> ServerUpdateState {
        let problem = ConnectionProblem.classify(error)
        if let status = problem.status, [404, 405, 410, 501].contains(status) {
            return ServerUpdateState(kind: .unsupported)
        }
        if problem.kind == .unauthorized && problem.status == 403 { return ServerUpdateState(kind: .notAllowed) }
        if problem.kind == .unauthorized {
            return ServerUpdateState(kind: .unauthorized, status: problem.status, code: problem.code)
        }
        return ServerUpdateState(kind: .unavailable, problem: problem)
    }

    /// The answer to the user's POST (contract §Server update, Start).
    static func fromStart(_ answer: StartAnswer, prior: ServerUpdateState) -> ServerUpdateState {
        if answer.status == 200 || answer.status == 202, let job = answer.job, !job.id.isEmpty {
            return prior.with {
                $0.kind = .running; $0.job = job; $0.attached = answer.attached; $0.outage = false
                $0.target = job.toVersion ?? prior.target; $0.lastFailure = nil
            }
        }
        if (200..<300).contains(answer.status) { return prior.with { $0.kind = .recovering } }
        switch answer.status {
        case 403 where answer.manualCommand != nil:
            return ServerUpdateState(kind: .ineligible, current: prior.current, plane: prior.plane,
                                     reason: answer.detail, manualCommand: answer.manualCommand ?? defaultManualCommand)
        case 403 where prior.plane == .remote:
            return prior.with { $0.kind = .needsPairing; $0.pairMessage = nil }
        case 403:
            return ServerUpdateState(kind: .notAllowed)
        case 401:
            return ServerUpdateState(kind: .unauthorized, status: 401)
        case 404, 405:
            return ServerUpdateState(kind: .unsupported)
        default:
            return prior.with {
                $0.kind = .failed; $0.failedPhase = "request"
                $0.message = answer.detail ?? "HTTP \(answer.status)"
                $0.manualCommand = answer.manualCommand ?? defaultManualCommand
            }
        }
    }

    /// A progress read that answered.
    static func fromJob(_ job: UpdateJob, attached: Bool, prior: ServerUpdateState) -> ServerUpdateState {
        switch job.phase {
        case "succeeded":
            return prior.with { $0.kind = .succeeded; $0.job = job; $0.outage = false }
        case "failed":
            return prior.with {
                $0.kind = .failed; $0.job = job; $0.outage = false
                $0.failedPhase = job.failedPhase ?? "failed"; $0.message = job.message ?? ""
            }
        default:
            return prior.with { $0.kind = .running; $0.job = job; $0.attached = attached; $0.outage = false }
        }
    }

    /// A progress read that failed: the planned outage keeps the job running.
    static func fromPollFailure(_ error: Error, prior: ServerUpdateState) -> ServerUpdateState {
        let problem = ConnectionProblem.classify(error)
        return prior.with { $0.kind = .running; $0.outage = true; $0.problem = problem }
    }

    static func steps(_ phase: String?) -> [String] {
        let p = phase == "ready" ? "starting" : phase
        guard let p, let index = stepPhases.firstIndex(of: p) else { return [] }
        return stepPhases.indices.map { $0 < index ? "done" : $0 == index ? "now" : "todo" }
    }

    static func stepLabels(_ version: String?) -> [String] {
        [L10n.t("srvupd_step_stopping"), L10n.t("srvupd_step_backup"),
         L10n.t("srvupd_step_install", version ?? "?"), L10n.t("srvupd_step_verify")]
    }

    static func phaseText(_ job: UpdateJob) -> String {
        let p = job.phase == "ready" ? "starting" : job.phase
        guard let index = stepPhases.firstIndex(of: p) else { return L10n.t("srvupd_preparing") }
        return stepLabels(job.toVersion)[index]
    }

    private static func triggerText(_ trigger: String?) -> String {
        switch trigger {
        case "cli": return L10n.t("srvupd_from_cli")
        case "companion": return L10n.t("srvupd_from_companion")
        default: return L10n.t("srvupd_from_dashboard")
        }
    }

    static func present(_ s: ServerUpdateState, label: String) -> ServerUpdateView {
        func view(_ headline: String, detail: String? = nil, note: String? = nil, action: String? = nil,
                  manual: Bool = false, manualHint: String? = nil, pairing: Bool = false,
                  recheck: Bool = true, busy: Bool = false) -> ServerUpdateView {
            var steps: [String] = []
            if s.kind == .running, let job = s.job { steps = Self.steps(job.phase) }
            return ServerUpdateView(headline: headline, detail: detail, note: note, action: action,
                                    manualLabel: manual ? (manualHint ?? L10n.t("srvupd_run_on", label)) : nil,
                                    manualCommand: manual ? s.manualCommand : nil,
                                    steps: steps, stepLabels: stepLabels(s.job?.toVersion ?? s.target),
                                    showsPairing: pairing, canRecheck: recheck, busy: busy)
        }
        let available = L10n.t("srvupd_available", label, s.current ?? "?", s.target ?? "?")
        switch s.kind {
        case .idle, .checking:
            return view(L10n.t("srvupd_checking", label), recheck: false, busy: true)
        case .unavailable:
            return view(s.problem?.title ?? L10n.t("banner_offline_title"), detail: s.problem?.body)
        case .wrongServer:
            return view(L10n.t("srvupd_wrong_instance"))
        case .unsupported:
            return view(L10n.t("srvupd_unsupported", label), manual: true)
        case .notAllowed:
            return view(L10n.t("srvupd_not_allowed", label), manual: true)
        case .unauthorized:
            let status = s.status.map(String.init) ?? "?"
            let text = (s.code?.isEmpty == false) ? "HTTP \(status): \(s.code ?? "")" : "HTTP \(status)"
            return view(L10n.t("srvupd_unauthorized", label, text))
        case .ineligible:
            return view(L10n.t("srvupd_ineligible", label), detail: s.reason, manual: true)
        case .checksOff:
            return view(L10n.t("srvupd_checks_off", label, s.current ?? "?"), manual: true,
                        manualHint: L10n.t("srvupd_checks_off_hint", label))
        case .upToDate:
            return view(L10n.t("srvupd_up_to_date", label, s.current ?? "?"))
        case .needsPairing where s.pairingNeedsHTTPS:
            return view(available, detail: L10n.t("srvupd_pair_https", label), manual: true)
        case .needsPairing:
            return view(available, detail: L10n.t("srvupd_pair_hint", label), note: s.pairMessage, pairing: true)
        case .available:
            var note: String?
            if let failure = s.lastFailure {
                note = L10n.t("srvupd_last_failed", failure.failedPhase ?? "failed", failure.message ?? "")
            }
            return view(available, note: note, action: L10n.t("srvupd_action", label, s.target ?? "?"), recheck: false)
        case .starting:
            return view(L10n.t("srvupd_updating", label, s.target ?? "?"), detail: L10n.t("srvupd_preparing"),
                        recheck: false, busy: true)
        case .running, .recovering:
            guard s.kind == .running, let job = s.job else {
                return view(L10n.t("srvupd_updating", label, s.target ?? "?"), detail: L10n.t("srvupd_recovering", label),
                            recheck: false, busy: true)
            }
            return view(L10n.t("srvupd_updating", label, job.toVersion ?? s.target ?? "?"),
                        detail: s.outage ? L10n.t("srvupd_restarting", label) : phaseText(job),
                        note: s.attached ? L10n.t("srvupd_joined", triggerText(job.trigger)) : nil,
                        recheck: false, busy: true)
        case .succeeded:
            return view(L10n.t("srvupd_done", label, s.job?.resultVersion ?? s.job?.toVersion ?? s.target ?? "?"))
        case .failed:
            return view(L10n.t("srvupd_failed", s.failedPhase ?? "failed", s.message ?? ""), manual: true)
        case .outcomeUnknown:
            return view(L10n.t("srvupd_timeout"), manual: true)
        }
    }
}

/// The server-update flow for the picked server: read-only inspection, the user's start
/// (local token or remote pairing session), then progress polling across the planned
/// restart. Owned by the store for the app's lifetime, so a running update keeps being
/// watched (and the flyout keeps reading "restarting") after Settings closes.
@MainActor
final class BackendUpdater: ObservableObject {
    @Published private(set) var state = ServerUpdateState(kind: .idle)
    @Published private(set) var server: CompanionServerSettings?
    private(set) var route: String?
    private(set) var client: BackendUpdateClient?
    private weak var store: CompanionStore?
    private let makeClient: (URL) -> BackendUpdateClient
    private let delay: (TimeInterval) async throws -> Void
    private var generation = 0
    private var watchTask: Task<Void, Never>?
    private var ownJobID: String?
    var maxMisses = 90

    init(store: CompanionStore?,
         makeClient: @escaping (URL) -> BackendUpdateClient = { BackendUpdateClient(baseURL: $0) },
         delay: @escaping (TimeInterval) async throws -> Void = { try await Task.sleep(nanoseconds: UInt64($0 * 1_000_000_000)) }) {
        self.store = store
        self.makeClient = makeClient
        self.delay = delay
    }

    var view: ServerUpdateView { ServerUpdateRules.present(state, label: server?.label ?? "") }

    /// The address to talk to for this server: a loopback route of the same daemon first
    /// (the local plane), else the route the flyout uses, else the base URL. Never another
    /// configured server's address.
    nonisolated static func route(for server: CompanionServerSettings, activeRoute: String?) -> String {
        let addresses = server.addresses
        if let loopback = addresses.first(where: { ServerUpdateRules.isLoopbackURL($0) }) { return loopback }
        if let active = activeRoute?.trimmingCharacters(in: CharacterSet(charactersIn: "/")), addresses.contains(active) {
            return active
        }
        return addresses.first ?? server.baseURL
    }

    /// Pick a server and inspect it (GET /health + GET /api/update/capability). Ignored
    /// while a job is being watched: the section names one server until it ends.
    func select(_ server: CompanionServerSettings, activeRoute: String?) async {
        if state.isActive && self.server != nil { return }
        let route = Self.route(for: server, activeRoute: activeRoute)
        if self.server?.id != server.id || self.route != route || client == nil {
            guard let url = URL(string: route) else { return }
            client = makeClient(url)
            ownJobID = nil
        }
        self.server = server
        self.route = route
        await inspect()
    }

    private func nextGeneration() -> Int {
        generation += 1
        return generation
    }

    func inspect() async {
        guard let client, server != nil, !state.isActive else { return }
        let gen = nextGeneration()
        state = ServerUpdateState(kind: .checking)
        let health: HealthResponse
        do { health = try await client.health() } catch {
            if gen == generation { state = ServerUpdateState(kind: .unavailable, problem: ConnectionProblem.classify(error)) }
            return
        }
        guard gen == generation else { return }
        guard sameServer(health) else { state = ServerUpdateState(kind: .wrongServer); return }
        let cap: UpdateCapability
        do { cap = try await client.capability() } catch {
            if gen == generation { state = ServerUpdateRules.fromCapabilityFailure(error) }
            return
        }
        guard gen == generation else { return }
        let paired = await client.hasSession
        let next = ServerUpdateRules.evaluate(cap, baseURL: client.baseURL.absoluteString, paired: paired)
        // The server no longer knows this session.
        if next.kind == .needsPairing && paired && cap.enrolled == false { await client.forgetSession() }
        if next.kind == .running, let job = next.job {
            state = next.with { $0.attached = job.id != ownJobID }
            beginWatch(job.id)
            return
        }
        state = next
    }

    private func sameServer(_ health: HealthResponse) -> Bool {
        guard health.service == "tokdash" else { return false }
        guard let identity = server?.instanceId, !identity.isEmpty else { return true }
        return health.instanceId == identity
    }

    /// The user's click - the only way the companion ever POSTs to a server.
    func start() async {
        guard let client, let server, state.kind == .available, let target = state.target else { return }
        let prior = state
        let gen = nextGeneration()
        state = prior.with { $0.kind = .starting }
        // Nothing has been sent yet: a failure here is an ordinary unavailability.
        var token: String?
        do {
            let health = try await client.health()
            guard sameServer(health) else { state = ServerUpdateState(kind: .wrongServer); return }
            if prior.plane == .local { token = try await client.csrfToken() }
        } catch TokdashError.unauthorized(403, _) {
            state = ServerUpdateState(kind: .notAllowed)
            return
        } catch {
            state = ServerUpdateState(kind: .unavailable, problem: ConnectionProblem.classify(error))
            return
        }
        guard gen == generation else { return }
        let answer: StartAnswer
        do {
            answer = try await client.start(version: target, plane: prior.plane, token: token)
        } catch {
            // The answer was lost - most likely because the accepted update stopped this
            // very server. The job is durable: find it, never POST again on our own.
            beginRecovery(prior, serverID: server.id)
            return
        }
        let next = ServerUpdateRules.fromStart(answer, prior: prior)
        if next.kind == .needsPairing { await client.forgetSession() }
        if next.kind == .recovering { beginRecovery(prior, serverID: server.id); return }
        state = next
        if next.kind == .running, let job = next.job {
            if !next.attached { ownJobID = job.id }
            beginWatch(job.id)
        }
    }

    /// Redeem a pairing code from `tokdash update-enroll` (remote plane only).
    func pair(code raw: String) async {
        let code = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let client, !code.isEmpty, state.kind == .needsPairing, !state.pairingNeedsHTTPS else { return }
        let prior = state
        do {
            let status = try await client.enroll(code: code)
            if status == 200 { await inspect(); return }
            state = prior.with { $0.pairMessage = L10n.t(status == 429 ? "srvupd_pair_locked" : "srvupd_pair_failed") }
        } catch {
            state = prior.with { $0.pairMessage = ConnectionProblem.classify(error).title }
        }
    }

    /// Bounded recovery for a lost start answer: read capability until the server answers,
    /// then adopt its latest job. Runs detached, like the watch, and outlives Settings.
    private func beginRecovery(_ prior: ServerUpdateState, serverID: String) {
        state = prior.with { $0.kind = .recovering }
        store?.markServerUpdating(serverID, target: prior.target)
        watchTask?.cancel()
        watchTask = Task { [weak self] in await self?.recover(prior) }
    }

    private func recover(_ prior: ServerUpdateState) async {
        guard let client else { return }
        var wait: TimeInterval = 2
        for _ in 0..<maxMisses {
            do { try await delay(wait) } catch { return }
            if Task.isCancelled { return }
            do {
                let cap = try await client.capability()
                if let job = cap.latestJob, !job.isTerminal {
                    ownJobID = job.id
                    state = prior.with { $0.kind = .running; $0.job = job; $0.attached = false; $0.outage = false }
                    startWatching(job.id)
                    return
                }
                if let job = cap.latestJob, job.toVersion == prior.target {
                    state = ServerUpdateRules.fromJob(job, attached: false, prior: prior)
                    finish(succeeded: job.phase == "succeeded")
                    return
                }
                state = ServerUpdateRules.evaluate(cap, baseURL: client.baseURL.absoluteString, paired: await client.hasSession)
                finish(succeeded: false)
                return
            } catch {
                wait = min(10, wait * 1.5)
            }
        }
        state = prior.with { $0.kind = .outcomeUnknown }
        finish(succeeded: false)
    }

    private func beginWatch(_ jobID: String) {
        watchTask?.cancel()
        startWatching(jobID)
    }

    private func startWatching(_ jobID: String) {
        if let server { store?.markServerUpdating(server.id, target: state.job?.toVersion ?? state.target) }
        watchTask = Task { [weak self] in await self?.watch(jobID) }
    }

    /// Poll the job every 2 s (x1.5 per failed read, up to 10 s) until it ends; 90 failed
    /// reads in a row and the outcome is unknown.
    private func watch(_ jobID: String) async {
        guard let client else { return }
        var misses = 0
        var wait: TimeInterval = 2
        while !Task.isCancelled {
            do { try await delay(wait) } catch { return }
            if Task.isCancelled { return }
            do {
                let job = try await client.status(jobID: jobID)
                if Task.isCancelled { return }
                misses = 0
                wait = 2
                guard let job else {
                    state = state.with { $0.kind = .outcomeUnknown }
                    finish(succeeded: false)
                    return
                }
                state = ServerUpdateRules.fromJob(job, attached: state.attached, prior: state)
                if job.isTerminal {
                    finish(succeeded: job.phase == "succeeded")
                    return
                }
            } catch {
                if Task.isCancelled { return }
                misses += 1
                wait = min(10, wait * 1.5)
                state = ServerUpdateRules.fromPollFailure(error, prior: state)
                if misses >= maxMisses {
                    state = state.with { $0.kind = .outcomeUnknown }
                    finish(succeeded: false)
                    return
                }
            }
        }
    }

    private func finish(succeeded: Bool) {
        if let server { store?.serverUpdateFinished(server.id, succeeded: succeeded) }
    }

    /// "Check again" / "Try again": a fresh read-only inspection.
    func recheck() async {
        guard !state.isActive else { return }
        state = ServerUpdateState(kind: .idle)
        await inspect()
    }

    /// Stop watching (app teardown, tests).
    func cancel() {
        watchTask?.cancel()
        watchTask = nil
        _ = nextGeneration()
    }
}
