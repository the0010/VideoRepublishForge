"""Build, mirror and validate the component fallback manifest.

运行时只负责读取随程序发布的静态兜底清单；这个模块负责在发布前从官方来源重新
生成它。用法与迁移参考实现
（``FluentYTDL/scripts/generate_manifest.py``）一致——构建/运维时离线执行，产出一份
可托管的 JSON——但清单结构完全按本项目 schema 1 的口径来，而不是上游那套
``manifest_version``/``components`` 映射。

设计约束：

* **摘要只有两个来源：官方解析结果，或本机制品的真实哈希。** 前者由
  :class:`OfficialSourceProvider` 给出，与程序自己走官方路径拿到的完全一致；后者由
  ``--from-local`` 逐字节算出。镜像改写只动 URL，绝不重算或放松摘要——否则「兜底」
  就成了绕过完整性校验的后门。
* **生成侧和用户侧的网络是两回事。** 兜底清单解决的是*用户机器*访问不到官方源；
  生成机器也访问不到时走 ``--from-local``（完全离线），或先配好代理再解析。
  已过期但内容未变的清单用 ``--renew`` 离线续期。
* **本模块不进 GUI 导入路径**，因此刻意不从 ``components/__init__.py`` 导出：
  它是维护工具，不是产品入口（唯一产品入口仍是 ``main.py``）。

用法（PowerShell，均在项目根目录、用项目 venv 执行）：

.. code-block:: text

    # 快照官方来源，产出可托管的兜底清单
    python -m subforge_app.components.fallback_manifest -o fallback.json

    # 指定组件，并把下载地址改写到自建镜像
    python -m subforge_app.components.fallback_manifest -o fallback.json -c yt-dlp -c ffmpeg
        --mirror-base-url https://mirror.example.com/linguaforge

    # 连官方 API 都访问不到时：用本机已有制品算摘要
    python -m subforge_app.components.fallback_manifest -o fallback.json --from-local recipe.json
        --mirror-base-url https://mirror.example.com/linguaforge

    # 内容不变，只把快过期的清单续期
    python -m subforge_app.components.fallback_manifest --renew fallback.json -o fallback.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from .catalog import COMPONENT_CATALOG
from .models import ArtifactCandidate, ComponentCandidate, LicenseInfo, SourceKind
from .providers import (
    FallbackManifestProvider,
    OfficialSourceProvider,
    ProviderError,
    is_mutable_artifact_url,
)


#: 与 ``FallbackManifestProvider`` 校验的常量一致，改这里必须同时改读取侧。
MANIFEST_SCHEMA = 1
MANIFEST_PLATFORM = "windows-x64"

#: 默认有效期。清单里的 URL 会随上游发布滚动失效（尤其是 ffmpeg 的 rolling release），
#: 因此清单本身必须有保质期，逼运维定期重新生成，而不是挂着一份半年前的死链。
DEFAULT_TTL = timedelta(days=30)

#: 默认组件集：在线视频与转录链路真正会卡住用户的那几个。解析它们只读元数据，
#: 不下载制品；``hunspell:*`` 要下载词典正文算摘要，只在显式指定时才做。
DEFAULT_COMPONENT_IDS: tuple[str, ...] = (
    "yt-dlp",
    "ffmpeg",
    "deno",
    "pot-provider",
    "whisper-cpu",
    "whisper-cuda",
)

_MIRROR_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]+")

#: 只有这个主机会收到 GitHub token。制品下载走 ``github.com`` /
#: ``objects.githubusercontent.com``，模型走 ``huggingface.co``——都不需要、也不该
#: 拿到凭据。
_GITHUB_API_HOST = "api.github.com"

#: 读 token 的环境变量，按顺序取第一个非空的。
_GITHUB_TOKEN_ENV = ("LINGUAFORGE_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")


class ManifestBuildError(Exception):
    """兜底清单无法生成或输入清单不符合 schema 1。"""


class GitHubTokenSession(requests.Session):
    """A session that authenticates to the GitHub API and nothing else.

    未认证的 GitHub API 配额是每小时 60 次；解析一轮默认组件就要 8 次，
    多试几次就会整片 403，看起来像被墙，其实只是配额用尽。带上 token 后是
    5000 次/小时。

    token 只加在 ``api.github.com`` 上：其余主机（制品 CDN、Hugging Face、
    LibreOffice 词典）既不需要凭据，也不该看到它。requests 自己还会在跨主机
    重定向时丢掉 ``Authorization``，这里是同一件事的第一道闸。
    """

    def __init__(self, token: str) -> None:
        super().__init__()
        if not isinstance(token, str) or not token.strip():
            raise ManifestBuildError("GitHub token 不能为空。")
        self._token = token.strip()

    def request(self, method: str, url: str, **kwargs: Any) -> Any:  # type: ignore[override]
        host = (urlsplit(str(url)).hostname or "").lower()
        if host == _GITHUB_API_HOST:
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("Authorization", f"Bearer {self._token}")
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)


def github_token_from_environment(
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the first non-empty GitHub token from the environment."""

    source = environ if environ is not None else os.environ
    for name in _GITHUB_TOKEN_ENV:
        value = source.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _require_https(url: str, label: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ManifestBuildError(f"{label} 必须是绝对 HTTPS URL。")
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ManifestBuildError(f"{label} 必须是绝对 HTTPS URL。")
    if parsed.username is not None or parsed.password is not None:
        raise ManifestBuildError(f"{label} 不能包含用户信息。")
    if parsed.query or parsed.fragment:
        raise ManifestBuildError(f"{label} 不能包含查询串或片段标识。")
    return url.strip()


def _as_utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ManifestBuildError(f"{field} 必须是 datetime。")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ManifestBuildError(f"{field} 必须带时区。")
    return value.astimezone(UTC).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _unique(component_ids: Iterable[str]) -> Iterator[str]:
    seen: set[str] = set()
    for component_id in component_ids:
        if not isinstance(component_id, str) or not component_id.strip():
            raise ManifestBuildError("组件 ID 必须是非空文本。")
        value = component_id.strip()
        if value in seen:
            continue
        seen.add(value)
        yield value


def entry_from_candidate(candidate: ComponentCandidate) -> dict[str, Any]:
    """Render one resolved candidate as a schema-1 manifest component entry."""

    entry: dict[str, Any] = {
        "id": candidate.component_id,
        "version": candidate.version,
        "artifacts": [
            {
                "url": artifact.url,
                "filename": artifact.filename,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "source_type": artifact.source_type,
            }
            for artifact in candidate.artifacts
        ],
    }
    if candidate.license is not None:
        entry["license"] = {
            "name": candidate.license.name,
            "url": candidate.license.url,
        }
    return entry


def candidate_from_entry(entry: Mapping[str, Any]) -> ComponentCandidate:
    """Parse one manifest entry back into a validated candidate.

    走一遍与产品运行时相同的 dataclass 校验（HTTPS URL、纯文件名、64 位十六进制
    摘要、正整数大小、``direct``/``zip``），因此 ``--renew`` 读到的旧清单只要有一处
    不合法就会当场失败，而不是被原样重新签发出去。
    """

    if not isinstance(entry, Mapping):
        raise ManifestBuildError("清单组件条目必须是对象。")
    component_id = entry.get("id")
    version = entry.get("version")
    raw_artifacts = entry.get("artifacts")
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        raise ManifestBuildError(f"组件 {component_id!r} 的 artifacts 必须是非空数组。")
    artifacts: list[ArtifactCandidate] = []
    for item in raw_artifacts:
        if not isinstance(item, Mapping):
            raise ManifestBuildError(f"组件 {component_id!r} 含无效制品条目。")
        try:
            artifacts.append(
                ArtifactCandidate(
                    url=item["url"],
                    filename=item["filename"],
                    sha256=item["sha256"],
                    size=item["size"],
                    source_type=item["source_type"],
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestBuildError(
                f"组件 {component_id!r} 的制品无效：{exc}"
            ) from exc
        if is_mutable_artifact_url(artifacts[-1].url):
            raise ManifestBuildError(
                f"组件 {component_id!r} 的制品 URL 是 mutable rolling 地址，"
                "不能与固定摘要绑定；请使用已核验的不可变地址或镜像。"
            )

    raw_license = entry.get("license")
    license_info: LicenseInfo | None = None
    if raw_license is not None:
        if not isinstance(raw_license, Mapping):
            raise ManifestBuildError(f"组件 {component_id!r} 的 license 必须是对象。")
        try:
            license_info = LicenseInfo(name=raw_license["name"], url=raw_license["url"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestBuildError(
                f"组件 {component_id!r} 的 license 无效：{exc}"
            ) from exc

    try:
        return ComponentCandidate(
            component_id=component_id,
            version=version,
            artifacts=tuple(artifacts),
            source_kind=SourceKind.FALLBACK,
            license=license_info,
        )
    except (TypeError, ValueError) as exc:
        raise ManifestBuildError(f"组件 {component_id!r} 无效：{exc}") from exc


def resolve_official_entries(
    component_ids: Sequence[str],
    *,
    provider: Any | None = None,
    allow_partial: bool = False,
    report: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Resolve every component from its official source and render manifest entries."""

    source = provider if provider is not None else OfficialSourceProvider()
    entries: list[dict[str, Any]] = []
    failures: list[tuple[str, str]] = []
    for component_id in _unique(component_ids):
        try:
            candidate = source.resolve(component_id)
        except (ProviderError, KeyError, ValueError) as exc:
            message = f"{type(exc).__name__}: {exc}"
            failures.append((component_id, message))
            if report is not None:
                report(f"[FAIL] {component_id}: {message}")
            continue
        if candidate.component_id != component_id:
            raise ManifestBuildError(
                f"官方来源为 {component_id!r} 返回了 {candidate.component_id!r} 的候选。"
            )
        entries.append(entry_from_candidate(candidate))
        if report is not None:
            report(
                f"[OK]   {component_id} {candidate.version} "
                f"（{len(candidate.artifacts)} 个制品）"
            )
    if failures and not allow_partial:
        detail = "；".join(f"{name}（{reason}）" for name, reason in failures)
        raise ManifestBuildError(f"以下组件无法从官方来源解析：{detail}")
    if not entries:
        raise ManifestBuildError("没有任何组件解析成功，兜底清单不能为空。")
    return entries


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise ManifestBuildError(f"无法读取制品 {path}：{exc}") from exc
    if size <= 0:
        raise ManifestBuildError(f"制品为空文件：{path}")
    return digest.hexdigest(), size


def entries_from_local_recipe(
    recipe: Mapping[str, Any] | Sequence[Any],
    *,
    root: Path,
    mirror_base_url: str | None = None,
    report: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Build manifest entries from artifacts already on this machine.

    官方来源解析需要能访问 ``api.github.com``；而兜底清单最需要的场合，往往正是那台
    机器连官方 API 都摸不到。这条路径完全离线：摘要按本地文件真算，地址由运维给出
    （逐制品的 ``url``，或统一的 ``--mirror-base-url``）。

    配方格式（路径相对配方文件所在目录）::

        {"components": [
          {"id": "yt-dlp", "version": "2026.08.01",
           "artifacts": [{"path": "tools/yt-dlp/yt-dlp.exe", "source_type": "direct"}],
           "license": {"name": "The Unlicense", "url": "https://..."}}
        ]}
    """

    components = recipe.get("components") if isinstance(recipe, Mapping) else recipe
    if not isinstance(components, list) or not components:
        raise ManifestBuildError("配方的 components 必须是非空数组。")
    base = _require_https(mirror_base_url, "镜像基址").rstrip("/") if mirror_base_url else None

    entries: list[dict[str, Any]] = []
    for item in components:
        if not isinstance(item, Mapping):
            raise ManifestBuildError("配方组件条目必须是对象。")
        component_id = item.get("id")
        if not isinstance(component_id, str) or not component_id.strip():
            raise ManifestBuildError("配方组件条目缺少 ID。")
        component_id = component_id.strip()
        if component_id not in COMPONENT_CATALOG:
            raise ManifestBuildError(f"内置组件目录中没有 {component_id!r}。")
        raw_artifacts = item.get("artifacts")
        if not isinstance(raw_artifacts, list) or not raw_artifacts:
            raise ManifestBuildError(f"组件 {component_id!r} 的 artifacts 必须是非空数组。")

        artifacts: list[dict[str, Any]] = []
        for raw in raw_artifacts:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("path"), str):
                raise ManifestBuildError(f"组件 {component_id!r} 的制品缺少 path。")
            path = Path(raw["path"])
            resolved = path if path.is_absolute() else root / path
            filename = raw.get("filename") or resolved.name
            digest, size = _sha256_file(resolved)
            url = raw.get("url")
            if url is None:
                if base is None:
                    raise ManifestBuildError(
                        f"组件 {component_id!r} 的制品既没有 url，也没有提供 --mirror-base-url。"
                    )
                url = f"{base}/{_mirror_segment(component_id)}/{quote(str(filename), safe='')}"
            artifacts.append(
                {
                    "url": url,
                    "filename": filename,
                    "sha256": digest,
                    "size": size,
                    "source_type": raw.get("source_type", "direct"),
                }
            )
            if report is not None:
                report(f"       {resolved}  sha256={digest}  {size} 字节")

        entry: dict[str, Any] = {
            "id": component_id,
            "version": item.get("version"),
            "artifacts": artifacts,
        }
        if item.get("license") is not None:
            entry["license"] = item["license"]
        # 立刻走一遍运行时校验：版本为空、URL 非 HTTPS、文件名带路径分隔符等
        # 问题必须在这里报，而不是等清单托管出去以后由用户那侧失败。
        entries.append(entry_from_candidate(candidate_from_entry(entry)))
        if report is not None:
            report(f"[OK]   {component_id} {entry['version']}（{len(artifacts)} 个制品）")
    return entries


def load_local_recipe(path: Path) -> Mapping[str, Any] | Sequence[Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestBuildError(f"无法读取配方 {path}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestBuildError(f"配方 {path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, (dict, list)):
        raise ManifestBuildError(f"配方 {path} 必须是对象或数组。")
    return data


def _mirror_segment(component_id: str) -> str:
    # 组件 ID 带冒号（``hunspell:en_US``、``whisper-model:*``）。冒号在 URL 路径段里
    # 合法，但镜像那一侧多半是 Windows 目录，冒号建不出来，统一降成连字符。
    segment = component_id.replace(":", "-")
    if _MIRROR_SEGMENT_RE.fullmatch(segment) is None:
        raise ManifestBuildError(f"组件 ID {component_id!r} 无法映射为镜像路径段。")
    return segment


def rewrite_artifact_urls(
    entries: Sequence[Mapping[str, Any]],
    *,
    mirror_base_url: str | None = None,
    url_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Point every artifact at a mirror, keeping the official digests untouched.

    两种改写互斥，对应两类真实镜像：

    ``mirror_base_url``
        自建镜像。地址变成 ``<base>/<组件目录>/<文件名>``，运维需要把制品按这个布局
        上传上去（``--mirror-base-url`` 会打印上传清单）。
    ``url_prefix``
        反向代理型镜像（把整条官方 URL 接在代理地址后面），无需自行托管文件。
    """

    if mirror_base_url and url_prefix:
        raise ManifestBuildError("--mirror-base-url 与 --url-prefix 不能同时使用。")
    if not mirror_base_url and not url_prefix:
        return [json.loads(json.dumps(entry)) for entry in entries]

    base = _require_https(mirror_base_url, "镜像基址").rstrip("/") if mirror_base_url else None
    prefix = _require_https(url_prefix, "代理前缀").rstrip("/") + "/" if url_prefix else None

    rewritten: list[dict[str, Any]] = []
    for entry in entries:
        item = json.loads(json.dumps(entry))
        component_id = item.get("id")
        if not isinstance(component_id, str) or not component_id:
            raise ManifestBuildError("清单组件条目缺少 ID。")
        segment = _mirror_segment(component_id) if base is not None else ""
        for artifact in item.get("artifacts", ()):
            filename = artifact.get("filename")
            original = artifact.get("url")
            if not isinstance(filename, str) or not filename:
                raise ManifestBuildError(f"组件 {component_id!r} 的制品缺少文件名。")
            if not isinstance(original, str) or not original:
                raise ManifestBuildError(f"组件 {component_id!r} 的制品缺少 URL。")
            if base is not None:
                artifact["url"] = f"{base}/{segment}/{quote(filename, safe='')}"
            else:
                artifact["url"] = f"{prefix}{original}"
        # 改写后的 URL 必须仍然通得过运行时校验，别把不合法的地址写进清单。
        candidate_from_entry(item)
        rewritten.append(item)
    return rewritten


def build_manifest(
    entries: Sequence[Mapping[str, Any]],
    *,
    generated_at: datetime,
    ttl: timedelta = DEFAULT_TTL,
) -> dict[str, Any]:
    """Assemble validated entries into a schema-1 fallback manifest."""

    if not entries:
        raise ManifestBuildError("兜底清单必须至少包含一个组件。")
    if not isinstance(ttl, timedelta) or ttl <= timedelta(0):
        raise ManifestBuildError("兜底清单有效期必须为正。")
    generated = _as_utc(generated_at, "generated_at")
    normalized = [entry_from_candidate(candidate_from_entry(entry)) for entry in entries]
    identifiers = [entry["id"] for entry in normalized]
    if len(identifiers) != len(set(identifiers)):
        raise ManifestBuildError("兜底清单存在重复组件 ID。")
    normalized.sort(key=lambda entry: entry["id"])
    return {
        "schema": MANIFEST_SCHEMA,
        "generated_at": _iso(generated),
        "expires_at": _iso(generated + ttl),
        "platform": MANIFEST_PLATFORM,
        "components": normalized,
    }


def load_manifest(path: Path) -> dict[str, Any]:
    """Read an existing manifest and reject anything the runtime would not accept."""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestBuildError(f"无法读取清单 {path}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestBuildError(f"清单 {path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ManifestBuildError(f"清单 {path} 的顶层必须是对象。")
    if data.get("schema") != MANIFEST_SCHEMA:
        raise ManifestBuildError(f"清单 {path} 的 schema 必须等于 {MANIFEST_SCHEMA}。")
    if data.get("platform") != MANIFEST_PLATFORM:
        raise ManifestBuildError(f"清单 {path} 的 platform 必须是 {MANIFEST_PLATFORM}。")
    components = data.get("components")
    if not isinstance(components, list) or not components:
        raise ManifestBuildError(f"清单 {path} 的 components 必须是非空数组。")
    return data


def renew_manifest(
    manifest: Mapping[str, Any],
    *,
    generated_at: datetime,
    ttl: timedelta = DEFAULT_TTL,
    mirror_base_url: str | None = None,
    url_prefix: str | None = None,
) -> dict[str, Any]:
    """Re-stamp an existing manifest's validity window without touching its digests.

    过期是兜底清单最常见的失效原因，而续期不需要联网：URL、摘要、版本原样保留，
    只重新盖时间戳（可顺带改写镜像地址）。上游内容变了仍然要重新解析官方来源。
    """

    components = manifest.get("components")
    if not isinstance(components, list) or not components:
        raise ManifestBuildError("待续期的清单没有任何组件。")
    entries = rewrite_artifact_urls(
        components, mirror_base_url=mirror_base_url, url_prefix=url_prefix
    )
    return build_manifest(entries, generated_at=generated_at, ttl=ttl)


def render_manifest(manifest: Mapping[str, Any]) -> str:
    """Serialize the manifest exactly as it should be published."""

    return json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=False) + "\n"


class _InMemoryResponse:
    """Minimal ``requests``-shaped response used to self-check a generated manifest."""

    status_code = 200
    history: tuple[Any, ...] = ()

    def __init__(self, text: str, url: str) -> None:
        self.text = text
        self.url = url

    def json(self) -> Any:
        return json.loads(self.text)


class _InMemorySession:
    def __init__(self, text: str) -> None:
        self._text = text

    def get(self, url: str, **_: Any) -> _InMemoryResponse:
        return _InMemoryResponse(self._text, url)


#: 自检用的占位地址：只为满足 provider 的 HTTPS 校验，永远不会真正发起请求。
_VERIFY_URL = "https://fallback-manifest.invalid/manifest.json"


def verify_manifest_text(
    text: str, *, now: datetime | None = None
) -> tuple[ComponentCandidate, ...]:
    """Read the rendered manifest back through the real runtime provider.

    生成器和读取侧各写一遍 schema 检查毫无意义——这里直接用产品运行时那个
    ``FallbackManifestProvider`` 解析自己刚生成的文本，任何一条产品会拒绝的清单
    都在写盘前就失败。
    """

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestBuildError(f"生成的清单不是合法 JSON：{exc}") from exc
    components = data.get("components") if isinstance(data, dict) else None
    if not isinstance(components, list) or not components:
        raise ManifestBuildError("生成的清单没有任何组件。")
    moment = _as_utc(now, "now") if now is not None else datetime.now(UTC)
    candidates: list[ComponentCandidate] = []
    for entry in components:
        component_id = entry.get("id") if isinstance(entry, Mapping) else None
        if not isinstance(component_id, str) or not component_id:
            raise ManifestBuildError("生成的清单含缺少 ID 的组件条目。")
        provider = FallbackManifestProvider(
            _VERIFY_URL,
            user_consented=True,
            session=_InMemorySession(text),
            now=lambda: moment,
        )
        try:
            candidate = provider.resolve(component_id)
        except ProviderError as exc:
            raise ManifestBuildError(
                f"生成的清单未通过运行时校验（{component_id}）：{exc}"
            ) from exc
        if candidate.source_kind is not SourceKind.FALLBACK:
            raise ManifestBuildError(
                f"组件 {component_id!r} 的来源类型不是 fallback。"
            )
        candidates.append(candidate)
    return tuple(candidates)


def mirror_upload_plan(
    before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]]
) -> list[tuple[str, str, int, str, str]]:
    """Pair original and mirrored URLs so the operator knows what to upload where."""

    plan: list[tuple[str, str, int, str, str]] = []
    for original_entry, mirrored_entry in zip(before, after, strict=True):
        original_artifacts = list(original_entry.get("artifacts", ()))
        mirrored_artifacts = list(mirrored_entry.get("artifacts", ()))
        for original, mirrored in zip(original_artifacts, mirrored_artifacts, strict=True):
            plan.append(
                (
                    str(mirrored_entry.get("id", "")),
                    str(original["sha256"]),
                    int(original["size"]),
                    str(original["url"]),
                    str(mirrored["url"]),
                )
            )
    return plan


def _parse_generated_at(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestBuildError(f"--generated-at 不是合法的 ISO-8601 时间：{value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ManifestBuildError("--generated-at 必须带时区（例如 2026-08-15T00:00:00Z）。")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m subforge_app.components.fallback_manifest",
        description="生成「设置 → 工具与组件」使用的兜底清单（schema 1, windows-x64）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "发布清单应写入 resources/components/fallback_manifest.json。程序不会自动使用\n"
            "兜底来源：官方来源失败后仍会逐次询问用户是否同意。"
        ),
    )
    parser.add_argument(
        "--output", "-o", required=True, type=Path, help="输出清单路径（已存在会被覆盖）"
    )
    parser.add_argument(
        "--component",
        "-c",
        action="append",
        default=[],
        metavar="ID",
        help=f"要写入清单的组件 ID，可重复。默认：{' '.join(DEFAULT_COMPONENT_IDS)}",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="包含内置目录中的全部组件（含 Whisper 模型与 Hunspell 词典；词典需要下载正文算摘要，很慢）",
    )
    parser.add_argument(
        "--renew",
        type=Path,
        metavar="PATH",
        help="不联网，只把已有清单的有效期重新盖章（可与镜像改写同时使用）",
    )
    parser.add_argument(
        "--from-local",
        type=Path,
        metavar="RECIPE",
        help=(
            "不联网，按配方 JSON 用本机已有制品算摘要（路径相对配方文件所在目录）；"
            "适合连官方 API 都访问不到的机器"
        ),
    )
    parser.add_argument(
        "--mirror-base-url",
        metavar="URL",
        help="把下载地址改写为 <URL>/<组件目录>/<文件名>（自建镜像，需自行上传制品）",
    )
    parser.add_argument(
        "--url-prefix",
        metavar="URL",
        help="把下载地址改写为 <URL>/<官方 URL>（反向代理型镜像）",
    )
    parser.add_argument(
        "--ttl-days",
        type=float,
        default=DEFAULT_TTL.days,
        metavar="N",
        help=f"清单有效期天数（默认 {DEFAULT_TTL.days}）",
    )
    parser.add_argument(
        "--generated-at",
        metavar="ISO8601",
        help="固定 generated_at（带时区），用于可复现地重新生成同一份清单",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="允许部分组件解析失败；默认只要有一个失败就整体失败",
    )
    parser.add_argument(
        "--github-token",
        metavar="TOKEN",
        help=(
            "GitHub API token，把配额从 60 次/小时提到 5000 次/小时；"
            f"更推荐用环境变量 {' / '.join(_GITHUB_TOKEN_ENV)}（命令行参数会进程列表可见）。"
            "只需要公开仓库读取权限，且只会发给 api.github.com"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    def report(message: str) -> None:
        print(message)

    try:
        exclusive = [
            name
            for name, used in (
                ("--renew", args.renew is not None),
                ("--from-local", args.from_local is not None),
                ("--component/--all", bool(args.component or args.all)),
            )
            if used
        ]
        if len(exclusive) > 1:
            raise ManifestBuildError(f"{' 与 '.join(exclusive)} 不能同时使用。")
        if args.mirror_base_url and args.url_prefix:
            raise ManifestBuildError("--mirror-base-url 与 --url-prefix 不能同时使用。")
        if args.ttl_days <= 0:
            raise ManifestBuildError("--ttl-days 必须为正。")
        ttl = timedelta(days=args.ttl_days)
        generated_at = (
            _parse_generated_at(args.generated_at)
            if args.generated_at
            else datetime.now(UTC)
        )

        if args.renew is not None:
            report(f"续期已有清单：{args.renew}")
            source_entries = load_manifest(args.renew)["components"]
        elif args.from_local is not None:
            report(f"按本机制品生成（配方 {args.from_local}）……")
            source_entries = entries_from_local_recipe(
                load_local_recipe(args.from_local),
                root=args.from_local.parent,
                mirror_base_url=args.mirror_base_url,
                report=report,
            )
        else:
            if args.all and args.component:
                raise ManifestBuildError("--all 与 --component 不能同时使用。")
            component_ids = (
                tuple(COMPONENT_CATALOG)
                if args.all
                else tuple(args.component) or DEFAULT_COMPONENT_IDS
            )
            token = args.github_token or github_token_from_environment()
            report(
                f"解析官方来源（{len(component_ids)} 个组件，"
                f"{'已认证' if token else '未认证，配额 60 次/小时'}）……"
            )
            source_entries = resolve_official_entries(
                component_ids,
                provider=OfficialSourceProvider(
                    session=GitHubTokenSession(token) if token else None
                ),
                allow_partial=args.allow_partial,
                report=report,
            )

        rewritten = rewrite_artifact_urls(
            source_entries,
            mirror_base_url=args.mirror_base_url,
            url_prefix=args.url_prefix,
        )
        manifest = build_manifest(rewritten, generated_at=generated_at, ttl=ttl)
        text = render_manifest(manifest)
        verify_manifest_text(text, now=generated_at)

        output: Path = args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
    except ManifestBuildError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        # 未认证时的 403 几乎总是配额用尽，而不是网络不通——报文里看不出这点，
        # 会把人往"被墙了"的方向带。
        if "HTTP 403" in str(exc) and not (
            args.github_token or github_token_from_environment()
        ):
            print(
                "       提示：GitHub API 未认证配额是 60 次/小时，解析一轮默认组件要 8 次。"
                f"设置 {_GITHUB_TOKEN_ENV[0]} 或传 --github-token 可提到 5000 次/小时；"
                "或等配额重置后只解析需要的组件（-c yt-dlp）。",
                file=sys.stderr,
            )
        return 1
    except OSError as exc:
        print(f"[FAIL] 无法写入清单：{exc}", file=sys.stderr)
        return 1

    if args.mirror_base_url and args.from_local is None:
        # ``--from-local`` 的地址一开始就是镜像地址，再打印一遍"官方 -> 镜像"
        # 只会是两条相同的 URL；那条路径要上传什么，已经在解析配方时逐个报过了。
        report("")
        report("需要上传到镜像的制品（sha256 / 字节数 / 官方地址 -> 镜像地址）：")
        for component_id, digest, size, original, mirrored in mirror_upload_plan(
            source_entries, rewritten
        ):
            report(f"  {component_id}")
            report(f"    {digest}  {size}")
            report(f"    {original}")
            report(f"    -> {mirrored}")

    report("")
    report(f"[OK]   已写入 {output}")
    report(f"       组件 {len(manifest['components'])} 个")
    report(f"       生成 {manifest['generated_at']}，过期 {manifest['expires_at']}")
    report("       过期后清单会被程序拒绝；请在到期前重新生成或用 --renew 续期。")
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
