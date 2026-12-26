"""API connectivity check and model fetching with scripted clients (no network)."""

from __future__ import annotations

import time

import pytest

from core.llm.types import APIConfig
from subforge_app.application.api_tools_domain import ApiToolsDomain
from subforge_app.frontend_bridge.protocol import ProtocolError


def pump(domain, predicate):
    events = []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        events += domain.tick()
        if predicate():
            return events
        time.sleep(0.01)
    raise AssertionError("not reached")


def config():
    return APIConfig(provider="OpenAI", base_url="https://api.example.test/v1", model="m", api_key="SECRET-KEY-123")


def test_check_reports_each_endpoint_and_redacts_the_key():
    def checker(candidate):
        raise RuntimeError("401 bad key SECRET-KEY-123 in header")

    domain = ApiToolsDomain(api_config=config, checker=checker)
    domain.check()
    events = pump(domain, lambda: not domain.state()["checking"])
    results = domain.state()["results"]
    assert results[0]["label"] == "主 API" and not results[0]["ok"] and "SECRET-KEY-123" not in results[0]["detail"]
    assert events[-1]["event"] == "api.tools_changed" and "SECRET-KEY-123" not in repr(events)


def test_check_without_endpoint_data_and_success_text():
    domain = ApiToolsDomain(api_config=lambda: APIConfig(provider="OpenAI", base_url="", model="", api_key=""))
    domain.check()
    assert "请先填写" in domain.state()["results"][0]["detail"]
    ok = ApiToolsDomain(api_config=config, checker=lambda c: None)
    ok.check()
    pump(ok, lambda: not ok.state()["checking"])
    assert ok.state()["results"][0]["ok"] is True and ok.stop()


def test_fetch_models_returns_sorted_unique_ids_and_errors_are_safe():
    domain = ApiToolsDomain(api_config=config, model_lister=lambda c: ["b", "a", "b"])
    domain.fetch_models({"side": "main"})
    pump(domain, lambda: not domain.state()["fetching"])
    assert domain.state()["models"]["main"] == ["a", "b"]
    failing = ApiToolsDomain(api_config=config, model_lister=lambda c: (_ for _ in ()).throw(RuntimeError("boom SECRET-KEY-123")))
    failing.fetch_models({"side": "main"})
    pump(failing, lambda: "main" in failing.state()["model_errors"])
    assert "SECRET-KEY-123" not in failing.state()["model_errors"]["main"]
    with pytest.raises(ProtocolError):
        domain.fetch_models({"side": "x"})
    with pytest.raises(ProtocolError):
        ApiToolsDomain(api_config=config).fetch_models({"side": "backup"})
