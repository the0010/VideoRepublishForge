"""Make an ``os.replace`` target writable on Windows, and put it back on failure.

Windows refuses ``os.replace`` onto a file carrying the read-only attribute with
``PermissionError``, which silently turned "保存" into a no-op in two places
(``subforge_app/bili_drafts.py`` and ``media_sink/bili/credential.py``).
``subforge_app/user_settings.py``:597 already handled it inline for the settings
snapshot; this is that same treatment, extracted so the call sites cannot drift.

Exposed as a context manager rather than a ``replace()`` wrapper on purpose: the
callers keep making the ``os.replace`` call themselves, which keeps their own
module-level ``os`` patchable by the existing tests and keeps the atomic step
visible where it happens.

POSIX has no equivalent problem -- directory write permission is what governs a
rename there -- so the whole dance is a no-op off Windows.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path
from typing import Iterator

__all__ = ["writable_replace_target"]


@contextlib.contextmanager
def writable_replace_target(target: str | Path) -> Iterator[None]:
    """Clear ``target``'s read-only bit for the duration of the block.

    The original mode is restored if the block raises and the file is still
    there, so a failed save never leaves a file the user deliberately protected
    sitting there writable.  A successful replace consumes the target, so there
    is nothing to restore.
    """
    target_path = Path(target)
    original_mode: int | None = None
    if os.name == "nt":
        try:
            original_mode = target_path.stat().st_mode
        except OSError:
            original_mode = None
        if original_mode is not None and not original_mode & stat.S_IWRITE:
            with contextlib.suppress(OSError):
                os.chmod(target_path, original_mode | stat.S_IWRITE)
    try:
        yield
    except Exception:
        if (
            original_mode is not None
            and not original_mode & stat.S_IWRITE
            and target_path.exists()
        ):
            with contextlib.suppress(OSError):
                os.chmod(target_path, original_mode)
        raise
