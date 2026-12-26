using Microsoft.UI.Xaml.Controls;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// A check box that reads and writes like a switch (<see cref="IsOn"/>): the Qt settings use check boxes ("开启", "启用 ...") where earlier pages used switches, and
/// the code behind them only cares about on and off.
/// </summary>
public sealed class ToggleCheckBox : CheckBox
{
    public bool IsOn
    {
        get => IsChecked == true;
        set => IsChecked = value;
    }
}
