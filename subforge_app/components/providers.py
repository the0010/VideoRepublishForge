"""Integrity-first discovery of official and explicitly selected fallback sources."""

from __future__ import annotations

import hashlib
import json
import math
import random as random_module
import re
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from subforge_app.local_data_paths import RESOURCES_DIR

from .catalog import WHISPER_CUDA_ABI_MAJOR
from .hunspell_catalog import HUNSPELL_CATALOG, HunspellCatalogEntry
from .models import (
    ArtifactCandidate,
    ComponentCandidate,
    LicenseInfo,
    SourceKind,
)
from .speech_models import (
    SPEECH_MODEL_CATALOG_ERROR,
    SpeechModelCatalogEntry,
    speech_model_entry_for_component,
)
from .runtime_catalog import (
    RUNTIME_CATALOG_ERROR,
    RuntimeProfile,
    runtime_profile_for_component,
)
from .transfer import CancellationToken
from .whisper_models import WHISPER_MODEL_CATALOG, WhisperModelCatalogEntry


DEFAULT_TIMEOUT = (10.0, 30.0)
_DEFAULT_SLEEP = time.sleep
_OFFICIAL_REQUEST_ATTEMPTS = 3
_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_MAX_RETRY_DELAY_SECONDS = 30.0
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_GITHUB_API = "https://api.github.com/repos"
_HF_REPOSITORY = "ggerganov/whisper.cpp"
# VAD models never lived in the whisper.cpp weights repository; upstream keeps
# them in a dedicated one.
_HF_VAD_REPOSITORY = "ggml-org/whisper-vad"
BUNDLED_FALLBACK_MANIFEST_PATH = RESOURCES_DIR / "components" / "fallback_manifest.json"
_HISTORY_VERSION_LIMIT = 20
_GITHUB_HISTORY_SCAN_LIMIT = 40
_HUGGINGFACE_HISTORY_LIMIT = 10
_HUGGINGFACE_HISTORY_SCAN_LIMIT = 20
_HUNSPELL_HISTORY_LIMIT = 5
_HUNSPELL_HISTORY_SCAN_LIMIT = 20
_INSTALLABLE_RELEASE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_GITHUB_HISTORY_REPOSITORIES = {
    "yt-dlp": "yt-dlp/yt-dlp",
    "ffmpeg": "BtbN/FFmpeg-Builds",
    "deno": "denoland/deno",
    "pot-provider": "jim60105/bgutil-ytdlp-pot-provider-rs",
    "whisper-cpu": "ggml-org/whisper.cpp",
    "whisper-cuda": "ggml-org/whisper.cpp",
}


# 解析阶段唯一会把响应体整个读进内存的路径是 Hunspell 词典（要算 SHA-256）。
# 上游最大的词典也只有几 MB，64 MB 已经是数量级的余量。
MAX_INLINE_BYTES = 64 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
_INLINE_CHUNK_BYTES = 256 * 1024
_PROVIDER_CANCELLATION_TOKEN: ContextVar[CancellationToken | None] = ContextVar(
    "component_provider_cancellation_token", default=None
)


@dataclass(frozen=True, slots=True)
class ComponentVersionChoice:
    """One older official version that passed component and integrity checks."""

    version: str
    label: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.version, str)
            or _INSTALLABLE_RELEASE_TAG_RE.fullmatch(self.version) is None
        ):
            raise ValueError("Version choice must be a safe release tag")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("Version choice label must not be empty")


def _raise_if_cancelled() -> None:
    token = _PROVIDER_CANCELLATION_TOKEN.get()
    if token is not None:
        token.raise_if_cancelled()


def _close_response(response: Any | None) -> None:
    if response is None:
        return
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            # Closing is best-effort and must not hide the provider outcome.
            pass


def _header_value(response: Any, name: str) -> Any | None:
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    return headers.get(name) if name in headers else headers.get(name.lower())


def _natural_sort_key(filename: str) -> tuple:
    """按版本号而非字典序比较文件名。

    多个候选（如 ``ggml-silero-v5.1.2.bin`` 与 ``ggml-silero-v6.2.0.bin``）里取
    "最新"的那个时，字典序会把 ``v10`` 排在 ``v6`` 前面。数字段按整数比。
    """
    return tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in re.split(r"(\d+)", filename)
    )


class ProviderError(Exception):
    """A component source could not produce a trustworthy candidate."""


class ProviderHTTPError(ProviderError):
    """A source returned a non-successful HTTP status."""

    def __init__(
        self, status_code: int, url: str, *, retry_after: str | None = None
    ) -> None:
        self.status_code = status_code
        self.url = url
        self.retry_after = retry_after
        super().__init__(f"Source returned HTTP {status_code}: {url}")


class ProviderResponseError(ProviderError):
    """A source returned malformed or unsupported data."""


class ProviderIntegrityError(ProviderError):
    """A source did not provide a trustworthy SHA-256 digest."""


class _UnsupportedHistoryCandidate(ProviderResponseError):
    """One historical item is incompatible, while the history query still works."""


class FallbackConsentRequired(ProviderError):
    """Fallback manifests require explicit user consent before access."""


class ManifestValidationError(ProviderResponseError):
    """A fallback manifest failed strict schema or freshness validation."""


def _require_https_url(url: str, label: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"{label} must be an absolute HTTPS URL")
    return url


def is_mutable_artifact_url(url: str) -> bool:
    """Return whether a known upstream URL can change without changing address."""

    parsed = urlsplit(url)
    return (
        (parsed.hostname or "").lower() == "github.com"
        and "/releases/download/latest/" in parsed.path.lower()
    )


def parse_sha256_checksum(text: str, filename: str) -> str:
    """Return the one checksum whose recorded filename exactly equals *filename*."""

    matches: list[str] = []
    for line in text.splitlines():
        _raise_if_cancelled()
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+[* ]?(.+)", line)
        if match is not None and match.group(2) == filename:
            matches.append(match.group(1).lower())
    if not matches:
        raise ProviderIntegrityError(f"No SHA-256 checksum found for {filename!r}")
    if len(matches) != 1:
        qualifier = "conflicting" if len(set(matches)) > 1 else "duplicate"
        raise ProviderIntegrityError(
            f"Checksum list contains {qualifier} entries for {filename!r}"
        )
    return matches[0]


