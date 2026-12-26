"""Bounded, in-memory online cover previews; no Cookie or token is sent to the image host."""

from __future__ import annotations

import base64
import time
from urllib.parse import urlsplit

MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024
MAX_PREVIEW_BYTES = 128 * 1024
MAX_PREVIEW_PIXELS = 16_000_000


def fetch_thumbnail_preview(url, settings, cancel) -> str:
    """Return a small PNG as base64, honoring the online proxy and a bounded lifetime.

    Redirects are checked individually and credentials are never accepted in a URL. The caller owns
    cancellation; this function changes no domain state and never writes a temporary image to disk.
    """
    import requests
    from PyQt5.QtCore import QByteArray, QBuffer, QIODevice, QSize, Qt
    from PyQt5.QtGui import QImageReader

    deadline = time.monotonic() + 8.0
    proxy = str(getattr(settings, "proxy", "") or "")
    proxies = {"http": proxy, "https": proxy} if proxy else {}
    with requests.Session() as session:
        # A browser login, PO Token, managed Cookie or .netrc credential must not reach the CDN.
        session.trust_env = False
        for _ in range(4):
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("unsupported cover address")
            if cancel.is_set() or time.monotonic() >= deadline:
                return ""
            with session.get(url, stream=True, timeout=(3, 3), proxies=proxies, allow_redirects=False) as response:
                if response.is_redirect:
                    from urllib.parse import urljoin

                    url = urljoin(url, response.headers.get("Location", ""))
                    session.cookies.clear()
                    continue
                response.raise_for_status()
                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > MAX_DOWNLOAD_BYTES:
                    raise ValueError("cover is too large")
                raw = bytearray()
                for chunk in response.iter_content(16 * 1024):
                    if cancel.is_set() or time.monotonic() >= deadline:
                        return ""
                    raw.extend(chunk)
                    if len(raw) > MAX_DOWNLOAD_BYTES:
                        raise ValueError("cover is too large")
                break
        else:
            raise ValueError("too many cover redirects")
    source = QBuffer()
    source.setData(QByteArray(bytes(raw)))
    source.open(QIODevice.ReadOnly)
    reader = QImageReader(source)
    size = reader.size()
    if not size.isValid() or size.width() * size.height() > MAX_PREVIEW_PIXELS:
        raise ValueError("invalid cover dimensions")
    reader.setScaledSize(size.scaled(QSize(256, 144), Qt.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        raise ValueError("cover cannot be decoded")
    # Normalizing to RGB bounds even an incompressible PNG below the bridge's byte budget.
    image = image.convertToFormat(image.Format_RGB888)
    output = QBuffer()
    output.open(QIODevice.WriteOnly)
    if not image.save(output, "PNG"):
        raise ValueError("cover cannot be encoded")
    data = bytes(output.data())
    if len(data) > MAX_PREVIEW_BYTES:
        raise ValueError("cover preview is too large")
    return base64.b64encode(data).decode("ascii")
