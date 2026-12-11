using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace TokdashCompanion;

/// <summary>
/// Detached-signature check for companion update assets.
///
/// Releases are not Authenticode-signed, and a checksum file published next to the asset
/// proves nothing about who published it. Every release asset therefore carries a
/// <c>&lt;asset&gt;.sig</c>: an ECDSA P-256 / SHA-256 signature, DER-encoded exactly as
/// <c>openssl dgst -sha256 -sign</c> writes it, made in the release workflow with a private
/// key held only in a GitHub Actions environment secret. The public half is compiled in
/// below, so an asset swapped on GitHub, on the wire, or on disk fails here. Mirrors
/// <c>SelfUpdate.swift</c> (CryptoKit) on macOS and the one-line installers; the key list is
/// generated into all four by <c>companion/scripts/update_signing.py</c>.
/// </summary>
public static class UpdateSignature
{
    // BEGIN UPDATE-SIGNING KEYS - generated from companion/update-signing/public-keys.pem by companion/scripts/update_signing.py; do not edit by hand.
    public static readonly string[] TrustedPublicKeys =
    [
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE+1RYGuX1L2iEYTh+5heTHIbCA5g3LF8pZ+xs3n3kXWXtv6M/UDmIDg4fWuyOi1JjaxAOUBcMh9ut+JL1AOcbrA==",
    ];
    // END UPDATE-SIGNING KEYS

    /// <summary>No key compiled in means no self-update: the Settings section keeps the
    /// original "View update" link and never offers Install.</summary>
    public static bool IsProvisioned => TrustedPublicKeys.Length > 0;

    /// <summary>A DER ECDSA P-256 signature is at most 72 bytes; anything far outside that
    /// is not a signature and is rejected before any parsing.</summary>
    public const int MaxSignatureBytes = 80;

    /// <summary>DER prefix of a P-256 SubjectPublicKeyInfo carrying an uncompressed point:
    /// SEQUENCE { SEQUENCE { id-ecPublicKey, prime256v1 }, BIT STRING 04 || X || Y }.
    /// Pinning the exact shape means no other curve or key type is ever accepted.</summary>
    private static readonly byte[] P256SpkiPrefix =
        Convert.FromHexString("3059301306072a8648ce3d020106082a8648ce3d03010703420004");

    /// <summary>True when <paramref name="base64"/> is a P-256 SubjectPublicKeyInfo.</summary>
    public static bool IsP256PublicKey(string? base64)
    {
        if (string.IsNullOrWhiteSpace(base64)) return false;
        try
        {
            byte[] der = Convert.FromBase64String(base64.Trim());
            return der.Length == P256SpkiPrefix.Length + 64 && der.AsSpan(0, P256SpkiPrefix.Length).SequenceEqual(P256SpkiPrefix);
        }
        catch (FormatException)
        {
            return false;
        }
    }

    /// <summary>Verify <paramref name="signature"/> over the whole file at
    /// <paramref name="path"/>. Streams the hash, so a large asset is never held in memory.</summary>
    public static bool VerifyFile(string path, byte[] signature, IReadOnlyList<string> trustedKeys)
    {
        if (trustedKeys.Count == 0 || signature.Length is < 8 or > MaxSignatureBytes) return false;
        byte[] digest;
        using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            digest = SHA256.HashData(stream);
        return VerifyDigest(digest, signature, trustedKeys);
    }

    /// <summary>True when any trusted key verifies the signature. Several keys exist only so
    /// a signing key can be rotated without stranding builds that trust the old one.</summary>
    public static bool VerifyDigest(byte[] digest, byte[] signature, IReadOnlyList<string> trustedKeys)
    {
        if (signature.Length is < 8 or > MaxSignatureBytes) return false;
        foreach (string key in trustedKeys)
        {
            if (!IsP256PublicKey(key)) continue;
            try
            {
                using var ecdsa = ECDsa.Create();
                ecdsa.ImportSubjectPublicKeyInfo(Convert.FromBase64String(key.Trim()), out _);
                if (ecdsa.VerifyHash(digest, signature, DSASignatureFormat.Rfc3279DerSequence)) return true;
            }
            catch (CryptographicException)
            {
                // A malformed signature or key is a failed check, never a crash.
            }
        }
        return false;
    }
}

