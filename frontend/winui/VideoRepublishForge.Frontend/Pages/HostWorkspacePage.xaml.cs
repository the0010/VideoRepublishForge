using System.Text.Json;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Navigation;
using Windows.UI.Text;

namespace VideoRepublishForge.Frontend.Pages;

/// <summary>A paged view of Python-owned synthetic documents; no filesystem or configuration access.</summary>
public sealed partial class HostWorkspacePage : Page
{
    private sealed record Row(string Id, int Number, string Source, string Translation)
    {
        public override string ToString() => $"{Number}　{Source.Replace('\n', ' ')}\n译文：{Translation}";
    }

    private readonly TextBlock _status = new() { Text = "正在连接宿主…", TextWrapping = TextWrapping.Wrap };
    private readonly TextBlock _position = new() { TextWrapping = TextWrapping.Wrap };
    private readonly ComboBox _sizes = new() { Width = 145 };
    private readonly ListView _rows = new() { SelectionMode = ListViewSelectionMode.Single };
    private readonly TextBox _editor = new() { Header = "当前行译文", AcceptsReturn = true, TextWrapping = TextWrapping.Wrap, MinHeight = 88, MaxHeight = 150 };
    private readonly Button _generate = new() { Content = "生成合成文档" };
    private readonly Button _previous = new() { Content = "上一页" };
    private readonly Button _next = new() { Content = "下一页" };
    private readonly Button _commit = new() { Content = "提交当前行" };
    private readonly Button _refresh = new() { Content = "重新获取本页" };
    private readonly Button _simulate = new() { Content = "开始模拟翻译" };
    private readonly Button _cancelTask = new() { Content = "取消模拟任务", IsEnabled = false };
    private readonly TextBlock _taskStatus = new() { Text = "尚无模拟任务。", TextWrapping = TextWrapping.Wrap };
    private readonly Dictionary<(string, string), string> _drafts = new();
    private string? _documentId;
    private long _revision;
    private int _offset;
    private int _total;
    private int _nextOffset;
    private bool _hasMore;
    private readonly Stack<int> _backOffsets = new();
    private bool _busy;
    private bool _settingEditor;
    private Row? _selected;
    private string? _taskId;
    private string? _runId;
    private bool _taskRunning;
    private bool _canCancel;

    public bool HasUnsubmittedDrafts => _drafts.Count > 0;

