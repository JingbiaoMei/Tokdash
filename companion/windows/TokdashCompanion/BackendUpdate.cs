using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace TokdashCompanion;

// Settings -> Server update (contract §Server update, the companion's one write).
//
// The companion drives the server's own click-to-update API for exactly one configured
// server. It installs nothing and builds no command: eligibility, the shared update lock,
// the isolated helper and the job journal are the server's. Inspection is GET-only; the
// one POST happens on the user's click. Mirrors the macOS BackendUpdate.swift.

/// <summary>The sanitized job record (<c>update_jobs.public_view</c>).</summary>
public sealed class UpdateJob
{
    public string Id { get; set; } = "";
    public string? Host { get; set; }
    public string? Trigger { get; set; }
    [JsonPropertyName("from_version")] public string? FromVersion { get; set; }
    [JsonPropertyName("to_version")] public string? ToVersion { get; set; }
    public string Phase { get; set; } = "";
    [JsonPropertyName("failed_phase")] public string? FailedPhase { get; set; }
    public string? Message { get; set; }
    [JsonPropertyName("result_version")] public string? ResultVersion { get; set; }
    public bool? Terminal { get; set; }

    public bool IsTerminal => Terminal ?? Phase is "succeeded" or "failed";
}

/// <summary><c>GET /api/update/capability</c>. <c>Plane</c> is absent on servers that predate it.</summary>
public sealed class UpdateCapability
{
    public bool Eligible { get; set; }
    public string? Reason { get; set; }
    public string? Method { get; set; }
    public string? Current { get; set; }
    public string? Target { get; set; }
    [JsonPropertyName("update_check_enabled")] public bool? UpdateCheckEnabled { get; set; }
    [JsonPropertyName("remote_updates_enabled")] public bool? RemoteUpdatesEnabled { get; set; }
    [JsonPropertyName("manual_command")] public string? ManualCommand { get; set; }
    [JsonPropertyName("latest_job")] public UpdateJob? LatestJob { get; set; }
    public string? Plane { get; set; }
    public bool? Enrolled { get; set; }
}

public enum UpdatePlane { Local, Remote }

/// <summary>The answer to <c>POST /api/update/start</c>, whatever its status.</summary>
public sealed record StartAnswer(int Status, UpdateJob? Job, bool Attached, string? Detail, string? ManualCommand);

/// <summary>
/// HTTP for the server-update flow, bound to one server address. Owns its own HttpClient
/// with no cookie jar and no redirects: the pairing session is attached explicitly, kept
/// in memory only and sent only over https to the origin that issued it. Never sends an
/// Origin header.
/// </summary>
public sealed class BackendUpdateClient : IDisposable
{
    public const string SessionCookie = "tokdash_update_session";
    public const string CsrfHeader = "X-Tokdash-Csrf";
    public const string TokenHeader = "X-Tokdash-Token";

    private static readonly JsonSerializerOptions JsonOpts = new() { PropertyNameCaseInsensitive = true };

    private readonly HttpClient _http;
    private readonly Uri _base;
    private readonly object _lock = new();
    private readonly List<string> _requests = [];
    private string? _session;
    private string? _csrf;
    private string? _sessionAuthority;

    public BackendUpdateClient(string baseUrl, HttpMessageHandler? handler = null)
    {
        _base = new Uri(baseUrl.Trim().TrimEnd('/') + "/");
        _http = handler is null
            ? new HttpClient(new SocketsHttpHandler { UseCookies = false, AllowAutoRedirect = false })
            : new HttpClient(handler, disposeHandler: false);
        _http.Timeout = Timeout.InfiniteTimeSpan; // per-request deadlines below
    }

    public string BaseUrl => _base.AbsoluteUri.TrimEnd('/');

    /// <summary>Requests in call order ("GET /health"), for the contract's request-shape cases.</summary>
    public IReadOnlyList<string> Requests { get { lock (_lock) return _requests.ToList(); } }

    /// <summary>A remote-plane pairing session is held (cookie value and CSRF token).</summary>
    public bool HasSession => _session is not null && _csrf is not null;

    public void ForgetSession() { _session = null; _csrf = null; _sessionAuthority = null; }

    public async Task<HealthResponse> HealthAsync(CancellationToken ct)
    {
        using var resp = await SendAsync(HttpMethod.Get, "/health", null, TimeSpan.FromSeconds(5), ct);
        await TokdashClient.ThrowForStatusAsync(resp, ct);
        return await ReadAsync<HealthResponse>(resp, ct);
    }

