from __future__ import annotations

import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from subforge_app.components import bootstrap
from subforge_app.components.bootstrap import (
    BuiltinDictionaryBootstrapError,
    ensure_builtin_en_us,
)
from subforge_app.local_data_paths import BUILTIN_DICTIONARIES_DIR, PROJECT_ROOT


def _source_pair(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "en_US.aff").write_bytes(b"SET UTF-8\n")
    (source / "en_US.dic").write_bytes(b"1\nword\n")
    return source


def test_builtin_source_is_the_bundled_hunspell_directory():
    assert BUILTIN_DICTIONARIES_DIR == PROJECT_ROOT / "resources" / "hunspell"


def test_first_run_imports_only_the_en_us_pair(tmp_path):
    source = _source_pair(tmp_path)
    (source / "fr.aff").write_bytes(b"not copied")
    target = tmp_path / "runtime" / "dictionaries"

    result = ensure_builtin_en_us(source, target)

    assert result.status == "imported"
    assert {path.name for path in result.copied_files} == {"en_US.aff", "en_US.dic"}
    assert {path.name for path in target.iterdir()} == {"en_US.aff", "en_US.dic"}
    assert (target / "en_US.aff").read_bytes() == b"SET UTF-8\n"
    assert (target / "en_US.dic").read_bytes() == b"1\nword\n"


def test_repeated_bootstrap_is_idempotent_and_does_not_overwrite(tmp_path):
    source = _source_pair(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    (target / "en_US.aff").write_bytes(b"user aff")
    (target / "en_US.dic").write_bytes(b"user dic")

    first = ensure_builtin_en_us(source, target)
    second = ensure_builtin_en_us(source, target)

    assert first.status == second.status == "already_present"
    assert not first.changed and not second.changed
    assert (target / "en_US.aff").read_bytes() == b"user aff"
    assert (target / "en_US.dic").read_bytes() == b"user dic"


@pytest.mark.parametrize("existing_name", ["en_US.aff", "en_US.dic"])
def test_partial_pair_keeps_the_user_file_and_adds_only_the_missing_file(
    tmp_path, existing_name
):
    source = _source_pair(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    (target / existing_name).write_bytes(b"user-owned")

    result = ensure_builtin_en_us(source, target)

    missing_name = ({"en_US.aff", "en_US.dic"} - {existing_name}).pop()
    assert result.status == "repaired"
    assert [path.name for path in result.copied_files] == [missing_name]
    assert (target / existing_name).read_bytes() == b"user-owned"
    assert (target / "en_US.aff").is_file()
    assert (target / "en_US.dic").is_file()


@pytest.mark.parametrize("bad_name", ["en_US.aff", "en_US.dic"])
def test_missing_or_empty_source_pair_fails_without_publishing(tmp_path, bad_name):
    source = _source_pair(tmp_path)
    (source / bad_name).unlink()
    target = tmp_path / "target"

    with pytest.raises(BuiltinDictionaryBootstrapError):
        ensure_builtin_en_us(source, target)

    assert not target.exists()


@pytest.mark.serial
def test_concurrent_calls_finish_with_one_complete_pair(tmp_path):
    source = _source_pair(tmp_path)
    target = tmp_path / "target"

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(
            executor.map(lambda _: ensure_builtin_en_us(source, target), range(24))
        )

    assert sum(result.status == "imported" for result in results) == 1
    assert (target / "en_US.aff").read_bytes() == b"SET UTF-8\n"
    assert (target / "en_US.dic").read_bytes() == b"1\nword\n"
    assert not list(target.glob("*.tmp"))


class _OsSpy:
    """只在 bootstrap 模块内替身 ``os``，记录每一次 ``close`` 的 fd。"""

    def __init__(self) -> None:
        self.closed: list[int] = []

    def __getattr__(self, name):
        return getattr(os, name)

    def close(self, fd):
        self.closed.append(fd)
        return os.close(fd)


def _handed_out_descriptors(monkeypatch) -> list[int]:
    handed_out: list[int] = []
    real_mkstemp = tempfile.mkstemp

    def spy_mkstemp(*args, **kwargs):
        descriptor, name = real_mkstemp(*args, **kwargs)
        handed_out.append(descriptor)
        return descriptor, name

    monkeypatch.setattr(bootstrap.tempfile, "mkstemp", spy_mkstemp)
    return handed_out


@pytest.mark.parametrize("failure", ["copy_error", "empty_copy"])
def test_copy_failure_never_closes_a_descriptor_owned_by_the_file_object(
    tmp_path, monkeypatch, failure
):
    """``os.fdopen`` 接管 fd 后再 ``os.close`` 是二次关闭：多线程下那个 fd 号
    可能已被别的线程新开的文件或 socket 复用，会静默关掉无关对象。"""

    source = _source_pair(tmp_path)
    target = tmp_path / "target"
    handed_out = _handed_out_descriptors(monkeypatch)
    spy = _OsSpy()
    monkeypatch.setattr(bootstrap, "os", spy)

    if failure == "copy_error":

        def copyfileobj(origin, destination, *args, **kwargs):
            raise OSError(28, "No space left on device")

    else:

        def copyfileobj(origin, destination, *args, **kwargs):
            return None  # 一个字节都没写，触发 "copied file is empty"

    monkeypatch.setattr(bootstrap.shutil, "copyfileobj", copyfileobj)

    with pytest.raises(BuiltinDictionaryBootstrapError):
        ensure_builtin_en_us(source, target)

    assert handed_out, "mkstemp 替身没有生效，本用例不成立"
    assert [fd for fd in spy.closed if fd in handed_out] == []
    assert not list(target.glob("*.tmp"))


def test_a_failing_fdopen_still_closes_the_descriptor_it_did_not_take_over(
    tmp_path, monkeypatch
):
    """正向对照：``fdopen`` 自己失败时没有任何对象接管 fd，必须由这里关掉。"""

    source = _source_pair(tmp_path)
    target = tmp_path / "target"
    handed_out = _handed_out_descriptors(monkeypatch)
    spy = _OsSpy()

    def failing_fdopen(descriptor, *args, **kwargs):
        raise OSError("injected fdopen failure")

    spy.fdopen = failing_fdopen  # type: ignore[method-assign]
    monkeypatch.setattr(bootstrap, "os", spy)

    with pytest.raises(BuiltinDictionaryBootstrapError):
        ensure_builtin_en_us(source, target)

    assert handed_out
    assert [fd for fd in spy.closed if fd in handed_out] == handed_out
    assert not list(target.glob("*.tmp"))
