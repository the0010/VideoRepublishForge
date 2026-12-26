"""Compact media rows and a useful empty state for the transcription workspace."""

from pathlib import Path

from PyQt5.QtCore import QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QFontMetrics, QPainter
from PyQt5.QtWidgets import QListWidget, QStyle, QStyledItemDelegate
from qfluentwidgets import isDarkTheme

from gui.components.task_state_badge import STATE_COLORS
from gui.components.workspace_shell import paint_pane_row_background
from gui.design_tokens import PANE_ROW_HEIGHT, PANE_ROW_RADIUS, swiss_colors
from gui.line_icons import LineIcon
from gui.theme_surfaces import apply_control_opacity, control_color


PRESENTATION_ROLE = Qt.UserRole + 1


def state_label(state: str, *, text_task: bool = False, progress=None) -> str:
    """The same task state wording in the list and current-object header."""
    label = {
        "pending": "待转录", "queued": "排队中", "running": "转录中",
        "done": "已完成", "failed": "失败", "stopped": "已停止",
    }.get(state, "待转录")
    if text_task:
        label = {"pending": "待生成字幕", "running": "生成时间中"}.get(state, label)
    if state == "running" and progress is not None:
        label += f" {progress}%"
    return label


class _MediaRowDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, PANE_ROW_HEIGHT + 4)

    def paint(self, painter, option, index):
        colors = swiss_colors()
        painter.save()
        rect = QRectF(option.rect).adjusted(4, 1, -4, -1)
        view = self.parent()
        active = index == view.currentIndex()
        if option.state & QStyle.State_Selected and not active:
            painter.setPen(Qt.NoPen)
            painter.setBrush(control_color(view, role="selected"))
            painter.drawRoundedRect(rect, PANE_ROW_RADIUS, PANE_ROW_RADIUS)
        paint_pane_row_background(
            painter, rect, active=active,
            hovered=bool(option.state & QStyle.State_MouseOver),
            focused=bool(option.state & QStyle.State_HasFocus),
        )
        bounds = option.rect.adjusted(12, 4, -12, -4)
        path = str(index.data(Qt.UserRole) or "")
        data = index.data(PRESENTATION_ROLE) or {}
        state = str(data.get("state") or "pending")
        badge_state = {"running": "running", "done": "completed", "failed": "failed",
                       "stopped": "paused"}.get(state, "neutral")
        status = state_label(state, text_task=bool(data.get("text_task")), progress=data.get("progress"))
        font = QFont(option.font)
        font.setPixelSize(12)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        badge_width = metrics.horizontalAdvance(status) + 20
        badge = QRect(bounds.right() - badge_width, bounds.top() + 1, badge_width, 25)
        foreground, background = STATE_COLORS[badge_state][int(isDarkTheme())]
        painter.setPen(Qt.NoPen)
        painter.setBrush(apply_control_opacity(view, background))
        painter.drawRoundedRect(QRectF(badge), 5, 5)
        painter.setPen(QColor(foreground))
        painter.drawText(badge, Qt.AlignCenter, status)
        icon_rect = QRect(bounds.left(), bounds.top() + 4, 24, 24)
        LineIcon.FILM.render(painter, QRectF(icon_rect), stroke=colors.muted)
        title_rect = QRect(bounds.left() + 36, bounds.top(),
                           max(0, badge.left() - bounds.left() - 48), 27)
        font.setPixelSize(13)
        font.setWeight(QFont.Medium)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        painter.setPen(QColor(colors.text))
        painter.drawText(title_rect, Qt.AlignVCenter,
                         metrics.elidedText(str(data.get("source") or Path(path).name or index.data() or ""), Qt.ElideMiddle, title_rect.width()))
        detail = str(data.get("detail") or "")
        subtitle = detail if state in {"running", "failed", "done"} and detail else str(Path(path).parent)
        subtitle_rect = QRect(title_rect.left(), bounds.top() + 26,
                              max(0, bounds.right() - title_rect.left()), 20)
        font.setPixelSize(12)
        font.setWeight(QFont.Normal)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        painter.setPen(QColor(colors.muted))
        painter.drawText(subtitle_rect, Qt.AlignVCenter,
                         metrics.elidedText(subtitle, Qt.ElideMiddle, subtitle_rect.width()))
        painter.restore()


class TranscriptionInputList(QListWidget):
    filesDropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("transcriptionInputList")
        self.setItemDelegate(_MediaRowDelegate(self))
        self.setFrameShape(QListWidget.NoFrame)
        self.setAcceptDrops(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QListWidget.ScrollPerPixel)
        self.setAccessibleName("转录文件列表")
        self.setAccessibleDescription("支持多选；拖入音视频文件，或使用添加文件按钮。")

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count():
            return
        painter = QPainter(self.viewport())
        colors = swiss_colors()
        center = self.viewport().rect().center()
        if self.viewport().height() >= 160:
            LineIcon.WAVE.render(painter, QRectF(center.x() - 20, center.y() - 66, 40, 40), stroke=colors.accent)
        font = QFont(self.font())
        font.setPixelSize(14)
        painter.setFont(font)
        painter.setPen(QColor(colors.text))
        painter.drawText(QRect(12, center.y() - 20, self.viewport().width() - 24, 28),
                         Qt.AlignCenter, "添加 TXT / SRT 并配对音视频" if self.property("textInputList") else "拖入音频或视频文件")
        painter.end()

    @staticmethod
    def _paths(event):
        return [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]

    def dragEnterEvent(self, event):
        if self._paths(event):
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        paths = self._paths(event)
        if paths:
            self.filesDropped.emit(paths)
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()
