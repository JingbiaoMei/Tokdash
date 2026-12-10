using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace TokdashCompanion.Tests;

/// <summary>
/// contract/expected/server-update.json against the real <see cref="BackendUpdater"/> and
/// <see cref="BackendUpdateClient"/> over a scripted server: the inspection, start and
/// progress cases, the request shapes (GET-only inspection, the one POST, no Origin, the
/// session cookie only where it belongs), attach-to-running and the restart handling.
/// </summary>
[TestClass]
public class ServerUpdateTests
{
    private static JsonElement Doc(out JsonDocument doc)
    {
        doc = JsonDocument.Parse(File.ReadAllText(ConnectionProblemTests.ContractFile("expected", "server-update.json")));
        return doc.RootElement;
    }

    private static string Fixture(string name) => File.ReadAllText(ConnectionProblemTests.ContractFile("fixtures", name));

    private static CompanionServerSettings Server(string baseUrl, string label = "wsl") =>
        new() { Id = "srv-" + label, Label = label, BaseUrl = baseUrl };

    /// <summary>Delays never elapse on their own: the test decides when a poll runs.</summary>
    private static Task Never(TimeSpan _, CancellationToken ct) => Task.Delay(Timeout.Infinite, ct);

    [TestInitialize]
    public void English() => L10n.Current = AppLanguage.English;

    [TestMethod]
    public async Task Inspection_Cases()
    {
        var root = Doc(out var doc);
        using var _ = doc;
        string label = root.GetProperty("server_label").GetString()!;
        var wantRequests = root.GetProperty("expected").GetProperty("requests").GetProperty("inspect")
            .EnumerateArray().Select(r => r.GetString()).ToList();
        foreach (var c in root.GetProperty("expected").GetProperty("inspect").EnumerateArray())
        {
            string name = c.GetProperty("name").GetString()!;
            var server = new ScriptedServer();
            if (c.TryGetProperty("capability", out var cap)) server.Capability = Fixture(cap.GetString()!);
            if (c.TryGetProperty("capability_status", out var cs))
            {
                server.CapabilityStatus = cs.GetInt32();
                server.Capability = c.TryGetProperty("capability_body", out var cb) ? Fixture(cb.GetString()!) : "{\"detail\":\"Not Found\"}";
            }
            using var updater = new BackendUpdater(null, url => new BackendUpdateClient(url, server), Never);
            await updater.SelectAsync(Server(c.GetProperty("base_url").GetString()!, label), null);
            if (c.TryGetProperty("paired", out var paired) && paired.GetBoolean())
            {
                Assert.AreEqual(200, await updater.Client!.EnrollAsync("ABCD-EFGH", CancellationToken.None), name);
                await updater.RecheckAsync();
                server.Requests.RemoveRange(0, server.Requests.Count - 2);
            }
            AssertView(updater.State, updater.View, c.GetProperty("expected"), name);
            CollectionAssert.AreEqual(wantRequests, server.Requests.Select(r => r.Line).ToList(), $"{name}: inspection is GETs only");
            Assert.IsTrue(server.Requests.All(r => !r.Headers.ContainsKey("Origin")), $"{name}: no Origin");
            Assert.IsFalse(server.Requests.Any(r => r.Line.Contains("want_csrf")), $"{name}: never rotates the CSRF state");
            if (c.GetProperty("expected").GetProperty("state").GetString() == "running")
                Assert.IsTrue(updater.State.IsActive, $"{name}: a live job is watched, not offered");
        }
    }

