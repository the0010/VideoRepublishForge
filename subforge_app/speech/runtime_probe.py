"""Isolated import smoke test for a staged speech runtime."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _source_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--path", required=True)
    arguments = parser.parse_args()

    # -I -S keeps the main venv, user site, .pth files, and global packages out
    # of import resolution. Add only the trusted source and the staged profile.
    sys.dont_write_bytecode = True
    source = _source_root()
    sys.path.insert(0, str(source))
    from subforge_app.local_data_paths import SPEECH_CACHE_DIR

    cache_root = Path(SPEECH_CACHE_DIR)
    for name, path in {
        "HF_HOME": cache_root / "huggingface",
        "HF_HUB_CACHE": cache_root / "huggingface" / "hub",
        "TRANSFORMERS_CACHE": cache_root / "huggingface" / "transformers",
        "TORCH_HOME": cache_root / "torch",
        "NUMBA_CACHE_DIR": cache_root / "numba",
        "XDG_CACHE_HOME": cache_root / "xdg",
    }.items():
        os.environ[name] = str(path)
    from subforge_app.components.runtime_catalog import get_runtime_profile
    from subforge_app.speech.runtime import (
        RUNTIME_DLL_DIRECTORIES,
        validate_runtime_staging,
    )

    profile = get_runtime_profile(arguments.profile)
    root = validate_runtime_staging(profile.profile_id, arguments.path)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    sys.path.insert(0, str(root))
    add_dll_directory = getattr(os, "add_dll_directory", None)
    dll_handles = []
    if callable(add_dll_directory):
        for relative in RUNTIME_DLL_DIRECTORIES:
            candidate = root.joinpath(*relative.split("/"))
            if candidate.is_dir():
                dll_handles.append(add_dll_directory(str(candidate)))

    import numpy
    import torch
    import transformers

    if torch.__version__ != profile.torch:
        raise RuntimeError("staged torch version does not match its profile")
    if transformers.__version__ != profile.transformers:
        raise RuntimeError("staged transformers version does not match its profile")
    if numpy.__version__ == "":
        raise RuntimeError("staged numpy version is missing")
    if profile.profile_id.startswith("qwen-"):
        from qwen_asr import Qwen3ASRModel, Qwen3ForcedAligner

        if Qwen3ASRModel is None or Qwen3ForcedAligner is None:
            raise RuntimeError("Qwen inference imports are unavailable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
