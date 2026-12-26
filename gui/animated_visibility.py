"""Height transitions for user-controlled disclosure, without fading text."""

from PyQt5.QtCore import QEasingCurve, QObject, QVariantAnimation
from PyQt5.QtWidgets import QWidget


#: Shared by every user-driven disclosure (cards, drawers, settings categories).
DISCLOSURE_DURATION_MS = 200
DISCLOSURE_EASING = QEasingCurve.InOutCubic


class HeightTransition(QObject):
    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.widget = widget
        self.target_visible = not widget.isHidden()
        self._bounds = (widget.minimumHeight(), widget.maximumHeight())
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(DISCLOSURE_DURATION_MS)
        self.animation.setEasingCurve(DISCLOSURE_EASING)
        self.animation.valueChanged.connect(self._resize)
        self.animation.finished.connect(self.finish)

    def _resize(self, height) -> None:
        self.widget.setFixedHeight(int(height))
        self.widget.updateGeometry()

    def _activate_parent_layouts(self) -> None:
        layouts = []
        parent = self.widget.parentWidget()
        while parent is not None:
            if parent.layout() is not None:
                parent.layout().invalidate()
                layouts.append(parent.layout())
            parent = parent.parentWidget()
        # Publish each child's updated minimum before its parent measures it.
        for layout in layouts:
            layout.activate()

    def _natural_height(self) -> int:
        layout = self.widget.layout()
        if layout is not None and layout.hasHeightForWidth():
            height = layout.totalHeightForWidth(self.widget.width())
        else:
            height = self.widget.sizeHint().height()
        parent = self.widget.parentWidget()
        if parent is not None and parent.layout() is not None:
            # Measure the height the enclosing layouts will actually allocate
            # once finish() releases the temporary animation constraints.
            bounds = (self.widget.minimumHeight(), self.widget.maximumHeight())
            self.widget.setMinimumHeight(self._bounds[0])
            self.widget.setMaximumHeight(self._bounds[1])
            self._activate_parent_layouts()
            height = max(height, self.widget.height())
            self.widget.setMinimumHeight(bounds[0])
            self.widget.setMaximumHeight(bounds[1])
        return min(self._bounds[1], max(self._bounds[0], height))

    def set_visible(self, visible: bool, *, animated: bool = True) -> None:
        visible = bool(visible)
        if visible == self.target_visible:
            return
        running = self.animation.state() == self.animation.Running
        if not running:
            self._bounds = (self.widget.minimumHeight(), self.widget.maximumHeight())
        current = 0 if self.widget.isHidden() else self.widget.height()
        self.animation.stop()
        self.target_visible = visible
        parent = self.widget.parentWidget()
        if (not animated or not self.widget.window().isVisible()
                or (parent is not None and not parent.isVisible()) or motion_reduced(self.widget)):
            self.finish()
            return
        self._resize(current)
        self.widget.show()
        # A never-shown conditional section still has its construction width.
        # Lay it out at zero/current height before measuring wrapped content.
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()
        target = self._natural_height() if visible else 0
        self.animation.setStartValue(current)
        self.animation.setEndValue(target)
        self.animation.start()

    def finish(self) -> None:
        self.animation.stop()
        if self.target_visible and self.widget.isVisible():
            # finished follows the final valueChanged in the same event. Let
            # ancestors consume that height before releasing the constraints;
            # otherwise a small host can stay at the penultimate frame's size
            # and clip wrapped content even after the animation has stopped.
            self._resize(self._natural_height())
            self._activate_parent_layouts()
        self.widget.setMinimumHeight(self._bounds[0])
        self.widget.setMaximumHeight(self._bounds[1])
        self.widget.setVisible(self.target_visible)
        # Clear height-for-width caches left by the clipped frames before
        # returning control to the natural layout (especially wrapped labels).
        if self.widget.layout() is not None:
            self.widget.layout().invalidate()
        parent = self.widget.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().invalidate()
        self.widget.updateGeometry()


def motion_reduced(widget: QWidget) -> bool:
    owner = widget
    while owner is not None:
        if owner.property("reduceDisclosureMotion") is not None:
            return bool(owner.property("reduceDisclosureMotion"))
        owner = owner.parentWidget()
    return False


def set_animated_visible(widget: QWidget, visible: bool, *, animated: bool = True) -> None:
    transition = getattr(widget, "_height_transition", None)
    if transition is None:
        transition = widget._height_transition = HeightTransition(widget)
    transition.set_visible(visible, animated=animated)


def set_disclosure_motion(root: QWidget, enabled: bool) -> None:
    root.setProperty("reduceDisclosureMotion", not enabled)
    if not enabled:
        for transition in root.findChildren(HeightTransition):
            transition.finish()
