using System.ComponentModel;
using System.Runtime.CompilerServices;

namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>Minimal INotifyPropertyChanged base. Hand written on purpose: no MVVM toolkit dependency in P1.</summary>
public abstract class ObservableBase : INotifyPropertyChanged
{
    public event PropertyChangedEventHandler? PropertyChanged;

    protected void Raise([CallerMemberName] string? propertyName = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(propertyName));
    }

    protected bool Set<T>(ref T field, T value, [CallerMemberName] string? propertyName = null)
    {
        if (EqualityComparer<T>.Default.Equals(field, value))
        {
            return false;
        }

        field = value;
        Raise(propertyName);
        return true;
    }
}
