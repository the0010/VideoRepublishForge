using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Contracts;
using VideoRepublishForge.Frontend.Infrastructure;
using VideoRepublishForge.Frontend.ViewModels;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>What a component row asks the page to do.</summary>
public enum ComponentAction { Check, Install, Cancel, RetryOfficial, Fallback, CancelConsent, Import, Reveal, Details }

/// <summary>
/// One compact component row (see ComponentRow.xaml). <see cref="Apply"/> takes the host's item for one component; a selector page applies a
/// different component to the same row when the choice changes. The row sends <see cref="ActionRequested"/> and the two version events; it never
/// talks to the host itself, so a fallback source can only be chosen through the page's one-time decision.
/// </summary>
public sealed partial class ComponentRow : UserControl
{
    private ComponentFacts _facts = new();
    private string _versionSignature = string.Empty;
    private string _versionState = "idle";
    private bool _suppressVersion;

    public ComponentRow()
    {
        InitializeComponent();
        VersionBox.Items.Add(new ChoiceItem(string.Empty, "最新版本"));
        VersionBox.SelectedIndex = 0;
        var iconSize = 16.0;
        ImportButton.Content = new StackPanel
        {
            Orientation = Orientation.Horizontal, Spacing = 6,
            Children = { LineIcon.Create(LineIconKind.Download, iconSize), new TextBlock { Text = "导入", VerticalAlignment = VerticalAlignment.Center } },
        };
        FolderButton.Content = LineIcon.Create(LineIconKind.Folder, iconSize);
        DetailsButton.Content = LineIcon.Create(LineIconKind.Info, iconSize);
    }

    public event Action<ComponentRow, ComponentAction>? ActionRequested;

    /// <summary>The picker is opened for the first time (the page asks the host for the official version history).</summary>
    public event Action<ComponentRow>? VersionsRequested;

    /// <summary>The user chose a version ("" = the latest): the page starts a check of exactly that version.</summary>
    public event Action<ComponentRow, string>? VersionChosen;

    public string ComponentId => _facts.Id;
    public ComponentFacts Facts => _facts;
    public ComponentRowPlan Plan { get; private set; } = ComponentRows.Plan(new ComponentFacts(), connected: false);

    /// <summary>Shows one component. <paramref name="item"/> is the host's view of it.</summary>
    public void Apply(JsonElement item, bool connected)
    {
        var facts = ComponentFacts.From(item);
        var sameComponent = facts.Id == _facts.Id;
        _facts = facts;
        var plan = ComponentRows.Plan(facts, connected);
        Plan = plan;

        if (!sameComponent) IconHost.Content = LineIcon.Create(ComponentRows.IconFor(facts.Id), (double)Application.Current.Resources["VrfIconSizeCard"]);
        NameText.Text = facts.Name;
        ToolTipService.SetToolTip(NameText, facts.Description.Length > 0 ? facts.Description : null);
        Badge.Kind = plan.Badge;
        Badge.Text = plan.BadgeText;
        var versionLine = ComponentRows.VersionLine(facts);
        VersionText.Text = versionLine.Length > 0 ? versionLine : facts.Description;
        ToolTipService.SetToolTip(VersionText, facts.Description.Length > 0 ? facts.Description : null);
        var summary = ComponentRows.SummaryLine(facts);
        SummaryText.Text = summary;
        SummaryText.Visibility = summary.Length > 0 ? Visibility.Visible : Visibility.Collapsed;
        CheckedText.Text = ComponentRows.CheckedText(facts.LastCheckedAt);

        Progress.Visibility = facts.ShowProgress ? Visibility.Visible : Visibility.Collapsed;
        Progress.IsIndeterminate = facts.Indeterminate;
        if (!facts.Indeterminate) Progress.Value = facts.Progress;
        AutomationProperties.SetName(Progress, $"{facts.Name} 进度");

        // The one main button: install / update / repair (accent), cancel, retry or check.
        PrimaryButton.Visibility = plan.Primary == RowPrimary.None ? Visibility.Collapsed : Visibility.Visible;
        PrimaryButton.Content = plan.PrimaryLabel;
        PrimaryButton.IsEnabled = plan.PrimaryEnabled;
        PrimaryButton.Style = plan.PrimaryAccent ? (Style)Application.Current.Resources["VrfAccentButtonStyle"] : null;
        AutomationProperties.SetName(PrimaryButton, $"{plan.PrimaryLabel}：{facts.Name}");
        AutomationProperties.SetName(ImportButton, $"导入离线制品：{facts.Name}");
        AutomationProperties.SetName(FolderButton, $"打开组件目录：{facts.Name}");
        AutomationProperties.SetName(DetailsButton, $"查看组件详情：{facts.Name}");
        ImportButton.IsEnabled = plan.ImportEnabled;
        ToolTipService.SetToolTip(ImportButton, plan.ImportTip);
        FolderButton.Visibility = plan.ShowFolder ? Visibility.Visible : Visibility.Collapsed;

        // The consent banner: the failure, and three buttons side by side.
        Banner.Visibility = plan.ShowConsentBanner ? Visibility.Visible : Visibility.Collapsed;
        if (plan.ShowConsentBanner)
        {
            BannerText.Text = facts.ConsentError.Length > 0
                ? $"官方来源失败：{facts.ConsentError}"
                : "官方来源暂时不可用。";
            FallbackButton.Visibility = plan.ShowFallback ? Visibility.Visible : Visibility.Collapsed;
        }

        ApplyVersions(item.Obj("versions"), facts.RequestedVersion, locked: facts.Busy || facts.AwaitingConsent || !connected, reset: !sameComponent);
    }

