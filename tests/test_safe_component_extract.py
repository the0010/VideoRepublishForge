from __future__ import annotations

import hashlib
import stat
import zipfile

import pytest

from subforge_app.components.installer import (
    ExtractionLimits,
    InstallError,
    UnsafeArchiveError,
    safe_extract_zip,
)
from subforge_app.components import installer


def make_zip(path, entries, *, compression=zipfile.ZIP_STORED):
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, content in entries:
            archive.writestr(name, content)


@pytest.mark.parametrize(
    "member",
    [
        "../escape.exe",
        "/absolute.exe",
        "C:/drive.exe",
        "\\\\server\\share\\unc.exe",
        "safe.exe:payload",
    ],
)
def test_rejects_absolute_traversing_drive_unc_and_ads_paths(tmp_path, member):
    archive = tmp_path / "malicious.zip"
    make_zip(archive, [(member, b"bad")])

    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip(archive, tmp_path / "out")

    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "escape.exe").exists()


def test_rejects_symlinks(tmp_path):
    archive_path = tmp_path / "symlink.zip"
    link = zipfile.ZipInfo("link")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(link, "target")

    with pytest.raises(UnsafeArchiveError, match="Symlink"):
        safe_extract_zip(archive_path, tmp_path / "out")


def test_rejects_case_collisions(tmp_path):
    archive = tmp_path / "collision.zip"
    make_zip(archive, [("Bin/tool.exe", b"one"), ("bin/TOOL.exe", b"two")])

    with pytest.raises(UnsafeArchiveError, match="conflict"):
        safe_extract_zip(archive, tmp_path / "out")


def test_allowlist_extracts_only_selected_and_enforces_required_files(tmp_path):
    archive = tmp_path / "component.zip"
    make_zip(
        archive,
        [
            ("bin/tool.exe", b"tool"),
            ("licenses/LICENSE", b"license"),
            ("docs/readme", b"no"),
        ],
    )

    extracted = safe_extract_zip(
        archive,
        tmp_path / "out",
        allowlist=("bin/*", "licenses/LICENSE"),
        required_files=("bin/tool.exe",),
    )

    assert extracted == ("bin/tool.exe", "licenses/LICENSE")
    assert (tmp_path / "out/bin/tool.exe").read_bytes() == b"tool"
    assert not (tmp_path / "out/docs").exists()

    with pytest.raises(InstallError, match="Required"):
        safe_extract_zip(
            archive,
            tmp_path / "missing",
            allowlist=("licenses/*",),
            required_files=("bin/tool.exe",),
        )


def test_rejects_file_count_size_and_compression_ratio_limits(tmp_path):
    too_many = tmp_path / "many.zip"
    make_zip(too_many, [("a", b"a"), ("b", b"b")])
    with pytest.raises(UnsafeArchiveError, match="file-count"):
        safe_extract_zip(
            too_many,
            tmp_path / "many",
            limits=ExtractionLimits(max_files=1),
        )

    too_large = tmp_path / "large.zip"
    make_zip(too_large, [("large", b"1234")])
    with pytest.raises(UnsafeArchiveError, match="size limit"):
        safe_extract_zip(
            too_large,
            tmp_path / "large",
            limits=ExtractionLimits(max_file_size=3),
        )

    compressed = tmp_path / "compressed.zip"
    make_zip(compressed, [("zeros", b"0" * 10_000)], compression=zipfile.ZIP_DEFLATED)
    with pytest.raises(UnsafeArchiveError, match="compression-ratio"):
        safe_extract_zip(
            compressed,
            tmp_path / "compressed",
            limits=ExtractionLimits(max_compression_ratio=2),
        )


def test_zip_candidate_identity_is_checked_before_zipfile_reads(tmp_path, monkeypatch):
    archive = tmp_path / "component.zip"
    make_zip(archive, [("tool.exe", b"tool")])
    expected = archive.read_bytes()
    opened_values = []
    real_zipfile = zipfile.ZipFile

    def recording_zipfile(value, *args, **kwargs):
        opened_values.append(value)
        return real_zipfile(value, *args, **kwargs)

    monkeypatch.setattr(installer.zipfile, "ZipFile", recording_zipfile)
    safe_extract_zip(
        archive,
        tmp_path / "out",
        expected_sha256=hashlib.sha256(expected).hexdigest(),
        expected_size=len(expected),
    )

    assert opened_values and hasattr(opened_values[0], "read")
    assert (tmp_path / "out/tool.exe").read_bytes() == b"tool"


def test_zip_candidate_identity_mismatch_is_rejected(tmp_path):
    archive = tmp_path / "component.zip"
    make_zip(archive, [("tool.exe", b"evil")])

    with pytest.raises(InstallError, match="SHA-256"):
        safe_extract_zip(
            archive,
            tmp_path / "out",
            expected_sha256=hashlib.sha256(b"different").hexdigest(),
            expected_size=archive.stat().st_size,
        )


@pytest.mark.parametrize(
    "member",
    ["NUL", "CON", "COM1", "LPT1.exe", "aux/tool.exe", "nul.txt"],
)
def test_rejects_windows_reserved_device_names(tmp_path, member):
    """保留设备名打开的是设备而不是文件：``NUL`` 成员写入被丢弃，摘要与大小
    校验却照常通过，调用方会拿到一份磁盘上并不存在的「已解包」清单。"""

    archive = tmp_path / "reserved.zip"
    make_zip(archive, [(member, b"payload bytes")])

    with pytest.raises(UnsafeArchiveError, match="reserved device name"):
        safe_extract_zip(archive, tmp_path / "out")

    assert not (tmp_path / "out").exists()


def test_ordinary_names_that_merely_contain_a_reserved_word_are_accepted(tmp_path):
    """正向对照：只是包含保留字的普通文件名不得被误杀。"""

    archive = tmp_path / "ordinary.zip"
    make_zip(
        archive,
        [("console.exe", b"a"), ("bin/nullify.dll", b"b"), ("com10.txt", b"c")],
    )

    members = safe_extract_zip(archive, tmp_path / "out")

    assert set(members) == {"console.exe", "bin/nullify.dll", "com10.txt"}
    assert (tmp_path / "out" / "console.exe").read_bytes() == b"a"


def test_rejects_existing_reparse_point_in_destination_chain(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating a directory symlink is not permitted")
    archive = tmp_path / "component.zip"
    make_zip(archive, [("tool.exe", b"tool")])

    with pytest.raises(UnsafeArchiveError, match="Reparse"):
        safe_extract_zip(archive, link / "out")

    assert not (outside / "out").exists()
