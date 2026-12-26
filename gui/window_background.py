"""In-memory background decoding; the selected original is never copied."""

from __future__ import annotations

import math
import os

from PyQt5.QtCore import QRectF, QSize, Qt
from PyQt5.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap
from PyQt5.QtWidgets import QGraphicsBlurEffect, QGraphicsScene


# Keep a display-sized copy rather than retaining an arbitrarily large original.
# A 32-bit 4K background needs about 32 MiB; no image is enlarged on load.
_MAX_BACKGROUND_EDGE = 3840
_MAX_BACKGROUND_PIXELS = 3840 * 2160


def _decode_size(size: QSize) -> QSize:
    if size.isEmpty():
        return size
    width, height = size.width(), size.height()
    scale = min(1.0, _MAX_BACKGROUND_EDGE / max(width, height),
                math.sqrt(_MAX_BACKGROUND_PIXELS / (width * height)))
    return QSize(max(1, int(width * scale)), max(1, int(height * scale)))


class WindowBackgroundImage:
    def __init__(self):
        self.path = ""
        self.image = QImage()
        self.status = "未选择图片。"
        self._cache_key = None
        self._blurred = QImage()

    @property
    def is_active(self) -> bool:
        return not self.image.isNull()

    def load(self, path: str) -> None:
        """Decode only on explicit load, clearing stale pixels on every failure."""
        self.path = path
        self.image = QImage()
        self._cache_key = None
        self._blurred = QImage()
        if not path:
            self.status = "未选择图片。"
            return
        if not os.path.isfile(path):
            self.status = "图片缺失或无法访问，已回退到透明背景或纯色背景。"
            return
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        original_size = reader.size()
        target_size = _decode_size(original_size)
        if target_size != original_size:
            reader.setScaledSize(target_size)
        image = reader.read()
        if image.isNull():
            self.status = "图片损坏或格式不支持，已回退到透明背景或纯色背景。"
            return
        # Some formats/readers cannot report dimensions before decoding. Also
        # enforce the retained-image bound after EXIF orientation is applied.
        bounded_size = _decode_size(image.size())
        if bounded_size != image.size():
            image = image.scaled(bounded_size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if image.depth() > 32:
            image = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
        self.image = image
        self.status = "图片背景已生效，可调节图片毛玻璃；修改原图后请点“重新读取”。"

    def _cover_source(self, size: QSize) -> QRectF:
        scale = max(size.width() / self.image.width(), size.height() / self.image.height())
        width, height = size.width() / scale, size.height() / scale
        return QRectF((self.image.width() - width) / 2,
                      (self.image.height() - height) / 2, width, height)

    def _frosted_image(self, size: QSize, radius: int) -> QImage:
        """Blur only cached wallpaper pixels, never the widget tree or its text."""
        key = (size.width(), size.height(), radius)
        if key == self._cache_key:
            return self._blurred
        # Bound work and memory for large monitors. Radius is in window logical
        # pixels; the reduced image is smoothly enlarged only after the blur.
        scale = min(1.0, 960 / max(size.width(), size.height()), max(0.25, 4 / radius))
        work = QSize(max(1, round(size.width() * scale)), max(1, round(size.height() * scale)))
        image = QImage(work, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(QRectF(image.rect()), self.image, self._cover_source(size))
        painter.end()
        blur_radius = radius * scale
        pad = math.ceil(blur_radius * 2) + 2
        padded = QImage(work.width() + 2 * pad, work.height() + 2 * pad, image.format())
        padded.fill(Qt.transparent)
        painter = QPainter(padded)
        # Extend edge pixels before blurring to prevent faded/black window edges.
        for sx, sw, tx, tw in ((0, 1, 0, pad), (0, work.width(), pad, work.width()),
                               (work.width() - 1, 1, pad + work.width(), pad)):
            for sy, sh, ty, th in ((0, 1, 0, pad), (0, work.height(), pad, work.height()),
                                   (work.height() - 1, 1, pad + work.height(), pad)):
                painter.drawImage(QRectF(tx, ty, tw, th), image, QRectF(sx, sy, sw, sh))
        painter.end()
        scene = QGraphicsScene()
        item = scene.addPixmap(QPixmap.fromImage(padded))
        effect = QGraphicsBlurEffect()
        effect.setBlurRadius(blur_radius)
        effect.setBlurHints(QGraphicsBlurEffect.QualityHint)
        item.setGraphicsEffect(effect)
        result = QImage(work, image.format())
        result.fill(Qt.transparent)
        painter = QPainter(result)
        scene.render(painter, QRectF(result.rect()), QRectF(pad, pad, work.width(), work.height()))
        painter.end()
        self._cache_key, self._blurred = key, result
        return result

    def paint(self, painter: QPainter, rect, base: QColor, opacity: int, blur_radius: int = 0) -> None:
        # Source guarantees an opaque base even for transparent PNG pixels.
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.fillRect(rect, base)
        if not self.is_active or rect.isEmpty() or opacity >= 100:
            return
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        if blur_radius > 0:
            painter.drawImage(QRectF(rect), self._frosted_image(rect.size(), blur_radius))
        else:
            painter.drawImage(QRectF(rect), self.image, self._cover_source(rect.size()))
        overlay = QColor(base)
        overlay.setAlpha(round(255 * opacity / 100))
        painter.fillRect(rect, overlay)