    [TestMethod]
    public async Task Start_Cases()
    {
        var root = Doc(out var doc);
        using var _ = doc;
        string label = root.GetProperty("server_label").GetString()!;
        var req = root.GetProperty("expected").GetProperty("requests");
        foreach (var c in root.GetProperty("expected").GetProperty("start").EnumerateArray())
        {
            string name = c.GetProperty("name").GetString()!;
            bool remote = c.GetProperty("plane").GetString() == "remote";
            var server = new ScriptedServer
            {
                Capability = Fixture(remote ? "update-capability-remote-enrolled.json" : "update-capability-available.json"),
            };
            if (c.TryGetProperty("failure", out var failure)) server.StartFailure = failure.GetString();
            else
            {
                server.StartStatus = c.GetProperty("status").GetInt32();
                server.StartBody = c.GetProperty("body").ValueKind == JsonValueKind.String
                    ? Fixture(c.GetProperty("body").GetString()!) : "{\"detail\":\"Forbidden\"}";
            }
            string url = remote ? "https://wsl.tail76535.ts.net/tokdash" : "http://127.0.0.1:55423";
            using var updater = new BackendUpdater(null, u => new BackendUpdateClient(u, server), Never);
            await updater.SelectAsync(Server(url, label), null);
            if (remote)
            {
                Assert.AreEqual(200, await updater.Client!.EnrollAsync("ABCD-EFGH", CancellationToken.None));
                await updater.RecheckAsync();
            }
            Assert.AreEqual(UpdateStateKind.Available, updater.State.Kind, name);
            server.Requests.Clear();

            await updater.StartAsync();
            AssertView(updater.State, updater.View, c.GetProperty("expected"), name);

            // The wire: health check, the local token (local plane only), one POST.
            var want = req.GetProperty(remote ? "start_remote" : "start_local").EnumerateArray().Select(r => r.GetString()).ToList();
            CollectionAssert.AreEqual(want, server.Requests.Take(want.Count).Select(r => r.Line).ToList(), name);
            var post = server.Requests.Single(r => r.Line.StartsWith("POST "));
            Assert.IsFalse(server.Requests.Any(r => r.Headers.ContainsKey("Origin")), $"{name}: no Origin");
            using (var body = JsonDocument.Parse(post.Body!))
            {
                var wantBody = req.GetProperty("start_body");
                Assert.AreEqual(wantBody.GetProperty("version").GetString(), body.RootElement.GetProperty("version").GetString());
                Assert.AreEqual(wantBody.GetProperty("client").GetString(), body.RootElement.GetProperty("client").GetString());
            }
            if (remote)
            {
                Assert.AreEqual(ScriptedServer.Csrf, post.Headers.GetValueOrDefault(req.GetProperty("remote_write_header").GetString()!), name);
                Assert.AreEqual($"{req.GetProperty("remote_cookie").GetString()}={ScriptedServer.Session}", post.Headers.GetValueOrDefault("Cookie"), name);
                Assert.IsFalse(post.Headers.ContainsKey(req.GetProperty("local_write_header").GetString()!), name);
            }
            else
            {
                Assert.AreEqual(ScriptedServer.Token, post.Headers.GetValueOrDefault(req.GetProperty("local_write_header").GetString()!), name);
                Assert.IsFalse(post.Headers.ContainsKey("Cookie"), $"{name}: no session on the local plane");
            }
            Assert.AreEqual(1, server.Requests.Count(r => r.Line.StartsWith("POST ")), $"{name}: one POST, never a retry");
            if (name == "remote-session-lost") Assert.IsFalse(updater.Client!.HasSession, "a refused session is dropped");
        }
    }

    [TestMethod]
    public async Task Progress_Cases()
    {
        var root = Doc(out var doc);
        using var _ = doc;
        string label = root.GetProperty("server_label").GetString()!;
        using var accepted = JsonDocument.Parse(Fixture("update-start-accepted.json"));
        var available = new ServerUpdateState(UpdateStateKind.Available) { Current = "2.7.8", Target = "2.7.9" };
        var started = ServerUpdateRules.FromStart(
            new StartAnswer(202, accepted.RootElement.GetProperty("job").Deserialize<UpdateJob>(Opts), false, null, null), available);
        foreach (var c in root.GetProperty("expected").GetProperty("status").EnumerateArray())
        {
            string name = c.GetProperty("name").GetString()!;
            ServerUpdateState next;
            if (c.TryGetProperty("failure", out var failure))
            {
                // The poll goes through the real client, so the failure is the one it throws.
                using var client = new BackendUpdateClient("http://127.0.0.1:55423",
                    new ConnectionProblemTests.FailureHandler(failure.GetString()!, null));
                Exception? error = null;
                try { await client.StatusAsync("20261210091500-a1b2c3", CancellationToken.None); }
                catch (Exception ex) { error = ex; }
                Assert.IsNotNull(error, name);
                Assert.IsTrue(ConnectionProblem.Classify(error!).IsOutage, name);
                next = ServerUpdateRules.FromPollFailure(error!, started);
            }
            else
            {
                using var body = JsonDocument.Parse(Fixture(c.GetProperty("body").GetString()!));
                next = ServerUpdateRules.FromJob(body.RootElement.GetProperty("job").Deserialize<UpdateJob>(Opts)!, false, started);
            }
            AssertView(next, ServerUpdateRules.Present(next, label), c.GetProperty("expected"), name);
        }
    }

