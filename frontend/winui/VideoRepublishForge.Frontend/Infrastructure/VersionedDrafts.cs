namespace VideoRepublishForge.Frontend.Infrastructure;

/// <summary>Tracks each edit separately so a late acknowledgement cannot erase newer input.</summary>
internal sealed class VersionedDrafts<TKey> where TKey : notnull
{
    private readonly Dictionary<TKey, (string Value, long Version)> _items = new();
    private long _version;
    public int Count => _items.Count;
    public IEnumerable<TKey> Keys => _items.Keys;
    public bool ContainsKey(TKey key) => _items.ContainsKey(key);
    public string this[TKey key] => _items[key].Value;
    public void Set(TKey key, string value) => _items[key] = (value, ++_version);
    public bool TryGetValue(TKey key, out string value)
    {
        if (_items.TryGetValue(key, out var item)) { value = item.Value; return true; }
        value = string.Empty; return false;
    }
    public long Version(TKey key) => _items.TryGetValue(key, out var item) ? item.Version : 0;
    public bool Acknowledge(TKey key, long version) => Version(key) == version && version != 0 && _items.Remove(key);
    public bool Remove(TKey key) => _items.Remove(key);
}