    public HostWorkspacePage()
    {
        InitializeComponent();
        NavigationCacheMode = NavigationCacheMode.Required;
        var layout = new Grid { Margin = new Thickness(24, 18, 24, 18), RowSpacing = 10 };
        foreach (var height in new[] { GridLength.Auto, GridLength.Auto, GridLength.Auto, new GridLength(1, GridUnitType.Star), GridLength.Auto, GridLength.Auto })
            layout.RowDefinitions.Add(new RowDefinition { Height = height });
        var heading = new Controls.PageHeader
        {
            Title = "字幕翻译（合成会话）", Description = "合成字幕由后台服务管理，关闭后不会保存。",
            HelpText = "合成字幕由 Python 宿主管理。提交成功仅代表当前会话内确认，关闭后不会保存。",
        };
        Place(layout, heading, 0);
        var toolbar = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        foreach (var size in new[] { 1000, 10000, 50000 }) _sizes.Items.Add(size);
        _sizes.SelectedIndex = 0;
        toolbar.Children.Add(_sizes);
        toolbar.Children.Add(_generate);
        Place(layout, toolbar, 1);
        Place(layout, _status, 2);
        Place(layout, _rows, 3);
        Place(layout, _editor, 4);
        var footer = new StackPanel { Spacing = 8 };
        var paging = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        paging.Children.Add(_previous);
        paging.Children.Add(_next);
        paging.Children.Add(_refresh);
        paging.Children.Add(_commit);
        footer.Children.Add(paging);
        footer.Children.Add(_position);
        var tasks = new StackPanel { Spacing = 8 };
        var taskActions = new StackPanel { Orientation = Orientation.Horizontal, Spacing = 8 };
        taskActions.Children.Add(_simulate);
        taskActions.Children.Add(_cancelTask);
        tasks.Children.Add(taskActions);
        tasks.Children.Add(_taskStatus);
        footer.Children.Add(new Expander { Header = "合成任务", HorizontalAlignment = HorizontalAlignment.Stretch, Content = tasks });
        Place(layout, footer, 5);
        Content = layout;
        _generate.Click += async (_, _) => await RunAsync(GenerateAsync);
        _previous.Click += async (_, _) => await RunAsync(async () => { if (_backOffsets.TryPop(out var previous)) _offset = previous; await LoadRowsAsync(); });
        _next.Click += async (_, _) => await RunAsync(async () => { _backOffsets.Push(_offset); _offset = _nextOffset; await LoadRowsAsync(); });
        _refresh.Click += async (_, _) => await RunAsync(LoadRowsAsync);
        _commit.Click += async (_, _) => await RunAsync(CommitAsync);
        _simulate.Click += async (_, _) => await RunAsync(async () =>
        {
            if (_drafts.Count > 0) { _status.Text = "请先提交编辑，再开始模拟翻译。"; return; }
            var task = await App.Bridge!.RequestAsync("translation.simulate", new { document_id = _documentId, expected_revision = _revision }, mutation: true);
            UpdateTask(task);
        });
        _cancelTask.Click += async (_, _) => await RunAsync(async () =>
        {
            var task = await App.Bridge!.RequestAsync("tasks.cancel", new { task_id = _taskId, run_id = _runId }, mutation: true);
            UpdateTask(task);
        });
        _rows.SelectionChanged += (_, _) => SelectRow(_rows.SelectedItem as Row);
        _editor.TextChanged += (_, _) =>
        {
            if (_settingEditor || _selected is null || _documentId is null) return;
            var text = Normalize(_editor.Text);
            var key = (_documentId, _selected.Id);
            if (text == _selected.Translation) _drafts.Remove(key); else _drafts[key] = text;
            _status.Text = _drafts.Count == 0 ? "当前页没有未提交的编辑。" : $"有 {_drafts.Count} 行输入尚未提交；切页后仍保留。";
            UpdateAvailability();
        };
        Loaded += OnLoaded;
        Unloaded += (_, _) =>
        {
            if (App.Bridge is null) return;
            App.Bridge.Disconnected -= OnDisconnected;
            App.Bridge.EventReceived -= OnHostEvent;
        };
        UpdateAvailability();
    }

    private async void OnLoaded(object sender, RoutedEventArgs args)
    {
        if (App.Bridge is null || App.BridgeBootstrap is null) return;
        App.Bridge.Disconnected -= OnDisconnected;
        App.Bridge.Disconnected += OnDisconnected;
        App.Bridge.EventReceived -= OnHostEvent;
        App.Bridge.EventReceived += OnHostEvent;
        if (_documentId is not null)
        {
            await RunAsync(async () =>
            {
                if (_taskId is not null)
                    UpdateTask(await App.Bridge.RequestAsync("tasks.get", new { task_id = _taskId, run_id = _runId }));
            });
            return;
        }
        await RunAsync(async () =>
        {
            var bootstrap = await App.BridgeBootstrap;
            var documents = bootstrap.GetProperty("documents");
            if (documents.GetArrayLength() == 0) { _status.Text = "尚无文档，请生成合成字幕。"; return; }
            _documentId = documents[0].GetProperty("document_id").GetString();
            await LoadRowsAsync();
        });
    }

    private void OnDisconnected(string reason) => DispatcherQueue.TryEnqueue(() =>
    {
        _status.Text = reason;
        UpdateAvailability();
    });

    private void OnHostEvent(JsonElement message)
    {
        if (message.GetProperty("event").GetString() != "tasks.changed") return;
        var payload = message.GetProperty("payload").Clone();
        DispatcherQueue.TryEnqueue(() => UpdateTask(payload));
    }

    private void UpdateTask(JsonElement task)
    {
        if (!task.TryGetProperty("task_id", out var identity)) return;
        _taskId = identity.GetString();
        _runId = task.GetProperty("run_id").GetString();
        var state = task.GetProperty("state").GetString();
        _taskRunning = !task.GetProperty("terminal").GetBoolean();
        _canCancel = task.GetProperty("can_cancel").GetBoolean();
        var label = state switch
        {
            "running" => "运行中", "cancelling" => "取消中", "cancelled" => "已取消",
            "completed" => "已完成", "failed" => "失败", _ => state,
        };
        _taskStatus.Text = $"模拟翻译：{label}，{task.GetProperty("completed").GetInt32()} / {task.GetProperty("total").GetInt32()} 行。";
        if (!_taskRunning) _taskStatus.Text += " 刷新本页以取得最新字幕；未提交输入会保留。";
        UpdateAvailability();
    }

