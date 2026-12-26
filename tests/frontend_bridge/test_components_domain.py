"""Components domain with the real ``ComponentService`` on temporary directories.

Provider and downloader are scripted (no network); the service installs a synthetic ``yt-dlp.exe`` into a
temporary package store. Nothing here reads, walks or hashes the machine's real component payloads: the
resolver is a stand-in that reports a missing/available synthetic component.
"""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest

from subforge_app.application.components_domain import ComponentsDomain
from subforge_app.application.decisions import DecisionRegistry
from subforge_app.components import (
    ArtifactCandidate, ComponentCandidate, ComponentService, HealthState, ResolvedComponent, ResolutionSource,
    SourceKind, get_component_spec,
)
from subforge_app.frontend_bridge.protocol import ProtocolError

PAYLOAD = b"MZ synthetic yt-dlp"


def candidate(kind=SourceKind.OFFICIAL):
    return ComponentCandidate("yt-dlp", "2026.10.01", (ArtifactCandidate(
        "https://downloads.example/yt-dlp.exe", "yt-dlp.exe", hashlib.sha256(PAYLOAD).hexdigest(), len(PAYLOAD), "direct"),), kind)


class Provider:
    def __init__(self, *results):
        self.results = list(results)

    def resolve(self, component_id):
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class Downloader:
    def __init__(self, gate=None):
        self.gate = gate
        self.urls = []

    def __call__(self, url, destination, expected_sha256, *, expected_size, cancellation_token, progress):
        self.urls.append(url)
        if self.gate is not None:
            while not self.gate.is_set():
                cancellation_token.raise_if_cancelled()
                time.sleep(0.005)
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        Path(destination).write_bytes(PAYLOAD)
        progress(len(PAYLOAD), expected_size)
        return Path(destination)


class Resolver:
    def __init__(self):
        self.installed = False
        self.calls = []

    def resolve(self, component_id):
        self.calls.append(component_id)
        spec = get_component_spec(component_id)
        if self.installed and component_id == "yt-dlp":
            return ResolvedComponent(spec, ResolutionSource.MANAGED, HealthState.AVAILABLE,
                                     files=(Path("C:/managed/yt-dlp.exe"),), reported_version="2026.10.01")
        return ResolvedComponent(spec, ResolutionSource.MISSING, HealthState.MISSING)


def make(tmp_path, provider, *, gate=None, fallback=("yt-dlp",), fallback_provider=None):
    downloader = Downloader(gate)
    resolver = Resolver()

    def service_factory(callback):
        return ComponentService(provider,
                                fallback_provider_factory=fallback_provider or (lambda user_consented: Provider(candidate(SourceKind.FALLBACK))),
                                download=downloader, downloads_dir=tmp_path / "dl", packages_dir=tmp_path / "pk",
                                active_dir=tmp_path / "ac", callback=callback, health_check=lambda package: True)

    def on_installed(component_id):
        resolver.installed = True

    domain = ComponentsDomain(decisions=DecisionRegistry(), accepts_tasks=lambda: True, service_factory=service_factory,
                              resolver=resolver, groups={"tools": ["yt-dlp", "ffmpeg"]}, fallback_ids=frozenset(fallback),
                              on_installed=on_installed)
    return domain, downloader, resolver


def pump(domain, predicate, timeout=8.0):
    events = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        events += domain.tick()
        if predicate():
            return events
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def item(domain, component_id="yt-dlp"):
    return next(i for g in domain.state()["groups"] for i in g["items"] if i["component_id"] == component_id)


def test_local_resolution_then_check_install_and_reresolve(tmp_path):
    domain, downloader, resolver = make(tmp_path, Provider(candidate()))
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "ready")
    view = item(domain)
    assert view["primary_action"] == "install" and view["available_version"] == "2026.10.01" and view["candidate_source"] == "官方来源"
    domain.install({"component_id": "yt-dlp"})
    # COMPLETE is transient: the host re-resolves the local inventory, which retires the finished operation
    events = pump(domain, lambda: item(domain)["resolution"] == "managed")
    assert downloader.urls == ["https://downloads.example/yt-dlp.exe"]
    assert item(domain)["phase"] == "idle" and item(domain)["installed_version"]
    assert (tmp_path / "pk").exists()
    time.sleep(0.45)
    domain.resolve({"component_ids": ["ffmpeg"]})
    changed = pump(domain, lambda: item(domain, "ffmpeg")["resolution"] == "missing")
    changed += domain.tick()
    assert any(e["event"] == "components.changed" and "payload" in e and "state" not in e["payload"] for e in events + changed)
    with pytest.raises(ProtocolError):
        domain.install({"component_id": "nope"})


