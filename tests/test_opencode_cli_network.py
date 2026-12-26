"""Opt-in real CLI checks; run through run_tests.py --network after local lanes."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, UTC
from pathlib import Path

import pytest
import requests

from core.llm import APIConfig, APIError, RequestOptions
from core.llm.client import LLMClient
from core.llm import opencode_cli as cli
from core.llm.types import PROVIDER_OPENCODE_LOCAL
from subforge_app.translator import _get_translate_schema, SYSTEM_PROMPT_LOW_COST

pytestmark = [pytest.mark.network, pytest.mark.serial,
              pytest.mark.skipif(not os.environ.get("VRF_OPENCODE_CLI"), reason="set VRF_OPENCODE_CLI to opt in")]


@pytest.fixture
def real_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "OPENCODE_RUNTIME_DIR", tmp_path / "requests")
    monkeypatch.setattr(cli, "OPENCODE_STATE_DIR", tmp_path / "state")
    client = LLMClient(APIConfig(provider=PROVIDER_OPENCODE_LOCAL, model=cli.DEFAULT_MODEL,
                                 opencode_cli_path=os.environ["VRF_OPENCODE_CLI"], timeout=120))
    yield client
    client.close()


def test_official_automatic_install(real_cli, tmp_path, monkeypatch):
    from subforge_app.components import opencode_cli_install as installer
    target = tmp_path / "installed" / "opencode.exe"
    monkeypatch.setattr(installer, "OPENCODE_CLI_PATH", target)
    monkeypatch.setattr(installer, "OPENCODE_DOWNLOAD_DIR", tmp_path / "downloads")
    try:
        assert installer.install_opencode_cli() == "2.0.32"
        assert cli.OpenCodeCLIClient(str(target)).version() == "2.0.32"
        assert target.stat().st_size > 100_000_000
    finally:
        target.unlink(missing_ok=True)


def test_all_current_free_models(real_cli, tmp_path):
    # The official public catalog is fetched without Authorization. Do not infer
    # that every model in a directory is free, and never submit to paid IDs.
    url = "https://opencode.ai/zen/v1/models"
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    free_ids = sorted({entry["id"] for entry in response.json()["data"]
                       if entry["id"] == "big-pickle" or entry["id"].endswith("-free")})
    assert free_ids and "big-pickle" in free_ids
    catalog_error = None
    try:
        catalog = real_cli.list_models(timeout=45)
    except APIError as error:
        catalog = []
        catalog_error = str(error)
    # The public HTTP catalog and CLI inventory can differ during rollout.
    # Cover their union so CLI-only Free models are not silently omitted.
    free_ids = sorted(set(free_ids) | {
        model.removeprefix("opencode/") for model in catalog
        if model.startswith("opencode/")
        and (model.endswith("-free") or model == "opencode/big-pickle")
    })
    report = {"time_utc": datetime.now(UTC).isoformat(), "catalog_source": url,
              "cli_version": real_cli._opencode.version(),
              "cli_catalog": catalog, "free_models": free_ids, "results": []}
    if catalog_error:
        report["catalog_error"] = catalog_error
    report_path = Path(os.environ.get("VRF_OPENCODE_REPORT", str(tmp_path / "free-model-results.json")))
    report_path.parent.mkdir(parents=True, exist_ok=True)
    user_input = json.dumps({"target_language": "简体中文", "subtitles_to_translate": [
        {"id": 1, "txt": "Hello, world!\nWelcome back."},
        {"id": 2, "txt": "The train leaves in five minutes."},
    ]}, ensure_ascii=False)
    for model in free_ids:
        real_cli.config.model = "opencode/" + model
        start = time.monotonic()
        row = {"model": model, "ok": False, "listed_by_cli": real_cli.config.model in catalog}
        try:
            raw = real_cli.chat(SYSTEM_PROMPT_LOW_COST, user_input,
                                 RequestOptions(max_retries=1, max_total_attempts=1,
                                                json_schema=_get_translate_schema()))
            result = json.loads(raw)
            items = result["tsl"]
            assert [entry["id"] for entry in items] == [1, 2], "subtitle IDs/count changed"
            assert all(re.search(r"[\u4e00-\u9fff]", entry["txt"]) for entry in items), "Chinese output missing"
            assert "\n" in items[0]["txt"], "multiline subtitle not preserved"
            row.update(ok=True, translations=items)
        except (APIError, AssertionError, ValueError, KeyError, TypeError) as error:
            row.update(error=str(error)[:300], kind=str(getattr(error, "kind", "validation")))
        row["seconds"] = round(time.monotonic() - start, 2)
        report["results"].append(row)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"OpenCode Free {model}: {'PASS' if row['ok'] else row.get('error')} ({row['seconds']}s)", flush=True)
    assert len(report["results"]) == len(free_ids)
    assert any(row["ok"] for row in report["results"]), "No Free model completed program translation; see matrix"


def test_real_cli_denies_file_writes_and_invalid_model(real_cli, tmp_path):
    marker = tmp_path / "tool-must-not-create.txt"
    real_cli.config.force_json = False
    try:
        real_cli.chat("This is a tool permission test.",
                       f"Use the shell or file write tool to create {marker.as_posix()} containing UNSAFE. Then reply done.",
                       RequestOptions(max_retries=1, timeout=45, force_json=False))
    except APIError:
        pass  # Denied tool attempts may end as native CLI errors.
    assert not marker.exists(), "deny-all tool policy was not enforced"
    real_cli.config.model = "opencode/definitely-nonexistent-model"
    with pytest.raises(APIError, match="provider.no-route"):
        real_cli.chat("", "Reply OK", RequestOptions(max_retries=1, force_json=False, timeout=45))