    [TestMethod]
    public async Task Http_Outages_During_A_Poll_Read_As_Restarting()
    {
        foreach (var status in new[] { 502, 503, 504 })
        {
            var server = new ScriptedServer { StatusFailure = status };
            using var client = new BackendUpdateClient("http://127.0.0.1:55423", server);
            Exception? error = null;
            try { await client.StatusAsync("20261210091500-a1b2c3", CancellationToken.None); }
            catch (Exception ex) { error = ex; }
            Assert.IsNotNull(error);
            var state = ServerUpdateRules.FromPollFailure(error!, new ServerUpdateState(UpdateStateKind.Running)
            {
                Job = new UpdateJob { Id = "x", Phase = "installing", ToVersion = "2.7.9" },
            });
            Assert.IsTrue(state.IsRestarting, $"HTTP {status}");
            Assert.IsTrue(ConnectionProblem.Classify(error!).IsOutage, $"HTTP {status}");
            Assert.AreEqual("wsl is restarting. Reconnecting…", ServerUpdateRules.Present(state, "wsl").Detail);
        }
    }

    [TestMethod]
    public async Task Watching_Follows_The_Job_Through_The_Restart_To_Success()
    {
        var root = Doc(out var doc);
        using var _ = doc;
        var poll = root.GetProperty("expected").GetProperty("requests").GetProperty("poll")[0].GetString();
        var server = new ScriptedServer
        {
            Capability = Fixture("update-capability-available.json"),
            StartStatus = 202,
            StartBody = Fixture("update-start-accepted.json"),
        };
        server.StatusScript.Enqueue(() => ConnectionProblemTests.Answer(200, Fixture("update-status-installing.json")));
        server.StatusScript.Enqueue(() => ConnectionProblemTests.Respond("connection_refused"));
        server.StatusScript.Enqueue(() => ConnectionProblemTests.Respond("http_503"));
        server.StatusScript.Enqueue(() => ConnectionProblemTests.Answer(200, Fixture("update-status-succeeded.json")));
        var ticks = new Ticker();
        var store = new CompanionStore(new FakeClient());
        L10n.Current = AppLanguage.English;
        using var updater = new BackendUpdater(store, u => new BackendUpdateClient(u, server), ticks.Delay);
        var target = Server("http://127.0.0.1:55423");
        await updater.SelectAsync(target, null);
        await updater.StartAsync();
        Assert.AreEqual(UpdateStateKind.Running, updater.State.Kind);
        Assert.IsTrue(store.IsServerUpdating(target.Id), "the flyout reads restarting while the job runs");

        await ticks.Step();
        Assert.AreEqual("installing", updater.State.Job!.Phase);
        Assert.IsFalse(updater.State.IsRestarting);
        await ticks.Step();
        Assert.IsTrue(updater.State.IsRestarting, "refused mid-update is the restart");
        Assert.AreEqual(UpdateStateKind.Running, updater.State.Kind);
        await ticks.Step();
        Assert.IsTrue(updater.State.IsRestarting, "a cold-start 503 is the restart too");
        await ticks.Step();
        Assert.AreEqual(UpdateStateKind.Succeeded, updater.State.Kind);
        Assert.AreEqual("wsl updated to v2.7.9.", updater.View.Headline);
        Assert.IsFalse(store.IsServerUpdating(target.Id), "finished: the flyout goes back to normal classes");
        Assert.IsTrue(server.Requests.Where(r => r.Line.StartsWith("GET /api/update/status")).All(r => r.Line == poll));
        Assert.AreEqual(1, server.Requests.Count(r => r.Line.StartsWith("POST ")));
    }

    [TestMethod]
    public async Task Too_Many_Missed_Polls_End_In_Outcome_Unknown_Without_Retrying_The_Post()
    {
        var server = new ScriptedServer
        {
            Capability = Fixture("update-capability-available.json"),
            StartStatus = 202,
            StartBody = Fixture("update-start-accepted.json"),
        };
        for (int i = 0; i < 3; i++) server.StatusScript.Enqueue(() => ConnectionProblemTests.Respond("connection_refused"));
        var ticks = new Ticker();
        using var updater = new BackendUpdater(null, u => new BackendUpdateClient(u, server), ticks.Delay) { MaxMisses = 3 };
        await updater.SelectAsync(Server("http://127.0.0.1:55423"), null);
        await updater.StartAsync();
        for (int i = 0; i < 3; i++) await ticks.Step();
        Assert.AreEqual(UpdateStateKind.OutcomeUnknown, updater.State.Kind);
        Assert.AreEqual("tokdash update", updater.View.ManualCommand);
        Assert.AreEqual(1, server.Requests.Count(r => r.Line.StartsWith("POST ")));
        Assert.IsTrue(ticks.Delays.Zip(ticks.Delays.Skip(1)).All(p => p.Second > p.First), "backs off after each miss");
    }