/// <summary>Why this copy cannot install updates itself. <see cref="None"/> means it can.</summary>
public enum SelfUpdateBlock
{
    None,
    /// <summary>Microsoft Store (MSIX) install: the Store owns updates for it.</summary>
    StoreManaged,
    /// <summary>This build carries no update-signing key, so nothing could be verified.</summary>
    NotProvisioned,
    /// <summary>Not the portable single-file build (a development build, say).</summary>
    NotPortableBuild,
    /// <summary>The folder holding the executable is not writable by this user.</summary>
    FolderNotWritable,
}

/// <summary>Pure helpers: which asset to fetch, from where, and whether this copy may
/// replace itself. Pinned to the same cases as <c>SelfUpdate.swift</c>.</summary>
public static class SelfUpdatePlan
{
    public const string ExecutableName = "TokdashCompanion.exe";
    public const string SignatureSuffix = ".sig";
    /// <summary>Generous for a ~70 MB self-contained ZIP, small enough that a runaway or
    /// hostile response cannot fill the disk.</summary>
    public const long MaxAssetBytes = 400L * 1024 * 1024;

    /// <summary>The published release for exactly <paramref name="version"/>, drafts excluded.</summary>
    public static GitHubRelease? FindRelease(IEnumerable<GitHubRelease>? releases, string version)
    {
        if (releases is null || UpdateChecker.ParseVersion(version) is null) return null;
        string tag = UpdateChecker.TagPrefix + version;
        return releases.FirstOrDefault(r => r is not null && !r.Draft && r.TagName.Trim() == tag);
    }

    /// <summary>
    /// The Windows asset for <paramref name="version"/>, or null when the release has none
    /// that is also signed. The name must be exactly
    /// <c>Tokdash-Companion-&lt;version&gt;-windows-x64[-suffix].zip</c> (the suffix is
    /// <c>-unsigned</c> today and may change once Authenticode arrives), its
    /// <c>.sig</c> must be published beside it, and its size must be plausible.
    /// </summary>
    public static (string Name, long Size)? SelectAsset(GitHubRelease? release, string version)
    {
        if (release is null || UpdateChecker.ParseVersion(version) is null) return null;
        var pattern = new Regex(
            "^Tokdash-Companion-" + Regex.Escape(version) + "-windows-x64(-[a-z]+)*\\.zip$",
            RegexOptions.CultureInvariant);
        var names = new HashSet<string>(release.Assets.Select(a => a?.Name ?? ""), StringComparer.Ordinal);
        foreach (var asset in release.Assets.Where(a => a is not null).OrderBy(a => a.Name, StringComparer.Ordinal))
        {
            if (!pattern.IsMatch(asset.Name)) continue;
            if (!names.Contains(asset.Name + SignatureSuffix)) continue;
            if (asset.Size <= 0 || asset.Size > MaxAssetBytes) continue;
            return (asset.Name, asset.Size);
        }
        return null;
    }

    /// <summary>The download URL, built from the parsed version and a name that already
    /// matched <see cref="SelectAsset"/>'s pattern - never from a URL the API returned.</summary>
    public static Uri DownloadUri(string version, string assetName) =>
        new("https://github.com/JingbiaoMei/Tokdash/releases/download/"
            + UpdateChecker.TagPrefix + version + "/" + Uri.EscapeDataString(assetName));

