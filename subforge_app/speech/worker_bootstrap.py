"""Small isolated entry point for the speech worker supervisor.

Run with the project venv interpreter using ``-I -S``.  Before importing the
application worker, this module removes inherited Python overrides, disables
bytecode/user-site use, and exposes only the trusted source root plus the
interpreter's standard library paths.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _prepare_environment() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(
                encoding="utf-8",
                errors="strict" if stream is sys.stdout else "backslashreplace",
                newline="\n",
            )
    project_root = Path(__file__).resolve().parents[2]
    os.environ.pop("PYTHONPATH", None)
    os.environ.pop("PYTHONHOME", None)
    os.environ.pop("PYTHONUSERBASE", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    sys.dont_write_bytecode = True
    # -I excludes the caller's working directory and user site.  The project
    # root is the only application path added to that standard-library path.
    sys.path.insert(0, str(project_root))

    # This trusted constants module imports only pathlib and defines all local
    # data locations in one place.
    from subforge_app.local_data_paths import SPEECH_CACHE_DIR

    cache_root = Path(SPEECH_CACHE_DIR)
    cache_locations = {
        "HF_HOME": cache_root / "huggingface",
        "HF_HUB_CACHE": cache_root / "huggingface" / "hub",
        "TRANSFORMERS_CACHE": cache_root / "huggingface" / "transformers",
        "TORCH_HOME": cache_root / "torch",
        "NUMBA_CACHE_DIR": cache_root / "numba",
        "XDG_CACHE_HOME": cache_root / "xdg",
    }
    for key, path in cache_locations.items():
        os.environ[key] = str(path)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 2:
        return 2
    _prepare_environment()
    from subforge_app.speech.worker import run_worker

    return run_worker(arguments[0], arguments[1])


if __name__ == "__main__":
    raise SystemExit(main())
