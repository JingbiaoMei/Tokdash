using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;

namespace TokdashCompanion;

/// <summary>
/// Settings -> Server update (contract §Server update). The section names one server - the
/// one picked here - on every line and on the button. Opening it and picking a server only
/// read (<c>GET /health</c>, <c>GET /api/update/capability</c>); the update itself is the
/// button. The flow lives on <see cref="CompanionStore.ServerUpdate"/>, so a running update
/// keeps being watched after this window closes.
/// </summary>
public partial class SettingsWindow
{
    private bool _serverUpdateWired;
    private List<CompanionServerSettings> _serverUpdateChoices = [];

    private void InitServerUpdate()
    {
        if (Store is null || _serverUpdateWired) return;
        _serverUpdateWired = true;
        var updater = Store.ServerUpdate;
        updater.PropertyChanged += ServerUpdate_PropertyChanged;
        Closed += (_, _) =>
        {
            updater.PropertyChanged -= ServerUpdate_PropertyChanged;
            updater.SettingsClosed();
        };
        PopulateServerUpdatePicker();
        RenderServerUpdate();
    }

    private void PopulateServerUpdatePicker()
    {
        _serverUpdateChoices = Store.Settings.Servers.Where(s => CompanionStore.IsValidBaseURL(s.BaseUrl)).ToList();
        ServerUpdatePicker.SelectionChanged -= ServerUpdatePicker_Changed;
        ServerUpdatePicker.Items.Clear();
        foreach (var server in _serverUpdateChoices) ServerUpdatePicker.Items.Add(server.Label);
        // The server already being updated stays picked; otherwise the first enabled one.
        var current = Store.ServerUpdate.Server;
        int index = current is null ? -1 : _serverUpdateChoices.FindIndex(s => s.Id == current.Id);
        if (index < 0) index = Math.Max(0, _serverUpdateChoices.FindIndex(s => s.Enabled));
        ServerUpdatePicker.SelectedIndex = _serverUpdateChoices.Count > 0 ? index : -1;
        // One configured server needs no menu: the label in every line names it.
        ServerUpdatePicker.Visibility = _serverUpdateChoices.Count > 1 ? Visibility.Visible : Visibility.Collapsed;
        ServerUpdatePicker.SelectionChanged += ServerUpdatePicker_Changed;
        if (_serverUpdateChoices.Count > 0) _ = SelectServerForUpdate(_serverUpdateChoices[ServerUpdatePicker.SelectedIndex]);
    }

    private Task SelectServerForUpdate(CompanionServerSettings server) =>
        Store.ServerUpdate.SelectAsync(server, Store.ActiveRouteFor(server.Id));

    private void ServerUpdatePicker_Changed(object sender, SelectionChangedEventArgs e)
    {
        int i = ServerUpdatePicker.SelectedIndex;
        if (i >= 0 && i < _serverUpdateChoices.Count) _ = SelectServerForUpdate(_serverUpdateChoices[i]);
    }

    private void ServerUpdate_PropertyChanged(object? sender, System.ComponentModel.PropertyChangedEventArgs e) =>
        Dispatcher.BeginInvoke(RenderServerUpdate);

    private static void SetOptionalText(TextBlock block, string? text)
    {
        block.Text = text ?? "";
        block.Visibility = string.IsNullOrEmpty(text) ? Visibility.Collapsed : Visibility.Visible;
    }

    private void RenderServerUpdate()
    {
        if (Store is null || ServerUpdatePanel is null) return;
        var updater = Store.ServerUpdate;
        var view = updater.View;
        ServerUpdateLabel.Text = L10n.T("srvupd_section");
        ServerUpdateCopyBtn.Content = L10n.T("srvupd_copy");
        ServerUpdatePairBtn.Content = L10n.T("srvupd_pair");
        AutomationProperties.SetName(ServerUpdatePicker, L10n.T("srvupd_server"));
        AutomationProperties.SetName(ServerUpdatePairBox, L10n.T("srvupd_pair"));
        AutomationProperties.SetName(ServerUpdateManualBox, view.ManualLabel ?? L10n.T("srvupd_copy"));
        // A running update keeps its server: the menu unlocks when the job ends.
        ServerUpdatePicker.IsEnabled = !updater.State.IsActive;
        ServerUpdateHeadline.Text = view.Headline;
        SetOptionalText(ServerUpdateDetail, view.Detail);
        SetOptionalText(ServerUpdateNote, view.Note);

        ServerUpdateSteps.Children.Clear();
        for (int i = 0; i < view.Steps.Count && i < view.StepLabels.Count; i++)
        {
            string glyph = view.Steps[i] switch { "done" => "✓", "now" => "●", _ => "○" };
            var line = new TextBlock
            {
                Text = $"{glyph}  {view.StepLabels[i]}",
                FontSize = 11,
                FontWeight = view.Steps[i] == "now" ? FontWeights.SemiBold : FontWeights.Normal,
                Margin = new Thickness(0, 0, 0, 1),
            };
            if (view.Steps[i] == "todo") line.SetResourceReference(TextBlock.ForegroundProperty, "SettingsMuted");
            ServerUpdateSteps.Children.Add(line);
        }
        ServerUpdateSteps.Visibility = view.Steps.Count > 0 ? Visibility.Visible : Visibility.Collapsed;

        SetOptionalText(ServerUpdateManualLabel, view.ManualLabel);
        ServerUpdateManualRow.Visibility = view.ManualCommand is null ? Visibility.Collapsed : Visibility.Visible;
        ServerUpdateManualBox.Text = view.ManualCommand ?? "";
        ServerUpdatePairRow.Visibility = view.ShowsPairing ? Visibility.Visible : Visibility.Collapsed;
        ServerUpdateActionBtn.Content = view.Action ?? "";
        ServerUpdateActionBtn.Visibility = view.Action is null ? Visibility.Collapsed : Visibility.Visible;
        ServerUpdateRecheckBtn.Content = L10n.T(updater.State.Kind == UpdateStateKind.Failed ? "srvupd_try_again" : "srvupd_check_again");
        ServerUpdateRecheckBtn.Visibility = view.CanRecheck ? Visibility.Visible : Visibility.Collapsed;
    }

    private async void ServerUpdateAction_Click(object sender, RoutedEventArgs e)
    {
        ServerUpdateActionBtn.IsEnabled = false;
        try { await Store.ServerUpdate.StartAsync(); }
        finally { ServerUpdateActionBtn.IsEnabled = true; }
    }

    private async void ServerUpdatePair_Click(object sender, RoutedEventArgs e)
    {
        // A code is single-use server-side whether or not it was right: never keep it.
        var code = ServerUpdatePairBox.Text;
        ServerUpdatePairBox.Text = "";
        await Store.ServerUpdate.PairAsync(code);
    }

    private async void ServerUpdateRecheck_Click(object sender, RoutedEventArgs e) =>
        await Store.ServerUpdate.RecheckAsync();

    private void ServerUpdateCopy_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            Clipboard.SetText(ServerUpdateManualBox.Text);
            ServerUpdateCopyBtn.Content = L10n.T("srvupd_copied");
        }
        catch (System.Runtime.InteropServices.COMException) { /* clipboard busy: the text stays selectable */ }
    }
}
