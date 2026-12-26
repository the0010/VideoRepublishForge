"""Copy Git-listed text sources to an independent checkout, never user data.

This is a test snapshot, not the source-release/archive workflow. Neither the
source index nor its working files are changed. Git metadata is private to the
new checkout; its object database is shared read-only with the source checkout.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path, PurePosixPath


TEXT_SUFFIXES = frozenset({
    ".py", ".md", ".cs", ".xaml", ".json", ".jsonl", ".txt", ".bat",
    ".ps1", ".csproj", ".props", ".targets", ".toml", ".html", ".manifest",
    ".sln", ".config", ".ini", ".svg", ".aff", ".dic", ".xml", ".yml",
    ".yaml", ".tsv", ".lock",
})
SOURCE_DIRECTORIES = frozenset({
    "core", "gui", "media_sink", "media_source", "subforge_app", "tests",
    "whisper_transcribe", "frontend", "resources", "third_party_licenses", "docs",
})
ROOT_SOURCE_FILES = frozenset({
    ".gitignore", ".gitattributes", ".ruff.toml", ".env.example", "readme.md", "agents.md",
    "license", "license.txt", "pytest.ini", "pyproject.toml", "requirements.txt", "requirements-dev.txt",
})
BLOCKED_PARTS = frozenset({
    ".git", "local_data", "state", "legacy_json", ".venv", "venv", "__pycache__",
    "bin", "obj", ".vs", ".nuget", ".dotnet", "packages", "publish", "artifacts",
    "testresults", "tools", "cpp", "cppcublas", "backups", "downloads", "outputs",
})
BLOCKED_NAMES = frozenset({
    "api_config.json", "ui_settings.json", "terms.json", "glossary.json",
    "proper_nouns.json", "online_video_settings.json", "session.json", "tasks.json",
})
MARKER = Path(".git/info/winui-smoke.json")


def source_path_allowed(value: str) -> bool:
    """An allowlist plus runtime-name exclusions, even for accidentally tracked data."""
    path = PurePosixPath(value)
    parts = tuple(part.lower() for part in path.parts)
    if (not parts or path.is_absolute() or ".." in parts or ":" in value
            or "\\" in value or any(part in BLOCKED_PARTS for part in parts)):
        return False
    if len(parts) > 1 and parts[0] not in SOURCE_DIRECTORIES:
        return False
    name = parts[-1]
    if (len(parts) == 1 and name not in ROOT_SOURCE_FILES
            and path.suffix.lower() not in {".py", ".ps1", ".bat"}
            and not name.endswith(".example.json")):
        return False
    sensitive_document = (path.suffix.lower() in {".json", ".txt"}
                          and name.startswith(("cookies", "credential", "bili_drafts",
                                               "video_submission_session", ".cookie-")))
    if (name in BLOCKED_NAMES or sensitive_document
            or (name.startswith(".env") and name != ".env.example")):
        return False
    return path.suffix.lower() in TEXT_SUFFIXES or name in {".gitignore", ".gitattributes", ".env.example", "license"}


def _git(root: Path, *arguments: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(root), *arguments], stderr=subprocess.PIPE, timeout=60,
    )


def _listed_sources(root: Path) -> list[str]:
    output = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted({os.fsdecode(item) for item in output.split(b"\0") if item
                   and source_path_allowed(os.fsdecode(item))})


def _source_bytes(root: Path, relative: str) -> bytes | None:
    path = root / relative
    # Reject links/junctions before opening, including links in an ancestor.
    for node in (path, *path.parents):
        if node == root:
            break
        if node.is_symlink() or node.is_junction():
            raise ValueError(f"Linked source is not allowed: {relative}")
    if not path.exists():
        return None  # preserve deletions of tracked files
    if not path.is_file():
        raise ValueError(f"Source is not a regular file: {relative}")
    data = path.read_bytes()
    if b"\0" in data:
        raise ValueError(f"Binary content in text source: {relative}")
    data.decode("utf-8-sig")  # fail closed rather than copying an unknown payload
    return data


def create_snapshot(source: Path, destination: Path, *, python: Path) -> dict:
    source, destination = source.resolve(), destination.resolve()
    if destination.exists():
        raise ValueError("The smoke checkout must be a new directory.")
    if source == destination or source.is_relative_to(destination):
        raise ValueError("The smoke checkout cannot contain its source.")
    if Path(os.fsdecode(_git(source, "rev-parse", "--show-toplevel")).strip()).resolve() != source:
        raise ValueError("Run the smoke entry from a Git checkout root.")
    head = _git(source, "rev-parse", "HEAD").decode("ascii").strip()
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--local", "--shared", "--no-hardlinks", "--no-checkout",
         "--", str(source), str(destination)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    _git(destination, "read-tree", "HEAD")
    if _git(destination, "rev-parse", "HEAD").decode("ascii").strip() != head:
        raise RuntimeError("Source HEAD changed while creating the smoke checkout.")
    paths = _listed_sources(source)
    fingerprints: dict[str, str | None] = {}
    for relative in paths:
        data = _source_bytes(source, relative)
        fingerprints[relative] = None if data is None else hashlib.sha256(data).hexdigest()
        if data is not None:
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    # Detect concurrent editing before any test can use an incoherent snapshot.
    if paths != _listed_sources(source) or head != _git(source, "rev-parse", "HEAD").decode("ascii").strip():
        raise RuntimeError("Source changed during snapshot creation; no tests were started.")
    for relative, expected in fingerprints.items():
        data = _source_bytes(source, relative)
        if (None if data is None else hashlib.sha256(data).hexdigest()) != expected:
            raise RuntimeError(f"Source changed during snapshot creation: {relative}")
    marker = {"source": str(source), "checkout": str(destination), "python": str(python.resolve()),
              "head": head, "files": len([item for item in fingerprints.values() if item is not None]),
              "deleted": len([item for item in fingerprints.values() if item is None])}
    (destination / MARKER).write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    return marker


def require_snapshot(root: Path) -> dict:
    root = root.resolve()
    marker = json.loads((root / MARKER).read_text(encoding="utf-8"))
    if Path(marker["checkout"]).resolve() != root or Path(marker["source"]).resolve() == root:
        raise ValueError("Internal smoke stages require an independent smoke checkout.")
    return marker
