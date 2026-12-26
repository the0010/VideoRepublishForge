using System.Collections.ObjectModel;
using VideoRepublishForge.Frontend.Infrastructure;
using Xunit;

namespace VideoRepublishForge.Tests;

public class ChildPlacementTests
{
    // Models WinUI's logical ownership before the collapsed form has a visual parent.
    private sealed class Child
    {
        public OwnedChildren? Owner { get; set; }
        public object? Parent => null;
    }

    private sealed class OwnedChildren : Collection<Child>
    {
        public int Attachments { get; private set; }

        protected override void InsertItem(int index, Child item)
        {
            if (item.Owner is not null) throw new InvalidOperationException("Element already has an owner");
            base.InsertItem(index, item);
            item.Owner = this;
            Attachments++;
        }

        protected override void RemoveItem(int index)
        {
            this[index].Owner = null;
            base.RemoveItem(index);
        }
    }

    [Fact]
    public void Refreshing_a_hidden_form_does_not_attach_the_status_twice()
    {
        var status = new Child();
        var category = new OwnedChildren { status };
        var tags = new OwnedChildren();
        var title = new OwnedChildren();
        ICollection<Child>[] slots = [category, tags, title];
        Assert.Null(status.Parent);

        for (var refresh = 0; refresh < 3; refresh++)
            ChildPlacement.Move(status, category, slots);

        Assert.Same(category, status.Owner);
        Assert.Single(category);
        Assert.Equal(1, category.Attachments);
        Assert.Empty(tags);
        Assert.Empty(title);
    }

    [Fact]
    public void Switching_suggestions_moves_the_same_status_and_keeps_other_controls()
    {
        var status = new Child();
        var sibling = new Child();
        var category = new OwnedChildren { sibling, status };
        var tags = new OwnedChildren();
        var title = new OwnedChildren();
        ICollection<Child>[] slots = [category, tags, title];

        foreach (var destination in new[] { tags, title, category, tags, category })
        {
            ChildPlacement.Move(status, destination, slots);
            Assert.Same(destination, status.Owner);
            Assert.Equal(1, slots.Sum(slot => slot.Count(child => ReferenceEquals(child, status))));
            Assert.Same(category, sibling.Owner);
        }
        Assert.Equal(new[] { sibling, status }, category);
        Assert.Empty(tags);
        Assert.Empty(title);
    }
}
