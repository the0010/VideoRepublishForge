using System.ComponentModel;
using Microsoft.UI.Input;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using VideoRepublishForge.Frontend.ViewModels;
using Windows.System;
using Windows.UI.Core;

namespace VideoRepublishForge.Frontend.Controls;

/// <summary>
/// Row template. Editing rules (plan 5.3 / 4.4):
///  - typing writes a draft into the view model (survives container recycling);
///  - Enter commits (Shift+Enter inserts a line break), Esc reverts to the committed text;
///  - losing focus commits;
///  - Enter/Esc are ignored while an IME composition is active, so confirming a composition
///    never commits or reverts by accident.
/// An incoming automatic result can synchronize an untouched focused box, preserving its caret.
/// </summary>
public sealed partial class SubtitleRowControl : UserControl
{
    private SubtitleRowViewModel? _vm;
    private bool _updatingText;
    private bool _composing;

    public SubtitleRowControl()
    {
        InitializeComponent();

        DataContextChanged += OnDataContextChanged;
        Loaded += (_, _) =>
        {
            ColumnLayout.Shared.Changed += OnLayoutChanged;
            ApplyColumns();
        };
        Unloaded += (_, _) => ColumnLayout.Shared.Changed -= OnLayoutChanged;

        TranslationBox.TextChanged += OnTextChanged;
        TranslationBox.LostFocus += OnLostFocus;
        TranslationBox.KeyDown += OnKeyDown;
        TranslationBox.TextCompositionStarted += (_, _) =>
        {
            _composing = true;
            if (_vm is not null) _vm.IsCompositionActive = true;
        };
        TranslationBox.TextCompositionEnded += (_, _) =>
        {
            _composing = false;
            if (_vm is not null) _vm.IsCompositionActive = false;
        };
    }

    private void OnDataContextChanged(FrameworkElement sender, DataContextChangedEventArgs args)
    {
        if (_vm is not null)
        {
            _vm.PropertyChanged -= OnViewModelChanged;
            _vm.IsCompositionActive = false;
        }

        _vm = args.NewValue as SubtitleRowViewModel;
        _composing = false;

        if (_vm is not null)
        {
            _vm.PropertyChanged += OnViewModelChanged;
        }

        Refresh();
    }

    private void OnViewModelChanged(object? sender, PropertyChangedEventArgs e)
    {
        if (_vm is null)
        {
            return;
        }

        switch (e.PropertyName)
        {
            case nameof(SubtitleRowViewModel.DisplayTranslation):
                // Focus alone is not an edit. Sync an untouched focused box so later typing
                // starts from the actual committed value; draft/composition buffers remain local.
                if (TranslationBox.FocusState == FocusState.Unfocused || (!_vm.HasDraft && !_composing))
                {
                    SetBoxText(_vm.DisplayTranslation);
                }

                break;
            case nameof(SubtitleRowViewModel.StateText):
                StateText.Text = _vm.StateText;
                break;
            case nameof(SubtitleRowViewModel.Number):
                IndexText.Text = _vm.Number.ToString();
                break;
            case nameof(SubtitleRowViewModel.Source):
                SourceText.Text = _vm.Source;
                break;
            case nameof(SubtitleRowViewModel.TimeCodeText):
            case nameof(SubtitleRowViewModel.TimeCodeStatusText):
                RefreshTime();
                break;
        }
    }

    private void Refresh()
    {
        if (_vm is null)
        {
            IndexText.Text = string.Empty;
            TimeText.Text = string.Empty;
            SourceText.Text = string.Empty;
            StateText.Text = string.Empty;
            SetBoxText(string.Empty);
            return;
        }

        IndexText.Text = _vm.Number.ToString();
        SourceText.Text = _vm.Source;
        StateText.Text = _vm.StateText;
        RefreshTime();
        SetBoxText(_vm.DisplayTranslation);
        AutomationProperties.SetName(TranslationBox, $"第 {_vm.Number} 行 译文");
        AutomationProperties.SetName(SourceText, $"第 {_vm.Number} 行 原文");
    }

    private void RefreshTime()
    {
        if (_vm is null)
        {
            return;
        }

        TimeText.Text = _vm.TimeCodeText;
        TimeStatusText.Text = _vm.TimeCodeStatusText;
        TimeStatusText.Visibility = _vm.IsTimeCodeInvalid ? Visibility.Visible : Visibility.Collapsed;
    }

    private void SetBoxText(string text)
    {
        // TextBox.Text uses '\r' line breaks; compare in the document's '\n' form.
        var current = TranslationBox.Text.Replace("\r\n", "\n").Replace('\r', '\n');
        if (current == text)
        {
            return;
        }

        _updatingText = true;
        var start = TranslationBox.SelectionStart;
        var length = TranslationBox.SelectionLength;
        TranslationBox.Text = text;
        start = Math.Min(start, TranslationBox.Text.Length);
        TranslationBox.Select(start, Math.Min(length, TranslationBox.Text.Length - start));
        _updatingText = false;
    }

    private void OnTextChanged(object sender, TextChangedEventArgs e)
    {
        if (_updatingText || _vm is null)
        {
            return;
        }

        _vm.SetDraft(TranslationBox.Text);
    }

    private void OnLostFocus(object sender, RoutedEventArgs e)
    {
        Commit();
        if (_vm is not null && !_vm.HasDraft) SetBoxText(_vm.DisplayTranslation);
    }

    private void OnKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (_composing || _vm is null)
        {
            return;
        }

        if (e.Key == VirtualKey.Enter && !IsShiftDown())
        {
            e.Handled = true;
            Commit();
        }
        else if (e.Key == VirtualKey.Escape)
        {
            e.Handled = true;
            _vm.DiscardDraft();
            SetBoxText(_vm.DisplayTranslation);
        }
    }

    private void Commit()
    {
        if (_vm is { HasDraft: true, Owner: not null })
        {
            _vm.Owner.CommitDraft(_vm);
        }
    }

    private static bool IsShiftDown()
    {
        return InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Shift)
            .HasFlag(CoreVirtualKeyStates.Down);
    }

    private void OnLayoutChanged(object? sender, EventArgs e) => ApplyColumns();

    private void ApplyColumns()
    {
        var layout = ColumnLayout.Shared;
        ColIndex.Width = new GridLength(layout.IndexPx);
        ColTime.Width = new GridLength(layout.TimePx);
        ColSource.Width = new GridLength(layout.SourceWeight, GridUnitType.Star);
        ColTranslation.Width = new GridLength(layout.TranslationWeight, GridUnitType.Star);
    }
}