    public async Task<UpdateCapability> CapabilityAsync(CancellationToken ct)
    {
        // Never ?want_csrf: it rotates server state, and inspection is read-only.
        using var resp = await SendAsync(HttpMethod.Get, "/api/update/capability", null, TimeSpan.FromSeconds(45), ct);
        await TokdashClient.ThrowForStatusAsync(resp, ct);
        return await ReadAsync<UpdateCapability>(resp, ct);
    }

    /// <summary>The local plane's per-process write token, fetched right before the click.</summary>
    public async Task<string> CsrfTokenAsync(CancellationToken ct)
    {
        using var resp = await SendAsync(HttpMethod.Get, "/api/csrf-token", null, TimeSpan.FromSeconds(10), ct);
        await TokdashClient.ThrowForStatusAsync(resp, ct);
        using var doc = await ReadDocumentAsync(resp, ct);
        return doc.RootElement.TryGetProperty("token", out var t) && t.ValueKind == JsonValueKind.String
            ? t.GetString() ?? throw new TokdashException(TokdashError.Decode)
            : throw new TokdashException(TokdashError.Decode);
    }

    /// <summary>
    /// The user's click: <c>{"version", "client": "companion"}</c> with the local token or
    /// the remote session. HTTP answers come back as a <see cref="StartAnswer"/>; a lost
    /// answer (transport failure, cut-off body) throws, because the update may already be
    /// running and stopping this very server.
    /// </summary>
    public async Task<StartAnswer> StartAsync(string version, UpdatePlane plane, string? token, CancellationToken ct)
    {
        var body = JsonSerializer.Serialize(new Dictionary<string, string> { ["version"] = version, ["client"] = "companion" });
        var headers = new Dictionary<string, string>();
        if (plane == UpdatePlane.Local && token is not null) headers[TokenHeader] = token;
        if (plane == UpdatePlane.Remote && _csrf is not null) headers[CsrfHeader] = _csrf;
        using var resp = await SendAsync(HttpMethod.Post, "/api/update/start", body, TimeSpan.FromSeconds(75), ct, headers);
        int status = (int)resp.StatusCode;
        JsonDocument? doc = null;
        try
        {
            try { doc = await ReadDocumentAsync(resp, ct); }
            catch (TokdashException) when (!resp.IsSuccessStatusCode) { doc = null; }
            var root = doc?.RootElement;
            UpdateJob? job = null;
            bool attached = false;
            string? detail = null, manual = null;
            if (root is { ValueKind: JsonValueKind.Object } r)
            {
                if (r.TryGetProperty("job", out var j) && j.ValueKind == JsonValueKind.Object)
                    job = j.Deserialize<UpdateJob>(JsonOpts);
                attached = r.TryGetProperty("attached", out var a) && a.ValueKind == JsonValueKind.True;
                if (r.TryGetProperty("detail", out var d) && d.ValueKind == JsonValueKind.String) detail = d.GetString();
                if (r.TryGetProperty("manual_command", out var m) && m.ValueKind == JsonValueKind.String) manual = m.GetString();
            }
            return new StartAnswer(status, job, attached, detail, manual);
        }
        finally { doc?.Dispose(); }
    }

    /// <summary>One progress read. Null when the server has no record of the job.</summary>
    public async Task<UpdateJob?> StatusAsync(string jobId, CancellationToken ct)
    {
        using var resp = await SendAsync(HttpMethod.Get, "/api/update/status?job=" + Uri.EscapeDataString(jobId), null,
            TimeSpan.FromSeconds(10), ct);
        await TokdashClient.ThrowForStatusAsync(resp, ct);
        using var doc = await ReadDocumentAsync(resp, ct);
        if (!doc.RootElement.TryGetProperty("job", out var j)) throw new TokdashException(TokdashError.Decode);
        return j.ValueKind == JsonValueKind.Object ? j.Deserialize<UpdateJob>(JsonOpts) : null;
    }

    /// <summary>
    /// Redeem a pairing code from <c>tokdash update-enroll</c>. Returns the HTTP status; on
    /// 200 the session cookie value and CSRF token are kept in memory for this server.
    /// </summary>
    public async Task<int> EnrollAsync(string code, CancellationToken ct)
    {
        // The code and the session it buys never travel over plain http: the server only
        // pairs its https TOKDASH_UPDATE_ORIGIN, and a Secure cookie must not be taken
        // from an http answer. Refused before anything is sent.
        if (!ServerUpdateRules.IsHttpsUrl(BaseUrl)) throw new TokdashException(TokdashError.Tls);
        var body = JsonSerializer.Serialize(new Dictionary<string, string> { ["code"] = code });
        using var resp = await SendAsync(HttpMethod.Post, "/api/update/enroll", body, TimeSpan.FromSeconds(20), ct);
        int status = (int)resp.StatusCode;
        if (status != 200) return status;
        string? session = null;
        if (resp.Headers.TryGetValues("Set-Cookie", out var cookies))
            foreach (var header in cookies)
            {
                var pair = header.Split(';', 2)[0];
                int eq = pair.IndexOf('=');
                if (eq > 0 && pair[..eq].Trim() == SessionCookie) session = pair[(eq + 1)..].Trim();
            }
        using var doc = await ReadDocumentAsync(resp, ct);
        var csrf = doc.RootElement.TryGetProperty("csrf", out var c) && c.ValueKind == JsonValueKind.String ? c.GetString() : null;
        if (string.IsNullOrEmpty(session) || string.IsNullOrEmpty(csrf)) throw new TokdashException(TokdashError.Decode);
        _session = session;
        _csrf = csrf;
        _sessionAuthority = _base.GetLeftPart(UriPartial.Authority);
        return status;
    }