    /// <summary>Decide whether this copy may replace itself. Ordered so the most
    /// fundamental reason wins: a Store install is never self-updated, whatever else holds.</summary>
    public static SelfUpdateBlock Evaluate(bool packaged, bool provisioned, string? exePath, Func<string, bool> canWriteDirectory)
    {
        if (packaged) return SelfUpdateBlock.StoreManaged;
        if (!provisioned) return SelfUpdateBlock.NotProvisioned;
        if (string.IsNullOrEmpty(exePath)
            || !string.Equals(Path.GetFileName(exePath), ExecutableName, StringComparison.OrdinalIgnoreCase))
            return SelfUpdateBlock.NotPortableBuild;
        string? dir = Path.GetDirectoryName(exePath);
        if (string.IsNullOrEmpty(dir)) return SelfUpdateBlock.NotPortableBuild;
        // The portable ZIP is one self-contained file. A framework-dependent build (dotnet
        // run, a Debug bin folder, the test host) ships TokdashCompanion.dll beside it, and
        // replacing that folder from a release ZIP would wreck a developer checkout.
        if (File.Exists(Path.Combine(dir, "TokdashCompanion.dll"))) return SelfUpdateBlock.NotPortableBuild;
        if (!canWriteDirectory(dir)) return SelfUpdateBlock.FolderNotWritable;
        return SelfUpdateBlock.None;
    }

    /// <summary>Probe by creating (and immediately discarding) a file: ACLs, read-only
    /// media, and Controlled Folder Access all surface here, which an attribute check
    /// would miss.</summary>
    public static bool CanWriteDirectory(string dir)
    {
        try
        {
            string probe = Path.Combine(dir, ".tokdash-write-test-" + Guid.NewGuid().ToString("N"));
            using (new FileStream(probe, FileMode.CreateNew, FileAccess.Write, FileShare.None, 1, FileOptions.DeleteOnClose)) { }
            return true;
        }
        catch
        {
            return false;
        }
    }

    /// <summary>True when a file/product version ("1.2.0", "1.2.0+abc", "1.2.0.2") names
    /// exactly <paramref name="expected"/>.</summary>
    public static bool VersionMatches(string? actual, string expected)
    {
        if (string.IsNullOrWhiteSpace(actual)) return false;
        string raw = actual.Trim();
        int plus = raw.IndexOf('+');
        if (plus >= 0) raw = raw[..plus];
        string[] parts = raw.Split('.');
        if (parts.Length < 3) return false;
        int[]? parsed = UpdateChecker.ParseVersion($"{parts[0]}.{parts[1]}.{parts[2]}");
        int[]? want = UpdateChecker.ParseVersion(expected);
        return parsed is not null && want is not null && parsed.SequenceEqual(want);
    }
}

public enum SelfUpdatePhase { Idle, Preparing, Downloading, Verifying, Installing, Restarting, Failed }

public enum SelfUpdateError
{
    None,
    /// <summary>GitHub lists no published release for the offered version.</summary>
    ReleaseNotFound,
    /// <summary>The release has no signed asset for this platform (e.g. it predates signing).</summary>
    ReleaseUnsigned,
    Download,
    /// <summary>The signature did not verify. The download is deleted.</summary>
    Signature,
    /// <summary>The verified archive is not a companion build of the offered version.</summary>
    Package,
    /// <summary>Files could not be replaced; everything was put back.</summary>
    Folder,
    /// <summary>The new version did not start; everything was put back.</summary>
    Relaunch,
}

public sealed record SelfUpdateState(SelfUpdatePhase Phase, double? Progress = null, SelfUpdateError Error = SelfUpdateError.None)
{
    public static readonly SelfUpdateState Idle = new(SelfUpdatePhase.Idle);
    public bool InProgress => Phase is SelfUpdatePhase.Preparing or SelfUpdatePhase.Downloading
        or SelfUpdatePhase.Verifying or SelfUpdatePhase.Installing or SelfUpdatePhase.Restarting;
}

public sealed class SelfUpdateException : Exception
{
    public SelfUpdateError Error { get; }
    public SelfUpdateException(SelfUpdateError error, string? detail = null) : base(detail ?? error.ToString()) => Error = error;
}

/// <summary>The slice of a started process the handoff needs; a seam for tests.</summary>
public interface IUpdateProcess : IDisposable
{
    bool HasExited { get; }
    void Kill();
    bool WaitForExit(int milliseconds);
}