    private async Task GenerateAsync()
    {
        if (_drafts.Count > 0)
        {
            _status.Text = "请先提交当前文档的输入，再生成其他档位；未提交内容已保留。";
            return;
        }
        var summary = await App.Bridge!.RequestAsync("documents.synthetic", new { count = (int)_sizes.SelectedItem }, mutation: true);
        _documentId = summary.GetProperty("document_id").GetString();
        _offset = 0;
        _backOffsets.Clear();
        await LoadRowsAsync();
    }

    private async Task LoadRowsAsync()
    {
        if (_documentId is null) return;
        var selectedId = _selected?.Id;
        var page = await App.Bridge!.RequestAsync("documents.rows", new { document_id = _documentId, offset = _offset, limit = 200 });
        _revision = page.GetProperty("revision").GetInt64();
        _total = page.GetProperty("total").GetInt32();
        var rows = page.GetProperty("rows").EnumerateArray().Select(row => new Row(
            row.GetProperty("row_id").GetString()!, row.GetProperty("number").GetInt32(),
            row.GetProperty("source").GetString()!, row.GetProperty("translation").GetString()!)).ToList();
        _nextOffset = _offset + rows.Count;
        _hasMore = page.GetProperty("has_more").GetBoolean();
        _rows.ItemsSource = rows;
        _rows.SelectedItem = rows.FirstOrDefault(row => row.Id == selectedId) ?? rows.FirstOrDefault();
        _position.Text = $"第 {_offset + 1}–{_offset + rows.Count} 行，共 {_total:N0} 行；文档修订 {_revision}。";
        _status.Text = _drafts.Count == 0 ? "已取得宿主快照。选中一行后编辑译文。" : $"已更新快照；仍保留 {_drafts.Count} 行未提交输入，请核对后提交。";
    }

    private async Task CommitAsync()
    {
        if (_selected is null || _documentId is null) return;
        var rowId = _selected.Id;
        var key = (_documentId, rowId);
        if (!_drafts.TryGetValue(key, out var value)) return;
        // Only a successful host response clears the draft. Revision conflicts leave the text intact.
        await App.Bridge!.RequestAsync("documents.edit", new
        {
            document_id = _documentId, row_id = rowId, expected_revision = _revision,
            field = "translation", value,
        }, mutation: true);
        _drafts.Remove(key);
        await LoadRowsAsync();
        _status.Text = "宿主已确认本次编辑（仅当前合成会话，未写入磁盘）。";
    }

    private void SelectRow(Row? row)
    {
        _selected = row;
        _settingEditor = true;
        _editor.Text = row is null || _documentId is null ? string.Empty
            : _drafts.GetValueOrDefault((_documentId, row.Id), row.Translation);
        _editor.Header = row is null ? "当前行译文" : $"第 {row.Number} 行译文";
        _settingEditor = false;
        UpdateAvailability();
    }

    private async Task RunAsync(Func<Task> operation)
    {
        if (_busy) return;
        _busy = true;
        UpdateAvailability();
        try { await operation(); }
        catch (Exception ex) { _status.Text = $"操作未完成：{ex.Message} 未提交输入已保留。"; }
        finally { _busy = false; UpdateAvailability(); }
    }

    private void UpdateAvailability()
    {
        var connected = App.Bridge?.IsConnected == true && !_busy;
        _generate.IsEnabled = connected && !_taskRunning;
        _previous.IsEnabled = connected && _backOffsets.Count > 0;
        _next.IsEnabled = connected && _hasMore;
        _refresh.IsEnabled = connected && _documentId is not null;
        _commit.IsEnabled = connected && _selected is not null && _documentId is not null && _drafts.ContainsKey((_documentId, _selected.Id));
        _editor.IsReadOnly = _selected is null || !connected;
        _simulate.IsEnabled = connected && _documentId is not null && !_taskRunning;
        _cancelTask.IsEnabled = connected && _taskId is not null && _canCancel;
    }

    private static string Normalize(string value) => value.Replace("\r\n", "\n").Replace('\r', '\n');
    private static void Place(Grid grid, FrameworkElement child, int row) { Grid.SetRow(child, row); grid.Children.Add(child); }
}