    private async Task<HttpResponseMessage> SendAsync(HttpMethod method, string path, string? json, TimeSpan timeout,
        CancellationToken ct, Dictionary<string, string>? headers = null)
    {
        lock (_lock) _requests.Add($"{method.Method} {path}");
        using var req = new HttpRequestMessage(method, new Uri(_base, path.TrimStart('/')));
        if (json is not null) req.Content = new StringContent(json, Encoding.UTF8, "application/json");
        foreach (var (k, v) in headers ?? []) req.Headers.TryAddWithoutValidation(k, v);
        // The pairing session goes only to the https origin that issued it.
        if (_session is not null && _base.Scheme == Uri.UriSchemeHttps
            && _base.GetLeftPart(UriPartial.Authority) == _sessionAuthority)
            req.Headers.TryAddWithoutValidation("Cookie", $"{SessionCookie}={_session}");
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
        deadline.CancelAfter(timeout);
        try
        {
            var resp = await _http.SendAsync(req, HttpCompletionOption.ResponseContentRead, deadline.Token);
            return resp;
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new TokdashException(TokdashError.Timeout);
        }
        catch (HttpRequestException ex)
        {
            throw TokdashClient.ClassifyTransport(ex);
        }
    }

    private static async Task<T> ReadAsync<T>(HttpResponseMessage resp, CancellationToken ct)
    {
        try
        {
            var text = await resp.Content.ReadAsStringAsync(ct);
            return JsonSerializer.Deserialize<T>(text, JsonOpts) ?? throw new TokdashException(TokdashError.Decode);
        }
        catch (JsonException) { throw new TokdashException(TokdashError.Decode); }
        catch (HttpRequestException ex) { throw TokdashClient.ClassifyTransport(ex); }
    }

    private static async Task<JsonDocument> ReadDocumentAsync(HttpResponseMessage resp, CancellationToken ct)
    {
        try
        {
            var text = await resp.Content.ReadAsStringAsync(ct);
            return JsonDocument.Parse(text);
        }
        catch (JsonException) { throw new TokdashException(TokdashError.Decode); }
        catch (HttpRequestException ex) { throw TokdashClient.ClassifyTransport(ex); }
    }

    public void Dispose() => _http.Dispose();
}

public enum UpdateStateKind
{
    Idle, Checking, Unavailable, WrongServer, Unsupported, NotAllowed, Unauthorized, Ineligible, ChecksOff,
    UpToDate, NeedsPairing, Available, Starting, Running, Recovering, Succeeded, Failed, OutcomeUnknown,
}

/// <summary>Where the server-update flow stands for the picked server.</summary>
public sealed record ServerUpdateState(UpdateStateKind Kind)
{
    public string? Current { get; init; }
    public string? Target { get; init; }
    public UpdatePlane Plane { get; init; }
    public string? Reason { get; init; }
    public string ManualCommand { get; init; } = ServerUpdateRules.DefaultManualCommand;
    public UpdateJob? Job { get; init; }
    public UpdateJob? LastFailure { get; init; }
    public bool Attached { get; init; }
    /// <summary>The last progress read failed the way a restarting server fails.</summary>
    public bool Outage { get; init; }
    public int? Status { get; init; }
    public string? Code { get; init; }
    public string? FailedPhase { get; init; }
    public string? Message { get; init; }
    public ConnectionProblem? Problem { get; init; }
    /// <summary>Why the last pairing attempt failed (wrong/expired code, locked).</summary>
    public string? PairMessage { get; init; }
    /// <summary>Remote plane on a plain-http address: pairing is impossible from here.</summary>
    public bool PairingNeedsHttps { get; init; }

    /// <summary>The service is down for the update: an outage read, or a stop/start phase.</summary>
    public bool IsRestarting => Kind == UpdateStateKind.Running
        && (Outage || Job?.Phase is "stopping" or "starting" or "ready");