/// <summary>
/// Written before the first file moves and removed once the update is finalized or rolled
/// back. A crash or power cut in between leaves it behind, and the next start of whichever
/// version is now in place uses it to finish the job (<see cref="SelfUpdater.RecoverOrFinalize"/>).
/// </summary>
internal sealed class PendingUpdate
{
    [JsonPropertyName("version")] public string Version { get; set; } = "";
    [JsonPropertyName("installDir")] public string InstallDir { get; set; } = "";
    /// <summary>Payload files, relative to the install dir, in swap order (exe last).</summary>
    [JsonPropertyName("files")] public List<string> Files { get; set; } = [];
    /// <summary>The subset of <see cref="Files"/> that existed before the swap. A file the
    /// update added is deleted on rollback; one it replaced is restored.</summary>
    [JsonPropertyName("existing")] public List<string> Existing { get; set; } = [];
}

public enum UpdateRecovery { None, Finalized, RolledBack }

/// <summary>
/// Download, verify, stage, swap, hand off, and roll back - the portable (ZIP) build only.
///
/// The sequence never leaves the user without a working app:
/// <list type="number">
///   <item>Everything is downloaded and extracted into <c>.tokdash-update</c> inside the
///     install folder (same volume, so every later move is a rename). The signature is
///     checked before the archive is opened, and the extracted exe must report the offered
///     version.</item>
///   <item>A pending record is written, then each payload file is swapped in by renaming the
///     old one to <c>&lt;name&gt;.tokdash-old</c> - legal for the running exe - with the exe
///     moved last. Any failure renames everything back.</item>
///   <item>The new exe is started with <c>--tokdash-update-handoff &lt;pid&gt; &lt;token&gt;</c>.
///     It writes a ready marker, waits for this process to exit, then runs as normal and
///     deletes the <c>.tokdash-old</c> files. If no marker arrives in time, the new process
///     is killed and the old files are renamed back, so the running version stays put.</item>
/// </list>
/// Settings live in %LOCALAPPDATA% and the launch-at-login Run value names the unchanged exe
/// path, so neither is touched. The handoff flag and marker location are a contract between
/// consecutive versions and must not change.
/// </summary>
public sealed class SelfUpdater
{
    public const string HandoffFlag = "--tokdash-update-handoff";
    internal const string StagingDirName = ".tokdash-update";
    internal const string BackupSuffix = ".tokdash-old";
    private const int MaxPayloadFiles = 64;

    /// <summary>Test seam: redirects the per-user state folder (pending record and ready
    /// markers). Null in production.</summary>
    internal static string? StateDirOverride { get; set; }

