"""Load and normalize settings for the bilibili upload core."""

from __future__ import annotations

from typing import Any, Mapping

from .models import UploadSettings


DEFAULT_UPLOAD_SETTINGS = UploadSettings()

#: Upload lines accepted by upstream ``BiliBili.upload_file`` (bili_webup.py:398-437).
#: Anything else falls back to ``AUTO``, which makes upstream probe for the fastest
#: endpoint instead of pinning a CDN that may not exist.
SUPPORTED_LINES = ("AUTO", "bda2", "cs-bda2", "bldsa", "tx", "txa", "alia", "estx", "akbd")


def _string(value: Any, default: str = "") -> str:
    return value.strip() if isinstance(value, str) else default


def _integer(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return min(maximum, max(minimum, parsed))


def _tags(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return default
    return tuple(tag.strip() for tag in value if isinstance(tag, str) and tag.strip())


def _line(value: Any, default: str) -> str:
    candidate = _string(value)
    return candidate if candidate in SUPPORTED_LINES else default


def _copyright(value: Any, default: int) -> int:
    """Fall back to ``default`` on any out-of-range value -- never clamp.

    Clamping is what ``_integer`` does, and it is wrong here: ``0`` or ``-3``
    would land on ``1`` (self-made), and a self-made archive is exempt from the
    ``copyright == 2`` "source is mandatory" check in ``validate_archive_meta``.
    A corrupt settings file must not be able to silently reclassify a reprint as
    original work; falling back to the caller's default keeps the stricter
    branch in play.
    """
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed in (1, 2) else default


def load_upload_settings(mapping: Mapping[str, Any] | None) -> UploadSettings:
    """Normalize persisted values into an immutable settings DTO.

    Unknown keys are dropped rather than carried along, and out-of-range values are
    clamped or replaced by the default instead of raising -- a bad stored setting
    must never make the upload page unopenable.
    """
    data = mapping if isinstance(mapping, Mapping) else {}
    return UploadSettings(
        default_tid=_integer(
            data.get("default_tid"), DEFAULT_UPLOAD_SETTINGS.default_tid, minimum=1, maximum=100000
        ),
        default_copyright=_copyright(data.get("default_copyright"), DEFAULT_UPLOAD_SETTINGS.default_copyright),
        default_tags=_tags(data.get("default_tags"), DEFAULT_UPLOAD_SETTINGS.default_tags),
        default_source=_string(data.get("default_source"), DEFAULT_UPLOAD_SETTINGS.default_source),
        line=_line(data.get("line"), DEFAULT_UPLOAD_SETTINGS.line),
        # Upstream defaults to 3 concurrent chunk tasks (bili_webup.py:56, :398).
        threads=_integer(data.get("threads"), DEFAULT_UPLOAD_SETTINGS.threads, minimum=1, maximum=16),
        credential_dir=_string(data.get("credential_dir"), DEFAULT_UPLOAD_SETTINGS.credential_dir),
    )


def upload_settings_to_mapping(settings: UploadSettings) -> dict[str, Any]:
    """Return the canonical persisted upload settings mapping."""
    return {
        "default_tid": settings.default_tid,
        "default_copyright": settings.default_copyright,
        "default_tags": list(settings.default_tags),
        "default_source": settings.default_source,
        "line": settings.line,
        "threads": settings.threads,
        "credential_dir": settings.credential_dir,
    }
