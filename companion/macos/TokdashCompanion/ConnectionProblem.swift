import Foundation

/// Classes of connection failure (contract §Connection problems). The flyout used to fold
/// every failure into one "Offline"; each class now has its own header label, banner and
/// hint. Mirrors the Windows `ConnectionProblem`.
enum ProblemKind: String, CaseIterable, Sendable {
    /// Connection refused: nothing listens on that port.
    case notRunning = "not_running"
    /// DNS failure, host or network unreachable, connection dropped.
    case unreachable
    /// Timed out, or a transport failure with no more detail.
    case timedOut = "timed_out"
    /// Certificate or TLS failure.
    case tls
    /// HTTP 401/403 (status and body error code kept).
    case unauthorized
    /// HTTP 503: starting up, or rebuilding after an update.
    case starting
    /// Other 5xx, or any other unexpected status.
    case serverError = "server_error"
    /// 400/404/405/410/422/501 for an endpoint the companion needs.
    case incompatible
    /// A 2xx that is not the expected JSON.
    case malformed
    /// The planned outage of an update the companion is driving.
    case restarting
}

struct ConnectionProblem: Equatable, Sendable {
    var kind: ProblemKind
    var status: Int? = nil
    var code: String? = nil
    var rebuilding = false
    var target: String? = nil

    /// Classify any failure a client call can throw.
    static func classify(_ error: Error) -> ConnectionProblem {
        if let error = error as? TokdashError { return classify(error) }
        if let error = error as? URLError { return classify(TokdashClient.classify(error)) }
        if error is DecodingError { return ConnectionProblem(kind: .malformed) }
        return ConnectionProblem(kind: .timedOut)
    }

    static func classify(_ error: TokdashError) -> ConnectionProblem {
        switch error {
        case .refused: return ConnectionProblem(kind: .notRunning)
        case .unreachable: return ConnectionProblem(kind: .unreachable)
        case .timeout, .offline, .other, .badBaseURL: return ConnectionProblem(kind: .timedOut)
        case .tls: return ConnectionProblem(kind: .tls)
        case .busy: return ConnectionProblem(kind: .starting, status: 503)
        case .unauthorized(let status, let code): return ConnectionProblem(kind: .unauthorized, status: status, code: code)
        case .decode, .badResponse: return ConnectionProblem(kind: .malformed)
        case .httpStatus(let status): return fromStatus(status)
        }
    }

    /// The class an HTTP answer maps to (contract §Connection problems).
    static func fromStatus(_ status: Int, code: String? = nil) -> ConnectionProblem {
        switch status {
        case 401, 403: return ConnectionProblem(kind: .unauthorized, status: status, code: code)
        case 503: return ConnectionProblem(kind: .starting, status: status)
        case 400, 404, 405, 410, 422, 501: return ConnectionProblem(kind: .incompatible, status: status)
        default: return ConnectionProblem(kind: .serverError, status: status)
        }
    }

    static func restarting(for target: String?) -> ConnectionProblem {
        ConnectionProblem(kind: .restarting, target: target)
    }

    /// Failures a server being updated produces while it restarts.
    var isOutage: Bool {
        switch kind {
        case .notRunning, .unreachable, .timedOut, .starting, .malformed: return true
        case .serverError: return status == 502 || status == 504
        default: return false
        }
    }

    /// Amber classes retry on their own; every other class is red with Retry + Settings.
    var isAmber: Bool { kind == .starting || kind == .restarting }

    var connectionLabel: String {
        switch kind {
        case .notRunning: return L10n.t("conn_not_running")
        case .unreachable, .timedOut: return L10n.t("offline")
        case .tls: return L10n.t("conn_certificate")
        case .unauthorized: return L10n.t("conn_unauthorized")
        case .starting: return L10n.t("busy")
        case .serverError: return L10n.t("conn_server_error")
        case .incompatible: return L10n.t("conn_incompatible")
        case .malformed: return L10n.t("conn_bad_response")
        case .restarting: return L10n.t("conn_restarting")
        }
    }

    var title: String {
        switch kind {
        case .notRunning: return L10n.t("banner_not_running_title")
        case .unreachable: return L10n.t("banner_unreachable_title")
        case .timedOut: return L10n.t("banner_offline_title")
        case .tls: return L10n.t("banner_tls_title")
        case .unauthorized: return L10n.t("banner_unauthorized_title")
        case .starting: return L10n.t(rebuilding ? "banner_rebuilding_title" : "banner_busy_title")
        case .serverError: return L10n.t("banner_server_error_title")
        case .incompatible: return L10n.t("banner_incompatible_title")
        case .malformed: return L10n.t("banner_malformed_title")
        case .restarting: return L10n.t("banner_restarting_title")
        }
    }

    var body: String {
        let statusText = String(status ?? 0)
        switch kind {
        case .notRunning: return L10n.t("banner_not_running_body")
        case .unreachable: return L10n.t("banner_unreachable_body")
        case .timedOut: return L10n.t("banner_offline_body")
        case .tls: return L10n.t("banner_tls_body")
        case .unauthorized: return L10n.t("banner_unauthorized_body", httpText)
        case .starting: return L10n.t(rebuilding ? "banner_rebuilding_body" : "banner_busy_body")
        case .serverError where status == 502 || status == 504: return L10n.t("banner_gateway_body", statusText)
        case .serverError: return L10n.t("banner_server_error_body", statusText)
        case .incompatible: return L10n.t("banner_incompatible_body", statusText)
        case .malformed: return L10n.t("banner_malformed_body")
        case .restarting: return L10n.t("banner_restarting_body", target ?? "?")
        }
    }

    /// "HTTP 401 (access_token_required)", or "HTTP 403" without a code.
    var httpText: String {
        let statusText = status.map(String.init) ?? "?"
        if let code, !code.isEmpty { return "HTTP \(statusText) (\(code))" }
        return "HTTP \(statusText)"
    }

    /// Multi-server: the class every failure shares, else the generic offline class.
    static func common(_ problems: [ConnectionProblem]) -> ConnectionProblem {
        guard let first = problems.first,
              problems.allSatisfy({ $0.kind == first.kind && $0.status == first.status }) else {
            return ConnectionProblem(kind: .timedOut)
        }
        return first
    }

    /// The machine-readable error code of a 401/403 body: the first string among `code`,
    /// `error`, `detail.code`, `detail.error`. Nil when the body is not JSON or carries none
    /// - a future access-token 401 must stay distinguishable.
    static func errorCode(_ body: Data?) -> String? {
        guard let body, !body.isEmpty,
              let root = try? JSONSerialization.jsonObject(with: body) as? [String: Any] else { return nil }
        for key in ["code", "error"] { if let value = root[key] as? String { return value } }
        if let detail = root["detail"] as? [String: Any] {
            for key in ["code", "error"] { if let value = detail[key] as? String { return value } }
        }
        return nil
    }
}
