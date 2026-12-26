using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using VideoRepublishForge.Frontend.Infrastructure;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Count of unsaved edits with "撤销" and "保存" (see UnsavedBar.xaml). The page sets <see cref="Count"/>; both buttons are enabled only while
/// there is something to save and <see cref="CanSave"/> is true (for example not while a run is active).
/// </summary>
public sealed partial class UnsavedBar : UserControl
{
    public static readonly DependencyProperty CountProperty = DependencyProperty.Register(
        nameof(Count), typeof(int), typeof(UnsavedBar), new PropertyMetadata(0, (d, _) => ((UnsavedBar)d).Apply()));
    public static readonly DependencyProperty CanSaveProperty = DependencyProperty.Register(
        nameof(CanSave), typeof(bool), typeof(UnsavedBar), new PropertyMetadata(true, (d, _) => ((UnsavedBar)d).Apply()));
    public static readonly DependencyProperty ErrorMessageProperty = DependencyProperty.Register(
        nameof(ErrorMessage), typeof(string), typeof(UnsavedBar), new PropertyMetadata(string.Empty, (d, _) => ((UnsavedBar)d).Apply()));
    public static readonly DependencyProperty NoteProperty = DependencyProperty.Register(
        nameof(Note), typeof(string), typeof(UnsavedBar), new PropertyMetadata(string.Empty, (d, _) => ((UnsavedBar)d).Apply()));

    public UnsavedBar()
    {
        InitializeComponent();
        Apply();
    }

    public event RoutedEventHandler? SaveClick;
    public event RoutedEventHandler? RevertClick;

    /// <summary>How many edits are not saved yet.</summary>
    public int Count { get => (int)GetValue(CountProperty); set => SetValue(CountProperty, value); }

    /// <summary>False while saving is not possible (a run is active, the host is gone).</summary>
    public bool CanSave { get => (bool)GetValue(CanSaveProperty); set => SetValue(CanSaveProperty, value); }

    /// <summary>The reason the last save was refused, named at the field as well; empty when there is none.</summary>
    public string ErrorMessage { get => (string)GetValue(ErrorMessageProperty); set => SetValue(ErrorMessageProperty, value); }

    /// <summary>Replaces the count text while nothing is unsaved (for example "运行中不能修改参数").</summary>
    public string Note { get => (string)GetValue(NoteProperty); set => SetValue(NoteProperty, value); }

    private void Apply()
    {
        var count = Count;
        SummaryText.Text = count == 0 && Note.Length > 0 ? Note : ParamRules.UnsavedText(count);
        SummaryText.Style = (Style)Application.Current.Resources[count > 0 ? "VrfBodyTextStyle" : "VrfMutedTextStyle"];
        SaveButton.IsEnabled = CanSave && count > 0;
        RevertButton.IsEnabled = CanSave && count > 0;
        ErrorText.Text = ErrorMessage;
        ErrorText.Visibility = string.IsNullOrEmpty(ErrorMessage) ? Visibility.Collapsed : Visibility.Visible;
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(SaveButton, count > 0 ? $"保存 {count} 项更改" : "保存");
    }

    private void OnSaveClick(object sender, RoutedEventArgs e) => SaveClick?.Invoke(this, e);
    private void OnRevertClick(object sender, RoutedEventArgs e) => RevertClick?.Invoke(this, e);
}
