"""Wallpaper blur remains a cached image operation, independent of controls."""

import pytest

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QImage, QPainter

from gui.window_background import WindowBackgroundImage
from gui import window_background as background_module


def _paint(background, width=320, height=180, radius=24, opacity=0, base="white"):
    result = QImage(width, height, QImage.Format_ARGB32)
    result.fill(Qt.transparent)
    painter = QPainter(result)
    background.paint(painter, result.rect(), QColor(base), opacity, radius)
    painter.end()
    return result


def test_frost_removes_wallpaper_detail_caches_and_rebuilds(qapp, tmp_path, monkeypatch):
    source = QImage(320, 180, QImage.Format_ARGB32)
    painter = QPainter(source)
    for x in range(source.width()):
        painter.fillRect(x, 0, 1, source.height(), QColor("white" if x % 8 < 4 else "black"))
    painter.end()
    path = tmp_path / "stripes.png"
    assert source.save(str(path))
    background = WindowBackgroundImage()
    background.load(str(path))
    sharp = _paint(background, radius=0)
    frosted = _paint(background)
    sharp_range = max(sharp.pixelColor(x, 90).red() for x in range(40, 280)) - min(
        sharp.pixelColor(x, 90).red() for x in range(40, 280))
    frost_range = max(frosted.pixelColor(x, 90).red() for x in range(40, 280)) - min(
        frosted.pixelColor(x, 90).red() for x in range(40, 280))
    assert sharp_range == 255
    assert frost_range < 30
    assert frosted.pixelColor(160, 90).alpha() == 255
    cached = background._blurred.cacheKey()
    monkeypatch.setattr("gui.window_background.QImageReader", lambda *args: (_ for _ in ()).throw(
        AssertionError("paint/resize must not read the original file")))
    _paint(background, opacity=70, base="black")
    assert background._blurred.cacheKey() == cached
    assert _paint(background, radius=0) == sharp
    _paint(background, width=640)
    assert background._blurred.cacheKey() != cached
    resized = background._blurred.cacheKey()
    _paint(background, width=640, radius=64)
    assert background._blurred.cacheKey() != resized
    background.load("")
    assert background._blurred.isNull()


def test_frost_extends_edges_and_keeps_transparent_png_on_opaque_base(qapp, tmp_path):
    source = QImage(40, 30, QImage.Format_ARGB32)
    source.fill(QColor("#d12b38"))
    path = tmp_path / "solid.png"
    assert source.save(str(path))
    background = WindowBackgroundImage()
    background.load(str(path))
    result = _paint(background, radius=64)
    center = result.pixelColor(160, 90)
    for x, y in ((0, 0), (319, 0), (0, 179), (319, 179)):
        assert result.pixelColor(x, y) == center
    assert abs(center.red() - 209) <= 2
    source.fill(Qt.transparent)
    assert source.save(str(path))
    background.load(str(path))
    assert _paint(background, radius=64).pixelColor(0, 0) == QColor("white")


@pytest.mark.parametrize("size", [QSize(7680, 4320), QSize(6000, 6000), QSize(2000, 14000)])
def test_wallpaper_requests_bounded_decode_and_releases_old_cache(qapp, tmp_path, monkeypatch, size):
    path = tmp_path / "large-image.png"
    path.touch()
    requests = []

    class Reader:
        def __init__(self, _path):
            self.target = size

        def setAutoTransform(self, value):
            assert value

        def size(self):
            return size

        def setScaledSize(self, target):
            requests.append(target)
            self.target = target

        def read(self):
            result = QImage(self.target, QImage.Format_ARGB32)
            result.fill(QColor("red"))
            return result

    monkeypatch.setattr(background_module, "QImageReader", Reader)
    background = WindowBackgroundImage()
    background.load(str(path))
    assert len(requests) == 1
    actual = background.image.size()
    assert max(actual.width(), actual.height()) <= 3840
    assert actual.width() * actual.height() <= 3840 * 2160
    assert abs(actual.width() / actual.height() - size.width() / size.height()) < .002
    assert background.image.sizeInBytes() <= 3840 * 2160 * 4
    _paint(background)
    assert not background._blurred.isNull()
    background.load("")
    assert not background.is_active
    assert background._blurred.isNull()


def test_real_jpeg_is_decoded_at_display_size_and_keeps_small_images(qapp, tmp_path):
    path = tmp_path / "wallpaper.jpg"
    source = QImage(4000, 2400, QImage.Format_RGB32)
    source.fill(QColor("#d12b38"))
    assert source.save(str(path), "JPEG")
    background = WindowBackgroundImage()
    background.load(str(path))
    assert background.image.width() * background.image.height() <= 3840 * 2160
    assert abs(background.image.width() / background.image.height() - 4000 / 2400) < .002
    small_path = tmp_path / "small.png"
    small = QImage(32, 20, QImage.Format_ARGB32)
    small.fill(Qt.transparent)
    assert small.save(str(small_path))
    background.load(str(small_path))
    assert background.image == small


def test_unknown_header_dimensions_still_bound_retained_pixels(qapp, tmp_path, monkeypatch):
    path = tmp_path / "unknown.png"
    path.touch()

    class Reader:
        def __init__(self, _path):
            pass

        def setAutoTransform(self, _value):
            pass

        def size(self):
            return QSize()

        def read(self):
            result = QImage(4000, 2400, QImage.Format_RGB32)
            result.fill(Qt.blue)
            return result

    monkeypatch.setattr(background_module, "QImageReader", Reader)
    background = WindowBackgroundImage()
    background.load(str(path))
    assert background.image.width() * background.image.height() <= 3840 * 2160


def test_high_bit_depth_wallpaper_is_retained_as_display_pixels(qapp, tmp_path, monkeypatch):
    path = tmp_path / "wide-color.png"
    path.touch()

    class Reader:
        def __init__(self, _path):
            pass

        def setAutoTransform(self, _value):
            pass

        def size(self):
            return QSize(32, 20)

        def read(self):
            result = QImage(32, 20, QImage.Format_RGBA64)
            result.fill(QColor("#d12b38"))
            return result

    monkeypatch.setattr(background_module, "QImageReader", Reader)
    background = WindowBackgroundImage()
    background.load(str(path))
    assert background.image.depth() == 32
    assert background.image.pixelColor(0, 0) == QColor("#d12b38")
