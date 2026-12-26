from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile

import pytest

from core.llm.opencode_cli import OpenCodeCLIClient
from subforge_app.components import opencode_cli_install as installer


class Response:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.headers = {"Content-Length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.payload


class Session:
    def __init__(self, metadata, archive):
        self.responses = [Response(json.dumps(metadata).encode()), Response(archive)]
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def package(extra=None, package_name="@opencode/cli-windows-x64"):
    binary = b"synthetic executable fixture"
    package_json = json.dumps({"name": package_name, "version": "2.0.32"}).encode()
    files = [("package/bin/opencode.exe", binary), ("package/package.json", package_json)]
    if extra:
        files.append(extra)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, content in files:
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    archive = output.getvalue()
    metadata = {"name": "@opencode/cli-windows-x64", "version": "2.0.32", "dist": {
        "tarball": "https://registry.npmjs.org/@opencode/cli-windows-x64/-/cli-windows-x64-2.0.32.tgz",
        "integrity": "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode(),
        "unpackedSize": sum(len(content) for _, content in files),
    }}
    return metadata, archive, binary


@pytest.fixture
def paths(tmp_path, monkeypatch):
    target = tmp_path / "component" / "opencode.exe"
    target.parent.mkdir()
    target.write_bytes(b"original CLI")
    monkeypatch.setattr(installer, "OPENCODE_CLI_PATH", target)
    monkeypatch.setattr(installer, "OPENCODE_DOWNLOAD_DIR", tmp_path / "downloads")
    monkeypatch.setattr(installer.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(OpenCodeCLIClient, "version", lambda self, **kwargs: "2.0.32")
    return target


def test_official_install_verifies_sri_identity_then_replaces(paths):
    metadata, archive, binary = package()
    session = Session(metadata, archive)
    assert installer.install_opencode_cli(session=session) == "2.0.32"
    assert paths.read_bytes() == binary
    assert len(session.calls) == 2
    assert all(call[1]["allow_redirects"] is False for call in session.calls)
    assert not list(installer.OPENCODE_DOWNLOAD_DIR.iterdir())
    assert list(paths.parent.iterdir()) == [paths]


@pytest.mark.parametrize("failure", ["digest", "traversal", "identity", "mirror", "no-sri", "size", "version"])
def test_install_failures_preserve_existing_cli_and_remove_staging(paths, monkeypatch, failure):
    metadata, archive, binary = package(
        extra=("../escaped.exe", b"untrusted") if failure == "traversal" else None,
        package_name="wrong" if failure == "identity" else "@opencode/cli-windows-x64")
    if failure == "digest":
        metadata["dist"]["integrity"] = "sha512-" + base64.b64encode(b"x" * 64).decode()
    if failure == "mirror":
        metadata["dist"]["tarball"] = "https://example.test/untrusted.tgz"
    if failure == "no-sri":
        metadata["dist"].pop("integrity")
    if failure == "size":
        metadata["dist"]["unpackedSize"] = 1
    if failure == "version":
        monkeypatch.setattr(OpenCodeCLIClient, "version", lambda self, **kwargs: "2.0.99")
    with pytest.raises(installer.OpenCodeInstallError):
        installer.install_opencode_cli(session=Session(metadata, archive))
    assert paths.read_bytes() == b"original CLI"
    assert not (paths.parent.parent / "escaped.exe").exists()
    if installer.OPENCODE_DOWNLOAD_DIR.exists():
        assert not list(installer.OPENCODE_DOWNLOAD_DIR.iterdir())
    assert list(paths.parent.iterdir()) == [paths]


def test_cancel_during_download_preserves_existing_cli(paths):
    metadata, archive, _ = package()
    cancelled = False

    def progress(message):
        nonlocal cancelled
        if "正在下载" in message:
            cancelled = True

    with pytest.raises(installer.OpenCodeInstallCancelled):
        installer.install_opencode_cli(session=Session(metadata, archive),
                                       stop_checker=lambda: cancelled, on_progress=progress)
    assert paths.read_bytes() == b"original CLI"
    assert not list(installer.OPENCODE_DOWNLOAD_DIR.iterdir())


@pytest.mark.serial
def test_component_card_can_install_in_background(qtbot, monkeypatch, tmp_path):
    from gui.components import opencode_cli_card as gui
    monkeypatch.setattr(gui, "OPENCODE_CLI_PATH", tmp_path / "missing.exe")
    calls = []
    monkeypatch.setattr(gui, "install_opencode_cli", lambda **kwargs: calls.append(kwargs) or "2.0.32")
    card = gui.OpenCodeCLICard()
    qtbot.addWidget(card)
    try:
        card.install_button.click()
        qtbot.waitUntil(lambda: card._worker is None, timeout=5000)
        assert len(calls) == 1
        assert "已就绪 · v2.0.32" in card.contentLabel.text()
        assert card.install_button.text() == "立即安装"
    finally:
        card.shutdown()
