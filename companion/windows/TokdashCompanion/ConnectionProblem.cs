using System.Net.Http;
using System.Net.Sockets;
using System.Security.Authentication;
using System.Text.Json;

namespace TokdashCompanion;

/// <summary>
/// Classes of connection failure (contract §Connection problems). The flyout used to fold
/// every failure into one "Offline"; each class now has its own header label, banner and
/// hint. Mirrors the macOS <c>ConnectionProblem</c>.
/// </summary>
public enum ProblemKind
{
    /// <summary>Connection refused: nothing listens on that port.</summary>
    NotRunning,
    /// <summary>DNS failure, host or network unreachable, connection dropped.</summary>
    Unreachable,
    /// <summary>Timed out, or a transport failure with no more detail.</summary>
    TimedOut,
    /// <summary>Certificate or TLS failure.</summary>
    Tls,
    /// <summary>HTTP 401/403 (status and body error code kept).</summary>
    Unauthorized,
    /// <summary>HTTP 503: starting up, or rebuilding after an update.</summary>
    Starting,
    /// <summary>Other 5xx, or any other unexpected status.</summary>
    ServerError,
    /// <summary>400/404/405/410/422/501 for an endpoint the companion needs.</summary>
    Incompatible,
    /// <summary>A 2xx that is not the expected JSON.</summary>
    Malformed,
    /// <summary>The planned outage of an update the companion is driving.</summary>
    Restarting,
}

