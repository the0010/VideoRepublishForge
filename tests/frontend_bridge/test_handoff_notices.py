"""The fields of the two hand-off notices (C-H06): ``speech.handoff`` and ``online.notice``.

The shell's notice stack colours, times, de-duplicates and offers a "go to" button from ``severity``, ``page``, ``id`` and ``cost``. Only
pure construction is exercised here (no domain is started, nothing is downloaded or transcribed): the end-to-end events of the domains
are asserted in test_speech_domain.py and test_online_domain.py with their scripted doubles.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from subforge_app.application.handoff import NOTICE_SEVERITIES, notice_fields
from subforge_app.application.online_domain import OnlineDomain
from subforge_app.application.speech_domain import SpeechDomain


def test_notice_fields_default_severity_follows_the_outcome():
    ok = notice_fields(event="speech.handoff", key="item-1", imported=True, page="translation")
    refused = notice_fields(event="speech.handoff", key="item-1", imported=False, page="speech")
    assert ok == {"severity": "success", "page": "translation", "id": "speech.handoff:item-1", "cost": False}
    assert refused["severity"] == "warning" and refused["page"] == "speech"


@pytest.mark.parametrize("severity", NOTICE_SEVERITIES)
def test_notice_fields_accepts_every_documented_severity(severity):
    assert notice_fields(event="e", key="k", imported=True, page="p", severity=severity)["severity"] == severity


def test_notice_fields_ignores_an_unknown_severity_and_coerces_cost_to_bool():
    fields = notice_fields(event="e", key="k", imported=False, page="p", severity="loud", cost=1)
    assert fields["severity"] == "warning" and fields["cost"] is True


def test_speech_handoff_points_at_translation_on_success_and_costs_only_when_a_translation_started():
    item = SimpleNamespace(item_id="item-7")
    started = SpeechDomain._handoff_notice(item, {"imported": True, "started": True})
    imported_only = SpeechDomain._handoff_notice(item, {"imported": True, "started": False})
    refused = SpeechDomain._handoff_notice(item, {"imported": False, "started": False})
    assert started["cost"] is True and started["page"] == "translation" and started["severity"] == "success"
    assert imported_only["cost"] is False
    assert refused["page"] == "speech" and refused["severity"] == "warning" and refused["cost"] is False
    assert started["id"] == imported_only["id"] == refused["id"] == "speech.handoff:item-7"


def _online_notice(*, kind, accepted, started, navigate):
    fake = SimpleNamespace(
        _pending_events=[], _navigated_this_drain=False,
        _current_settings=lambda: SimpleNamespace(auto_switch_to_result_page=True))
    task = SimpleNamespace(task_id="task-3", media=SimpleNamespace(title="Demo"))
    OnlineDomain._emit_notice(fake, task, "完成", kind, accepted, started, navigate)
    (event,) = fake._pending_events
    assert event["event"] == "online.notice"
    return event["payload"]


def test_online_subtitle_import_goes_to_translation_and_a_started_translation_costs():
    payload = _online_notice(kind="subtitle", accepted=True, started=True, navigate="translation")
    assert (payload["severity"], payload["page"], payload["cost"]) == ("success", "translation", True)
    assert payload["id"] == "online.notice:task-3:subtitle" and payload["navigate"] == "translation"


def test_online_qwen_alignment_is_local_work_on_the_speech_page_without_cost():
    payload = _online_notice(kind="subtitle", accepted=True, started=True, navigate="speech")
    assert (payload["page"], payload["cost"]) == ("speech", False)


def test_online_media_goes_to_the_speech_queue_even_without_an_automatic_page_switch():
    payload = _online_notice(kind="media", accepted=True, started=False, navigate="")
    assert (payload["page"], payload["cost"], payload["navigate"]) == ("speech", False, "")


def test_online_refusal_points_at_the_download_page_whose_task_row_keeps_the_reason():
    payload = _online_notice(kind="subtitle", accepted=False, started=False, navigate="translation")
    assert (payload["severity"], payload["page"], payload["cost"]) == ("warning", "online", False)
    assert payload["navigate"] == ""  # a refused hand-off never switches the page
