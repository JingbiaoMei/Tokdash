using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.Sockets;
using System.Runtime.CompilerServices;
using System.Security.Authentication;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace TokdashCompanion.Tests;

/// <summary>
/// contract/expected/connection-problems.json, end to end: each failure token is produced
/// the way the platform produces it (a SocketException inside HttpRequestException, an
/// AuthenticationException, an HTTP answer, a body that is not JSON), goes through the real
/// <see cref="TokdashClient"/>, and the store's label, dot, banner and actions are asserted.
/// </summary>
[TestClass]
public class ConnectionProblemTests
{
    internal const string ServerUrl = "http://127.0.0.1:56123";

    [TestMethod]
    public async Task Every_Failure_Row_Classifies_And_Renders_Its_Banner()
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(ContractFile("expected", "connection-problems.json")));
        var rows = doc.RootElement.GetProperty("expected").GetProperty("cases").EnumerateArray().ToList();
        Assert.AreEqual(13, rows.Count, "a new failure row needs a token in FailureHandler");
        foreach (var row in rows)
        {
            string failure = row.GetProperty("failure").GetString()!;
            string? body = row.TryGetProperty("body", out var b) && b.ValueKind == JsonValueKind.String ? b.GetString() : null;
            var store = await RunAsync(new FailureHandler(failure, body));
            AssertRow(store, row.GetProperty("expected"), failure);
        }
    }

    [TestMethod]
    public async Task A_Server_Being_Updated_Reads_As_Restarting_Never_Offline()
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(ContractFile("expected", "connection-problems.json")));
        var restarting = doc.RootElement.GetProperty("expected").GetProperty("restarting");
        string target = restarting.GetProperty("target").GetString()!;
        foreach (var failure in restarting.GetProperty("failures").EnumerateArray().Select(f => f.GetString()!))
        {
            var store = Store(new FailureHandler(failure, null));
            store.MarkServerUpdating(store.Settings.Servers.First(s => s.Enabled).Id, target);
            await store.RefreshAsync();
            Assert.AreEqual(ConnectionState.Restarting, store.ConnectionState, failure);
            AssertRow(store, restarting.GetProperty("expected"), failure);
        }
    }

    [TestMethod]
    public async Task A_Real_Failure_Class_Is_Not_Hidden_By_An_Update()
    {
        // A certificate failure is not the planned restart: it keeps its own class.
        var store = Store(new FailureHandler("tls", null));
        store.MarkServerUpdating(store.Settings.Servers.First(s => s.Enabled).Id, "2.7.9");
        await store.RefreshAsync();
        Assert.AreEqual(ProblemKind.Tls, store.Problem!.Kind);
        Assert.AreEqual(ConnectionState.Offline, store.ConnectionState);
    }

    [TestMethod]
    public async Task Busy_Right_After_A_Version_Change_Reads_As_Rebuilding()
    {
        using var doc = JsonDocument.Parse(File.ReadAllText(ContractFile("expected", "connection-problems.json")));
        var rebuilding = doc.RootElement.GetProperty("expected").GetProperty("rebuilding");
        var handler = new SwitchingHandler { Version = "2.7.8" };
        var store = Store(handler);
        await store.RefreshAsync();
        Assert.AreEqual(ConnectionState.Connected, store.ConnectionState);

        // The new version answers /health and is still re-reading its data.
        handler.Version = "2.7.9";
        handler.DataStatus = 503;
        await store.RefreshAsync();
        AssertRow(store, rebuilding.GetProperty("expected"), "rebuilding (data 503)");

        // Then /health itself is busy: still inside the window.
        handler.HealthStatus = 503;
        await store.RefreshAsync();
        AssertRow(store, rebuilding.GetProperty("expected"), "rebuilding (health 503)");

        // Fifteen minutes on, a 503 is plain busy again.
        CompanionStore.ClockOverride = DateTimeOffset.Now + CompanionStore.RebuildWindow + TimeSpan.FromMinutes(1);
        try
        {
            await store.RefreshAsync();
            Assert.AreEqual("Tokdash is busy - retrying", store.BannerTitle);
        }
        finally { CompanionStore.ClockOverride = null; }
    }

    [TestMethod]
    public async Task Recovery_Clears_The_Problem()
    {
        var handler = new SwitchingHandler { Version = "2.7.8", HealthStatus = 500 };
        var store = Store(handler);
        await store.RefreshAsync();
        Assert.AreEqual(ProblemKind.ServerError, store.Problem!.Kind);
        handler.HealthStatus = 200;
        await store.RefreshAsync();
        Assert.IsNull(store.Problem);
        Assert.AreEqual(ConnectionState.Connected, store.ConnectionState);
        Assert.IsFalse(store.ShowsBanner);
    }

    [TestMethod]
    public async Task Health_Ok_But_Every_Data_Call_Refused_Shows_The_Shared_Class()
    {
        var handler = new SwitchingHandler { Version = "2.7.8", DataStatus = 401 };
        var store = Store(handler);
        await store.RefreshAsync();
        Assert.AreEqual(ProblemKind.Unauthorized, store.Problem!.Kind, "a public /health must not hide a 401 on the data");
        Assert.AreEqual(401, store.Problem.Status);
        Assert.AreEqual("access_token_required", store.Problem.Code);
    }

    [TestMethod]
    public void Error_Code_Reads_The_Documented_Keys_Only()
    {
        Assert.AreEqual("access_token_required", ConnectionProblem.ErrorCode("{\"code\":\"access_token_required\"}"));
        Assert.AreEqual("bad_token", ConnectionProblem.ErrorCode("{\"error\":\"bad_token\"}"));
        Assert.AreEqual("x", ConnectionProblem.ErrorCode("{\"detail\":{\"code\":\"x\"}}"));
        Assert.AreEqual("y", ConnectionProblem.ErrorCode("{\"detail\":{\"error\":\"y\"}}"));
        Assert.IsNull(ConnectionProblem.ErrorCode("{\"detail\":\"Forbidden\"}"));
        Assert.IsNull(ConnectionProblem.ErrorCode("<html>Sign in</html>"));
        Assert.IsNull(ConnectionProblem.ErrorCode(null));
    }

    [TestMethod]
    public void Every_Route_Failing_The_Same_Way_Keeps_That_Class()
    {
        var refused = new TokdashException(TokdashError.Refused);
        var probes = new List<RouteProbe>
        {
            new("http://a.test", null, 0, "x", TokdashError.Refused, refused),
            new("http://b.test", null, 0, "x", TokdashError.Refused, new TokdashException(TokdashError.Refused)),
        };
        Assert.AreEqual(TokdashError.Refused, TokdashClient.AggregateProbeFailure(probes).Error);
        probes[1] = new("http://b.test", null, 0, "x", TokdashError.Tls, new TokdashException(TokdashError.Tls));
        Assert.AreEqual(TokdashError.Offline, TokdashClient.AggregateProbeFailure(probes).Error,
            "mixed classes fall back to the generic class, never a guess");
        Assert.AreEqual(ProblemKind.TimedOut, ConnectionProblem.Common([new(ProblemKind.NotRunning), new(ProblemKind.Tls)]).Kind);
        Assert.AreEqual(ProblemKind.NotRunning, ConnectionProblem.Common([new(ProblemKind.NotRunning), new(ProblemKind.NotRunning)]).Kind);
    }

    [TestMethod]
    public void Every_Class_Has_Its_Strings_In_Both_Languages()
    {
        var saved = L10n.Current;
        try
        {
            foreach (var language in new[] { AppLanguage.English, AppLanguage.ZhHans })
            {
                L10n.Current = language;
                foreach (ProblemKind kind in Enum.GetValues<ProblemKind>())
                {
                    var p = new ConnectionProblem(kind, 500, Target: "2.7.9");
                    foreach (var text in new[] { p.ConnectionLabel, p.Title, p.Body })
                        Assert.IsFalse(text.StartsWith("banner_") || text.StartsWith("conn_"), $"{language} {kind}: {text}");
                }
            }
        }
        finally { L10n.Current = saved; }
    }

    // MARK: - helpers

    private static CompanionStore Store(HttpMessageHandler handler)
    {
        var store = new CompanionStore(new TokdashClient(ServerUrl, handler));
        L10n.Current = AppLanguage.English; // the store ctor resolves the machine culture
        return store;
    }

    private static async Task<CompanionStore> RunAsync(HttpMessageHandler handler)
    {
        var store = Store(handler);
        await store.RefreshAsync();
        return store;
    }

    internal static string KindName(ProblemKind kind) => kind switch
    {
        ProblemKind.NotRunning => "not_running",
        ProblemKind.TimedOut => "timed_out",
        ProblemKind.ServerError => "server_error",
        _ => kind.ToString().ToLowerInvariant(),
    };

    private static void AssertRow(CompanionStore store, JsonElement want, string where)
    {
        Assert.IsNotNull(store.Problem, where);
        Assert.AreEqual(want.GetProperty("kind").GetString(), KindName(store.Problem!.Kind), where);
        Assert.AreEqual(want.GetProperty("connection").GetString(), store.ConnectionLabel, where);
        Assert.AreEqual(want.GetProperty("dot").GetString() == "err" ? "#FF453A" : "#FF9F0A", store.DotColor, where);
        Assert.IsTrue(store.ShowsBanner, where);
        Assert.AreEqual(want.GetProperty("title").GetString(), store.BannerTitle, where);
        StringAssert.Contains(store.BannerBody, want.GetProperty("body_contains").GetString(), where);
        CollectionAssert.AreEqual(
            want.GetProperty("actions").EnumerateArray().Select(a => a.GetString()).ToList(),
            store.BannerActions.Select(a => L10n.T(a)).ToList(), where);
        if (want.TryGetProperty("status", out var status))
            Assert.AreEqual(status.GetInt32(), store.Problem.Status, where);
        if (want.TryGetProperty("code", out var code))
            Assert.AreEqual(code.ValueKind == JsonValueKind.Null ? null : code.GetString(), store.Problem.Code, where);
    }

    internal static string ContractFile(string leaf, string file, [CallerFilePath] string source = "") =>
        Path.Combine(Path.GetDirectoryName(source)!, "..", "..", "contract", leaf, file);

    /// <summary>Every request fails with one failure token from connection-problems.json.</summary>
    internal sealed class FailureHandler(string failure, string? bodyFixture) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct) =>
            Task.FromResult(Respond(failure, bodyFixture));
    }

    /// <summary>The platform shape of each failure token.</summary>
    internal static HttpResponseMessage Respond(string failure, string? bodyFixture = null)
    {
        static HttpRequestException Socket(SocketError error, HttpRequestError kind = HttpRequestError.ConnectionError) =>
            new(kind, error.ToString(), new SocketException((int)error));
        switch (failure)
        {
            case "connection_refused": throw Socket(SocketError.ConnectionRefused);
            case "host_unreachable": throw Socket(SocketError.HostUnreachable);
            case "dns": throw Socket(SocketError.HostNotFound, HttpRequestError.NameResolutionError);
            case "timeout": throw new TaskCanceledException("The request was canceled due to the configured HttpClient.Timeout",
                new TimeoutException());
            case "tls": throw new HttpRequestException(HttpRequestError.SecureConnectionError,
                "The SSL connection could not be established", new AuthenticationException("The remote certificate is invalid"));
            case "malformed_json": return Answer(200, "{\"status\": \"ok\", \"serv");
            case "html_page": return Answer(200, "<!doctype html><html><body>Sign in to continue</body></html>", "text/html");
        }
        if (failure.StartsWith("http_", StringComparison.Ordinal))
        {
            int status = int.Parse(failure[5..]);
            string body = bodyFixture is null
                ? status == 502 ? "<html><body>502 Bad Gateway</body></html>" : "{\"detail\":\"error\"}"
                : File.ReadAllText(ContractFile("fixtures", bodyFixture));
            return Answer(status, body, bodyFixture is null && status == 502 ? "text/html" : "application/json");
        }
        throw new AssertFailedException($"unknown failure token {failure}");
    }

    internal static HttpResponseMessage Answer(int status, string body, string type = "application/json") =>
        new((HttpStatusCode)status) { Content = new StringContent(body, Encoding.UTF8, type) };

    /// <summary>A server whose /health version and answers the test switches between cycles.</summary>
    private sealed class SwitchingHandler : HttpMessageHandler
    {
        public volatile string Version = "1";
        public volatile int HealthStatus = 200;
        public volatile int DataStatus = 200;

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            if (request.RequestUri!.AbsolutePath == "/health")
                return Task.FromResult(HealthStatus == 200
                    ? Answer(200, $"{{\"status\":\"ok\",\"service\":\"tokdash\",\"version\":\"{Version}\"}}")
                    : Answer(HealthStatus, "{}"));
            if (DataStatus == 401)
                return Task.FromResult(Answer(401, File.ReadAllText(ContractFile("fixtures", "error-401-access-token.json"))));
            return Task.FromResult(DataStatus == 200 ? Answer(200, "{}") : Answer(DataStatus, "{}"));
        }
    }
}