public sealed record ConnectionProblem(ProblemKind Kind, int? Status = null, string? Code = null,
    bool Rebuilding = false, string? Target = null)
{
    /// <summary>Classify any failure a client call can throw.</summary>
    public static ConnectionProblem Classify(Exception error) => error switch
    {
        TokdashException t => FromTokdash(t),
        JsonException => new(ProblemKind.Malformed),
        HttpRequestException h => FromTokdash(TokdashClient.ClassifyTransport(h)),
        TaskCanceledException => new(ProblemKind.TimedOut),
        AggregateException { InnerException: { } inner } => Classify(inner),
        _ => new(ProblemKind.TimedOut),
    };

    private static ConnectionProblem FromTokdash(TokdashException e) => e.Error switch
    {
        TokdashError.Refused => new(ProblemKind.NotRunning),
        TokdashError.Unreachable => new(ProblemKind.Unreachable),
        TokdashError.Timeout or TokdashError.Offline or TokdashError.Other => new(ProblemKind.TimedOut),
        TokdashError.Tls => new(ProblemKind.Tls),
        TokdashError.Busy => new(ProblemKind.Starting, 503),
        TokdashError.Unauthorized => new(ProblemKind.Unauthorized, e.StatusCode, e.Code),
        TokdashError.Decode => new(ProblemKind.Malformed),
        TokdashError.HttpStatus => FromStatus(e.StatusCode ?? 0, e.Code),
        _ => new(ProblemKind.TimedOut),
    };

    /// <summary>The class an HTTP answer maps to (contract §Connection problems).</summary>
    public static ConnectionProblem FromStatus(int status, string? code = null) => status switch
    {
        401 or 403 => new(ProblemKind.Unauthorized, status, code),
        503 => new(ProblemKind.Starting, status),
        400 or 404 or 405 or 410 or 422 or 501 => new(ProblemKind.Incompatible, status),
        _ => new(ProblemKind.ServerError, status),
    };

    /// <summary>Failures a server being updated produces while it restarts.</summary>
    public bool IsOutage => Kind is ProblemKind.NotRunning or ProblemKind.Unreachable or ProblemKind.TimedOut
        or ProblemKind.Starting or ProblemKind.Malformed
        || (Kind == ProblemKind.ServerError && Status is 502 or 504);

    /// <summary>Failures another verified route of the same daemon may not share.</summary>
    public bool IsTransport => Kind is ProblemKind.NotRunning or ProblemKind.Unreachable or ProblemKind.TimedOut
        or ProblemKind.Tls;

    /// <summary>Amber classes retry on their own; every other class is red with Retry + Settings.</summary>
    public bool IsAmber => Kind is ProblemKind.Starting or ProblemKind.Restarting;

    public string DotColor => IsAmber ? "#FF9F0A" : "#FF453A";

    public static ConnectionProblem RestartingFor(string? target) => new(ProblemKind.Restarting, Target: target);

    public string ConnectionLabel => Kind switch
    {
        ProblemKind.NotRunning => L10n.T("conn_not_running"),
        ProblemKind.Unreachable or ProblemKind.TimedOut => L10n.T("offline"),
        ProblemKind.Tls => L10n.T("conn_certificate"),
        ProblemKind.Unauthorized => L10n.T("conn_unauthorized"),
        ProblemKind.Starting => L10n.T("busy"),
        ProblemKind.ServerError => L10n.T("conn_server_error"),
        ProblemKind.Incompatible => L10n.T("conn_incompatible"),
        ProblemKind.Malformed => L10n.T("conn_bad_response"),
        ProblemKind.Restarting => L10n.T("conn_restarting"),
        _ => L10n.T("offline"),
    };

    public string Title => Kind switch
    {
        ProblemKind.NotRunning => L10n.T("banner_not_running_title"),
        ProblemKind.Unreachable => L10n.T("banner_unreachable_title"),
        ProblemKind.TimedOut => L10n.T("banner_offline_title"),
        ProblemKind.Tls => L10n.T("banner_tls_title"),
        ProblemKind.Unauthorized => L10n.T("banner_unauthorized_title"),
        ProblemKind.Starting => L10n.T(Rebuilding ? "banner_rebuilding_title" : "banner_busy_title"),
        ProblemKind.ServerError => L10n.T("banner_server_error_title"),
        ProblemKind.Incompatible => L10n.T("banner_incompatible_title"),
        ProblemKind.Malformed => L10n.T("banner_malformed_title"),
        ProblemKind.Restarting => L10n.T("banner_restarting_title"),
        _ => L10n.T("banner_offline_title"),
    };

    public string Body => Kind switch
    {
        ProblemKind.NotRunning => L10n.T("banner_not_running_body"),
        ProblemKind.Unreachable => L10n.T("banner_unreachable_body"),
        ProblemKind.TimedOut => L10n.T("banner_offline_body"),
        ProblemKind.Tls => L10n.T("banner_tls_body"),
        ProblemKind.Unauthorized => L10n.T("banner_unauthorized_body", HttpText),
        ProblemKind.Starting => L10n.T(Rebuilding ? "banner_rebuilding_body" : "banner_busy_body"),
        ProblemKind.ServerError when Status is 502 or 504 => L10n.T("banner_gateway_body", Status!.Value),
        ProblemKind.ServerError => L10n.T("banner_server_error_body", Status ?? 0),
        ProblemKind.Incompatible => L10n.T("banner_incompatible_body", Status ?? 0),
        ProblemKind.Malformed => L10n.T("banner_malformed_body"),
        ProblemKind.Restarting => L10n.T("banner_restarting_body", Target ?? "?"),
        _ => L10n.T("banner_offline_body"),
    };

    /// <summary>"HTTP 401 (access_token_required)", or "HTTP 403" without a code.</summary>
    public string HttpText => Code is { Length: > 0 } c ? $"HTTP {Status} ({c})" : $"HTTP {Status}";

    /// <summary>Multi-server: the class every failure shares, else the generic offline class.</summary>
    public static ConnectionProblem Common(IReadOnlyCollection<ConnectionProblem> problems)
    {
        if (problems.Count == 0) return new(ProblemKind.TimedOut);
        var first = problems.First();
        return problems.All(p => p.Kind == first.Kind && p.Status == first.Status) ? first : new(ProblemKind.TimedOut);
    }

    /// <summary>
    /// The machine-readable error code of a 401/403 body: the first string among
    /// <c>code</c>, <c>error</c>, <c>detail.code</c>, <c>detail.error</c>. Null when the body
    /// is not JSON or carries none - a future access-token 401 must stay distinguishable.
    /// </summary>
    public static string? ErrorCode(string? body)
    {
        if (string.IsNullOrWhiteSpace(body)) return null;
        try
        {
            using var doc = JsonDocument.Parse(body);
            return CodeIn(doc.RootElement);
        }
        catch (JsonException) { return null; }
    }

    private static string? CodeIn(JsonElement root)
    {
        if (root.ValueKind != JsonValueKind.Object) return null;
        foreach (var key in new[] { "code", "error" })
            if (root.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String) return v.GetString();
        if (root.TryGetProperty("detail", out var detail) && detail.ValueKind == JsonValueKind.Object)
            foreach (var key in new[] { "code", "error" })
                if (detail.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String) return v.GetString();
        return null;
    }
}