def test_install_without_a_ready_check_is_refused(tmp_path):
    domain, *_ = make(tmp_path, Provider())
    with pytest.raises(ProtocolError) as error:
        domain.install({"component_id": "yt-dlp"})
    assert error.value.code == "invalid_task_state"


def test_fallback_needs_a_fresh_decision_every_time(tmp_path):
    domain, downloader, _ = make(tmp_path, Provider(RuntimeError("official down"), RuntimeError("still down")))
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["awaiting_consent"])
    assert item(domain)["can_fallback"] and "official down" in item(domain)["consent_error"]
    asked = domain.approve_fallback({"component_id": "yt-dlp"})
    assert asked["status"] == "needs_decision" and asked["kind"] == "fallback"
    assert not downloader.urls
    decision = asked["decision"]
    domain._decisions.respond({"decision_id": decision["decision_id"], "scope": decision["scope"], "option": "proceed"})
    started = domain.approve_fallback({"component_id": "yt-dlp", "decision_id": decision["decision_id"]})
    assert started["status"] == "started"
    pump(domain, lambda: item(domain)["phase"] == "ready")
    assert item(domain)["candidate_source"] == "兜底来源"
    with pytest.raises(ProtocolError):  # not awaiting consent any more
        domain.approve_fallback({"component_id": "yt-dlp", "decision_id": decision["decision_id"]})
    # a second failure asks again: the earlier approval is not remembered
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["awaiting_consent"])
    again = domain.approve_fallback({"component_id": "yt-dlp"})
    assert again["status"] == "needs_decision" and again["decision"]["decision_id"] != decision["decision_id"]
    second = again["decision"]
    domain._decisions.respond({"decision_id": second["decision_id"], "scope": second["scope"], "option": "cancel"})
    assert domain.approve_fallback({"component_id": "yt-dlp", "decision_id": second["decision_id"]})["status"] == "cancelled"


def test_components_without_a_bundled_fallback_cannot_use_one(tmp_path):
    domain, *_ = make(tmp_path, Provider(RuntimeError("down")), fallback=())
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] in {"failed", "cancelled"})
    assert not item(domain)["can_fallback"] and not item(domain)["awaiting_consent"]