    public bool IsActive => Kind is UpdateStateKind.Starting or UpdateStateKind.Running or UpdateStateKind.Recovering;
}

/// <summary>What the Settings section shows for a state (all strings localized).</summary>
public sealed record ServerUpdateView(
    string Headline, string? Detail, string? Note, string? Action, string? ManualLabel, string? ManualCommand,
    IReadOnlyList<string> Steps, IReadOnlyList<string> StepLabels, bool ShowsPairing, bool CanRecheck, bool Busy);

/// <summary>The documented rules, pure so both the contract cases and the UI use them.</summary>
public static class ServerUpdateRules
{
    public const string DefaultManualCommand = "tokdash update";
    private static readonly string[] StepPhases = ["stopping", "backing_up", "installing", "starting"];

    public static bool IsHttpsUrl(string? url) =>
        Uri.TryCreate(url?.Trim(), UriKind.Absolute, out var uri) && uri.Scheme == Uri.UriSchemeHttps;

    public static bool IsLoopbackUrl(string? url)
    {
        if (!Uri.TryCreate(url?.Trim(), UriKind.Absolute, out var uri)) return false;
        var host = uri.Host.Trim('[', ']').ToLowerInvariant();
        return host is "localhost" or "::1" || host.StartsWith("127.", StringComparison.Ordinal);
    }

    /// <summary>The write plane: the server's own answer, or - for a server that predates
    /// <c>plane</c> - local on a loopback address and remote anywhere else.</summary>
    public static UpdatePlane PlaneOf(UpdateCapability cap, string baseUrl) => cap.Plane switch
    {
        "local" => UpdatePlane.Local,
        "remote" => UpdatePlane.Remote,
        _ => IsLoopbackUrl(baseUrl) ? UpdatePlane.Local : UpdatePlane.Remote,
    };

    public static ServerUpdateState Evaluate(UpdateCapability cap, string baseUrl, bool paired)
    {
        var plane = PlaneOf(cap, baseUrl);
        var manual = string.IsNullOrEmpty(cap.ManualCommand) ? DefaultManualCommand : cap.ManualCommand!;
        var job = cap.LatestJob;
        if (job is { IsTerminal: false })
            return new(UpdateStateKind.Running)
            {
                Current = cap.Current, Target = job.ToVersion ?? cap.Target, Plane = plane, ManualCommand = manual,
                Job = job, Attached = true,
            };
        if (!cap.Eligible)
            return new(UpdateStateKind.Ineligible) { Current = cap.Current, Reason = cap.Reason, ManualCommand = manual, Plane = plane };
        if (string.IsNullOrEmpty(cap.Target))
            return new(cap.UpdateCheckEnabled == false ? UpdateStateKind.ChecksOff : UpdateStateKind.UpToDate)
            {
                Current = cap.Current, ManualCommand = manual, Plane = plane,
            };
        bool needsPairing = plane == UpdatePlane.Remote && !(paired && cap.Enrolled == true);
        return new(needsPairing ? UpdateStateKind.NeedsPairing : UpdateStateKind.Available)
        {
            Current = cap.Current, Target = cap.Target, Plane = plane, ManualCommand = manual,
            PairingNeedsHttps = needsPairing && !IsHttpsUrl(baseUrl),
            LastFailure = job is { Phase: "failed" } && job.ToVersion == cap.Target ? job : null,
        };
    }

    /// <summary>The capability read failed: too old, refused, unauthorized, or unreachable.</summary>
    public static ServerUpdateState FromCapabilityFailure(Exception error)
    {
        var problem = ConnectionProblem.Classify(error);
        return problem switch
        {
            { Status: 404 or 405 or 410 or 501 } => new(UpdateStateKind.Unsupported),
            { Kind: ProblemKind.Unauthorized, Status: 403 } => new(UpdateStateKind.NotAllowed),
            { Kind: ProblemKind.Unauthorized } => new(UpdateStateKind.Unauthorized) { Status = problem.Status, Code = problem.Code },
            _ => new(UpdateStateKind.Unavailable) { Problem = problem },
        };
    }