class _HTTPSProvider:
    def __init__(
        self,
        *,
        session: Any | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
    ) -> None:
        self.session = session or requests.Session()
        self.timeout = timeout

    def _get(
        self,
        url: str,
        *,
        stream: bool = False,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        _require_https_url(url, "Source URL")
        _raise_if_cancelled()
        request_kwargs = {
            "timeout": self.timeout,
            "allow_redirects": True,
            "verify": True,
            "stream": stream,
        }
        if headers:
            request_kwargs["headers"] = dict(headers)
        try:
            response = self.session.get(url, **request_kwargs)
        except requests.RequestException as exc:
            raise ProviderError(f"Source request failed: {url}") from exc
        try:
            _raise_if_cancelled()
            status = int(response.status_code)
            if status < 200 or status >= 300:
                response_headers = getattr(response, "headers", {})
                retry_after = (
                    response_headers.get("Retry-After")
                    if isinstance(response_headers, Mapping)
                    else None
                )
                raise ProviderHTTPError(status, url, retry_after=retry_after)
            # 只校验最终 URL 会放行 `https → http → https` 的重定向链：中间那一跳
            # 明文出网，可被观测或篡改。校验口径与 transfer.download_file 一致——整条链每一跳。
            chain = [
                str(getattr(item, "url", ""))
                for item in getattr(response, "history", ())
            ]
            chain.append(str(getattr(response, "url", url)))
            for index, hop in enumerate(chain):
                _raise_if_cancelled()
                label = (
                    "Final response URL"
                    if index == len(chain) - 1
                    else "Redirected URL"
                )
                try:
                    _require_https_url(hop, label)
                except ValueError as exc:
                    raise ProviderResponseError(str(exc)) from exc
            _raise_if_cancelled()
            return response
        except BaseException:
            _close_response(response)
            raise

    def _get_json(self, url: str) -> Mapping[str, Any]:
        value = self._get_json_value(url)
        if not isinstance(value, dict):
            raise ProviderResponseError(f"Source JSON must be an object: {url}")
        return value

    def _get_json_list(self, url: str) -> list[Any]:
        value = self._get_json_value(url)
        if not isinstance(value, list):
            raise ProviderResponseError(f"Source JSON must be a list: {url}")
        return value

    def _get_json_value(self, url: str) -> Any:
        response = self._get(url, stream=True)
        try:
            _raise_if_cancelled()
            has_stream_body = callable(getattr(response, "iter_content", None)) and not (
                isinstance(response, requests.Response)
                and getattr(response, "raw", None) is None
                and getattr(response, "_content", False) is not False
            )
            if has_stream_body:
                content = self._read_limited_bytes(
                    response,
                    url,
                    max_bytes=MAX_INLINE_BYTES,
                    limit_label="JSON",
                )
                _raise_if_cancelled()
                try:
                    value = json.loads(content.decode("utf-8"))
                except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
                    raise ProviderResponseError(
                        f"Source returned invalid JSON: {url}"
                    ) from exc
            else:
                try:
                    value = response.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    raise ProviderResponseError(
                        f"Source returned invalid JSON: {url}"
                    ) from exc
            _raise_if_cancelled()
            return value
        finally:
            _close_response(response)

    def _read_limited_bytes(
        self,
        response: Any,
        url: str,
        *,
        max_bytes: int,
        limit_label: str,
        expected_bytes: int | None = None,
    ) -> bytes:
        _raise_if_cancelled()
        if expected_bytes is not None and expected_bytes > max_bytes:
            raise ProviderResponseError(
                f"Source file exceeds the {max_bytes} byte {limit_label} limit: {url}"
            )
        raw_encoding = _header_value(response, "Content-Encoding")
        has_encoded_body = (
            raw_encoding is not None
            and str(raw_encoding).strip().lower() not in ("", "identity")
        )
        raw_declared = _header_value(response, "Content-Length")
        declared: int | None = None
        if raw_declared is not None:
            try:
                declared = int(str(raw_declared).strip())
            except (TypeError, ValueError) as exc:
                raise ProviderResponseError(
                    f"Source returned an invalid Content-Length: {url}"
                ) from exc
            if declared < 0:
                raise ProviderResponseError(
                    f"Source returned an invalid Content-Length: {url}"
                )
        if not has_encoded_body and declared is not None and declared > max_bytes:
            raise ProviderResponseError(
                f"Source file exceeds the {max_bytes} byte {limit_label} limit: {url}"
            )
        _raise_if_cancelled()
        chunks: list[bytes] = []
        total = 0
        try:
            iterator = response.iter_content(chunk_size=_INLINE_CHUNK_BYTES)
        except AttributeError:
            try:
                iterator = iter((response.content,))
            except AttributeError as exc:
                raise ProviderResponseError(
                    f"Source returned invalid bytes: {url}"
                ) from exc
        _raise_if_cancelled()
        for chunk in iterator:
            _raise_if_cancelled()
            if not chunk:
                continue
            if not isinstance(chunk, bytes):
                raise ProviderResponseError(f"Source returned invalid bytes: {url}")
            total += len(chunk)
            if total > max_bytes:
                raise ProviderResponseError(
                    f"Source file exceeds the {max_bytes} byte {limit_label} limit: {url}"
                )
            chunks.append(chunk)
            _raise_if_cancelled()
        _raise_if_cancelled()
        if not has_encoded_body and declared is not None and declared != total:
            raise ProviderResponseError(
                f"Source Content-Length does not match received bytes: {url}"
            )
        if expected_bytes is not None and expected_bytes != total:
            raise ProviderResponseError(
                f"Source bytes do not match the release asset size: {url}"
            )
        content = b"".join(chunks)
        if not content:
            raise ProviderResponseError(f"Source returned an empty file: {url}")
        return content

    def _get_text(
        self,
        url: str,
        *,
        max_bytes: int = MAX_TEXT_BYTES,
        expected_bytes: int | None = None,
    ) -> str:
        response = self._get(url, stream=True)
        try:
            content = self._read_limited_bytes(
                response,
                url,
                max_bytes=max_bytes,
                limit_label="text",
                expected_bytes=expected_bytes,
            )
            _raise_if_cancelled()
            try:
                text = content.decode("utf-8")
            except UnicodeError as exc:
                raise ProviderResponseError(
                    f"Source returned invalid UTF-8 text: {url}"
                ) from exc
            _raise_if_cancelled()
            return text
        finally:
            _close_response(response)

    def _get_bytes(self, url: str, *, max_bytes: int = MAX_INLINE_BYTES) -> bytes:
        # 解析阶段要靠内容算 SHA-256，所以必须读进内存；但读多少必须有上限，
        # 否则响应体多大就吃多大内存。声明长度先挡一道，实际字节数边收边挡。
        response = self._get(url, stream=True)
        try:
            return self._read_limited_bytes(
                response, url, max_bytes=max_bytes, limit_label="inline"
            )
        finally:
            _close_response(response)


class OfficialSourceProvider(_HTTPSProvider):
    """Resolve supported components directly from their official upstream APIs."""

    def __init__(
        self,
        *,
        session: Any | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        sleep: Callable[[float], None] = _DEFAULT_SLEEP,
        random: Callable[[], float] = random_module.random,
        now: Callable[[], datetime] | None = None,
        github_token: str | None = None,
    ) -> None:
        super().__init__(session=session, timeout=timeout)
        self._sleep = sleep
        self._random = random
        self._retry_now = now or (lambda: datetime.now(UTC))
        if github_token is None:
            # Lazy import keeps the provider usable in tooling that does not load
            # the desktop API configuration module.
            try:
                from core.llm.types import APIConfig

                github_token = APIConfig.load().github_token
            except Exception:
                github_token = ""
        self._github_token = github_token.strip() if isinstance(github_token, str) else ""

    def _retry_delay(
        self, error: ProviderHTTPError, retry_index: int
    ) -> float | None:
        raw = error.retry_after
        if isinstance(raw, str):
            seconds: float | None = None
            try:
                seconds = float(raw.strip())
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(raw)
                    if retry_at.tzinfo is not None and retry_at.utcoffset() is not None:
                        seconds = (
                            retry_at.astimezone(UTC)
                            - self._retry_now().astimezone(UTC)
                        ).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    pass
            if seconds is not None and math.isfinite(seconds):
                seconds = max(0.0, seconds)
                if seconds > _MAX_RETRY_DELAY_SECONDS:
                    return None
                return seconds
        return self._exponential_retry_delay(retry_index)

    def _exponential_retry_delay(self, retry_index: int) -> float:
        base = min(0.25 * (2**retry_index), _MAX_RETRY_DELAY_SECONDS)
        return min(base + base * self._random(), _MAX_RETRY_DELAY_SECONDS)

    def _wait_for_retry(self, delay: float) -> None:
        _raise_if_cancelled()
        token = _PROVIDER_CANCELLATION_TOKEN.get()
        if token is not None and self._sleep is _DEFAULT_SLEEP:
            if token.wait(delay):
                token.raise_if_cancelled()
        else:
            # Keep an injected sleeper observable for deterministic tests while
            # checking cancellation on both sides of that test seam.
            self._sleep(delay)
        _raise_if_cancelled()

    def _get(self, url: str, *, stream: bool = False) -> Any:
        headers = None
        if self._github_token and (urlsplit(url).hostname or "").lower() == "api.github.com":
            headers = {"Authorization": f"Bearer {self._github_token}"}
        for retry_index in range(_OFFICIAL_REQUEST_ATTEMPTS):
            try:
                return super()._get(url, stream=stream, headers=headers)
            except ProviderHTTPError as exc:
                retryable = exc.status_code in _RETRYABLE_STATUS_CODES or (
                    exc.status_code == 403 and exc.retry_after is not None
                )
                if (
                    not retryable
                    or retry_index == _OFFICIAL_REQUEST_ATTEMPTS - 1
                ):
                    raise
                delay = self._retry_delay(exc, retry_index)
                if delay is None:
                    raise
                self._wait_for_retry(delay)
            except ProviderError as exc:
                if (
                    not isinstance(exc.__cause__, requests.RequestException)
                    or retry_index == _OFFICIAL_REQUEST_ATTEMPTS - 1
                ):
                    raise
                self._wait_for_retry(self._exponential_retry_delay(retry_index))
        raise AssertionError("unreachable")

    def resolve(
        self,
        component_id: str,
        *,
        version: str | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> ComponentCandidate:
        context_token = _PROVIDER_CANCELLATION_TOKEN.set(cancellation_token)
        try:
            _raise_if_cancelled()
            runtime_profile = runtime_profile_for_component(component_id)
            if (
                runtime_profile is None
                and component_id.startswith("speech-runtime:")
                and RUNTIME_CATALOG_ERROR is not None
            ):
                raise ProviderResponseError(
                    f"Speech runtime catalog is unavailable: {RUNTIME_CATALOG_ERROR}"
                )
            if runtime_profile is not None:
                if version is not None and version != runtime_profile.version:
                    raise ProviderResponseError(
                        "Speech runtime revisions are fixed by the shipped wheel lock"
                    )
                candidate = self._runtime_candidate(runtime_profile)
                _raise_if_cancelled()
                return candidate
            speech_entry = speech_model_entry_for_component(component_id)
            if (
                speech_entry is None
                and component_id.startswith("speech-model:")
                and SPEECH_MODEL_CATALOG_ERROR is not None
            ):
                raise ProviderResponseError(
                    f"Speech model catalog is unavailable: {SPEECH_MODEL_CATALOG_ERROR}"
                )
            if speech_entry is not None:
                if version is not None and (
                    not isinstance(version, str)
                    or re.fullmatch(r"[0-9a-f]{40}", version) is None
                ):
                    raise ProviderResponseError(
                        "Speech model revision must be an exact official SHA"
                    )
                candidate = self._resolve_speech_model(
                    speech_entry, revision=version
                )
                _raise_if_cancelled()
                return candidate
            if version is not None and (
                not isinstance(version, str)
                or _INSTALLABLE_RELEASE_TAG_RE.fullmatch(version) is None
            ):
                raise ProviderResponseError("Selected release tag is not installable")
            routes: dict[str, Callable[[], ComponentCandidate]] = {
                "yt-dlp": lambda: self._resolve_yt_dlp(version=version),
                "ffmpeg": lambda: self._resolve_ffmpeg(version=version),
                "deno": lambda: self._resolve_deno(version=version),
                "pot-provider": lambda: self._resolve_pot_provider(version=version),
                "whisper-cpu": lambda: self._resolve_whisper_bundle(
                    cuda=False, version=version
                ),
                "whisper-cuda": lambda: self._resolve_whisper_bundle(
                    cuda=True, version=version
                ),
                "whisper-vad:silero": lambda: self._resolve_silero(
                    revision=version
                ),
            }
            if component_id.startswith("whisper-model:"):
                entry = WHISPER_MODEL_CATALOG.get(component_id)
                if entry is None:
                    raise KeyError(f"Unsupported official component: {component_id}")
                candidate = self._resolve_whisper_model(entry, revision=version)
            elif component_id.startswith("hunspell:"):
                dictionary_id = component_id.removeprefix("hunspell:")
                entry = HUNSPELL_CATALOG.get(dictionary_id)
                if entry is None or not entry.installable:
                    raise KeyError(f"Unsupported official component: {component_id}")
                candidate = self._resolve_hunspell(
                    component_id, entry, version=version
                )
            else:
                try:
                    route = routes[component_id]
                except KeyError as exc:
                    raise KeyError(
                        f"Unsupported official component: {component_id}"
                    ) from exc
                candidate = route()
            _raise_if_cancelled()
            return candidate
        finally:
            _PROVIDER_CANCELLATION_TOKEN.reset(context_token)

    def _github_release(
        self, repository: str, version: str | None = None
    ) -> tuple[Mapping[str, Any], list[Mapping[str, Any]]]:
        requested_version = version
        release_path = (
            "/releases/latest"
            if version is None
            else f"/releases/tags/{quote(version, safe='')}"
        )
        data = self._get_json(f"{_GITHUB_API}/{repository}{release_path}")
        _raise_if_cancelled()
        release_tag = data.get("tag_name")
        assets = data.get("assets")
        if not isinstance(release_tag, str) or not release_tag.strip():
            raise ProviderResponseError("GitHub release is missing tag_name")
        if requested_version is not None and requested_version != release_tag:
            raise ProviderResponseError(
                "GitHub returned a different release tag than the selected version"
            )
        if not isinstance(assets, list):
            raise ProviderResponseError("GitHub release assets must be a list")
        for asset in assets:
            _raise_if_cancelled()
            if not isinstance(asset, dict):
                raise ProviderResponseError("GitHub release contains an invalid asset")
        return data, assets

    def available_versions(
        self,
        component_id: str,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> tuple[ComponentVersionChoice, ...] | None:
        context_token = _PROVIDER_CANCELLATION_TOKEN.set(cancellation_token)
        try:
            _raise_if_cancelled()
            return self._available_versions(component_id)
        finally:
            _PROVIDER_CANCELLATION_TOKEN.reset(context_token)

    def _available_versions(
        self, component_id: str
    ) -> tuple[ComponentVersionChoice, ...] | None:
        """Return integrity-checked older GitHub releases, or ``None`` if unsupported.

        The first page supplies up to 100 releases. At most 40 are examined and at
        most 20 releases that pass the same asset compatibility and SHA-256 checks
        as installation are shown. Releases without the expected Windows artifact
        or a trusted digest are omitted; source and network failures remain retryable.
        """

        speech_entry = speech_model_entry_for_component(component_id)
        if speech_entry is not None:
            return self._available_speech_model_versions(speech_entry)
        runtime_profile = runtime_profile_for_component(component_id)
        if runtime_profile is not None:
            return (
                ComponentVersionChoice(
                    runtime_profile.version,
                    f"{runtime_profile.display_name} · 官方冻结",
                ),
            )
        if component_id.startswith("whisper-model:"):
            entry = WHISPER_MODEL_CATALOG.get(component_id)
            if entry is None:
                return None
            return self._available_huggingface_versions(
                component_id,
                re.compile(re.escape(entry.upstream_filename)),
                local_filename=entry.local_filename,
                repository=_HF_REPOSITORY,
            )
        if component_id == "whisper-vad:silero":
            return self._available_huggingface_versions(
                component_id,
                re.compile(r"ggml-silero-v[^/]+\.bin"),
                repository=_HF_VAD_REPOSITORY,
            )
        if component_id.startswith("hunspell:"):
            dictionary_id = component_id.removeprefix("hunspell:")
            entry = HUNSPELL_CATALOG.get(dictionary_id)
            if entry is None or not entry.installable:
                return None
            if entry.archive is not None:
                return None
            return self._available_hunspell_versions(component_id, entry)

        repository = _GITHUB_HISTORY_REPOSITORIES.get(component_id)
        if repository is None:
            return None

        latest, _latest_assets = self._github_release(repository)
        latest_tag = latest["tag_name"]
        releases = self._get_json_list(
            f"{_GITHUB_API}/{repository}/releases?per_page=100"
        )
        _raise_if_cancelled()
        if component_id in {"whisper-cpu", "whisper-cuda"}:
            latest_tag = self._latest_whisper_candidate(
                component_id, latest, _latest_assets, releases
            ).version

        choices: list[ComponentVersionChoice] = []
        for release in releases[:_GITHUB_HISTORY_SCAN_LIMIT]:
            _raise_if_cancelled()
            if not isinstance(release, dict):
                continue
            tag = release.get("tag_name")
            if (
                not isinstance(tag, str)
                or _INSTALLABLE_RELEASE_TAG_RE.fullmatch(tag) is None
                or tag == latest_tag
                or tag.casefold() == "latest"
                or release.get("draft") is True
                or release.get("prerelease") is True
            ):
                continue
            assets = release.get("assets")
            if not isinstance(assets, list) or not all(
                isinstance(asset, dict) for asset in assets
            ):
                continue
            try:
                candidate = self._candidate_from_release(
                    component_id, release, assets
                )
            except ProviderHTTPError as exc:
                if exc.status_code != 404:
                    raise
                continue
            except (
                _UnsupportedHistoryCandidate,
                ProviderIntegrityError,
                ValueError,
                KeyError,
                TypeError,
            ):
                continue
            label = self._version_choice_label(component_id, release, candidate)
            choices.append(ComponentVersionChoice(tag, label))
            if len(choices) >= _HISTORY_VERSION_LIMIT:
                break
        return tuple(choices)

    @staticmethod
    def _runtime_candidate(profile: RuntimeProfile) -> ComponentCandidate:
        return ComponentCandidate(
            component_id=profile.component_id,
            version=profile.version,
            artifacts=tuple(
                ArtifactCandidate(
                    url=wheel.url,
                    filename=wheel.filename,
                    sha256=wheel.sha256,
                    size=wheel.size,
                    source_type="direct",
                )
                for wheel in profile.files
            ),
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(
                "Each wheel retains its published license", "https://pypi.org/"
            ),
        )

    @staticmethod
    def _version_choice_label(
        component_id: str,
        release: Mapping[str, Any],
        candidate: ComponentCandidate,
    ) -> str:
        if component_id == "ffmpeg":
            filename = candidate.artifacts[0].filename
            match = re.fullmatch(
                r"ffmpeg-N-([0-9]+)-g[0-9a-f]+-win64-gpl\.zip",
                filename,
                flags=re.IGNORECASE,
            )
            if match is not None:
                updated_at = release.get("updated_at")
                date = (
                    updated_at[:10]
                    if isinstance(updated_at, str)
                    and re.match(r"^\d{4}-\d{2}-\d{2}", updated_at)
                    else ""
                )
                build = f"N-{match.group(1)}"
                return f"{date} · {build}" if date else build
        tag = release.get("tag_name")
        return tag if isinstance(tag, str) else candidate.version

    def _candidate_from_release(
        self,
        component_id: str,
        release: Mapping[str, Any],
        assets: list[Mapping[str, Any]],
    ) -> ComponentCandidate:
        """Build one candidate from a release list entry using install checks."""

        version = release.get("tag_name")
        if not isinstance(version, str):
            raise ProviderResponseError("GitHub release is missing tag_name")
        license_info: LicenseInfo
        if component_id == "yt-dlp":
            filename = "yt-dlp.exe"
            artifact_asset = self._asset_named(assets, filename)
            checksum_asset = self._asset_named(
                assets, "SHA2-256SUMS", integrity_asset=True
            )
            checksum_digest = parse_sha256_checksum(
                self._get_text(
                    self._asset_url(checksum_asset),
                    expected_bytes=self._asset_size(checksum_asset),
                ),
                filename,
            )
            api_digest = artifact_asset.get("digest")
            if isinstance(api_digest, str) and api_digest.startswith("sha256:"):
                if self._asset_sha256(artifact_asset) != checksum_digest:
                    raise ProviderIntegrityError(
                        "yt-dlp checksum list disagrees with the GitHub asset digest"
                    )
            artifact = ArtifactCandidate(
                url=self._asset_url(artifact_asset),
                filename=filename,
                sha256=checksum_digest,
                size=self._asset_size(artifact_asset),
                source_type="direct",
            )
            license_info = LicenseInfo(
                "The Unlicense",
                "https://github.com/yt-dlp/yt-dlp/blob/master/LICENSE",
            )
            candidate_version = version
            artifacts = (artifact,)
        elif component_id == "ffmpeg":
            matching = [
                asset
                for asset in assets
                if isinstance(asset.get("name"), str)
                and re.fullmatch(
                    r"ffmpeg-N-[0-9]+-g[0-9a-f]+-win64-gpl\.zip",
                    asset["name"],
                    flags=re.IGNORECASE,
                )
            ]
            if len(matching) != 1:
                raise _UnsupportedHistoryCandidate(
                    "Release does not contain one compatible FFmpeg master asset"
                )
            artifact_asset = matching[0]
            filename = artifact_asset["name"]
            checksum_asset = self._asset_named(
                assets, "checksums.sha256", integrity_asset=True
            )
            checksum_digest = parse_sha256_checksum(
                self._get_text(
                    self._asset_url(checksum_asset),
                    expected_bytes=self._asset_size(checksum_asset),
                ),
                filename,
            )
            github_digest = self._asset_sha256(artifact_asset)
            if checksum_digest != github_digest:
                raise ProviderIntegrityError(
                    "FFmpeg checksum list disagrees with the GitHub asset digest"
                )
            artifact = ArtifactCandidate(
                url=self._asset_url(artifact_asset),
                filename=filename,
                sha256=github_digest,
                size=self._asset_size(artifact_asset),
                source_type="zip",
            )
            license_info = LicenseInfo(
                "GNU General Public License v3.0",
                "https://github.com/BtbN/FFmpeg-Builds/blob/master/LICENSE.txt",
            )
            candidate_version = self._rolling_release_version(release, github_digest)
            artifacts = (artifact,)
        elif component_id == "deno":
            artifact = self._artifact_from_github_digest(
                self._asset_named(
                    assets, "deno-x86_64-pc-windows-msvc.zip"
                ),
                source_type="zip",
            )
            license_info = LicenseInfo(
                "MIT License",
                "https://github.com/denoland/deno/blob/main/LICENSE.md",
            )
            candidate_version = version
            artifacts = (artifact,)
        elif component_id == "pot-provider":
            artifacts = (
                self._artifact_from_github_digest(
                    self._asset_named(assets, "bgutil-pot-windows-x86_64.exe"),
                    source_type="direct",
                ),
                self._artifact_from_github_digest(
                    self._asset_named(assets, "bgutil-ytdlp-pot-provider-rs.zip"),
                    source_type="zip",
                ),
            )
            license_info = LicenseInfo(
                "GNU General Public License v3.0",
                "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/blob/master/LICENSE",
            )
            candidate_version = version
        elif component_id == "whisper-cpu":
            artifact = self._artifact_from_github_digest(
                self._asset_named(assets, "whisper-bin-x64.zip"),
                source_type="zip",
            )
            license_info = LicenseInfo(
                "MIT License",
                "https://github.com/ggml-org/whisper.cpp/blob/master/LICENSE",
            )
            candidate_version = version
            artifacts = (artifact,)
        elif component_id == "whisper-cuda":
            pattern = re.compile(
                rf"(?:whisper-cublas-{WHISPER_CUDA_ABI_MAJOR}(?:\.[0-9]+)+-bin|"
                rf"whisper-bin-win-cuda-{WHISPER_CUDA_ABI_MAJOR}(?:\.[0-9]+)+)-x64\.zip"
            )
            matches = [
                asset
                for asset in assets
                if isinstance(asset.get("name"), str)
                and pattern.fullmatch(asset["name"])
            ]
            if not matches:
                raise _UnsupportedHistoryCandidate(
                    "No whisper-cuda release asset is compatible with catalog CUDA ABI "
                    f"{WHISPER_CUDA_ABI_MAJOR}"
                )
            selected = max(
                matches,
                key=lambda item: tuple(
                    int(part)
                    for part in re.search(r"(\d+(?:\.\d+)+)", item["name"])[1].split(".")
                ),
            )
            artifact = self._artifact_from_github_digest(selected, source_type="zip")
            license_info = LicenseInfo(
                "MIT License",
                "https://github.com/ggml-org/whisper.cpp/blob/master/LICENSE",
            )
            candidate_version = version
            artifacts = (artifact,)
        else:
            raise ProviderResponseError(
                f"Version history is unsupported for {component_id!r}"
            )

        return ComponentCandidate(
            component_id=component_id,
            version=candidate_version,
            artifacts=artifacts,
            source_kind=SourceKind.OFFICIAL,
            license=license_info,
        )

    def _available_huggingface_versions(
        self,
        component_id: str,
        filename_pattern: re.Pattern[str],
        *,
        local_filename: str | None = None,
        repository: str,
    ) -> tuple[ComponentVersionChoice, ...]:
        encoded_repository = quote(repository, safe="/")
        latest = self._hugging_face_file(
            component_id,
            filename_pattern,
            local_filename=local_filename,
            repository=repository,
        )
        commits = self._get_json_list(
            f"https://huggingface.co/api/models/{encoded_repository}/commits/main?limit=100"
        )
        choices: list[ComponentVersionChoice] = []
        seen_digests = {artifact.sha256 for artifact in latest.artifacts}
        seen_revisions = {latest.version}
        attempts = 0
        for commit in commits:
            _raise_if_cancelled()
            if attempts >= _HUGGINGFACE_HISTORY_SCAN_LIMIT:
                break
            if not isinstance(commit, dict):
                continue
            revision = commit.get("id") or commit.get("sha")
            if (
                not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-fA-F]{40,64}", revision) is None
            ):
                continue
            revision = revision.lower()
            if revision in seen_revisions:
                continue
            # Record before I/O: duplicate entries from the API must not repeat
            # the same potentially expensive revision lookup after a failure.
            seen_revisions.add(revision)
            attempts += 1
            try:
                candidate = self._hugging_face_file(
                    component_id,
                    filename_pattern,
                    local_filename=local_filename,
                    repository=repository,
                    revision=revision,
                )
            except ProviderHTTPError as exc:
                if exc.status_code != 404:
                    raise
                continue
            except (
                _UnsupportedHistoryCandidate,
                ProviderIntegrityError,
                ValueError,
                KeyError,
                TypeError,
            ):
                continue
            digest_key = tuple(item.sha256 for item in candidate.artifacts)
            if len(digest_key) != len(set(digest_key)):
                # A bundle with repeated identical files is not a distinct model.
                continue
            if any(item.sha256 in seen_digests for item in candidate.artifacts):
                continue
            seen_digests.update(item.sha256 for item in candidate.artifacts)
            date = commit.get("date") or commit.get("createdAt")
            date_text = date[:10] if isinstance(date, str) and len(date) >= 10 else ""
            label = f"{date_text} · {revision[:10]}" if date_text else revision[:10]
            choices.append(ComponentVersionChoice(revision, label))
            if len(choices) >= _HUGGINGFACE_HISTORY_LIMIT:
                break
        return tuple(choices)

    def _available_speech_model_versions(
        self, entry: SpeechModelCatalogEntry
    ) -> tuple[ComponentVersionChoice, ...]:
        """Return a short list of SHA-verified revisions for one frozen model."""

        encoded_repository = quote(entry.repository, safe="/")
        latest = self._resolve_speech_model(entry)
        commits = self._get_json_list(
            f"https://huggingface.co/api/models/{encoded_repository}/commits/main?limit=100"
        )
        choices: list[ComponentVersionChoice] = []
        latest_identity = tuple(
            (item.filename, item.sha256, item.size) for item in latest.artifacts
        )
        seen_identities = {latest_identity}
        seen_revisions = {latest.version}
        attempts = 0
        for commit in commits:
            _raise_if_cancelled()
            if attempts >= _HUGGINGFACE_HISTORY_SCAN_LIMIT:
                break
            if not isinstance(commit, dict):
                continue
            revision = commit.get("id") or commit.get("sha")
            if (
                not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-fA-F]{40,64}", revision) is None
            ):
                continue
            revision = revision.lower()
            if revision in seen_revisions:
                continue
            seen_revisions.add(revision)
            attempts += 1
            try:
                candidate = self._resolve_speech_model(entry, revision=revision)
            except ProviderHTTPError as exc:
                if exc.status_code != 404:
                    raise
                continue
            except (
                _UnsupportedHistoryCandidate,
                ProviderIntegrityError,
                ProviderResponseError,
                ValueError,
                KeyError,
                TypeError,
            ):
                continue
            identity = tuple(
                (item.filename, item.sha256, item.size) for item in candidate.artifacts
            )
            if identity in seen_identities:
                continue
            seen_identities.add(identity)
            date = commit.get("date") or commit.get("createdAt")
            date_text = date[:10] if isinstance(date, str) and len(date) >= 10 else ""
            label = f"{date_text} · {revision[:10]}" if date_text else revision[:10]
            choices.append(ComponentVersionChoice(revision, label))
            if len(choices) >= _HUGGINGFACE_HISTORY_LIMIT:
                break

        # Keep the reviewed baseline selectable after upstream advances, even
        # when its commit fell outside the API's first page.
        if latest.version != entry.revision and len(choices) < _HUGGINGFACE_HISTORY_LIMIT:
            try:
                baseline = self._resolve_speech_model(entry, revision=entry.revision)
            except (ProviderError, ValueError, KeyError, TypeError):
                baseline = None
            if baseline is not None:
                identity = tuple(
                    (item.filename, item.sha256, item.size)
                    for item in baseline.artifacts
                )
                if identity not in seen_identities:
                    choices.append(
                        ComponentVersionChoice(
                            entry.revision, f"已审核基线 · {entry.revision[:10]}"
                        )
                    )
        return tuple(choices[:_HUGGINGFACE_HISTORY_LIMIT])

    def _resolve_speech_model(
        self,
        entry: SpeechModelCatalogEntry,
        *,
        revision: str | None = None,
    ) -> ComponentCandidate:
        """Resolve only the reviewed flat-file allowlist from one HF SHA."""

        if revision is not None and re.fullmatch(r"[0-9a-f]{40}", revision) is None:
            raise ProviderResponseError("Speech model revision must be an exact official SHA")
        requested_revision = revision
        encoded_repository = quote(entry.repository, safe="/")
        lookup_revision = revision or "main"
        data = self._get_json(
            f"https://huggingface.co/api/models/{encoded_repository}/revision/"
            f"{quote(lookup_revision, safe='')}?blobs=true"
        )
        resolved_revision = data.get("sha")
        siblings = data.get("siblings")
        if (
            not isinstance(resolved_revision, str)
            or re.fullmatch(r"[0-9a-fA-F]{40,64}", resolved_revision) is None
        ):
            raise ProviderIntegrityError("Hugging Face did not return a lockable speech revision")
        resolved_revision = resolved_revision.lower()
        if requested_revision is not None and resolved_revision != requested_revision:
            raise ProviderIntegrityError("Hugging Face resolved a different speech revision")
        if not isinstance(siblings, list):
            raise ProviderResponseError("Hugging Face speech siblings must be a list")
        sibling_by_name: dict[str, Mapping[str, Any]] = {}
        for item in siblings:
            _raise_if_cancelled()
            if not isinstance(item, dict):
                continue
            filename = item.get("rfilename")
            if not isinstance(filename, str):
                continue
            if filename in sibling_by_name:
                raise ProviderIntegrityError("Hugging Face returned duplicate speech filenames")
            sibling_by_name[filename] = item

        artifacts: list[ArtifactCandidate] = []
        inline_files: dict[str, bytes] = {}
        current_identity: dict[str, tuple[int, str]] = {}
        locked_identity = {
            item.filename: (item.size, item.sha256) for item in entry.files
        }
        for locked_file in entry.files:
            _raise_if_cancelled()
            sibling = sibling_by_name.get(locked_file.filename)
            if sibling is None:
                raise ProviderIntegrityError(
                    f"Official speech revision is missing {locked_file.filename!r}"
                )
            lfs = sibling.get("lfs")
            lfs_digest = lfs.get("sha256") if isinstance(lfs, dict) else None
            lfs_size = lfs.get("size") if isinstance(lfs, dict) else None
            if lfs_digest is not None and (
                not isinstance(lfs_digest, str)
                or _SHA256_RE.fullmatch(lfs_digest) is None
            ):
                raise ProviderIntegrityError(
                    f"Official speech file {locked_file.filename!r} has an invalid LFS SHA-256"
                )
            if lfs_size is not None and (type(lfs_size) is not int or lfs_size <= 0):
                raise ProviderIntegrityError(
                    f"Official speech file {locked_file.filename!r} has an invalid LFS size"
                )

            artifact_url = (
                f"https://huggingface.co/{encoded_repository}/resolve/"
                f"{resolved_revision}/{quote(locked_file.filename, safe='')}"
            )
            if locked_file.size > MAX_INLINE_BYTES:
                if not isinstance(lfs_digest, str) or type(lfs_size) is not int:
                    raise ProviderIntegrityError(
                        f"Large speech file {locked_file.filename!r} has no trustworthy LFS identity"
                    )
                digest = lfs_digest.lower()
                size = lfs_size
            else:
                content = self._get_bytes(artifact_url)
                if lfs_size is not None and len(content) != lfs_size:
                    raise ProviderIntegrityError(
                        f"Official speech file {locked_file.filename!r} disagrees with its LFS size"
                    )
                digest = hashlib.sha256(content).hexdigest()
                size = len(content)
                if isinstance(lfs_digest, str) and digest != lfs_digest.lower():
                    raise ProviderIntegrityError(
                        f"Official speech file {locked_file.filename!r} disagrees with its LFS SHA-256"
                    )
                inline_files[locked_file.filename] = content
            if size <= 0:
                raise ProviderIntegrityError(
                    f"Official speech file {locked_file.filename!r} is empty"
                )
            current_identity[locked_file.filename] = (size, digest)
            if resolved_revision == entry.revision and (
                size,
                digest,
            ) != locked_identity[locked_file.filename]:
                raise ProviderIntegrityError(
                    f"Speech baseline file {locked_file.filename!r} differs from the shipped lock"
                )
            artifacts.append(
                ArtifactCandidate(
                    url=artifact_url,
                    filename=locked_file.filename,
                    sha256=digest,
                    size=size,
                    source_type="direct",
                )
            )

        if "config.json" not in inline_files:
            raise ProviderIntegrityError("Official speech revision has no readable config.json")
        parsed_json: dict[str, Mapping[str, Any]] = {}
        for filename, content in inline_files.items():
            if not filename.endswith(".json"):
                continue
            try:
                parsed = json.loads(content.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ProviderIntegrityError(
                    f"Official speech file {filename!r} is not valid JSON"
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderIntegrityError(
                    f"Official speech file {filename!r} is not a JSON object"
                )
            parsed_json[filename] = parsed
        index = parsed_json.get("model.safetensors.index.json")
        if index is not None:
            weight_map = index.get("weight_map")
            if not isinstance(weight_map, dict) or not weight_map:
                raise ProviderIntegrityError("Official safetensors index has no weight_map")
            shard_names: set[str] = set()
            for shard in weight_map.values():
                if (
                    not isinstance(shard, str)
                    or PurePosixPath(shard).name != shard
                    or shard in {".", ".."}
                    or not shard.endswith(".safetensors")
                ):
                    raise ProviderIntegrityError(
                        "Official safetensors index contains an unsafe shard path"
                    )
                shard_names.add(shard)
            expected_shards = {
                item.filename for item in entry.files if item.filename.endswith(".safetensors")
            }
            if shard_names != expected_shards:
                raise ProviderIntegrityError(
                    "Official safetensors index does not match the allowlisted shards"
                )

        return ComponentCandidate(
            component_id=entry.component_id,
            version=resolved_revision,
            artifacts=tuple(artifacts),
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(entry.license_name, entry.license_url),
        )

    def _available_hunspell_versions(
        self, component_id: str, entry: HunspellCatalogEntry
    ) -> tuple[ComponentVersionChoice, ...]:
        assert entry.aff_path is not None and entry.dic_path is not None
        latest = self._resolve_hunspell(component_id, entry)
        commits_by_sha: dict[str, Mapping[str, Any]] = {}
        for path in (entry.dic_path, entry.aff_path):
            _raise_if_cancelled()
            commits_url = (
                f"{_GITHUB_API}/LibreOffice/dictionaries/commits"
                f"?path={quote(path, safe='/')}&per_page=100"
            )
            for commit in self._get_json_list(commits_url):
                _raise_if_cancelled()
                if not isinstance(commit, dict):
                    continue
                sha = commit.get("sha")
                if isinstance(sha, str) and re.fullmatch(
                    r"[0-9a-fA-F]{40}", sha
                ) is not None:
                    commits_by_sha.setdefault(sha.lower(), commit)
        commits = sorted(
            commits_by_sha.values(),
            key=lambda item: str(
                (
                    item.get("commit", {}).get("committer", {}).get("date")
                    if isinstance(item.get("commit"), dict)
                    and isinstance(item["commit"].get("committer"), dict)
                    else ""
                )
            ),
            reverse=True,
        )
        latest_identity = tuple(
            (artifact.filename, artifact.sha256, artifact.size)
            for artifact in latest.artifacts
        )
        seen_identities = {latest_identity}
        choices: list[ComponentVersionChoice] = []
        attempts = 0
        for commit in commits:
            _raise_if_cancelled()
            if attempts >= _HUNSPELL_HISTORY_SCAN_LIMIT:
                break
            if not isinstance(commit, dict):
                continue
            revision = commit.get("sha")
            if (
                not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-fA-F]{40}", revision) is None
            ):
                continue
            revision = revision.lower()
            if revision == latest.version:
                continue
            attempts += 1
            try:
                candidate = self._resolve_hunspell(
                    component_id, entry, version=revision
                )
            except ProviderHTTPError as exc:
                if exc.status_code != 404:
                    raise
                continue
            except (
                _UnsupportedHistoryCandidate,
                ProviderIntegrityError,
                ValueError,
                KeyError,
                TypeError,
            ):
                continue
            identity = tuple(
                (artifact.filename, artifact.sha256, artifact.size)
                for artifact in candidate.artifacts
            )
            if identity in seen_identities:
                continue
            seen_identities.add(identity)
            commit_info = commit.get("commit")
            committer = (
                commit_info.get("committer")
                if isinstance(commit_info, dict)
                else None
            )
            date = committer.get("date") if isinstance(committer, dict) else None
            date_text = date[:10] if isinstance(date, str) and len(date) >= 10 else ""
            label = f"{date_text} · {revision[:10]}" if date_text else revision[:10]
            choices.append(ComponentVersionChoice(revision, label))
            if len(choices) >= _HUNSPELL_HISTORY_LIMIT:
                break
        return tuple(choices)

    @staticmethod
    def _asset_named(
        assets: list[Mapping[str, Any]],
        filename: str,
        *,
        integrity_asset: bool = False,
    ) -> Mapping[str, Any]:
        matches: list[Mapping[str, Any]] = []
        for asset in assets:
            _raise_if_cancelled()
            if asset.get("name") == filename:
                matches.append(asset)
        _raise_if_cancelled()
        if not matches:
            error = ProviderIntegrityError if integrity_asset else ProviderResponseError
            if error is ProviderIntegrityError:
                raise error(f"Release asset not found: {filename}")
            raise _UnsupportedHistoryCandidate(
                f"Release asset not found: {filename}"
            )
        if len(matches) != 1:
            raise _UnsupportedHistoryCandidate(
                f"Release contains duplicate assets: {filename}"
            )
        return matches[0]

    @staticmethod
    def _asset_url(asset: Mapping[str, Any]) -> str:
        url = asset.get("browser_download_url")
        if not isinstance(url, str):
            raise _UnsupportedHistoryCandidate(
                "Release asset is missing its download URL"
            )
        try:
            return _require_https_url(url, "Release asset URL")
        except ValueError as exc:
            raise _UnsupportedHistoryCandidate(str(exc)) from exc

    @staticmethod
    def _asset_size(asset: Mapping[str, Any]) -> int:
        size = asset.get("size")
        if type(size) is not int or size <= 0:
            raise _UnsupportedHistoryCandidate("Release asset has an invalid size")
        return size

    @staticmethod
    def _asset_sha256(asset: Mapping[str, Any]) -> str:
        name = asset.get("name")
        digest_value = asset.get("digest")
        if not isinstance(digest_value, str) or not digest_value.startswith("sha256:"):
            raise ProviderIntegrityError(
                f"Official release does not publish a trusted SHA-256 for {name!r}"
            )
        digest = digest_value.removeprefix("sha256:")
        if _SHA256_RE.fullmatch(digest) is None:
            raise ProviderIntegrityError(
                f"Official release publishes an invalid SHA-256 for {name!r}"
            )
        return digest.lower()

    def _artifact_from_github_digest(
        self, asset: Mapping[str, Any], *, source_type: str
    ) -> ArtifactCandidate:
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            raise ProviderResponseError("Release asset is missing its name")
        return ArtifactCandidate(
            url=self._asset_url(asset),
            filename=name,
            sha256=self._asset_sha256(asset),
            size=self._asset_size(asset),
            source_type=source_type,
        )

    @staticmethod
    def _rolling_release_version(
        release: Mapping[str, Any], artifact_digest: str
    ) -> str:
        release_id = release.get("id")
        updated_at = release.get("updated_at")
        if type(release_id) is not int or release_id <= 0:
            raise ProviderResponseError("Rolling GitHub release is missing a valid ID")
        if not isinstance(updated_at, str):
            raise ProviderResponseError(
                "Rolling GitHub release is missing updated_at"
            )
        try:
            updated = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ProviderResponseError(
                "Rolling GitHub release has an invalid updated_at"
            ) from exc
        if updated.tzinfo is None or updated.utcoffset() is None:
            raise ProviderResponseError(
                "Rolling GitHub release updated_at must include a timezone"
            )
        timestamp = updated.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        return f"rolling-{release_id}-{timestamp}-{artifact_digest[:12]}"

    def _checksummed_release_candidate(
        self,
        component_id: str,
        repository: str,
        filename: str,
        checksum_filename: str,
        *,
        version: str | None = None,
        source_type: str,
        license_info: LicenseInfo,
    ) -> ComponentCandidate:
        release, assets = self._github_release(repository, version)
        version = release["tag_name"]
        artifact_asset = self._asset_named(assets, filename)
        checksum_asset = self._asset_named(
            assets, checksum_filename, integrity_asset=True
        )
        checksum_text = self._get_text(
            self._asset_url(checksum_asset),
            expected_bytes=self._asset_size(checksum_asset),
        )
        artifact = ArtifactCandidate(
            url=self._asset_url(artifact_asset),
            filename=filename,
            sha256=parse_sha256_checksum(checksum_text, filename),
            size=self._asset_size(artifact_asset),
            source_type=source_type,
        )
        return ComponentCandidate(
            component_id=component_id,
            version=version,
            artifacts=(artifact,),
            source_kind=SourceKind.OFFICIAL,
            license=license_info,
        )

    def _resolve_yt_dlp(self, *, version: str | None = None) -> ComponentCandidate:
        return self._checksummed_release_candidate(
            "yt-dlp",
            "yt-dlp/yt-dlp",
            "yt-dlp.exe",
            "SHA2-256SUMS",
            version=version,
            source_type="direct",
            license_info=LicenseInfo(
                "The Unlicense",
                "https://github.com/yt-dlp/yt-dlp/blob/master/LICENSE",
            ),
        )

    def _resolve_ffmpeg(self, *, version: str | None = None) -> ComponentCandidate:
        release, assets = self._github_release("BtbN/FFmpeg-Builds", version)
        if version is None:
            artifact_asset = self._asset_named(
                assets, "ffmpeg-master-latest-win64-gpl.zip"
            )
        else:
            matches = [
                asset
                for asset in assets
                if isinstance(asset.get("name"), str)
                and re.fullmatch(
                    r"ffmpeg-N-[0-9]+-g[0-9a-f]+-win64-gpl\.zip",
                    asset["name"],
                    flags=re.IGNORECASE,
                )
            ]
            if len(matches) != 1:
                raise ProviderResponseError(
                    "Release does not contain one compatible FFmpeg master asset"
                )
            artifact_asset = matches[0]
        filename = artifact_asset.get("name")
        if not isinstance(filename, str):
            raise ProviderResponseError("Release asset is missing its name")
        checksum_asset = self._asset_named(
            assets, "checksums.sha256", integrity_asset=True
        )
        checksum_digest = parse_sha256_checksum(
            self._get_text(
                self._asset_url(checksum_asset),
                expected_bytes=self._asset_size(checksum_asset),
            ),
            filename,
        )
        github_digest = self._asset_sha256(artifact_asset)
        if checksum_digest != github_digest:
            raise ProviderIntegrityError(
                "FFmpeg checksum list disagrees with the GitHub asset digest"
            )
        artifact = ArtifactCandidate(
            url=self._asset_url(artifact_asset),
            filename=filename,
            sha256=github_digest,
            size=self._asset_size(artifact_asset),
            source_type="zip",
        )
        return ComponentCandidate(
            component_id="ffmpeg",
            version=self._rolling_release_version(release, github_digest),
            artifacts=(artifact,),
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(
                "GNU General Public License v3.0",
                "https://github.com/BtbN/FFmpeg-Builds/blob/master/LICENSE.txt",
            ),
        )

    def _resolve_deno(self, *, version: str | None = None) -> ComponentCandidate:
        return self._candidate_from_github_digest(
            "deno",
            "denoland/deno",
            "deno-x86_64-pc-windows-msvc.zip",
            version=version,
            source_type="zip",
            license_info=LicenseInfo(
                "MIT License",
                "https://github.com/denoland/deno/blob/main/LICENSE.md",
            ),
        )

    def _candidate_from_github_digest(
        self,
        component_id: str,
        repository: str,
        asset_name: str | None = None,
        *,
        asset_pattern: re.Pattern[str] | None = None,
        version: str | None = None,
        asset_missing_error: str = "Matching Windows release asset not found",
        source_type: str,
        license_info: LicenseInfo,
    ) -> ComponentCandidate:
        release, assets = self._github_release(repository, version)
        version = release["tag_name"]
        if asset_name is not None:
            asset = self._asset_named(assets, asset_name)
        else:
            matches: list[Mapping[str, Any]] = []
            for item in assets:
                _raise_if_cancelled()
                if (
                    isinstance(item.get("name"), str)
                    and asset_pattern is not None
                    and asset_pattern.fullmatch(item["name"])
                ):
                    matches.append(item)
            if not matches:
                raise ProviderResponseError(asset_missing_error)
            # 版本号比较必须按数字段，字典序会把 12.4.0 排在 12.10.0 之后。
            asset = max(matches, key=lambda item: _natural_sort_key(item["name"]))
            asset_name = asset["name"]
        artifact = self._artifact_from_github_digest(
            asset, source_type=source_type
        )
        return ComponentCandidate(
            component_id=component_id,
            version=version,
            artifacts=(artifact,),
            source_kind=SourceKind.OFFICIAL,
            license=license_info,
        )

    def _resolve_pot_provider(self, *, version: str | None = None) -> ComponentCandidate:
        release, assets = self._github_release(
            "jim60105/bgutil-ytdlp-pot-provider-rs", version
        )
        artifacts = (
            self._artifact_from_github_digest(
                self._asset_named(assets, "bgutil-pot-windows-x86_64.exe"),
                source_type="direct",
            ),
            self._artifact_from_github_digest(
                self._asset_named(assets, "bgutil-ytdlp-pot-provider-rs.zip"),
                source_type="zip",
            ),
        )
        return ComponentCandidate(
            component_id="pot-provider",
            version=release["tag_name"],
            artifacts=artifacts,
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(
                "GNU General Public License v3.0",
                "https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/blob/master/LICENSE",
            ),
        )

    def _resolve_whisper_bundle(
        self, *, cuda: bool, version: str | None = None
    ) -> ComponentCandidate:
        component_id = "whisper-cuda" if cuda else "whisper-cpu"
        release, assets = self._github_release("ggml-org/whisper.cpp", version)
        if version is not None:
            return self._candidate_from_release(component_id, release, assets)
        return self._latest_whisper_candidate(component_id, release, assets)

    def _latest_whisper_candidate(
        self,
        component_id: str,
        latest: Mapping[str, Any],
        assets: list[Mapping[str, Any]],
        releases: list[Mapping[str, Any]] | None = None,
    ) -> ComponentCandidate:
        """Select the newest stable Windows bundle, skipping source-only releases.

        Upstream now publishes source-only version tags and separate nightly builds.
        Keep the stable-release policy and require the official digest as before.
        """
        try:
            return self._candidate_from_release(component_id, latest, assets)
        except _UnsupportedHistoryCandidate as error:
            missing_error = error
        if releases is None:
            releases = self._get_json_list(
                f"{_GITHUB_API}/ggml-org/whisper.cpp/releases?per_page=100"
            )
        for release in releases[:_GITHUB_HISTORY_SCAN_LIMIT]:
            _raise_if_cancelled()
            if not isinstance(release, dict):
                continue
            tag = release.get("tag_name")
            if (
                not isinstance(tag, str)
                or _INSTALLABLE_RELEASE_TAG_RE.fullmatch(tag) is None
                or release.get("draft") is True
                or release.get("prerelease") is True
                or tag == latest["tag_name"]
            ):
                continue
            release_assets = release.get("assets")
            if not isinstance(release_assets, list) or not all(
                isinstance(asset, dict) for asset in release_assets
            ):
                continue
            try:
                return self._candidate_from_release(component_id, release, release_assets)
            except _UnsupportedHistoryCandidate:
                continue
        raise missing_error

    def _hugging_face_file(
        self,
        component_id: str,
        filename_pattern: re.Pattern[str],
        *,
        local_filename: str | None = None,
        repository: str = _HF_REPOSITORY,
        revision: str = "main",
    ) -> ComponentCandidate:
        if not isinstance(revision, str) or re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", revision
        ) is None:
            raise ProviderResponseError("Hugging Face revision is not installable")
        requested_revision = revision
        encoded_repository = quote(repository, safe="/")
        api_url = (
            f"https://huggingface.co/api/models/{encoded_repository}/revision/"
            f"{quote(revision, safe='')}"
            "?blobs=true"
        )
        data = self._get_json(api_url)
        resolved_revision = data.get("sha")
        siblings = data.get("siblings")
        if (
            not isinstance(resolved_revision, str)
            or re.fullmatch(r"[0-9a-fA-F]{40,64}", resolved_revision) is None
        ):
            raise ProviderIntegrityError("Hugging Face did not return a lockable revision")
        if requested_revision != "main" and (
            resolved_revision.casefold() != requested_revision.casefold()
        ):
            raise ProviderIntegrityError("Hugging Face resolved a different revision")
        revision = resolved_revision
        if not isinstance(siblings, list):
            raise ProviderResponseError("Hugging Face siblings must be a list")
        matches: list[Mapping[str, Any]] = []
        for item in siblings:
            _raise_if_cancelled()
            if (
                isinstance(item, dict)
                and isinstance(item.get("rfilename"), str)
                and filename_pattern.fullmatch(item["rfilename"])
            ):
                matches.append(item)
        _raise_if_cancelled()
        if not matches:
            raise _UnsupportedHistoryCandidate(
                "Hugging Face model file was not found"
            )
        selected = max(matches, key=lambda item: _natural_sort_key(item["rfilename"]))
        lfs = selected.get("lfs")
        digest = lfs.get("sha256") if isinstance(lfs, dict) else None
        size = lfs.get("size") if isinstance(lfs, dict) else None
        if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
            raise ProviderIntegrityError(
                "Hugging Face model file has no trustworthy LFS SHA-256"
            )
        if type(size) is not int or size <= 0:
            raise _UnsupportedHistoryCandidate(
                "Hugging Face model file has an invalid size"
            )
        remote_filename = selected["rfilename"]
        artifact_url = (
            f"https://huggingface.co/{encoded_repository}/resolve/"
            f"{revision}/{quote(remote_filename, safe='/')}"
        )
        artifact = ArtifactCandidate(
            url=artifact_url,
            filename=local_filename or remote_filename,
            sha256=digest,
            size=size,
            source_type="direct",
        )
        return ComponentCandidate(
            component_id=component_id,
            version=revision.lower(),
            artifacts=(artifact,),
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(
                "MIT License",
                "https://github.com/ggml-org/whisper.cpp/blob/master/LICENSE",
            ),
        )

    def _resolve_whisper_model(
        self,
        entry: WhisperModelCatalogEntry,
        *,
        revision: str | None = None,
    ) -> ComponentCandidate:
        return self._hugging_face_file(
            entry.component_id,
            re.compile(re.escape(entry.upstream_filename)),
            local_filename=entry.local_filename,
            revision=revision or "main",
        )

    def _resolve_silero(self, *, revision: str | None = None) -> ComponentCandidate:
        return self._hugging_face_file(
            "whisper-vad:silero",
            re.compile(r"ggml-silero-v[^/]+\.bin"),
            repository=_HF_VAD_REPOSITORY,
            revision=revision or "main",
        )

    def _resolve_hunspell(
        self,
        component_id: str,
        entry: HunspellCatalogEntry,
        *,
        version: str | None = None,
    ) -> ComponentCandidate:
        if entry.archive is not None:
            if version is not None:
                raise ProviderResponseError(
                    "Static dictionary archives expose only their bundled version"
                )
            assert entry.upstream_url is not None
            artifact = ArtifactCandidate(
                url=entry.upstream_url,
                filename=entry.archive.filename,
                sha256=entry.archive.sha256,
                size=entry.archive.size,
                source_type="zip",
            )
            return ComponentCandidate(
                component_id=component_id,
                version=f"archive-{entry.archive.sha256[:12]}",
                artifacts=(artifact,),
                source_kind=SourceKind.OFFICIAL,
                license=None,
            )

        if version is None:
            commit_data = self._get_json(
                f"{_GITHUB_API}/LibreOffice/dictionaries/commits/master"
            )
            revision = commit_data.get("sha")
        else:
            revision = version
        if not isinstance(revision, str) or re.fullmatch(r"[0-9a-fA-F]{40}", revision) is None:
            raise ProviderIntegrityError("LibreOffice did not return a lockable commit")
        artifacts: list[ArtifactCandidate] = []
        assert entry.aff_path is not None and entry.dic_path is not None
        for relative_path in (entry.aff_path, entry.dic_path):
            _raise_if_cancelled()
            filename = relative_path.rsplit("/", 1)[-1]
            url = (
                "https://raw.githubusercontent.com/LibreOffice/dictionaries/"
                f"{revision}/{quote(relative_path, safe='/')}"
            )
            content = self._get_bytes(url)
            artifacts.append(
                ArtifactCandidate(
                    url=url,
                    filename=filename,
                    sha256=hashlib.sha256(content).hexdigest(),
                    size=len(content),
                    source_type="direct",
                )
            )
        return ComponentCandidate(
            component_id=component_id,
            version=revision.lower(),
            artifacts=tuple(artifacts),
            source_kind=SourceKind.OFFICIAL,
            license=LicenseInfo(
                "See upstream dictionary license",
                "https://github.com/LibreOffice/dictionaries/tree/"
                f"{revision}/{quote(entry.aff_path.rsplit('/', 1)[0], safe='/')}",
            ),
        )


class FallbackManifestProvider(_HTTPSProvider):
    """Read one user-approved remote manifest; never selected automatically."""

    def __init__(
        self,
        manifest_url: str | None,
        *,
        user_consented: bool,
        session: Any | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        now: Callable[[], datetime] | None = None,
        _local_only: bool = False,
    ) -> None:
        if not user_consented:
            raise FallbackConsentRequired(
                "The user must explicitly consent to the fallback manifest"
            )
        if _local_only:
            if manifest_url is not None:
                raise ValueError("A local-only fallback provider cannot have a URL")
            self.manifest_url = None
        else:
            if manifest_url is None:
                raise ManifestValidationError("Manifest URL must be an absolute HTTPS URL")
            try:
                self.manifest_url = _require_https_url(manifest_url, "Manifest URL")
            except ValueError as exc:
                raise ManifestValidationError(str(exc)) from exc
        super().__init__(session=session, timeout=timeout)
        self._now = now or (lambda: datetime.now(UTC))

    @staticmethod
    def _datetime(value: Any, field: str) -> datetime:
        if not isinstance(value, str):
            raise ManifestValidationError(f"Manifest {field} must be an ISO-8601 string")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ManifestValidationError(
                f"Manifest {field} must be a valid ISO-8601 timestamp"
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ManifestValidationError(f"Manifest {field} must include a timezone")
        return parsed.astimezone(UTC)

    def resolve(
        self,
        component_id: str,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> ComponentCandidate:
        context_token = _PROVIDER_CANCELLATION_TOKEN.set(cancellation_token)
        try:
            _raise_if_cancelled()
            if self.manifest_url is None:
                raise ManifestValidationError(
                    "Remote fallback manifest URL is unavailable"
                )
            data = self._get_json(self.manifest_url)
            _raise_if_cancelled()
            candidate = self._candidate_from_data(data, component_id)
            _raise_if_cancelled()
            return candidate
        finally:
            _PROVIDER_CANCELLATION_TOKEN.reset(context_token)

    def _candidate_from_data(
        self,
        data: Mapping[str, Any],
        component_id: str,
        *,
        enforce_expiration: bool = True,
    ) -> ComponentCandidate:
        _raise_if_cancelled()
        if type(data.get("schema")) is not int or data["schema"] != 1:
            raise ManifestValidationError("Fallback manifest schema must equal 1")
        generated_at = self._datetime(data.get("generated_at"), "generated_at")
        expires_at = self._datetime(data.get("expires_at"), "expires_at")
        if generated_at >= expires_at:
            raise ManifestValidationError("Manifest generation must precede expiration")
        now = self._now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Injected clock must return a timezone-aware datetime")
        if enforce_expiration and expires_at <= now.astimezone(UTC):
            raise ManifestValidationError("Fallback manifest has expired")
        if generated_at > now.astimezone(UTC):
            raise ManifestValidationError("Fallback manifest generation is in the future")
        if data.get("platform") != "windows-x64":
            raise ManifestValidationError("Fallback manifest platform must be windows-x64")

        components = data.get("components")
        if not isinstance(components, list) or not components:
            raise ManifestValidationError("Manifest components must be a non-empty list")
        ids: list[str] = []
        matches: list[Mapping[str, Any]] = []
        for item in components:
            _raise_if_cancelled()
            if not isinstance(item, dict):
                raise ManifestValidationError(
                    "Manifest contains an invalid component entry"
                )
            value = item.get("id")
            if not isinstance(value, str) or not value:
                raise ManifestValidationError(
                    "Every manifest component must have an ID"
                )
            ids.append(value)
            if value == component_id:
                matches.append(item)
        _raise_if_cancelled()
        if len(ids) != len(set(ids)):
            raise ManifestValidationError("Manifest contains duplicate component IDs")
        if len(matches) != 1:
            raise ManifestValidationError(
                f"Manifest does not contain requested component {component_id!r}"
            )
        entry = matches[0]
        version = entry.get("version")
        if not isinstance(version, str) or not version.strip():
            raise ManifestValidationError("Manifest component version must not be empty")
        raw_artifacts = entry.get("artifacts")
        if not isinstance(raw_artifacts, list) or not raw_artifacts:
            raise ManifestValidationError("Manifest component artifacts must be non-empty")
        try:
            parsed_artifacts: list[ArtifactCandidate] = []
            for item in raw_artifacts:
                _raise_if_cancelled()
                if not isinstance(item, dict):
                    continue
                parsed_artifacts.append(
                    ArtifactCandidate(
                        url=item["url"],
                        filename=item["filename"],
                        sha256=item["sha256"],
                        size=item["size"],
                        source_type=item["source_type"],
                    )
                )
            artifacts = tuple(parsed_artifacts)
            _raise_if_cancelled()
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestValidationError(f"Manifest artifact is invalid: {exc}") from exc
        if len(artifacts) != len(raw_artifacts):
            raise ManifestValidationError("Manifest contains an invalid artifact entry")
        for artifact in artifacts:
            _raise_if_cancelled()
            if is_mutable_artifact_url(artifact.url):
                raise ManifestValidationError(
                    "Manifest artifact URL is mutable and cannot be bound to a fixed digest"
                )

        raw_license = entry.get("license")
        license_info: LicenseInfo | None = None
        if raw_license is not None:
            if not isinstance(raw_license, dict):
                raise ManifestValidationError("Manifest license must be an object")
            try:
                license_info = LicenseInfo(
                    name=raw_license["name"],
                    url=raw_license["url"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ManifestValidationError(f"Manifest license is invalid: {exc}") from exc
        return ComponentCandidate(
            component_id=component_id,
            version=version,
            artifacts=artifacts,
            source_kind=SourceKind.FALLBACK,
            license=license_info,
        )


class BundledFallbackManifestProvider(FallbackManifestProvider):
    """Read the shipped static manifest only after explicit user consent."""

    def __init__(
        self,
        *,
        user_consented: bool,
        manifest_path: str | Path | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(
            None,
            user_consented=user_consented,
            now=now,
            _local_only=True,
        )
        self.manifest_path = Path(manifest_path or BUNDLED_FALLBACK_MANIFEST_PATH)

    def resolve(
        self,
        component_id: str,
        *,
        cancellation_token: CancellationToken | None = None,
    ) -> ComponentCandidate:
        context_token = _PROVIDER_CANCELLATION_TOKEN.set(cancellation_token)
        try:
            _raise_if_cancelled()
            try:
                text = self.manifest_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ManifestValidationError(
                    f"Bundled fallback manifest is unavailable: {self.manifest_path}"
                ) from exc
            _raise_if_cancelled()
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ManifestValidationError(
                    "Bundled fallback manifest contains invalid JSON"
                ) from exc
            _raise_if_cancelled()
            if not isinstance(data, dict):
                raise ManifestValidationError("Fallback manifest must be a JSON object")
            # A bundled manifest is part of the installed application, not remotely
            # replaceable metadata. Its integrity-locked artifacts remain usable even
            # after the maintenance timestamp, while remote manifests still expire.
            candidate = self._candidate_from_data(
                data, component_id, enforce_expiration=False
            )
            _raise_if_cancelled()
            return candidate
        finally:
            _PROVIDER_CANCELLATION_TOKEN.reset(context_token)