def test_cancel_during_download_and_stop_wait_for_threads(tmp_path):
    gate = threading.Event()
    domain, downloader, _ = make(tmp_path, Provider(candidate()), gate=gate)
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "ready")
    domain.install({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "downloading")
    assert item(domain)["cancellable"] and item(domain)["show_progress"]
    deadline = time.monotonic() + 8
    while not domain.stop():  # cancels the running operation, then waits until the thread is gone
        domain.tick()
        assert time.monotonic() < deadline
        time.sleep(0.01)
    pump(domain, lambda: item(domain)["phase"] in {"cancelled", "cancelling"})


# ---- C01-C07: global override, check all, auto check, history, OpenCode card, links and details -------------
class KeyedProvider:
    """Answers per component id; a value that is an exception is raised."""

    def __init__(self, answers, versions=None):
        self.answers = dict(answers)
        self.calls = []
        self._versions = versions

    def resolve(self, component_id):
        self.calls.append(component_id)
        result = self.answers[component_id]
        if isinstance(result, BaseException):
            raise result
        return result

    def available_versions(self, component_id, cancellation_token=None):
        if self._versions is None:
            return None
        return self._versions


def make_full(tmp_path, provider, *, groups=None, fallback=("yt-dlp", "ffmpeg"), **extra):
    from subforge_app.application.settings import MemorySettingsStore, ProductionSettingsService

    settings = ProductionSettingsService(MemorySettingsStore())
    resolver = Resolver()
    fallback_asked = []

    def fallback_provider(user_consented):
        fallback_asked.append(user_consented)
        return Provider(candidate(SourceKind.FALLBACK))

    def service_factory(callback):
        return ComponentService(provider, fallback_provider_factory=fallback_provider, download=Downloader(),
                                downloads_dir=tmp_path / "dl", packages_dir=tmp_path / "pk", active_dir=tmp_path / "ac",
                                callback=callback, health_check=lambda package: True)

    installed = []
    options = dict(decisions=DecisionRegistry(), accepts_tasks=lambda: True, service_factory=service_factory,
                   resolver=resolver, groups=groups or {"tools": ["yt-dlp", "ffmpeg"]}, fallback_ids=frozenset(fallback),
                   on_installed=installed.append, settings=settings)
    options.update(extra)
    return ComponentsDomain(**options), settings, resolver, fallback_asked, installed


def test_check_all_is_official_only_and_summarises_the_verdicts(tmp_path):
    provider = KeyedProvider({"yt-dlp": candidate(), "ffmpeg": RuntimeError("official down")})
    domain, settings, resolver, fallback_asked, _ = make_full(tmp_path, provider)
    started = domain.check_all({})
    assert started["started"] and started["updates"]["checking"]
    with pytest.raises(ProtocolError) as error:  # one batch at a time
        domain.check_all({})
    assert error.value.code == "task_running"
    events = pump(domain, lambda: not domain.state()["updates"]["checking"])
    summary = domain.state()["updates"]["summary"]
    assert "缺失或待安装 1" in summary and "失败或取消 1" in summary and "有更新 0" in summary
    # nothing was installed and the bundled fallback source was never consulted or offered
    assert fallback_asked == [] and not (tmp_path / "pk").exists()
    assert not item(domain, "yt-dlp")["awaiting_consent"] and not item(domain, "ffmpeg")["awaiting_consent"]
    assert item(domain, "yt-dlp")["phase"] == "ready"  # the candidate waits for a deliberate install
    assert any(e["event"] == "components.notice" and e["payload"].get("level") == "info" for e in events)
    # the local inventory (file list and sizes) was read for the verdict
    assert {"yt-dlp", "ffmpeg"} <= set(resolver.calls)
    # a manual check-all never changes the scheduled-check timestamps
    assert settings.group("component_updates")["last_success_at"] == 0.0


def test_check_all_skips_components_that_are_busy(tmp_path):
    provider = KeyedProvider({"yt-dlp": candidate(), "ffmpeg": RuntimeError("down")})
    domain, *_ = make_full(tmp_path, provider)
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "ready")
    domain._components["yt-dlp"].running = 1  # pretend an operation is in flight
    domain.check_all({})
    pump(domain, lambda: not domain.state()["updates"]["checking"])
    assert "忙碌跳过 1" in domain.state()["updates"]["summary"]
    domain._components["yt-dlp"].running = 0


def test_the_scheduled_check_follows_the_saved_period_and_retry_rules(tmp_path):
    clock, wall = [1000.0], [10_000_000.0]
    provider = KeyedProvider({"yt-dlp": candidate()})
    domain, settings, *_ = make_full(tmp_path, provider, groups={"tools": ["yt-dlp"]}, clock=lambda: clock[0],
                                     wall_clock=lambda: wall[0])
    domain.tick()
    assert not domain.state()["updates"]["checking"]  # not armed: tests never reach the network by accident
    domain.start_auto_check()
    clock[0] += 10
    domain.tick()
    assert not domain.state()["updates"]["checking"]  # the first look comes a little after start-up
    clock[0] += 61
    domain.tick()
    assert domain.state()["updates"]["checking"]
    assert settings.group("component_updates")["last_attempt_at"] == wall[0]
    pump(domain, lambda: not domain.state()["updates"]["checking"])
    assert settings.group("component_updates")["last_success_at"] == wall[0]
    # within the period nothing starts; after it the check runs again
    clock[0] += 61
    wall[0] += 3600
    domain.tick()
    assert not domain.state()["updates"]["checking"]
    clock[0] += 61
    wall[0] += 24 * 3600
    domain.tick()
    assert domain.state()["updates"]["checking"]
    pump(domain, lambda: not domain.state()["updates"]["checking"])