    /// <summary>The answer to the user's POST (contract §Server update, Start).</summary>
    public static ServerUpdateState FromStart(StartAnswer answer, ServerUpdateState prior)
    {
        if (answer.Status is 200 or 202 && answer.Job is { Id.Length: > 0 } job)
            return prior with
            {
                Kind = UpdateStateKind.Running, Job = job, Attached = answer.Attached, Outage = false,
                Target = job.ToVersion ?? prior.Target, LastFailure = null,
            };
        if (answer.Status is >= 200 and < 300)
            return prior with { Kind = UpdateStateKind.Recovering };
        var manual = answer.ManualCommand ?? DefaultManualCommand;
        return answer.Status switch
        {
            403 when answer.ManualCommand is not null => new(UpdateStateKind.Ineligible)
            {
                Current = prior.Current, Reason = answer.Detail, ManualCommand = manual, Plane = prior.Plane,
            },
            403 when prior.Plane == UpdatePlane.Remote => prior with { Kind = UpdateStateKind.NeedsPairing, PairMessage = null },
            403 => new(UpdateStateKind.NotAllowed),
            401 => new(UpdateStateKind.Unauthorized) { Status = 401 },
            404 or 405 => new(UpdateStateKind.Unsupported),
            _ => prior with
            {
                Kind = UpdateStateKind.Failed, FailedPhase = "request",
                Message = answer.Detail ?? $"HTTP {answer.Status}", ManualCommand = manual,
            },
        };
    }

    /// <summary>A progress read that answered.</summary>
    public static ServerUpdateState FromJob(UpdateJob job, bool attached, ServerUpdateState prior) => job.Phase switch
    {
        "succeeded" => prior with { Kind = UpdateStateKind.Succeeded, Job = job, Outage = false },
        "failed" => prior with
        {
            Kind = UpdateStateKind.Failed, Job = job, Outage = false,
            FailedPhase = job.FailedPhase ?? "failed", Message = job.Message ?? "",
        },
        _ => prior with { Kind = UpdateStateKind.Running, Job = job, Attached = attached, Outage = false },
    };

    /// <summary>A progress read that failed: the planned outage keeps the job running.</summary>
    public static ServerUpdateState FromPollFailure(Exception error, ServerUpdateState prior)
    {
        var problem = ConnectionProblem.Classify(error);
        return prior with { Kind = UpdateStateKind.Running, Outage = true, Problem = problem };
    }

    public static IReadOnlyList<string> Steps(string? phase)
    {
        var p = phase == "ready" ? "starting" : phase;
        int i = Array.IndexOf(StepPhases, p);
        if (i < 0) return [];
        return StepPhases.Select((_, k) => k < i ? "done" : k == i ? "now" : "todo").ToList();
    }

    public static IReadOnlyList<string> StepLabels(string? version) =>
    [
        L10n.T("srvupd_step_stopping"), L10n.T("srvupd_step_backup"),
        L10n.T("srvupd_step_install", version ?? "?"), L10n.T("srvupd_step_verify"),
    ];

    public static string PhaseText(UpdateJob job)
    {
        var p = job.Phase == "ready" ? "starting" : job.Phase;
        int i = Array.IndexOf(StepPhases, p);
        return i < 0 ? L10n.T("srvupd_preparing") : StepLabels(job.ToVersion)[i];
    }

    private static string TriggerText(string? trigger) => trigger switch
    {
        "cli" => L10n.T("srvupd_from_cli"),
        "companion" => L10n.T("srvupd_from_companion"),
        _ => L10n.T("srvupd_from_dashboard"),
    };

    public static string StateName(UpdateStateKind kind) => kind switch
    {
        UpdateStateKind.NotAllowed => "not_allowed",
        UpdateStateKind.ChecksOff => "checks_off",
        UpdateStateKind.UpToDate => "up_to_date",
        UpdateStateKind.NeedsPairing => "needs_pairing",
        UpdateStateKind.OutcomeUnknown => "outcome_unknown",
        UpdateStateKind.WrongServer => "wrong_server",
        _ => kind.ToString().ToLowerInvariant(),
    };