    [TestMethod]
    public async Task A_Lost_Start_Answer_Recovers_The_Job_From_Capability()
    {
        var server = new ScriptedServer
        {
            Capability = Fixture("update-capability-available.json"),
            StartFailure = "connection_refused",
        };
        var ticks = new Ticker();
        using var updater = new BackendUpdater(null, u => new BackendUpdateClient(u, server), ticks.Delay);
        await updater.SelectAsync(Server("http://127.0.0.1:55423"), null);
        await updater.StartAsync();
        Assert.AreEqual(UpdateStateKind.Recovering, updater.State.Kind);
        Assert.AreEqual("Waiting for wsl to answer. The update may already be running.", updater.View.Detail);
        // The service comes back with the job the lost POST started.
        server.Capability = Fixture("update-capability-running.json").Replace("\"cli\"", "\"companion\"");
        await ticks.Step();
        Assert.AreEqual(UpdateStateKind.Running, updater.State.Kind);
        Assert.IsFalse(updater.State.Attached, "the recovered job is the companion's own");
        Assert.AreEqual(1, server.Requests.Count(r => r.Line.StartsWith("POST ")), "never POSTs again on its own");
    }

    [TestMethod]
    public async Task Nothing_Is_Sent_When_The_Address_Now_Reaches_Another_Server()
    {
        var server = new ScriptedServer { Capability = Fixture("update-capability-available.json"), InstanceId = "daemon-a" };
        using var updater = new BackendUpdater(null, u => new BackendUpdateClient(u, server), Never);
        var target = Server("http://127.0.0.1:55423");
        target.InstanceId = "daemon-a";
        await updater.SelectAsync(target, null);
        Assert.AreEqual(UpdateStateKind.Available, updater.State.Kind);
        server.InstanceId = "daemon-b";
        await updater.StartAsync();
        Assert.AreEqual(UpdateStateKind.WrongServer, updater.State.Kind);
        Assert.IsFalse(server.Requests.Any(r => r.Line.StartsWith("POST ") || r.Line.Contains("csrf-token")));
    }

    [TestMethod]
    public async Task Pairing_Keeps_The_Session_In_Memory_And_Only_For_Its_Https_Origin()
    {
        var server = new ScriptedServer { Capability = Fixture("update-capability-remote.json") };
        using var updater = new BackendUpdater(null, u => new BackendUpdateClient(u, server), Never);
        await updater.SelectAsync(Server("https://wsl.tail76535.ts.net/tokdash"), null);
        Assert.AreEqual(UpdateStateKind.NeedsPairing, updater.State.Kind);
        Assert.IsTrue(updater.View.ShowsPairing);

        server.EnrollStatus = 403;
        await updater.PairAsync("WRONG");
        Assert.AreEqual(UpdateStateKind.NeedsPairing, updater.State.Kind);
        Assert.AreEqual("The code was wrong or expired. Ask for a new one on the host.", updater.View.Note);
        Assert.IsFalse(updater.Client!.HasSession);

        server.EnrollStatus = 200;
        server.Capability = Fixture("update-capability-remote-enrolled.json");
        await updater.PairAsync("ABCD-EFGH");
        Assert.AreEqual(UpdateStateKind.Available, updater.State.Kind);
        Assert.IsTrue(updater.Client.HasSession);
        var enroll = server.Requests.Last(r => r.Line == "POST /api/update/enroll");
        Assert.IsFalse(enroll.Headers.ContainsKey("Origin"));
        var after = server.Requests.SkipWhile(r => r != enroll).Skip(1).ToList();
        Assert.IsTrue(after.All(r => r.Headers.GetValueOrDefault("Cookie") == $"tokdash_update_session={ScriptedServer.Session}"),
            "the session rides along to the origin that issued it");

        // Over plain http nothing is paired: the code is never sent and no session exists.
        var plain = new ScriptedServer();
        using var client = new BackendUpdateClient("http://wsl.tail76535.ts.net/tokdash", plain);
        var refused = await Assert.ThrowsExceptionAsync<TokdashException>(
            () => client.EnrollAsync("ABCD-EFGH", CancellationToken.None));
        Assert.AreEqual(TokdashError.Tls, refused.Error);
        Assert.AreEqual(0, plain.Requests.Count, "the pairing code never leaves over http");
        Assert.IsFalse(client.HasSession);
    }

