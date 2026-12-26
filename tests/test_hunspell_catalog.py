from __future__ import annotations

import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

from subforge_app.components.hunspell_catalog import (
    HUNSPELL_ENTRIES,
    INSTALLABLE_HUNSPELL_ENTRIES,
    HunspellCatalogError,
    load_hunspell_catalog,
    load_hunspell_catalog_or_degrade,
)

_RAW_BASE = "https://raw.githubusercontent.com/LibreOffice/dictionaries/master/"


def test_static_catalog_contains_direct_pairs_and_controlled_archives():
    supported = [entry for entry in HUNSPELL_ENTRIES if entry.supported]
    archives = [entry for entry in HUNSPELL_ENTRIES if entry.archive is not None]

    assert len(supported) == 75
    assert len(archives) == 18
    assert len(INSTALLABLE_HUNSPELL_ENTRIES) == 93
    assert all(entry.aff_path and entry.dic_path for entry in supported)
    assert all(entry.upstream_url and entry.reason for entry in archives)
    assert all(entry.aff_path is None and entry.dic_path is None for entry in archives)
    assert all(entry.installable for entry in HUNSPELL_ENTRIES)
    assert all(entry.archive is None for entry in supported)


def test_catalog_parser_rejects_unknown_fields_and_coerced_booleans(tmp_path):
    valid_entry = {
        "dictionary_id": "en_US",
        "english_name": "English (United States)",
        "native_name": "English (United States)",
        "description": "English dictionary",
        "supported": True,
        "aff_path": "en/en_US.aff",
        "dic_path": "en/en_US.dic",
        "upstream_url": None,
        "reason": None,
    }
    document = {
        "schema": 2,
        "upstream_repository": "LibreOffice/dictionaries",
        "archive_layouts": {},
        "entries": [valid_entry],
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert load_hunspell_catalog(path)[0].dictionary_id == "en_US"

    valid_entry["supported"] = 1
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(HunspellCatalogError, match="boolean"):
        load_hunspell_catalog(path)

    valid_entry["supported"] = True
    valid_entry["unexpected"] = "value"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(HunspellCatalogError, match="exactly"):
        load_hunspell_catalog(path)


def test_archive_metadata_is_exposed_and_strictly_validated(tmp_path):
    archive = {
        "filename": "sample.oxt",
        "size": 123,
        "sha256": "a" * 64,
        "aff_member": "dictionaries/source.aff",
        "dic_member": "dictionaries/source.dic",
    }
    entry = {
        "dictionary_id": "sample",
        "english_name": "Sample",
        "native_name": "Sample",
        "description": "Sample dictionary",
        "supported": False,
        "aff_path": None,
        "dic_path": None,
        "upstream_url": "https://example.test/sample.oxt",
        "reason": "Archive source",
    }
    document = {
        "schema": 2,
        "upstream_repository": "LibreOffice/dictionaries",
        "archive_layouts": {"sample": archive},
        "entries": [entry],
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    parsed = load_hunspell_catalog(path)[0]

    assert parsed.installable
    assert parsed.archive is not None
    assert parsed.archive.aff_member == "dictionaries/source.aff"

    invalid_values = (
        ("filename", "../sample.oxt", "filename"),
        ("size", 0, "positive integer"),
        ("sha256", "A" * 64, "lowercase"),
        ("aff_member", "../source.aff", "invalid"),
    )
    for field, value, message in invalid_values:
        archive[field] = value
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(HunspellCatalogError, match=message):
            load_hunspell_catalog(path)
        archive[field] = {
            "filename": "sample.oxt",
            "size": 123,
            "sha256": "a" * 64,
            "aff_member": "dictionaries/source.aff",
        }[field]

    archive["unexpected"] = True
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(HunspellCatalogError, match="exactly"):
        load_hunspell_catalog(path)


def _head_status(relative_path: str) -> tuple[str, int | Exception]:
    """HEAD 一个上游路径：返回状态码，网络层失败则返回异常本身。"""
    request = urllib.request.Request(_RAW_BASE + relative_path, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return relative_path, response.status
    except urllib.error.HTTPError as error:
        return relative_path, error.code
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        return relative_path, error


def classify_head_results(
    results: list[tuple[str, int | Exception]]
) -> tuple[list[str], list[str]]:
    """把一批 HEAD 结果分成「上游确实缺失的路径」与「本机够不着的路径」。

    150 次请求里只要**一次**碰上瞬时网络错误就整条 `pytest.skip`，会把已经拿到的
    149 个结果全部丢掉——上游真删了词典也不会报出来。判定离线的条件必须是
    **全部**请求都失败；只要有一个拿到了 HTTP 状态码，那批结果就有诊断价值。
    """
    missing = sorted(
        path for path, status in results if not isinstance(status, Exception) and status != 200
    )
    unreachable = sorted(
        path for path, status in results if isinstance(status, Exception)
    )
    return missing, unreachable


@pytest.mark.network
def test_supported_entries_resolve_on_the_upstream_repository():
    """契约测试：所有 supported 条目的 aff/dic 必须在上游 master 上真实存在。"""
    paths = [
        path
        for entry in HUNSPELL_ENTRIES
        if entry.supported
        for path in (entry.aff_path, entry.dic_path)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_head_status, paths))

    missing, unreachable = classify_head_results(results)
    if len(unreachable) == len(results):
        first_error = next(status for _, status in results if isinstance(status, Exception))
        pytest.skip(f"上游整体不可达，跳过网络契约测试：{first_error}")

    assert not missing, (
        f"上游返回非 200 的词典路径：{missing}"
        + (f"（另有 {len(unreachable)} 条因瞬时网络错误未判定）" if unreachable else "")
    )


# --- 批次 8b：S3 P3 ---


def test_an_unreadable_catalog_degrades_to_an_empty_list_instead_of_breaking_imports(
    tmp_path, caplog
):
    """损坏的词典清单只应让词典管理为空，不得炸掉整条组件导入链。"""

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    with caplog.at_level("ERROR", logger="subforge_app.components.hunspell_catalog"):
        entries = load_hunspell_catalog_or_degrade(broken)

    assert entries == ()
    assert any("Hunspell" in record.getMessage() for record in caplog.records)
    with pytest.raises(HunspellCatalogError):
        load_hunspell_catalog(broken)


def test_a_valid_catalog_still_loads_through_the_degrading_reader():
    """正向对照：清单完好时退化读取必须返回与严格读取完全相同的条目。"""

    assert load_hunspell_catalog_or_degrade() == load_hunspell_catalog()
    assert HUNSPELL_ENTRIES == load_hunspell_catalog()


# --- 批次 8d：S9 P3（上游契约测试的离线判据） ---


def test_one_transient_error_no_longer_discards_the_other_results():
    """一次瞬时网络错误不得让 149 个已拿到的结果全部作废。"""
    results = [
        ("en/en_US.aff", 200),
        ("en/en_US.dic", TimeoutError("transient")),
        ("xx/deleted.aff", 404),
    ]

    missing, unreachable = classify_head_results(results)

    assert missing == ["xx/deleted.aff"], "上游真删掉的路径必须仍被报出来"
    assert unreachable == ["en/en_US.dic"]
    assert len(unreachable) != len(results), "不该判定为离线"


def test_a_fully_unreachable_upstream_is_still_reported_as_offline():
    """正向对照：全部请求都失败时仍然判定离线（这才是应该跳过的情形）。"""
    results = [
        ("en/en_US.aff", OSError("no route")),
        ("en/en_US.dic", TimeoutError("timed out")),
    ]

    missing, unreachable = classify_head_results(results)

    assert missing == []
    assert len(unreachable) == len(results)


def test_a_fully_healthy_upstream_reports_nothing():
    """正向对照：全部 200 时既不缺失也不离线。"""
    assert classify_head_results([("a", 200), ("b", 200)]) == ([], [])