    public static ServerUpdateView Present(ServerUpdateState s, string label)
    {
        string? manualLabel = L10n.T("srvupd_run_on", label);
        ServerUpdateView View(string headline, string? detail = null, string? note = null, string? action = null,
            bool manual = false, bool pairing = false, bool recheck = true, bool busy = false, string? manualHint = null) =>
            new(headline, detail, note, action, manual ? manualHint ?? manualLabel : null, manual ? s.ManualCommand : null,
                s.Kind == UpdateStateKind.Running && s.Job is { } j ? Steps(j.Phase) : Array.Empty<string>(),
                StepLabels(s.Job?.ToVersion ?? s.Target), pairing, recheck, busy);

        string available() => L10n.T("srvupd_available", label, s.Current ?? "?", s.Target ?? "?");
        return s.Kind switch
        {
            UpdateStateKind.Idle or UpdateStateKind.Checking => View(L10n.T("srvupd_checking", label), recheck: false, busy: true),
            UpdateStateKind.Unavailable => View(s.Problem?.Title ?? L10n.T("banner_offline_title"), s.Problem?.Body),
            UpdateStateKind.WrongServer => View(L10n.T("srvupd_wrong_instance")),
            UpdateStateKind.Unsupported => View(L10n.T("srvupd_unsupported", label), manual: true),
            UpdateStateKind.NotAllowed => View(L10n.T("srvupd_not_allowed", label), manual: true),
            UpdateStateKind.Unauthorized => View(L10n.T("srvupd_unauthorized", label,
                s.Code is { Length: > 0 } c ? $"HTTP {s.Status}: {c}" : $"HTTP {s.Status}")),
            UpdateStateKind.Ineligible => View(L10n.T("srvupd_ineligible", label), s.Reason, manual: true),
            UpdateStateKind.ChecksOff => View(L10n.T("srvupd_checks_off", label, s.Current ?? "?"), manual: true,
                manualHint: L10n.T("srvupd_checks_off_hint", label)),
            UpdateStateKind.UpToDate => View(L10n.T("srvupd_up_to_date", label, s.Current ?? "?")),
            UpdateStateKind.NeedsPairing when s.PairingNeedsHttps => View(available(), L10n.T("srvupd_pair_https", label), manual: true),
            UpdateStateKind.NeedsPairing => View(available(), L10n.T("srvupd_pair_hint", label), s.PairMessage, pairing: true),
            UpdateStateKind.Available => View(available(),
                note: s.LastFailure is { } f ? L10n.T("srvupd_last_failed", f.FailedPhase ?? "failed", f.Message ?? "") : null,
                action: L10n.T("srvupd_action", label, s.Target ?? "?"), recheck: false),
            UpdateStateKind.Starting => View(L10n.T("srvupd_updating", label, s.Target ?? "?"), L10n.T("srvupd_preparing"),
                recheck: false, busy: true),
            UpdateStateKind.Running when s.Job is { } job => View(L10n.T("srvupd_updating", label, job.ToVersion ?? s.Target ?? "?"),
                s.Outage ? L10n.T("srvupd_restarting", label) : PhaseText(job),
                s.Attached ? L10n.T("srvupd_joined", TriggerText(job.Trigger)) : null, recheck: false, busy: true),
            UpdateStateKind.Running or UpdateStateKind.Recovering => View(L10n.T("srvupd_updating", label, s.Target ?? "?"),
                L10n.T("srvupd_recovering", label), recheck: false, busy: true),
            UpdateStateKind.Succeeded => View(L10n.T("srvupd_done", label, s.Job?.ResultVersion ?? s.Job?.ToVersion ?? s.Target ?? "?")),
            UpdateStateKind.Failed => View(L10n.T("srvupd_failed", s.FailedPhase ?? "failed", s.Message ?? ""), manual: true),
            UpdateStateKind.OutcomeUnknown => View(L10n.T("srvupd_timeout"), manual: true),
            _ => View(L10n.T("srvupd_checking", label)),
        };
    }
}

/// <summary>
/// The server-update flow for the picked server: read-only inspection, the user's start
/// (local token or remote pairing session), then progress polling across the planned
/// restart. Owned by the store for the app's lifetime, so a running update keeps being
/// watched (and the flyout keeps reading "restarting") after Settings closes.
/// </summary>
public sealed class BackendUpdater : BindableBase, IDisposable
{
    private readonly CompanionStore? _store;
    private readonly Func<string, BackendUpdateClient> _factory;
    private readonly Func<TimeSpan, CancellationToken, Task> _delay;
    private BackendUpdateClient? _client;
    private CancellationTokenSource? _work;
    private CancellationTokenSource? _watch;
    private string? _ownJobId;
    internal int MaxMisses { get; set; } = 90;

    public BackendUpdater(CompanionStore? store, Func<string, BackendUpdateClient>? factory = null,
        Func<TimeSpan, CancellationToken, Task>? delay = null)
    {
        _store = store;
        _factory = factory ?? (url => new BackendUpdateClient(url));
        _delay = delay ?? ((d, ct) => Task.Delay(d, ct));
    }

    public CompanionServerSettings? Server { get; private set; }
    public string? Route { get; private set; }
    internal BackendUpdateClient? Client => _client;

    private ServerUpdateState _state = new(UpdateStateKind.Idle);
    public ServerUpdateState State
    {
        get => _state;
        private set { if (SetProperty(ref _state, value)) OnPropertyChanged(nameof(View)); }
    }

    public ServerUpdateView View => ServerUpdateRules.Present(State, Server?.Label ?? "");

    /// <summary>
    /// The address to talk to for this server: a loopback route of the same daemon first
    /// (the local plane), else the route the flyout uses, else the base URL. Never another
    /// configured server's address.
    /// </summary>
    public static string RouteFor(CompanionServerSettings server, string? activeRoute)
    {
        var addresses = server.Addresses;
        var loopback = addresses.FirstOrDefault(ServerUpdateRules.IsLoopbackUrl);
        if (loopback is not null) return loopback;
        if (activeRoute is not null && addresses.Contains(activeRoute.TrimEnd('/'))) return activeRoute.TrimEnd('/');
        return addresses.FirstOrDefault() ?? server.BaseUrl;
    }