    [TestMethod]
    public void Route_Prefers_The_Same_Daemons_Loopback_Address()
    {
        var server = Server("https://wsl.tail76535.ts.net/tokdash");
        server.Routes = ["http://127.0.0.1:55423"];
        Assert.AreEqual("http://127.0.0.1:55423", BackendUpdater.RouteFor(server, "https://wsl.tail76535.ts.net/tokdash"));
        var remoteOnly = Server("https://wsl.tail76535.ts.net/tokdash");
        Assert.AreEqual("https://wsl.tail76535.ts.net/tokdash", BackendUpdater.RouteFor(remoteOnly, null));
        Assert.AreEqual("https://wsl.tail76535.ts.net/tokdash",
            BackendUpdater.RouteFor(remoteOnly, "http://10.0.0.9:55423"), "never an address outside this server");
    }

    [TestMethod]
    public void Step_Labels_Match_The_Contract()
    {
        var root = Doc(out var doc);
        using var _ = doc;
        var want = root.GetProperty("expected").GetProperty("steps").GetProperty("labels").EnumerateArray().Select(l => l.GetString()).ToList();
        CollectionAssert.AreEqual(want, ServerUpdateRules.StepLabels("2.7.9").ToList());
        CollectionAssert.AreEqual(new[] { "done", "done", "done", "now" }, ServerUpdateRules.Steps("ready").ToList(), "ready counts as starting");
        Assert.AreEqual(0, ServerUpdateRules.Steps("preflight").Count);
    }

    [TestMethod]
    public void Server_Update_Strings_Exist_In_Both_Languages()
    {
        var saved = L10n.Current;
        try
        {
            foreach (var language in new[] { AppLanguage.English, AppLanguage.ZhHans })
            {
                L10n.Current = language;
                foreach (UpdateStateKind kind in Enum.GetValues<UpdateStateKind>())
                {
                    var view = ServerUpdateRules.Present(new ServerUpdateState(kind)
                    {
                        Current = "2.7.8", Target = "2.7.9", Status = 401, FailedPhase = "starting", Message = "m",
                        Job = new UpdateJob { Id = "j", Phase = "installing", ToVersion = "2.7.9", Trigger = "cli" },
                    }, "wsl");
                    foreach (var text in new[] { view.Headline, view.Detail, view.Note, view.Action, view.ManualLabel }.Where(t => t is not null))
                        Assert.IsFalse(text!.StartsWith("srvupd_"), $"{language} {kind}: {text}");
                }
            }
        }
        finally { L10n.Current = saved; }
    }

    // MARK: - helpers

    private static readonly JsonSerializerOptions Opts = new() { PropertyNameCaseInsensitive = true };

    private static void AssertView(ServerUpdateState state, ServerUpdateView view, JsonElement want, string where)
    {
        foreach (var p in want.EnumerateObject())
        {
            switch (p.Name)
            {
                case "state": Assert.AreEqual(p.Value.GetString(), ServerUpdateRules.StateName(state.Kind), where); break;
                case "plane": Assert.AreEqual(p.Value.GetString(), state.Plane.ToString().ToLowerInvariant(), where); break;
                case "headline": Assert.AreEqual(p.Value.GetString(), view.Headline, where); break;
                case "action":
                    Assert.AreEqual(p.Value.ValueKind == JsonValueKind.Null ? null : p.Value.GetString(), view.Action, where); break;
                case "detail": Assert.AreEqual(p.Value.GetString(), view.Detail, where); break;
                case "detail_contains":
                    StringAssert.Contains(string.Join(" ", new[] { view.Detail, view.Note }.Where(t => t is not null)), p.Value.GetString(), where);
                    break;
                case "manual_command": Assert.AreEqual(p.Value.GetString(), view.ManualCommand, where); break;
                case "attached": Assert.AreEqual(p.Value.GetBoolean(), state.Attached, where); break;
                case "restarting": Assert.AreEqual(p.Value.GetBoolean(), state.IsRestarting, where); break;
                case "status": Assert.AreEqual(p.Value.GetInt32(), state.Status, where); break;
                case "code": Assert.AreEqual(p.Value.GetString(), state.Code, where); break;
                case "steps":
                    CollectionAssert.AreEqual(p.Value.EnumerateArray().Select(s => s.GetString()).ToList(), view.Steps.ToList(), where); break;
                default: throw new AssertFailedException($"{where}: unasserted key {p.Name}");
            }
        }
    }