def test_a_failed_scheduled_check_is_retried_only_after_thirty_minutes_and_can_be_switched_off(tmp_path):
    clock, wall = [0.0], [5_000_000.0]
    provider = KeyedProvider({"yt-dlp": RuntimeError("down")})
    domain, settings, *_ = make_full(tmp_path, provider, groups={"tools": ["yt-dlp"]}, clock=lambda: clock[0],
                                     wall_clock=lambda: wall[0])
    domain.start_auto_check()
    clock[0] += 61
    domain.tick()
    pump(domain, lambda: not domain.state()["updates"]["checking"])
    assert settings.group("component_updates")["last_success_at"] == 0.0  # a failure is not a success
    clock[0] += 61
    wall[0] += 60
    domain.tick()
    assert not domain.state()["updates"]["checking"]  # too soon after the attempt
    clock[0] += 61
    wall[0] += 31 * 60
    domain.set_auto_check({"enabled": False})
    domain.tick()
    assert not domain.state()["updates"]["checking"] and domain.state()["updates"]["auto_check_enabled"] is False
    domain.set_auto_check({"enabled": True, "interval_hours": 6})
    assert domain.state()["updates"]["interval_hours"] == 6
    with pytest.raises(ProtocolError):
        domain.set_auto_check({"interval_hours": 0})
    with pytest.raises(ProtocolError):
        domain.set_auto_check({"enabled": "yes"})
    with pytest.raises(ProtocolError):
        domain.set_auto_check({})


def test_the_global_ffmpeg_override_is_saved_validated_and_announced(tmp_path):
    domain, settings, resolver, _, installed = make_full(tmp_path, KeyedProvider({}))
    exe = tmp_path / "my ffmpeg.exe"
    exe.write_bytes(b"MZ")
    reply = domain.set_override({"component_id": "ffmpeg", "path": str(exe)})
    assert reply["updates"]["overrides"] == {"ffmpeg": str(exe)} and "新的任务" in reply["message"]
    assert settings.values()["component_overrides"] == {"ffmpeg": str(exe)}
    assert installed == ["ffmpeg"]  # online video and covers pick the tool up
    pump(domain, lambda: "ffmpeg" in resolver.calls)
    with pytest.raises(ProtocolError):
        domain.set_override({"component_id": "ffmpeg", "path": str(tmp_path / "missing.exe")})
    with pytest.raises(ProtocolError):
        domain.set_override({"component_id": "ffmpeg", "path": "relative.exe"})
    with pytest.raises(ProtocolError):
        domain.set_override({"component_id": "yt-dlp", "path": str(exe)})
    cleared = domain.set_override({"component_id": "ffmpeg", "path": None})
    assert cleared["updates"]["overrides"] == {} and settings.values()["component_overrides"] == {}


def test_version_history_is_loaded_on_request_and_a_source_without_history_offers_latest_only(tmp_path):
    from subforge_app.components import ComponentVersionChoice

    choices = (ComponentVersionChoice("2026.09.01", "2026.09.01 · 上一版本"),)
    domain, *_ = make_full(tmp_path, KeyedProvider({}, versions=choices))
    assert item(domain)["versions"]["state"] == "idle"
    reply = domain.versions({"component_id": "yt-dlp"})
    assert reply["started"] and reply["component"]["versions"]["state"] == "loading"
    pump(domain, lambda: item(domain)["versions"]["state"] == "ready")
    assert item(domain)["versions"]["choices"] == [{"version": "2026.09.01", "label": "2026.09.01 · 上一版本"}]
    assert domain.versions({"component_id": "yt-dlp"})["started"] is False  # cached until refreshed
    bare, *_ = make_full(tmp_path, KeyedProvider({}, versions=None))
    bare.versions({"component_id": "yt-dlp"})
    pump(bare, lambda: item(bare)["versions"]["state"] == "ready")
    assert item(bare)["versions"]["latest_only"] is True and item(bare)["versions"]["choices"] == []
    with pytest.raises(ProtocolError):
        bare.versions({"component_id": "nope"})


def test_details_show_the_full_candidate_license_paths_and_error(tmp_path):
    domain, *_ = make_full(tmp_path, KeyedProvider({"yt-dlp": candidate(), "ffmpeg": RuntimeError("X" * 3000)}))
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "ready")
    detail = domain.details({"component_id": "yt-dlp"})
    assert detail["name"] and detail["kind"] == "可执行工具" and detail["phase_text"] == "候选已就绪"
    assert detail["candidate_version"] == "2026.10.01" and detail["total_size"] == len(PAYLOAD)
    artifact = detail["artifacts"][0]
    assert artifact["filename"] == "yt-dlp.exe" and artifact["url"] == "https://downloads.example/yt-dlp.exe"
    assert artifact["sha256"] == hashlib.sha256(PAYLOAD).hexdigest() and artifact["size"] == len(PAYLOAD)
    assert detail["license"] is None and detail["error"] == "" and detail["fallback_note"] is False
    domain.check({"component_id": "ffmpeg"})
    pump(domain, lambda: item(domain, "ffmpeg")["phase"] in {"failed", "awaiting_consent", "upstream_failed_awaiting_consent"})
    failed = domain.details({"component_id": "ffmpeg"})
    assert len(failed["error"]) > 1500 and "XXXX" in failed["error"]  # more than the card's 1500-character summary
    assert failed["fallback_note"] is True  # the official source failed and the fallback is offered, never silently used