    /// <summary>Pick a server and inspect it (GET /health + GET /api/update/capability).
    /// Ignored while a job is being watched: the section names one server until it ends.</summary>
    public Task SelectAsync(CompanionServerSettings server, string? activeRoute)
    {
        if (State.IsActive && Server is not null) return Task.CompletedTask;
        var route = RouteFor(server, activeRoute);
        if (Server?.Id != server.Id || Route != route || _client is null)
        {
            _work?.Cancel();
            _client?.Dispose();
            _client = _factory(route);
            _ownJobId = null;
        }
        Server = server;
        Route = route;
        OnPropertyChanged(nameof(Server));
        return InspectAsync();
    }

    private CancellationToken NewWork()
    {
        _work?.Cancel();
        _work = new CancellationTokenSource();
        return _work.Token;
    }

    public async Task InspectAsync()
    {
        if (_client is null || Server is null || State.IsActive) return;
        var client = _client;
        var ct = NewWork();
        State = new(UpdateStateKind.Checking);
        HealthResponse health;
        try { health = await client.HealthAsync(ct); }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { return; }
        catch (Exception ex)
        {
            State = new(UpdateStateKind.Unavailable) { Problem = ConnectionProblem.Classify(ex) };
            return;
        }
        if (!SameServer(health)) { State = new(UpdateStateKind.WrongServer); return; }
        UpdateCapability cap;
        try { cap = await client.CapabilityAsync(ct); }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { return; }
        catch (Exception ex)
        {
            State = ServerUpdateRules.FromCapabilityFailure(ex);
            return;
        }
        var next = ServerUpdateRules.Evaluate(cap, client.BaseUrl, client.HasSession);
        if (next.Kind == UpdateStateKind.NeedsPairing && client.HasSession && cap.Enrolled == false)
            client.ForgetSession(); // the server no longer knows this session
        if (next.Kind == UpdateStateKind.Running && next.Job is { } job)
        {
            State = next with { Attached = job.Id != _ownJobId };
            BeginWatch(job.Id);
            return;
        }
        State = next;
    }

    private bool SameServer(HealthResponse health) =>
        health.Service == "tokdash"
        && (string.IsNullOrEmpty(Server?.InstanceId) || health.InstanceId == Server!.InstanceId);

