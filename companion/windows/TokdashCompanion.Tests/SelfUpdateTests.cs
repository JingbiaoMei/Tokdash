using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.VisualStudio.TestTools.UnitTesting;

namespace TokdashCompanion.Tests;

/// <summary>
/// Companion self-update: signature verification (against the openssl-made vector the
/// release workflow's format is pinned to), asset selection, eligibility, the staged swap,
/// rollback on every failure path, crash recovery, and the Store rule. Pinned to the same
/// cases as <c>SelfUpdateTests.swift</c> on macOS. Nothing here touches the network or the
/// real install: downloads, the relaunch, and the exe version read are seams.
/// </summary>
[TestClass]
public class SelfUpdateTests
{
    private string _temp = "";

    [TestInitialize]
    public void Init()
    {
        _temp = Path.Combine(Path.GetTempPath(), "TokdashSelfUpdateTests", Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(_temp);
        SelfUpdater.StateDirOverride = Path.Combine(_temp, "state");
    }

    [TestCleanup]
    public void Cleanup()
    {
        SelfUpdater.StateDirOverride = null;
        PackagedApp.OverrideForTests(null);
        try { Directory.Delete(_temp, recursive: true); } catch { }
    }

    // Shared test vector (openssl dgst -sha256 -sign, TEST-ONLY key).

    private static (string Key, byte[] Message, byte[] Signature) Vector([CallerFilePath] string source = "")
    {
        string path = Path.GetFullPath(Path.Combine(Path.GetDirectoryName(source)!, "..", "..", "update-signing", "test-vector.json"));
        using var doc = JsonDocument.Parse(File.ReadAllText(path));
        var root = doc.RootElement;
        return (root.GetProperty("public_key_spki_b64").GetString()!,
                Convert.FromBase64String(root.GetProperty("message_b64").GetString()!),
                Convert.FromBase64String(root.GetProperty("signature_der_b64").GetString()!));
    }

    private static string NewKeyPublic(ECDsa key) => Convert.ToBase64String(key.ExportSubjectPublicKeyInfo());

    private static ECDsa NewKey() => ECDsa.Create(ECCurve.NamedCurves.nistP256);

    private static byte[] Sign(ECDsa key, byte[] data) =>
        key.SignData(data, HashAlgorithmName.SHA256, DSASignatureFormat.Rfc3279DerSequence);

    [TestMethod]
    public void Openssl_Signature_Vector_Verifies()
    {
        var v = Vector();
        string file = Path.Combine(_temp, "message.bin");
        File.WriteAllBytes(file, v.Message);
        Assert.IsTrue(UpdateSignature.IsP256PublicKey(v.Key));
        Assert.IsTrue(UpdateSignature.VerifyFile(file, v.Signature, [v.Key]));
        using var other = NewKey();
        Assert.IsTrue(UpdateSignature.VerifyFile(file, v.Signature, [NewKeyPublic(other), v.Key]), "any trusted key may verify (rotation)");
    }

    [TestMethod]
    public void Tampered_File_Signature_Or_Key_Fails()
    {
        var v = Vector();
        string file = Path.Combine(_temp, "message.bin");
        byte[] tampered = (byte[])v.Message.Clone();
        tampered[0] ^= 1;
        File.WriteAllBytes(file, tampered);
        Assert.IsFalse(UpdateSignature.VerifyFile(file, v.Signature, [v.Key]));

        File.WriteAllBytes(file, v.Message);
        byte[] badSig = (byte[])v.Signature.Clone();
        badSig[^1] ^= 1;
        Assert.IsFalse(UpdateSignature.VerifyFile(file, badSig, [v.Key]));
        using var wrong = NewKey();
        Assert.IsFalse(UpdateSignature.VerifyFile(file, v.Signature, [NewKeyPublic(wrong)]));
        Assert.IsFalse(UpdateSignature.VerifyFile(file, v.Signature, []), "no trusted key means nothing verifies");
        Assert.IsFalse(UpdateSignature.VerifyFile(file, [], [v.Key]));
        Assert.IsFalse(UpdateSignature.VerifyFile(file, Enumerable.Repeat((byte)0x30, 200).ToArray(), [v.Key]));
        Assert.IsFalse(UpdateSignature.VerifyFile(file, v.Signature, ["not base64!"]));
    }

    [TestMethod]
    public void Only_P256_Keys_Are_Accepted()
    {
        using var p256 = NewKey();
        using var p384 = ECDsa.Create(ECCurve.NamedCurves.nistP384);
        Assert.IsTrue(UpdateSignature.IsP256PublicKey(NewKeyPublic(p256)));
        Assert.IsFalse(UpdateSignature.IsP256PublicKey(NewKeyPublic(p384)));
        Assert.IsFalse(UpdateSignature.IsP256PublicKey(""));
        Assert.IsFalse(UpdateSignature.IsP256PublicKey(null));
    }

    [TestMethod]
    public void Runtime_Signed_File_Verifies_And_Production_Has_No_Test_Key()
    {
        using var key = NewKey();
        byte[] payload = Enumerable.Range(0, 300_000).Select(i => (byte)(i % 251)).ToArray();
        string file = Path.Combine(_temp, "asset.zip");
        File.WriteAllBytes(file, payload);
        Assert.IsTrue(UpdateSignature.VerifyFile(file, Sign(key, payload), [NewKeyPublic(key)]));
        // The shipped list holds only real keys (or none yet), never the vector's test key.
        Assert.IsFalse(UpdateSignature.TrustedPublicKeys.Contains(Vector().Key));
        Assert.IsTrue(UpdateSignature.TrustedPublicKeys.All(UpdateSignature.IsP256PublicKey));
    }

    // Asset selection.

    private static GitHubReleaseAsset Asset(string name, long size = 70_000_000) => new() { Name = name, Size = size };

    [TestMethod]
    public void SelectAsset_Needs_The_Exact_Platform_Name_And_Its_Signature()
    {
        var signed = new GitHubRelease
        {
            TagName = "companion-v1.2.0",
            Assets =
            [
                Asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg"),
                Asset("Tokdash-Companion-1.2.0-macos-universal-unsigned.dmg.sig", 71),
                Asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip"),
                Asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip.sig", 71),
                Asset("SHA256SUMS", 200),
            ],
        };
        Assert.AreEqual("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip", SelfUpdatePlan.SelectAsset(signed, "1.2.0")?.Name);
        var plain = new GitHubRelease
        {
            TagName = "companion-v1.3.0",
            Assets = [Asset("Tokdash-Companion-1.3.0-windows-x64.zip"), Asset("Tokdash-Companion-1.3.0-windows-x64.zip.sig", 71)],
        };
        Assert.AreEqual("Tokdash-Companion-1.3.0-windows-x64.zip", SelfUpdatePlan.SelectAsset(plain, "1.3.0")?.Name);
        var unsigned = new GitHubRelease { TagName = "companion-v1.1.0", Assets = [Asset("Tokdash-Companion-1.1.0-windows-x64-unsigned.zip")] };
        Assert.IsNull(SelfUpdatePlan.SelectAsset(unsigned, "1.1.0"), "releases before signing are not installable");
        Assert.IsNull(SelfUpdatePlan.SelectAsset(signed, "1.2.1"));
        var lookalike = new GitHubRelease
        {
            TagName = "companion-v1.2.0",
            Assets =
            [
                Asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip.exe"),
                Asset("Tokdash-Companion-1.2.0-windows-x64-unsigned.zip.exe.sig"),
                Asset("..\\Tokdash-Companion-1.2.0-windows-x64.zip"),
                Asset("..\\Tokdash-Companion-1.2.0-windows-x64.zip.sig"),
            ],
        };
        Assert.IsNull(SelfUpdatePlan.SelectAsset(lookalike, "1.2.0"));
        var huge = new GitHubRelease
        {
            TagName = "companion-v1.2.0",
            Assets = [Asset("Tokdash-Companion-1.2.0-windows-x64.zip", SelfUpdatePlan.MaxAssetBytes + 1), Asset("Tokdash-Companion-1.2.0-windows-x64.zip.sig", 71)],
        };
        Assert.IsNull(SelfUpdatePlan.SelectAsset(huge, "1.2.0"));
        Assert.IsNull(SelfUpdatePlan.SelectAsset(signed, "1.2"));
    }

    [TestMethod]
    public void FindRelease_Is_Exact_And_Skips_Drafts()
    {
        var releases = new List<GitHubRelease>
        {
            new() { TagName = "v1.2.0" },
            new() { TagName = "companion-v1.2.0", Draft = true },
            new() { TagName = "companion-v1.2.0", HtmlUrl = "real" },
            new() { TagName = "companion-v1.2.01" },
        };
        Assert.AreEqual("real", SelfUpdatePlan.FindRelease(releases, "1.2.0")?.HtmlUrl);
        Assert.IsNull(SelfUpdatePlan.FindRelease(releases, "1.3.0"));
    }

    [TestMethod]
    public void DownloadUri_Is_Built_From_The_Version_Not_The_Api()
    {
        Assert.AreEqual(
            "https://github.com/JingbiaoMei/Tokdash/releases/download/companion-v1.2.0/Tokdash-Companion-1.2.0-windows-x64-unsigned.zip",
            SelfUpdatePlan.DownloadUri("1.2.0", "Tokdash-Companion-1.2.0-windows-x64-unsigned.zip").AbsoluteUri);
    }

    [TestMethod]
    public void Release_Assets_Decode_Additively()
    {
        const string json = """
        [{"tag_name": "companion-v1.2.0", "assets": [{"name": "a.zip", "size": 12, "browser_download_url": "https://x"}]},
         {"tag_name": "companion-v1.1.0"}]
        """;
        var releases = JsonSerializer.Deserialize<List<GitHubRelease>>(json, new JsonSerializerOptions { PropertyNameCaseInsensitive = true })!;
        Assert.AreEqual("a.zip", releases[0].Assets.Single().Name);
        Assert.AreEqual(12, releases[0].Assets.Single().Size);
        Assert.AreEqual(0, releases[1].Assets.Count);
    }

    // Eligibility.

    [TestMethod]
    public void Evaluate_Blocks_Everything_But_A_Writable_Portable_Copy()
    {
        string portable = Path.Combine(_temp, "portable");
        Directory.CreateDirectory(portable);
        string exe = Path.Combine(portable, "TokdashCompanion.exe");
        File.WriteAllText(exe, "exe");
        Func<string, bool> yes = _ => true;

        Assert.AreEqual(SelfUpdateBlock.StoreManaged, SelfUpdatePlan.Evaluate(true, true, exe, yes), "the Store always wins");
        Assert.AreEqual(SelfUpdateBlock.NotProvisioned, SelfUpdatePlan.Evaluate(false, false, exe, yes));
        Assert.AreEqual(SelfUpdateBlock.None, SelfUpdatePlan.Evaluate(false, true, exe, yes));
        Assert.AreEqual(SelfUpdateBlock.FolderNotWritable, SelfUpdatePlan.Evaluate(false, true, exe, _ => false));
        Assert.AreEqual(SelfUpdateBlock.NotPortableBuild, SelfUpdatePlan.Evaluate(false, true, null, yes));
        Assert.AreEqual(SelfUpdateBlock.NotPortableBuild, SelfUpdatePlan.Evaluate(false, true, Path.Combine(portable, "dotnet.exe"), yes));
        File.WriteAllText(Path.Combine(portable, "TokdashCompanion.dll"), "framework-dependent");
        Assert.AreEqual(SelfUpdateBlock.NotPortableBuild, SelfUpdatePlan.Evaluate(false, true, exe, yes), "dev builds never self-update");
        Assert.IsTrue(SelfUpdatePlan.CanWriteDirectory(portable));
        Assert.IsFalse(SelfUpdatePlan.CanWriteDirectory(Path.Combine(_temp, "missing")));
    }

    [TestMethod]
    public void Store_Build_Never_Offers_Install()
    {
        var store = new CompanionStore(new FakeClient());
        int[] parsed = UpdateChecker.ParseVersion(UpdateChecker.CurrentVersion)!;
        store.Settings.AvailableUpdateVersion = UpdateChecker.VersionString([parsed[0], parsed[1], parsed[2] + 1]);
        store.Settings.SkippedUpdateVersion = null;

        PackagedApp.OverrideForTests(true);
        Assert.AreEqual(SelfUpdateBlock.StoreManaged, store.SelfUpdateBlock);
        Assert.IsFalse(store.CanInstallUpdate);

        store.SetSelfUpdateBlockForTesting(SelfUpdateBlock.None);
        PackagedApp.OverrideForTests(false);
        Assert.IsTrue(store.CanInstallUpdate);
        PackagedApp.OverrideForTests(true);
        Assert.IsFalse(store.CanInstallUpdate, "no update is offered to a Store build at all");
    }

    [TestMethod]
    public void VersionMatches_Is_Exact()
    {
        Assert.IsTrue(SelfUpdatePlan.VersionMatches("1.2.0", "1.2.0"));
        Assert.IsTrue(SelfUpdatePlan.VersionMatches("1.2.0+abc123", "1.2.0"));
        Assert.IsTrue(SelfUpdatePlan.VersionMatches("1.2.0.2", "1.2.0"));
        Assert.IsFalse(SelfUpdatePlan.VersionMatches("1.2.1", "1.2.0"));
        Assert.IsFalse(SelfUpdatePlan.VersionMatches(null, "1.2.0"));
        Assert.IsFalse(SelfUpdatePlan.VersionMatches("1.2", "1.2.0"));
    }

    [TestMethod]
    public void Handoff_Arguments_Are_Strict()
    {
        string token = new('a', 32);
        Assert.AreEqual(123, SelfUpdater.ParseHandoff(["--startup", SelfUpdater.HandoffFlag, "123", token])?.Pid);
        Assert.IsNull(SelfUpdater.ParseHandoff([]));
        Assert.IsNull(SelfUpdater.ParseHandoff([SelfUpdater.HandoffFlag, "123"]));
        Assert.IsNull(SelfUpdater.ParseHandoff([SelfUpdater.HandoffFlag, "-1", token]));
        Assert.IsNull(SelfUpdater.ParseHandoff([SelfUpdater.HandoffFlag, "123", "..\\..\\evil"]));
        Assert.IsNull(SelfUpdater.ParseHandoff([SelfUpdater.HandoffFlag, "123", new string('A', 32)]));
    }

    // Install flow.

    private sealed class FakeDownloader(List<GitHubRelease> releases, Dictionary<string, byte[]> files) : IUpdateDownloader
    {
        public Task<List<GitHubRelease>> FetchReleasesAsync(CancellationToken ct = default) => Task.FromResult(releases);

        public Task DownloadAsync(Uri uri, string destination, long maxBytes, IProgress<double>? progress, CancellationToken ct = default)
        {
            string name = Uri.UnescapeDataString(uri.Segments[^1]);
            if (!files.TryGetValue(name, out var bytes)) throw new SelfUpdateException(SelfUpdateError.Download, "404");
            if (bytes.Length > maxBytes) throw new SelfUpdateException(SelfUpdateError.Download, "too large");
            File.WriteAllBytes(destination, bytes);
            progress?.Report(1.0);
            return Task.CompletedTask;
        }
    }

    private sealed class FakeProcess(bool exited) : IUpdateProcess
    {
        public bool HasExited { get; private set; } = exited;
        public bool Killed { get; private set; }
        public void Kill() { Killed = true; HasExited = true; }
        public bool WaitForExit(int milliseconds) => true;
        public void Dispose() { }
    }

    private const string NewVersion = "1.2.0";
    private const string AssetName = "Tokdash-Companion-1.2.0-windows-x64-unsigned.zip";

    private static byte[] Zip(Dictionary<string, string> entries)
    {
        using var buffer = new MemoryStream();
        using (var archive = new ZipArchive(buffer, ZipArchiveMode.Create, leaveOpen: true))
        {
            foreach (var (name, content) in entries)
            {
                using var writer = new StreamWriter(archive.CreateEntry(name).Open(), Encoding.UTF8);
                writer.Write(content);
            }
        }
        return buffer.ToArray();
    }

    // Windows PowerShell's Compress-Archive (which builds the release ZIP) writes
    // backslash entry names; other zip tools write forward slashes. Both must work.
    private static Dictionary<string, string> NewPayload(char separator = '/') => new()
    {
        ["TokdashCompanion.exe"] = "new exe",
        [$"Assets{separator}tray.ico"] = "new icon",
        ["LICENSE.txt"] = "license",
        ["NEW-IN-1.2.txt"] = "added by the update",
    };

    /// An installed 1.1.0 portable copy, plus a user file the update must not touch.
    private string MakeInstall()
    {
        string dir = Path.Combine(_temp, "install");
        Directory.CreateDirectory(Path.Combine(dir, "Assets"));
        File.WriteAllText(Path.Combine(dir, "TokdashCompanion.exe"), "old exe");
        File.WriteAllText(Path.Combine(dir, "Assets", "tray.ico"), "old icon");
        File.WriteAllText(Path.Combine(dir, "LICENSE.txt"), "license");
        File.WriteAllText(Path.Combine(dir, "user-notes.txt"), "mine");
        return dir;
    }

    private static string Read(string dir, string rel) => File.ReadAllText(Path.Combine(dir, rel));

    private SelfUpdater MakeUpdater(ECDsa key, byte[] zip, byte[]? signature = null, bool withSignatureAsset = true, string fileVersion = NewVersion)
    {
        var assets = new List<GitHubReleaseAsset> { Asset(AssetName, zip.Length) };
        if (withSignatureAsset) assets.Add(Asset(AssetName + ".sig", 71));
        var files = new Dictionary<string, byte[]> { [AssetName] = zip, [AssetName + ".sig"] = signature ?? Sign(key, zip) };
        var releases = new List<GitHubRelease> { new() { TagName = "companion-v" + NewVersion, Assets = assets } };
        return new SelfUpdater(new FakeDownloader(releases, files))
        {
            TrustedKeys = [NewKeyPublic(key)],
            ReadFileVersion = _ => fileVersion,
            HandoffTimeout = TimeSpan.FromMilliseconds(400),
            PollInterval = TimeSpan.FromMilliseconds(20),
        };
    }

    private static Task<SelfUpdateError> ExpectFailure(Func<Task> act) => ExpectFailureCore(act);

    private static async Task<SelfUpdateError> ExpectFailureCore(Func<Task> act)
    {
        try
        {
            await act();
        }
        catch (SelfUpdateException ex)
        {
            return ex.Error;
        }
        Assert.Fail("expected a SelfUpdateException");
        return SelfUpdateError.None;
    }

    [TestMethod]
    [DataRow('/')]
    [DataRow('\\')]
    public async Task Install_Swaps_Every_File_And_Finalizes_After_Handoff(char separator)
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        var updater = MakeUpdater(key, Zip(NewPayload(separator)));
        List<string>? launchArgs = null;
        updater.StartProcess = (path, args) =>
        {
            Assert.AreEqual(exe, path, "the new version starts from the same path (launch at login keeps working)");
            launchArgs = [.. args];
            File.WriteAllText(SelfUpdater.MarkerPath(args[2]), "4242");
            return new FakeProcess(exited: false);
        };
        var phases = new List<SelfUpdatePhase>();
        await updater.InstallAsync(NewVersion, exe, new SyncProgress(s => phases.Add(s.Phase)));

        Assert.AreEqual(SelfUpdater.HandoffFlag, launchArgs![0]);
        Assert.AreEqual(Environment.ProcessId.ToString(), launchArgs[1]);
        Assert.AreEqual("new exe", Read(dir, "TokdashCompanion.exe"));
        Assert.AreEqual("new icon", Read(dir, "Assets/tray.ico"));
        Assert.AreEqual("added by the update", Read(dir, "NEW-IN-1.2.txt"));
        Assert.AreEqual("mine", Read(dir, "user-notes.txt"), "files the release does not ship are left alone");
        Assert.AreEqual("old exe", Read(dir, "TokdashCompanion.exe.tokdash-old"), "the old exe is kept until the new one finalizes");
        CollectionAssert.IsSubsetOf(
            new[] { SelfUpdatePhase.Preparing, SelfUpdatePhase.Downloading, SelfUpdatePhase.Verifying, SelfUpdatePhase.Installing, SelfUpdatePhase.Restarting },
            phases);

        Assert.AreEqual(UpdateRecovery.Finalized, SelfUpdater.RecoverOrFinalize(NewVersion, exe));
        Assert.IsFalse(Directory.EnumerateFiles(dir, "*.tokdash-old", SearchOption.AllDirectories).Any());
        Assert.IsFalse(Directory.Exists(Path.Combine(dir, ".tokdash-update")));
        Assert.IsNull(SelfUpdater.ReadPending());
    }

