"""Install the official, tested OpenCode v2 npm binary without npm/scripts.

The registry's SHA-512 SRI is mandatory. Only the declared executable and npm
package metadata are read from the verified archive; tar paths are never extracted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import platform
import tarfile
import tempfile
import time
from pathlib import Path

import requests

from subforge_app.local_data_paths import OPENCODE_CLI_PATH, OPENCODE_DOWNLOAD_DIR

SUPPORTED_VERSION = "2.0.32"
MAX_METADATA_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_UNPACKED_BYTES = 512 * 1024 * 1024
REGISTRY = "https://registry.npmjs.org"


class OpenCodeInstallError(RuntimeError):
    pass


class OpenCodeInstallCancelled(OpenCodeInstallError):
    pass


def install_opencode_cli(*, stop_checker=None, on_progress=None, session=None) -> str:
    from core.llm.opencode_cli import OpenCodeCLIClient
    from core.llm.types import APIError, TranslationStoppedError

    machine = platform.machine().lower()
    if os.name != "nt" or machine not in {"amd64", "x86_64", "arm64", "aarch64"}:
        raise OpenCodeInstallError("自动安装支持 Windows x64 / ARM64。")
    architecture = "arm64" if machine in {"arm64", "aarch64"} else "x64"
    package = f"@opencode/cli-windows-{architecture}"
    tarball_url = f"{REGISTRY}/{package}/-/cli-windows-{architecture}-{SUPPORTED_VERSION}.tgz"
    deadline = time.monotonic() + 600

    def check():
        if stop_checker and stop_checker():
            raise OpenCodeInstallCancelled("OpenCode CLI 安装已取消。")
        if time.monotonic() >= deadline:
            raise OpenCodeInstallError("OpenCode CLI 下载超时，请重试。")

    def progress(message):
        if on_progress:
            on_progress(message)

    def response_chunks(response, limit):
        count = 0
        expected = response.headers.get("Content-Length")
        if expected and (not expected.isdigit() or int(expected) > limit):
            raise OpenCodeInstallError("官方下载大小无效或超过上限。")
        for chunk in response.iter_content(256 * 1024):
            check()
            count += len(chunk)
            if count > limit:
                raise OpenCodeInstallError("官方下载超过大小上限。")
            yield chunk
        check()
        if expected and count != int(expected):
            raise OpenCodeInstallError("官方下载不完整。")

    owns_session = session is None
    session = session or requests.Session()
    archive_path = None
    staged_path = None
    try:
        check()
        progress("正在读取官方发布信息")
        with session.get(f"{REGISTRY}/{package.replace('/', '%2f')}/{SUPPORTED_VERSION}",
                         stream=True, timeout=(10, 5), allow_redirects=False,
                         headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200:
                raise OpenCodeInstallError(f"无法读取官方发布信息（HTTP {response.status_code}）。")
            metadata = json.loads(b"".join(response_chunks(response, MAX_METADATA_BYTES)))
        if not isinstance(metadata, dict) or metadata.get("name") != package or metadata.get("version") != SUPPORTED_VERSION:
            raise OpenCodeInstallError("官方发布信息与请求版本不符。")
        distribution = metadata.get("dist", {})
        if not isinstance(distribution, dict):
            raise OpenCodeInstallError("官方发布信息格式无效。")
        integrity = distribution.get("integrity", "")
        if distribution.get("tarball") != tarball_url or not isinstance(integrity, str) or not integrity.startswith("sha512-"):
            raise OpenCodeInstallError("官方发布缺少有效的 SHA-512 校验信息。")
        try:
            expected_digest = base64.b64decode(integrity[7:], validate=True)
        except ValueError as error:
            raise OpenCodeInstallError("官方 SHA-512 格式无效。") from error
        if len(expected_digest) != 64:
            raise OpenCodeInstallError("官方 SHA-512 长度无效。")
        unpacked_size = distribution.get("unpackedSize")
        if isinstance(unpacked_size, bool) or not isinstance(unpacked_size, int) or not 0 < unpacked_size <= MAX_UNPACKED_BYTES:
            raise OpenCodeInstallError("官方发布缺少有效的解包大小。")
        OPENCODE_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=OPENCODE_DOWNLOAD_DIR, suffix=".tgz", delete=False) as archive:
            archive_path = Path(archive.name)
            digest = hashlib.sha512()
            downloaded = 0
            with session.get(tarball_url, stream=True, timeout=(10, 5), allow_redirects=False,
                             headers={"Accept-Encoding": "identity"}) as response:
                if response.status_code != 200:
                    raise OpenCodeInstallError(f"官方下载失败（HTTP {response.status_code}）。")
                for chunk in response_chunks(response, MAX_ARCHIVE_BYTES):
                    archive.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    progress(f"正在下载 CLI · {downloaded // (1024 * 1024)} MB")
        if not hmac.compare_digest(digest.digest(), expected_digest):
            raise OpenCodeInstallError("官方下载 SHA-512 校验失败，未安装。")
        check()
        progress("校验通过，正在安装")
        OPENCODE_CLI_PATH.parent.mkdir(parents=True, exist_ok=True)
        package_info = None
        seen = set()
        total_size = 0
        with tarfile.open(archive_path, mode="r|gz") as archive:
            for member in archive:
                check()
                if member.name in seen or len(seen) >= 8:
                    raise OpenCodeInstallError("官方包包含重复或过多文件。")
                seen.add(member.name)
                if member.isdir() and member.name.rstrip("/") in {"package", "package/bin"}:
                    continue
                if not member.isfile() or member.name not in {"package/bin/opencode.exe", "package/package.json"}:
                    raise OpenCodeInstallError("官方包布局不受支持，未安装。")
                total_size += member.size
                if not 0 < member.size <= MAX_UNPACKED_BYTES or total_size > unpacked_size:
                    raise OpenCodeInstallError("官方包解包大小不符。")
                stream = archive.extractfile(member)
                if stream is None:
                    raise OpenCodeInstallError("官方包文件缺失。")
                with stream:
                    if member.name == "package/package.json":
                        if member.size > MAX_METADATA_BYTES:
                            raise OpenCodeInstallError("包元数据过大。")
                        package_info = json.loads(stream.read())
                    else:
                        with tempfile.NamedTemporaryFile(dir=OPENCODE_CLI_PATH.parent, suffix=".exe", delete=False) as executable:
                            staged_path = Path(executable.name)
                            while chunk := stream.read(256 * 1024):
                                check()
                                executable.write(chunk)
                            executable.flush()
                            os.fsync(executable.fileno())
        if total_size != unpacked_size or staged_path is None or not isinstance(package_info, dict):
            raise OpenCodeInstallError("官方包不完整。")
        if package_info.get("name") != package or package_info.get("version") != SUPPORTED_VERSION:
            raise OpenCodeInstallError("官方包身份与发布信息不符。")
        client = OpenCodeCLIClient(str(staged_path))
        try:
            version = client.version(stop_checker=stop_checker)
        finally:
            client.close()
        if version != SUPPORTED_VERSION:
            raise OpenCodeInstallError("CLI 版本检测与发布版本不符。")
        check()
        os.replace(staged_path, OPENCODE_CLI_PATH)
        staged_path = None
        return version
    except TranslationStoppedError as error:
        raise OpenCodeInstallCancelled("OpenCode CLI 安装已取消。") from error
    except APIError as error:
        raise OpenCodeInstallError("安装包版本检测失败，原 CLI 保留。") from error
    except (requests.RequestException, OSError, ValueError, tarfile.TarError) as error:
        raise OpenCodeInstallError("OpenCode CLI 安装失败，请检查网络、可用空间及文件占用。") from error
    finally:
        for path in (archive_path, staged_path):
            if path is not None:
                path.unlink(missing_ok=True)
        if owns_session:
            session.close()