    public static string StateDir => StateDirOverride ?? Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "TokdashCompanion", "Updates");

    private static string PendingPath => Path.Combine(StateDir, "pending.json");

    internal static string MarkerPath(string token) => Path.Combine(StateDir, "ready-" + token);

    private readonly IUpdateDownloader _downloader;

    public SelfUpdater(IUpdateDownloader downloader) => _downloader = downloader;

    internal IReadOnlyList<string> TrustedKeys { get; set; } = UpdateSignature.TrustedPublicKeys;
    internal Func<string, string?> ReadFileVersion { get; set; } =
        path => FileVersionInfo.GetVersionInfo(path).ProductVersion;
    internal Action<string, string> MoveFile { get; set; } = (source, dest) => File.Move(source, dest);
    internal Func<string, IReadOnlyList<string>, IUpdateProcess?> StartProcess { get; set; } = StartRealProcess;
    internal TimeSpan HandoffTimeout { get; set; } = TimeSpan.FromSeconds(30);
    internal TimeSpan PollInterval { get; set; } = TimeSpan.FromMilliseconds(200);

    /// <summary>
    /// Install <paramref name="version"/> over the copy at <paramref name="exePath"/>.
    /// Returns once the new version has confirmed it started; the caller then quits. Throws
    /// <see cref="SelfUpdateException"/> on any failure, with the original files in place.
    /// </summary>
    public async Task InstallAsync(string version, string exePath, IProgress<SelfUpdateState>? progress, CancellationToken ct = default)
    {
        string installDir = Path.GetDirectoryName(exePath)
            ?? throw new SelfUpdateException(SelfUpdateError.Folder, "no install folder");
        string staging = Path.Combine(installDir, StagingDirName);

        progress?.Report(new SelfUpdateState(SelfUpdatePhase.Preparing));
        List<GitHubRelease> releases;
        try { releases = await _downloader.FetchReleasesAsync(ct); }
        catch (UpdateCheckException ex) { throw new SelfUpdateException(SelfUpdateError.Download, ex.Message); }
        var release = SelfUpdatePlan.FindRelease(releases, version)
            ?? throw new SelfUpdateException(SelfUpdateError.ReleaseNotFound);
        var asset = SelfUpdatePlan.SelectAsset(release, version)
            ?? throw new SelfUpdateException(SelfUpdateError.ReleaseUnsigned);

        try
        {
            ResetStaging(staging);
            string archive = Path.Combine(staging, asset.Name);
            string signature = archive + SelfUpdatePlan.SignatureSuffix;

            progress?.Report(new SelfUpdateState(SelfUpdatePhase.Downloading, 0));
            await _downloader.DownloadAsync(
                SelfUpdatePlan.DownloadUri(version, asset.Name + SelfUpdatePlan.SignatureSuffix),
                signature, UpdateSignature.MaxSignatureBytes, null, ct);
            // Forwarded inline: the caller's IProgress decides which thread renders it.
            IProgress<double>? downloadProgress = progress is null ? null
                : new ForwardProgress<double>(p => progress.Report(new SelfUpdateState(SelfUpdatePhase.Downloading, p)));
            await _downloader.DownloadAsync(
                SelfUpdatePlan.DownloadUri(version, asset.Name), archive, SelfUpdatePlan.MaxAssetBytes,
                downloadProgress, ct);

            progress?.Report(new SelfUpdateState(SelfUpdatePhase.Verifying));
            var keys = TrustedKeys;
            bool verified = await Task.Run(() =>
                UpdateSignature.VerifyFile(archive, File.ReadAllBytes(signature), keys), ct);
            if (!verified) throw new SelfUpdateException(SelfUpdateError.Signature);

            progress?.Report(new SelfUpdateState(SelfUpdatePhase.Installing));
            var (payload, files) = await Task.Run(() => ExtractAndValidate(archive, staging, version), ct);
            File.Delete(archive);

            var pending = PrepareSwap(installDir, files, version);
            WritePending(pending);
            try
            {
                Swap(installDir, payload, pending);
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
            {
                RollBackFiles(installDir, pending, runningExe: null);
                DeletePending();
                TryDeleteDirectory(staging);
                throw new SelfUpdateException(SelfUpdateError.Folder, ex.Message);
            }

            progress?.Report(new SelfUpdateState(SelfUpdatePhase.Restarting));
            string token = Convert.ToHexString(RandomNumberGenerator.GetBytes(16)).ToLowerInvariant();
            if (!await HandoffAsync(exePath, token))
            {
                RollBackFiles(installDir, pending, runningExe: null);
                DeletePending();
                TryDeleteDirectory(staging);
                throw new SelfUpdateException(SelfUpdateError.Relaunch);
            }
            // Success: the new process owns finalization (it deletes the .tokdash-old files
            // once this one has exited, which is the only point they become deletable).
        }
        catch (SelfUpdateException ex) when (ex.Error is SelfUpdateError.Download or SelfUpdateError.Signature
                                             or SelfUpdateError.Package or SelfUpdateError.ReleaseUnsigned)
        {
            TryDeleteDirectory(staging);
            throw;
        }
        catch (OperationCanceledException)
        {
            TryDeleteDirectory(staging);
            throw;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            // Before the swap: nothing in the install folder changed yet.
            TryDeleteDirectory(staging);
            throw new SelfUpdateException(SelfUpdateError.Folder, ex.Message);
        }
    }

    private static void ResetStaging(string staging)
    {
        TryDeleteDirectory(staging);
        var dir = Directory.CreateDirectory(staging);
        try { dir.Attributes |= FileAttributes.Hidden; } catch { }
    }

    /// <summary>
    /// Extract the verified archive and check it is a companion build of exactly
    /// <paramref name="version"/>. Returns the payload folder and its files relative to it,
    /// exe last. <see cref="ZipFile.ExtractToDirectory(string, string)"/> refuses entries
    /// that resolve outside the destination, so a crafted archive cannot write elsewhere -
    /// though by this point the signature has already vouched for it.
    /// </summary>
    internal (string Payload, List<string> Files) ExtractAndValidate(string archive, string staging, string version)
    {
        string payload = Path.Combine(staging, "payload");
        try
        {
            ZipFile.ExtractToDirectory(archive, payload);
        }
        catch (Exception ex) when (ex is InvalidDataException or IOException or UnauthorizedAccessException or NotSupportedException)
        {
            throw new SelfUpdateException(SelfUpdateError.Package, ex.Message);
        }
        var files = Directory.EnumerateFiles(payload, "*", SearchOption.AllDirectories)
            .Select(f => Path.GetRelativePath(payload, f))
            .ToList();
        if (files.Count == 0 || files.Count > MaxPayloadFiles)
            throw new SelfUpdateException(SelfUpdateError.Package, "unexpected file count");
        if (files.Any(f => f.EndsWith(BackupSuffix, StringComparison.OrdinalIgnoreCase)
                           || f.StartsWith(StagingDirName, StringComparison.OrdinalIgnoreCase)
                           || f.StartsWith("..", StringComparison.Ordinal)
                           || Path.IsPathRooted(f)))
            throw new SelfUpdateException(SelfUpdateError.Package, "unexpected file name");
        string? exe = files.FirstOrDefault(f => string.Equals(f, SelfUpdatePlan.ExecutableName, StringComparison.OrdinalIgnoreCase));
        if (exe is null) throw new SelfUpdateException(SelfUpdateError.Package, "no executable");
        string? fileVersion;
        try { fileVersion = ReadFileVersion(Path.Combine(payload, exe)); }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ArgumentException) { fileVersion = null; }
        if (!SelfUpdatePlan.VersionMatches(fileVersion, version))
            throw new SelfUpdateException(SelfUpdateError.Package, $"executable reports {fileVersion ?? "no version"}");
        // The executable moves last: as long as it is still the old one, a crash mid-swap
        // leaves a launchable old app that recovers on its next start.
        files.Remove(exe);
        files.Sort(StringComparer.OrdinalIgnoreCase);
        files.Add(exe);
        return (payload, files);
    }

    /// <summary>Record what exists before anything moves, and clear backup leftovers from an
    /// earlier interrupted attempt so the rollback rule ("a backup exists => restore it")
    /// can only ever see backups this attempt made.</summary>
    internal static PendingUpdate PrepareSwap(string installDir, List<string> files, string version)
    {
        var pending = new PendingUpdate { Version = version, InstallDir = installDir, Files = [.. files] };
        foreach (string rel in files)
        {
            string target = Path.Combine(installDir, rel);
            string backup = target + BackupSuffix;
            if (File.Exists(backup)) File.Delete(backup);
            if (File.Exists(target)) pending.Existing.Add(rel);
        }
        return pending;
    }

    internal void Swap(string installDir, string payload, PendingUpdate pending)
    {
        foreach (string rel in pending.Files)
        {
            string target = Path.Combine(installDir, rel);
            string? parent = Path.GetDirectoryName(target);
            if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
            if (File.Exists(target)) MoveFile(target, target + BackupSuffix);
            MoveFile(Path.Combine(payload, rel), target);
        }
    }

    /// <summary>
    /// Undo a full or partial swap from the pending record alone, so the same rule serves
    /// an in-process failure and recovery after a crash: a file with a backup gets the
    /// backup back; a file the update added is removed; anything else is left alone.
    ///
    /// <paramref name="runningExe"/> is set only for crash recovery, where the running
    /// process is the OLD version at the real exe name: that file is already correct and
    /// cannot be deleted, so a stray backup beside it is the stale one. During an in-process
    /// rollback the running image sits at the backup name instead (it was renamed away),
    /// renaming it back is legal, and null is passed.
    /// </summary>
    internal static void RollBackFiles(string installDir, PendingUpdate pending, string? runningExe)
    {
        for (int i = pending.Files.Count - 1; i >= 0; i--)
        {
            string rel = pending.Files[i];
            string target = Path.Combine(installDir, rel);
            string backup = target + BackupSuffix;
            bool isRunning = runningExe is not null
                && string.Equals(Path.GetFullPath(target), Path.GetFullPath(runningExe), StringComparison.OrdinalIgnoreCase);
            if (isRunning)
            {
                TryDelete(backup);
                continue;
            }
            if (File.Exists(backup))
            {
                if (File.Exists(target)) DeleteWithRetry(target);
                File.Move(backup, target);
            }
            else if (!pending.Existing.Contains(rel, StringComparer.OrdinalIgnoreCase) && File.Exists(target))
            {
                DeleteWithRetry(target);
            }
        }
    }

    private async Task<bool> HandoffAsync(string exePath, string token)
    {
        string marker = MarkerPath(token);
        Directory.CreateDirectory(StateDir);
        TryDelete(marker);
        IUpdateProcess? process;
        try { process = StartProcess(exePath, [HandoffFlag, Environment.ProcessId.ToString(System.Globalization.CultureInfo.InvariantCulture), token]); }
        catch (Exception ex) when (ex is System.ComponentModel.Win32Exception or IOException or InvalidOperationException) { process = null; }
        if (process is null) return false;
        using (process)
        {
            var clock = Stopwatch.StartNew();
            while (clock.Elapsed < HandoffTimeout)
            {
                if (File.Exists(marker))
                {
                    TryDelete(marker);
                    return true;
                }
                if (process.HasExited) break;
                await Task.Delay(PollInterval);
            }
            if (File.Exists(marker))
            {
                TryDelete(marker);
                return true;
            }
            try
            {
                if (!process.HasExited) process.Kill();
                process.WaitForExit(5000);
            }
            catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception) { }
            return false;
        }
    }

    private sealed class ForwardProgress<T>(Action<T> report) : IProgress<T>
    {
        public void Report(T value) => report(value);
    }

    private static IUpdateProcess? StartRealProcess(string exePath, IReadOnlyList<string> args)
    {
        var info = new ProcessStartInfo(exePath) { UseShellExecute = false, WorkingDirectory = Path.GetDirectoryName(exePath) ?? "" };
        foreach (string arg in args) info.ArgumentList.Add(arg);
        var process = Process.Start(info);
        return process is null ? null : new RealProcess(process);
    }

    private sealed class RealProcess(Process process) : IUpdateProcess
    {
        public bool HasExited => process.HasExited;
        public void Kill() => process.Kill(entireProcessTree: true);
        public bool WaitForExit(int milliseconds) => process.WaitForExit(milliseconds);
        public void Dispose() => process.Dispose();
    }

    // Startup side.

    /// <summary>
    /// Parse <c>--tokdash-update-handoff &lt;pid&gt; &lt;token&gt;</c>. The token is the only
    /// thing that reaches a path, and it must be 32 lowercase hex characters.
    /// </summary>
    public static (int Pid, string Token)? ParseHandoff(IReadOnlyList<string> args)
    {
        for (int i = 0; i + 2 < args.Count; i++)
        {
            if (!string.Equals(args[i], HandoffFlag, StringComparison.Ordinal)) continue;
            if (!int.TryParse(args[i + 1], System.Globalization.NumberStyles.None,
                              System.Globalization.CultureInfo.InvariantCulture, out int pid) || pid <= 0) return null;
            string token = args[i + 2];
            if (!Regex.IsMatch(token, "^[0-9a-f]{32}$", RegexOptions.CultureInvariant)) return null;
            return (pid, token);
        }
        return null;
    }

    /// <summary>
    /// New-version side of the handoff, run before the single-instance check: confirm we
    /// started, then wait for the old process to exit so the instance mutex is free.
    /// </summary>
    public static void CompleteHandoff(int oldPid, string token, TimeSpan wait)
    {
        try
        {
            Directory.CreateDirectory(StateDir);
            File.WriteAllText(MarkerPath(token), Environment.ProcessId.ToString(System.Globalization.CultureInfo.InvariantCulture));
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
        try
        {
            using var old = Process.GetProcessById(oldPid);
            // Guard against PID reuse: only wait on a process that is actually the companion.
            if (string.Equals(old.ProcessName, Path.GetFileNameWithoutExtension(SelfUpdatePlan.ExecutableName), StringComparison.OrdinalIgnoreCase))
                old.WaitForExit((int)wait.TotalMilliseconds);
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception) { }
    }

    /// <summary>
    /// Run once per start (after the single-instance check). If a pending record names this
    /// install folder: when the running version is the one it installed, delete the backups;
    /// otherwise the update did not take, so put any swapped files back.
    /// </summary>
    public static UpdateRecovery RecoverOrFinalize(string currentVersion, string? exePath)
    {
        if (string.IsNullOrEmpty(exePath)) return UpdateRecovery.None;
        PendingUpdate? pending = ReadPending();
        if (pending is null) return UpdateRecovery.None;
        string? installDir = Path.GetDirectoryName(exePath);
        if (installDir is null || !SamePath(pending.InstallDir, installDir))
        {
            // Another copy's record. Drop it only once that copy is gone.
            if (!Directory.Exists(pending.InstallDir)) DeletePending();
            return UpdateRecovery.None;
        }
        UpdateRecovery outcome;
        try
        {
            if (SelfUpdatePlan.VersionMatches(currentVersion, pending.Version))
            {
                foreach (string rel in pending.Files)
                    DeleteWithRetry(Path.Combine(installDir, rel + BackupSuffix));
                outcome = UpdateRecovery.Finalized;
            }
            else
            {
                RollBackFiles(installDir, pending, runningExe: exePath);
                outcome = UpdateRecovery.RolledBack;
            }
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            // Leave the record for the next start rather than half-finishing silently.
            Diag.Log($"self-update recovery deferred: {ex.Message}");
            return UpdateRecovery.None;
        }
        TryDeleteDirectory(Path.Combine(installDir, StagingDirName));
        DeletePending();
        return outcome;
    }

    internal static PendingUpdate? ReadPending()
    {
        try
        {
            if (!File.Exists(PendingPath)) return null;
            var pending = JsonSerializer.Deserialize<PendingUpdate>(File.ReadAllText(PendingPath));
            if (pending is null || string.IsNullOrWhiteSpace(pending.InstallDir)) return null;
            // Only plain relative names ever reach a path.
            if (pending.Files.Any(f => string.IsNullOrWhiteSpace(f) || Path.IsPathRooted(f) || f.Contains("..", StringComparison.Ordinal)))
                return null;
            return pending;
        }
        catch (Exception ex) when (ex is IOException or JsonException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    internal static void WritePending(PendingUpdate pending)
    {
        Directory.CreateDirectory(StateDir);
        string temp = PendingPath + ".tmp";
        File.WriteAllText(temp, JsonSerializer.Serialize(pending));
        File.Move(temp, PendingPath, overwrite: true);
    }

    internal static void DeletePending() => TryDelete(PendingPath);

    private static bool SamePath(string a, string b) =>
        string.Equals(Path.GetFullPath(a).TrimEnd(Path.DirectorySeparatorChar),
                      Path.GetFullPath(b).TrimEnd(Path.DirectorySeparatorChar),
                      StringComparison.OrdinalIgnoreCase);

    private static void DeleteWithRetry(string path)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                if (File.Exists(path)) File.Delete(path);
                return;
            }
            catch (Exception ex) when ((ex is IOException or UnauthorizedAccessException) && attempt < 20)
            {
                // The image may still be mapped for a moment after its process exits.
                Thread.Sleep(100);
            }
        }
    }

    private static void TryDelete(string path)
    {
        try { if (File.Exists(path)) File.Delete(path); }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
    }

    private static void TryDeleteDirectory(string path)
    {
        try { if (Directory.Exists(path)) Directory.Delete(path, recursive: true); }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { }
    }
}