    [TestMethod]
    public async Task Failed_Relaunch_Restores_Every_File()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        var updater = MakeUpdater(key, Zip(NewPayload()));
        FakeProcess? started = null;
        updater.StartProcess = (_, _) => started = new FakeProcess(exited: false); // never writes the marker

        Assert.AreEqual(SelfUpdateError.Relaunch, await ExpectFailure(() => updater.InstallAsync(NewVersion, exe, null)));
        Assert.IsTrue(started!.Killed, "a new version that never confirmed is stopped");
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public async Task New_Version_That_Exits_Immediately_Is_Rolled_Back()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        var updater = MakeUpdater(key, Zip(NewPayload()));
        updater.StartProcess = (_, _) => new FakeProcess(exited: true);
        Assert.AreEqual(SelfUpdateError.Relaunch, await ExpectFailure(() => updater.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public async Task Swap_Failure_Midway_Restores_Every_File()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        var updater = MakeUpdater(key, Zip(NewPayload()));
        int moves = 0;
        updater.MoveFile = (source, dest) =>
        {
            if (++moves == 4) throw new IOException("simulated sharing violation");
            File.Move(source, dest);
        };
        updater.StartProcess = (_, _) => { Assert.Fail("must not relaunch after a failed swap"); return null; };
        Assert.AreEqual(SelfUpdateError.Folder, await ExpectFailure(() => updater.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public async Task Bad_Signature_Never_Touches_The_Install()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        using var attacker = NewKey();
        byte[] zip = Zip(NewPayload());
        var updater = MakeUpdater(key, zip, signature: Sign(attacker, zip));
        updater.StartProcess = (_, _) => { Assert.Fail("must not relaunch"); return null; };
        Assert.AreEqual(SelfUpdateError.Signature, await ExpectFailure(() => updater.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public async Task Release_Without_Signature_Is_Not_Installable()
    {
        string dir = MakeInstall();
        using var key = NewKey();
        var updater = MakeUpdater(key, Zip(NewPayload()), withSignatureAsset: false);
        Assert.AreEqual(SelfUpdateError.ReleaseUnsigned,
            await ExpectFailure(() => updater.InstallAsync(NewVersion, Path.Combine(dir, "TokdashCompanion.exe"), null)));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public async Task Package_Of_The_Wrong_Version_Or_Shape_Is_Refused()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        using var key = NewKey();
        var wrongVersion = MakeUpdater(key, Zip(NewPayload()), fileVersion: "1.1.0");
        Assert.AreEqual(SelfUpdateError.Package, await ExpectFailure(() => wrongVersion.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);

        var noExe = MakeUpdater(key, Zip(new Dictionary<string, string> { ["README.txt"] = "x" }));
        Assert.AreEqual(SelfUpdateError.Package, await ExpectFailure(() => noExe.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);

        var notZip = MakeUpdater(key, Encoding.UTF8.GetBytes("definitely not a zip"));
        Assert.AreEqual(SelfUpdateError.Package, await ExpectFailure(() => notZip.InstallAsync(NewVersion, exe, null)));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public void Crash_Recovery_Rolls_Back_A_Partial_Swap_When_The_Old_Version_Starts()
    {
        string dir = MakeInstall();
        string exe = Path.Combine(dir, "TokdashCompanion.exe");
        // State after a power cut mid-swap: the icon was swapped and a new file added, the
        // exe (always last) was not.
        File.Move(Path.Combine(dir, "Assets", "tray.ico"), Path.Combine(dir, "Assets", "tray.ico.tokdash-old"));
        File.WriteAllText(Path.Combine(dir, "Assets", "tray.ico"), "new icon");
        File.WriteAllText(Path.Combine(dir, "NEW-IN-1.2.txt"), "added by the update");
        SelfUpdater.WritePending(new PendingUpdate
        {
            Version = NewVersion,
            InstallDir = dir,
            Files = ["Assets" + Path.DirectorySeparatorChar + "tray.ico", "LICENSE.txt", "NEW-IN-1.2.txt", "TokdashCompanion.exe"],
            Existing = ["Assets" + Path.DirectorySeparatorChar + "tray.ico", "LICENSE.txt", "TokdashCompanion.exe"],
        });

        Assert.AreEqual(UpdateRecovery.RolledBack, SelfUpdater.RecoverOrFinalize("1.1.0", exe));
        AssertOriginalInstall(dir);
    }

    [TestMethod]
    public void Recovery_Ignores_Another_Copys_Record()
    {
        string dir = MakeInstall();
        string other = Path.Combine(_temp, "other");
        Directory.CreateDirectory(other);
        SelfUpdater.WritePending(new PendingUpdate { Version = NewVersion, InstallDir = other, Files = ["TokdashCompanion.exe"] });
        Assert.AreEqual(UpdateRecovery.None, SelfUpdater.RecoverOrFinalize("1.1.0", Path.Combine(dir, "TokdashCompanion.exe")));
        Assert.IsNotNull(SelfUpdater.ReadPending(), "kept while that copy exists");
        Directory.Delete(other);
        SelfUpdater.RecoverOrFinalize("1.1.0", Path.Combine(dir, "TokdashCompanion.exe"));
        Assert.IsNull(SelfUpdater.ReadPending(), "dropped once that copy is gone");
    }

    [TestMethod]
    public void Pending_Record_With_Escaping_Paths_Is_Ignored()
    {
        Directory.CreateDirectory(SelfUpdater.StateDir);
        File.WriteAllText(Path.Combine(SelfUpdater.StateDir, "pending.json"),
            """{"version":"1.2.0","installDir":"C:\\x","files":["..\\..\\Windows\\win.ini"],"existing":[]}""");
        Assert.IsNull(SelfUpdater.ReadPending());
    }

    private static void AssertOriginalInstall(string dir)
    {
        Assert.AreEqual("old exe", Read(dir, "TokdashCompanion.exe"));
        Assert.AreEqual("old icon", Read(dir, "Assets/tray.ico"));
        Assert.AreEqual("license", Read(dir, "LICENSE.txt"));
        Assert.AreEqual("mine", Read(dir, "user-notes.txt"));
        Assert.IsFalse(File.Exists(Path.Combine(dir, "NEW-IN-1.2.txt")), "files the update added are removed");
        Assert.IsFalse(Directory.EnumerateFiles(dir, "*.tokdash-old", SearchOption.AllDirectories).Any());
        Assert.IsFalse(Directory.Exists(Path.Combine(dir, ".tokdash-update")));
        Assert.IsNull(SelfUpdater.ReadPending());
    }

    private sealed class SyncProgress(Action<SelfUpdateState> report) : IProgress<SelfUpdateState>
    {
        public void Report(SelfUpdateState value) => report(value);
    }

    // Strings and consent.

    [TestMethod]
    public void Failure_Text_Names_The_Reason_And_That_Nothing_Changed()
    {
        var previous = L10n.Current;
        L10n.Current = AppLanguage.English;
        try
        {
            string text = CompanionStore.SelfUpdateStatusText(new SelfUpdateState(SelfUpdatePhase.Failed, Error: SelfUpdateError.Signature))!;
            StringAssert.Contains(text, L10n.T("self_update_err_signature"));
            StringAssert.Contains(text, "still in place");
            Assert.IsNull(CompanionStore.SelfUpdateStatusText(SelfUpdateState.Idle));
            StringAssert.Contains(CompanionStore.SelfUpdateStatusText(new SelfUpdateState(SelfUpdatePhase.Downloading, 0.42))!, "42%");
        }
        finally
        {
            L10n.Current = previous;
        }
    }

    [TestMethod]
    public void Update_Checks_Are_Opt_In_And_Ignore_The_Old_Default_On_Key()
    {
        // 1.1.0 wrote AutomaticUpdateChecks: true for everyone; that is not consent.
        var legacy = JsonSerializer.Deserialize<CompanionSettings>("""{"AutomaticUpdateChecks": true}""")!;
        Assert.IsFalse(legacy.AutomaticUpdateChecks);
        Assert.IsFalse(new CompanionSettings().AutomaticUpdateChecks);
        var opted = new CompanionSettings { AutomaticUpdateChecks = true };
        string json = JsonSerializer.Serialize(opted);
        StringAssert.Contains(json, "\"UpdateCheckConsent\":true");
        Assert.IsTrue(JsonSerializer.Deserialize<CompanionSettings>(json)!.AutomaticUpdateChecks);
    }
}