    // ---- official version history (the picker in a flyout) ------------------------------------------------------------------------------

    private void ApplyVersions(JsonElement versions, string requested, bool locked, bool reset)
    {
        _versionState = versions.Str("state", "idle");
        var choices = versions.Items("choices");
        var signature = $"{_facts.Id}|{_versionState}|{versions.Bool("latest_only")}|{string.Join(",", choices.Select(c => c.Str("version")))}|{requested}";
        VersionBox.IsEnabled = !locked && _versionState != "loading";
        VersionBox.PlaceholderText = _versionState == "loading" ? "正在读取官方版本…" : string.Empty;
        if (!reset && signature == _versionSignature) return;
        _versionSignature = signature;
        _suppressVersion = true;
        VersionBox.Items.Clear();
        VersionBox.Items.Add(new ChoiceItem(string.Empty, "最新版本"));
        foreach (var choice in choices) VersionBox.Items.Add(new ChoiceItem(choice.Str("version"), choice.Str("label")));
        if (_versionState == "ready" && versions.Bool("latest_only")) VersionBox.Items.Add(new ChoiceItem("__latest_only__", "此来源仅提供最新版本"));
        else if (_versionState == "ready" && choices.Count == 0) VersionBox.Items.Add(new ChoiceItem("__no_history__", "暂无可验证的旧版本"));
        VersionBox.SelectedItem = VersionBox.Items.OfType<ChoiceItem>().FirstOrDefault(c => c.Value == requested) ?? (ChoiceItem)VersionBox.Items[0];
        _suppressVersion = false;
    }

    private void OnVersionOpened(object sender, object e)
    {
        if (_versionState == "idle") VersionsRequested?.Invoke(this);
    }

    private void OnVersionSelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressVersion || VersionBox.SelectedItem is not ChoiceItem choice) return;
        if (choice.Value.StartsWith("__", StringComparison.Ordinal))   // the explanatory entries are not choices
        {
            _suppressVersion = true;
            VersionBox.SelectedIndex = 0;
            _suppressVersion = false;
            return;
        }
        VersionChosen?.Invoke(this, choice.Value);
    }

    // ---- clicks ----------------------------------------------------------------------------------------------------------------------

    private void OnPrimaryClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, Plan.Primary switch
    {
        RowPrimary.Install => ComponentAction.Install,
        RowPrimary.Cancel => ComponentAction.Cancel,
        _ => ComponentAction.Check,
    });

    private void OnImportClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.Import);
    private void OnFolderClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.Reveal);
    private void OnDetailsClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.Details);
    private void OnRetryOfficialClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.RetryOfficial);
    private void OnFallbackClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.Fallback);
    private void OnCancelConsentClick(object sender, RoutedEventArgs e) => ActionRequested?.Invoke(this, ComponentAction.CancelConsent);
}