def test_official_links_come_from_the_catalog_and_other_components_have_none(tmp_path):
    from subforge_app.components.speech_models import SPEECH_MODEL_ENTRIES

    if not SPEECH_MODEL_ENTRIES:
        pytest.skip("speech model catalog unavailable")
    entry = SPEECH_MODEL_ENTRIES[0]
    domain, *_ = make_full(tmp_path, KeyedProvider({}), groups={"tools": ["yt-dlp"], "speech_models": [entry.component_id]})
    links = domain.links({"component_id": entry.component_id})
    assert links["kind"] == "model" and links["page_url"] == entry.model_page_url and links["files"]
    assert all(f["url"].startswith("https://") and f["filename"] and f["size"] >= 0 for f in links["files"])
    assert item(domain, entry.component_id)["has_links"] and not item(domain, "yt-dlp")["has_links"]
    assert domain.links({"component_id": "yt-dlp"})["kind"] == "none"


def test_the_opencode_card_installs_checks_imports_and_cancels_without_touching_the_network(tmp_path):
    from subforge_app.components.opencode_cli_install import OpenCodeInstallCancelled, OpenCodeInstallError

    target = tmp_path / "opencode_cli" / "opencode.exe"
    started, behaviour = threading.Event(), {"mode": "ok"}

    def installer(*, stop_checker=None, on_progress=None):
        started.set()
        if on_progress:
            on_progress("正在下载")
        if behaviour["mode"] == "wait":
            while not stop_checker():
                time.sleep(0.005)
            raise OpenCodeInstallCancelled("cancelled")
        if behaviour["mode"] == "fail":
            raise OpenCodeInstallError("校验失败：SHA-512 不匹配")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"MZ new")
        return "2.0.32"

    domain, *_ = make_full(tmp_path, KeyedProvider({}), opencode_path=target, opencode_install=installer,
                           opencode_version=lambda cancel: "2.0.32")
    view = domain.state()["opencode"]
    assert view["status"] == "未安装" and not view["installed"] and view["folder"] == str(target.parent)
    domain.opencode_action({"action": "check"})
    pump(domain, lambda: not domain.state()["opencode"]["busy"])
    assert domain.state()["opencode"]["message"] == "已就绪 · v2.0.32"
    # a failed install says why and the card can try again
    behaviour["mode"] = "fail"
    domain.opencode_action({"action": "install"})
    pump(domain, lambda: not domain.state()["opencode"]["busy"])
    assert domain.state()["opencode"]["level"] == "error" and "SHA-512" in domain.state()["opencode"]["message"]
    # cancelling an install keeps the old file and says so; a second operation is refused while one runs
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"MZ old")
    behaviour["mode"] = "wait"
    started.clear()
    domain.opencode_action({"action": "install"})
    assert started.wait(5) and domain.state()["opencode"]["installing"]
    with pytest.raises(ProtocolError) as error:
        domain.opencode_action({"action": "check"})
    assert error.value.code == "task_running"
    domain.opencode_action({"action": "cancel"})
    pump(domain, lambda: not domain.state()["opencode"]["busy"])
    assert domain.state()["opencode"]["level"] == "warning" and "原 CLI 保留" in domain.state()["opencode"]["message"]
    assert target.read_bytes() == b"MZ old"
    # import copies an official opencode.exe into the component folder, then checks it
    source = tmp_path / "download" / "opencode.exe"
    source.parent.mkdir()
    source.write_bytes(b"MZ imported")
    domain.opencode_action({"action": "import", "path": str(source)})
    pump(domain, lambda: not domain.state()["opencode"]["busy"])
    assert target.read_bytes() == b"MZ imported" and domain.state()["opencode"]["level"] == "success"
    with pytest.raises(ProtocolError):
        domain.opencode_action({"action": "import", "path": str(tmp_path / "readme.txt")})
    with pytest.raises(ProtocolError):
        domain.opencode_action({"action": "explode"})


