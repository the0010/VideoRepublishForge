namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>
/// Rules for the translation page's file list, with no WinUI types so the unit tests can compile it.
/// Opening a file and ticking it are two different things: the list's single selection decides which file the table on the
/// right shows, while the check boxes decide which files a batch action (translate, export, pause, remove ...) applies to.
/// The open file is NOT silently part of the batch: ticking files that do not include it must work.
/// </summary>
internal static class DocumentSelection
{
    /// <summary>
    /// The items a batch action applies to: ticked AND currently shown, in list order. A ticked file that the search or state
    /// filter hides is left out, so the action never touches something the user cannot see in the list.
    /// </summary>
    public static IReadOnlyList<T> BatchTargets<T>(IEnumerable<T> shown, Func<T, bool> isChecked) =>
        shown.Where(isChecked).ToList();

    /// <summary>Select every shown file unless all are already checked, in which case clear only the shown files.</summary>
    public static void ToggleAll<T>(IReadOnlyList<T> shown, Func<T, bool> isChecked, Action<T, bool> setChecked)
    {
        var value = !shown.All(isChecked);
        foreach (var item in shown) setChecked(item, value);
    }

    /// <summary>The line under the file list; it is always shown so the user sees what a batch action will use.</summary>
    public static string Summary(int checkedCount) =>
        checkedCount <= 0 ? "勾选文件后可批量操作" : $"已勾选 {checkedCount} 个文件，批量操作作用于勾选的文件";
}