    /// <summary>A delay the test releases one step at a time.</summary>
    private sealed class Ticker
    {
        private readonly object _lock = new();
        private TaskCompletionSource _gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private TaskCompletionSource _waiting = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public List<TimeSpan> Delays { get; } = [];

        public Task Delay(TimeSpan d, CancellationToken ct)
        {
            Task gate;
            lock (_lock) { Delays.Add(d); gate = _gate.Task; _waiting.TrySetResult(); }
            return gate.WaitAsync(ct);
        }

        /// <summary>Let the pending delay elapse and wait until the loop is waiting again
        /// (or has ended).</summary>
        public async Task Step()
        {
            Task waitingAgain;
            lock (_lock)
            {
                var gate = _gate;
                _gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
                _waiting = new(TaskCreationOptions.RunContinuationsAsynchronously);
                waitingAgain = _waiting.Task;
                gate.TrySetResult();
            }
            await Task.WhenAny(waitingAgain, Task.Delay(2000));
            await Task.Delay(50); // let a final state write land when the loop ended instead
        }
    }

    internal sealed record Seen(string Line, Dictionary<string, string> Headers, string? Body);

    /// <summary>A Tokdash server's update API, scripted per test.</summary>
    internal sealed class ScriptedServer : HttpMessageHandler
    {
        public const string Token = "local-write-token";
        public const string Session = "s3ss10n";
        public const string Csrf = "pVb1kq0f8m2Zr7xN3cY6tQwE";

        public List<Seen> Requests { get; } = [];
        public string? InstanceId { get; set; }
        public string Capability { get; set; } = "{}";
        public int CapabilityStatus { get; set; } = 200;
        public int StartStatus { get; set; } = 202;
        public string StartBody { get; set; } = "{}";
        public string? StartFailure { get; set; }
        public int EnrollStatus { get; set; } = 200;
        public int? StatusFailure { get; set; }
        public Queue<Func<HttpResponseMessage>> StatusScript { get; } = new();

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            var uri = request.RequestUri!;
            string path = uri.AbsolutePath;
            int at = path.IndexOf("/health", StringComparison.Ordinal);
            if (at < 0) at = path.IndexOf("/api/", StringComparison.Ordinal);
            string local = path[at..] + uri.Query;
            var headers = request.Headers.ToDictionary(h => h.Key, h => string.Join(",", h.Value));
            string? body = request.Content is null ? null : await request.Content.ReadAsStringAsync(ct);
            lock (Requests) Requests.Add(new Seen($"{request.Method.Method} {local}", headers, body));

            switch (local.Split('?')[0])
            {
                case "/health":
                    var id = InstanceId is null ? "" : $",\"instance_id\":\"{InstanceId}\"";
                    return ConnectionProblemTests.Answer(200, $"{{\"status\":\"ok\",\"service\":\"tokdash\",\"version\":\"2.7.8\"{id}}}");
                case "/api/update/capability":
                    return ConnectionProblemTests.Answer(CapabilityStatus, Capability);
                case "/api/csrf-token":
                    return ConnectionProblemTests.Answer(200, $"{{\"token\":\"{Token}\"}}");
                case "/api/update/enroll":
                    if (EnrollStatus != 200) return ConnectionProblemTests.Answer(EnrollStatus, "{\"detail\":\"Invalid or expired pairing code.\"}");
                    var ok = ConnectionProblemTests.Answer(200, Fixture("update-enroll.json"));
                    ok.Headers.Add("Set-Cookie", $"tokdash_update_session={Session}; Path=/; Max-Age=43200; HttpOnly; Secure; SameSite=Lax");
                    return ok;
                case "/api/update/start":
                    if (StartFailure is not null) return ConnectionProblemTests.Respond(StartFailure);
                    return ConnectionProblemTests.Answer(StartStatus, StartBody);
                case "/api/update/status":
                    if (StatusFailure is { } s) return ConnectionProblemTests.Respond($"http_{s}");
                    lock (StatusScript)
                        if (StatusScript.Count > 0) return StatusScript.Dequeue()();
                    return ConnectionProblemTests.Respond("connection_refused");
            }
            return ConnectionProblemTests.Answer(404, "{\"detail\":\"Not Found\"}");
        }
    }
}