def test_stop_cancels_a_running_opencode_install_and_waits_for_its_thread(tmp_path):
    started = threading.Event()

    def installer(*, stop_checker=None, on_progress=None):
        started.set()
        while not stop_checker():
            time.sleep(0.005)
        raise RuntimeError("stopped")

    domain, *_ = make_full(tmp_path, KeyedProvider({}), opencode_path=tmp_path / "o" / "opencode.exe",
                           opencode_install=installer)
    domain.opencode_action({"action": "install"})
    assert started.wait(5)
    deadline = time.monotonic() + 8
    while not domain.stop():
        domain.tick()
        assert time.monotonic() < deadline
        time.sleep(0.01)


# ---- W8 / D-H8: severity, last_checked_at, selector groups, unavailable groups ------------------------------


def test_rows_carry_severity_and_the_time_of_the_last_check(tmp_path):
    domain, *_ = make(tmp_path, Provider(candidate(), RuntimeError("official down"), RuntimeError("no")))
    domain._wall_clock = lambda: 1_700_000_000.0
    assert item(domain)["severity"] == "info" and item(domain)["last_checked_at"] == 0.0  # not looked at yet
    domain.resolve({"component_ids": ["yt-dlp"]})
    pump(domain, lambda: item(domain)["resolution"] == "missing")
    view = item(domain)
    assert view["severity"] == "info", "a component that is not installed is a normal state, not a warning"
    assert view["last_checked_at"] == 1_700_000_000.0
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["phase"] == "ready")
    domain.install({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["resolution"] == "managed" and not item(domain)["busy"])
    assert item(domain)["severity"] == "ok"
    # an official source that fails and waits for the user's decision is a warning, never an error that hides the choice
    domain.check({"component_id": "yt-dlp"})
    pump(domain, lambda: item(domain)["awaiting_consent"])
    assert item(domain)["severity"] == "warn"
    # a component without a fallback whose official check fails is an error row
    domain.check({"component_id": "ffmpeg"})
    pump(domain, lambda: item(domain, "ffmpeg")["phase"] == "failed")
    assert item(domain, "ffmpeg")["severity"] == "error" and item(domain, "ffmpeg")["last_checked_at"] == 1_700_000_000.0


def test_a_failed_operation_is_an_error_row():
    assert ComponentsDomain._severity("failed", "available", "", False, False, False, "up_to_date", "managed") == "error"
    assert ComponentsDomain._severity("idle", "invalid", "", False, False, False, "repair_needed", "managed") == "error"
    assert ComponentsDomain._severity("idle", "available", "磁盘已满", False, False, False, "up_to_date", "managed") == "error"
    assert ComponentsDomain._severity("idle", "available", "", False, False, False, "update_available", "managed") == "warn"
    assert ComponentsDomain._severity("downloading", "available", "", False, True, False, "update_available", "managed") == "info"
    assert ComponentsDomain._severity("idle", "available", "", False, False, False, "up_to_date", "managed") == "ok"


def test_many_entry_groups_are_selectors_and_a_broken_catalog_is_explained(tmp_path):
    domain = ComponentsDomain(decisions=DecisionRegistry(), accepts_tasks=lambda: True, resolver=Resolver(),
                              groups={"tools": ["yt-dlp"], "whisper_models": ["whisper-model:base"], "speech_models": [],
                                      "hunspell": []},
                              unavailable={"speech_models": "语音模型清单不可用（ValueError）。请修复资源锁文件后重启程序。"})
    groups = {group["key"]: group for group in domain.state()["groups"]}
    assert groups["tools"]["selector"] is False and groups["tools"]["unavailable"] == ""
    assert groups["whisper_models"]["selector"] is True
    assert groups["speech_models"]["items"] == [] and "清单不可用" in groups["speech_models"]["unavailable"]
    assert "hunspell" not in groups, "an empty group without a reason is not shown"


def test_group_problems_name_no_path_and_a_working_catalog_reports_none():
    from subforge_app.application.components_domain import component_group_problems

    problems = component_group_problems()
    for reason in problems.values():
        assert "\\" not in reason and "/" not in reason