    /// <summary>The user's click - the only way the companion ever POSTs to a server.</summary>
    public async Task StartAsync()
    {
        if (_client is null || Server is null || State.Kind != UpdateStateKind.Available || State.Target is null) return;
        var prior = State;
        var ct = NewWork();
        State = prior with { Kind = UpdateStateKind.Starting };
        // Nothing has been sent yet: a failure here is an ordinary unavailability.
        string? token = null;
        try
        {
            var health = await _client.HealthAsync(ct);
            if (!SameServer(health)) { State = new(UpdateStateKind.WrongServer); return; }
            if (prior.Plane == UpdatePlane.Local) token = await _client.CsrfTokenAsync(ct);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { State = prior; return; }
        catch (TokdashException ex) when (ex.Error == TokdashError.Unauthorized && ex.StatusCode == 403)
        {
            State = new(UpdateStateKind.NotAllowed);
            return;
        }
        catch (Exception ex)
        {
            State = new(UpdateStateKind.Unavailable) { Problem = ConnectionProblem.Classify(ex) };
            return;
        }

        StartAnswer answer;
        try
        {
            answer = await _client.StartAsync(prior.Target!, prior.Plane, token, ct);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { return; }
        catch (Exception)
        {
            // The answer was lost - most likely because the accepted update stopped this
            // very server. The job is durable: find it, never POST again on our own.
            _ = RecoverAsync(prior);
            return;
        }
        var next = ServerUpdateRules.FromStart(answer, prior);
        if (next.Kind == UpdateStateKind.NeedsPairing) _client.ForgetSession();
        if (next.Kind == UpdateStateKind.Recovering) { _ = RecoverAsync(prior); return; }
        State = next;
        if (next.Kind == UpdateStateKind.Running && next.Job is { } job)
        {
            if (!next.Attached) _ownJobId = job.Id;
            BeginWatch(job.Id);
        }
    }

    /// <summary>Redeem a pairing code from <c>tokdash update-enroll</c> (remote plane only).</summary>
    public async Task PairAsync(string code)
    {
        code = (code ?? "").Trim();
        if (_client is null || code.Length == 0 || State.Kind != UpdateStateKind.NeedsPairing || State.PairingNeedsHttps) return;
        var prior = State;
        var ct = NewWork();
        try
        {
            int status = await _client.EnrollAsync(code, ct);
            if (status == 200) { await InspectAsync(); return; }
            State = prior with { PairMessage = L10n.T(status == 429 ? "srvupd_pair_locked" : "srvupd_pair_failed") };
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested) { }
        catch (Exception ex)
        {
            State = prior with { PairMessage = ConnectionProblem.Classify(ex).Title };
        }
    }

    /// <summary>Bounded recovery for a lost start answer: read capability until the
    /// server answers, then adopt its latest job. Runs detached, like the watch: it sets
    /// Recovering before its first await and outlives the Settings window.</summary>
    private async Task RecoverAsync(ServerUpdateState prior)
    {
        var client = _client;
        if (client is null || Server is null) return;
        // The update may be running: like a watch, recovery outlives the Settings window.
        _watch?.Cancel();
        _watch = new CancellationTokenSource();
        var ct = _watch.Token;
        State = prior with { Kind = UpdateStateKind.Recovering };
        _store?.MarkServerUpdating(Server.Id, prior.Target);
        double delay = 2000;
        for (int miss = 0; miss < MaxMisses; miss++)
        {
            try { await _delay(TimeSpan.FromMilliseconds(delay), ct); }
            catch (OperationCanceledException) { return; }
            try
            {
                var cap = await client.CapabilityAsync(ct);
                var job = cap.LatestJob;
                if (job is { IsTerminal: false })
                {
                    _ownJobId = job.Id;
                    State = prior with { Kind = UpdateStateKind.Running, Job = job, Attached = false, Outage = false };
                    BeginWatch(job.Id);
                    return;
                }
                if (job is not null && job.ToVersion == prior.Target)
                {
                    State = ServerUpdateRules.FromJob(job, attached: false, prior);
                    Finish(job.Phase == "succeeded");
                    return;
                }
                State = ServerUpdateRules.Evaluate(cap, client.BaseUrl, client.HasSession);
                Finish(false);
                return;
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { return; }
            catch (Exception) { delay = Math.Min(10000, delay * 1.5); }
        }
        State = prior with { Kind = UpdateStateKind.OutcomeUnknown };
        Finish(false);
    }

    private void BeginWatch(string jobId)
    {
        _watch?.Cancel();
        _watch = new CancellationTokenSource();
        var ct = _watch.Token;
        if (Server is not null) _store?.MarkServerUpdating(Server.Id, State.Job?.ToVersion ?? State.Target);
        _ = WatchAsync(jobId, ct);
    }

    /// <summary>Poll the job every 2 s (x1.5 per failed read, up to 10 s) until it ends;
    /// 90 failed reads in a row and the outcome is unknown.</summary>
    private async Task WatchAsync(string jobId, CancellationToken ct)
    {
        var client = _client;
        if (client is null) return;
        int misses = 0;
        double delay = 2000;
        while (!ct.IsCancellationRequested)
        {
            try { await _delay(TimeSpan.FromMilliseconds(delay), ct); }
            catch (OperationCanceledException) { return; }
            try
            {
                var job = await client.StatusAsync(jobId, ct);
                misses = 0;
                delay = 2000;
                if (job is null)
                {
                    State = State with { Kind = UpdateStateKind.OutcomeUnknown };
                    Finish(false);
                    return;
                }
                State = ServerUpdateRules.FromJob(job, State.Attached, State);
                if (job.IsTerminal)
                {
                    Finish(job.Phase == "succeeded");
                    return;
                }
            }
            catch (OperationCanceledException) when (ct.IsCancellationRequested) { return; }
            catch (Exception ex)
            {
                misses++;
                delay = Math.Min(10000, delay * 1.5);
                State = ServerUpdateRules.FromPollFailure(ex, State);
                if (misses >= MaxMisses)
                {
                    State = State with { Kind = UpdateStateKind.OutcomeUnknown };
                    Finish(false);
                    return;
                }
            }
        }
    }

    private void Finish(bool succeeded)
    {
        if (Server is not null) _store?.ServerUpdateFinished(Server.Id, succeeded);
    }

    /// <summary>"Check again" / "Try again": a fresh read-only inspection.</summary>
    public Task RecheckAsync()
    {
        if (State.IsActive) return Task.CompletedTask;
        State = new(UpdateStateKind.Idle);
        return InspectAsync();
    }

    /// <summary>Settings closed: stop inspection work, keep watching a running job.</summary>
    public void SettingsClosed() => _work?.Cancel();

    public void Dispose()
    {
        _work?.Cancel();
        _watch?.Cancel();
        _client?.Dispose();
    }
}
