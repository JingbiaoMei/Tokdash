using System.IO;

namespace TokdashCompanion;

/// <summary>
/// Companion self-update state, kept apart from the update CHECK (CompanionStore.cs) and from
/// anything about the Tokdash server. The check says a newer companion exists; this installs
/// it, and only when the user clicks Install. Store builds never reach here: the Store owns
/// their updates, and <see cref="SelfUpdateBlock"/> reports StoreManaged.
/// </summary>
public sealed partial class CompanionStore
{
    private SelfUpdateState _selfUpdateState = SelfUpdateState.Idle;
    private SelfUpdateBlock? _selfUpdateBlock;
    private SelfUpdater? _selfUpdater;
    private int _selfUpdateGeneration;

    /// <summary>Raised on the UI thread once the new version has confirmed it started; the
    /// tray host quits so the new process can take the single-instance lock.</summary>
    public event Action? QuitRequested;

    private SelfUpdater Updater => _selfUpdater ??= new SelfUpdater(new GitHubReleasesClient());

    internal void SetSelfUpdaterForTesting(SelfUpdater updater) => _selfUpdater = updater;

    internal void SetSelfUpdateBlockForTesting(SelfUpdateBlock? block)
    {
        _selfUpdateBlock = block;
        OnPropertyChanged(nameof(CanInstallUpdate));
    }

    public SelfUpdateState SelfUpdateState
    {
        get => _selfUpdateState;
        private set
        {
            if (SetProperty(ref _selfUpdateState, value)) OnPropertyChanged(nameof(CanInstallUpdate));
        }
    }

    /// <summary>Why this copy cannot replace itself, or None. Evaluated once per process
    /// (it probes the install folder for write access); the answer cannot change while the
    /// app runs from the same place.</summary>
    public SelfUpdateBlock SelfUpdateBlock => _selfUpdateBlock ??= SelfUpdatePlan.Evaluate(
        PackagedApp.IsPackaged, UpdateSignature.IsProvisioned, Environment.ProcessPath, SelfUpdatePlan.CanWriteDirectory);

    /// <summary>Show Install only when there is a newer version, this copy may replace
    /// itself, and no install is already running.</summary>
    public bool CanInstallUpdate =>
        UpdateAvailableVersion is not null && SelfUpdateBlock == SelfUpdateBlock.None && !SelfUpdateState.InProgress;

    /// <summary>
    /// Download, verify, and install the available version, then ask the host to quit.
    /// Any failure leaves the running version in place and reports why; nothing here is ever
    /// scheduled - the only caller is the Install button.
    /// </summary>
    public async Task InstallUpdateAsync()
    {
        if (!CanInstallUpdate || UpdateAvailableVersion is not { } version) return;
        string? exe = Environment.ProcessPath;
        if (string.IsNullOrEmpty(exe)) return;
        int generation = ++_selfUpdateGeneration;
        // Progress<T> posts to the UI context; a late report must not overwrite the final
        // state, hence the generation and phase guards.
        var progress = new Progress<SelfUpdateState>(state =>
        {
            if (generation == _selfUpdateGeneration && SelfUpdateState.InProgress) SelfUpdateState = state;
        });
        SelfUpdateState = new SelfUpdateState(SelfUpdatePhase.Preparing);
        try
        {
            await Updater.InstallAsync(version, exe, progress);
            SelfUpdateState = new SelfUpdateState(SelfUpdatePhase.Restarting);
            QuitRequested?.Invoke();
        }
        catch (SelfUpdateException ex)
        {
            Diag.Log($"self-update failed: {ex.Error} {ex.Message}");
            SelfUpdateState = new SelfUpdateState(SelfUpdatePhase.Failed, Error: ex.Error);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or OperationCanceledException)
        {
            Diag.Log($"self-update failed: {ex.GetType().Name} {ex.Message}");
            SelfUpdateState = new SelfUpdateState(SelfUpdatePhase.Failed, Error: SelfUpdateError.Download);
        }
    }

    /// <summary>Status line for an install in progress or failed; null while idle.</summary>
    public static string? SelfUpdateStatusText(SelfUpdateState state) => state.Phase switch
    {
        SelfUpdatePhase.Preparing => L10n.T("self_update_preparing"),
        SelfUpdatePhase.Downloading when state.Progress is { } p and > 0 =>
            L10n.T("self_update_downloading_pct", (int)Math.Round(p * 100)),
        SelfUpdatePhase.Downloading => L10n.T("self_update_downloading"),
        SelfUpdatePhase.Verifying => L10n.T("self_update_verifying"),
        SelfUpdatePhase.Installing => L10n.T("self_update_installing"),
        SelfUpdatePhase.Restarting => L10n.T("self_update_restarting"),
        SelfUpdatePhase.Failed => L10n.T("self_update_failed", SelfUpdateErrorText(state.Error)),
        _ => null,
    };

    public static string SelfUpdateErrorText(SelfUpdateError error) => error switch
    {
        SelfUpdateError.ReleaseNotFound => L10n.T("self_update_err_not_found"),
        SelfUpdateError.ReleaseUnsigned => L10n.T("self_update_err_unsigned"),
        SelfUpdateError.Signature => L10n.T("self_update_err_signature"),
        SelfUpdateError.Package => L10n.T("self_update_err_package"),
        SelfUpdateError.Folder => L10n.T("self_update_err_folder"),
        SelfUpdateError.Relaunch => L10n.T("self_update_err_relaunch"),
        _ => L10n.T("self_update_err_download"),
    };

    /// <summary>Caption explaining why Install is not offered, or null when it is (or when
    /// the reason needs no explanation: an unprovisioned build simply keeps the browser link).</summary>
    public static string? SelfUpdateBlockText(SelfUpdateBlock block) => block switch
    {
        SelfUpdateBlock.FolderNotWritable => L10n.T("self_update_block_folder"),
        SelfUpdateBlock.NotPortableBuild => L10n.T("self_update_block_dev"),
        _ => null,
    };
}
