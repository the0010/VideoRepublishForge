"""Request-level concurrency with real translators and an offline HTTP boundary."""

import json
import threading
from collections import defaultdict
from pathlib import Path

import pytest
import requests

from core.llm.request_limiter import RequestLimiter
from core.llm.client import LLMClient
from core.llm.types import APIConfig, RequestOptions, TranslationStoppedError
from core.subtitles.model import TranslationInput
from gui.worker import BatchTranslateWorker
from subforge_app.srt_parser import Subtitle
from subforge_app.translator import BatchConfig, TranslateConfig, Translator


pytestmark = pytest.mark.serial


def response(content=None, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps({
        "choices": [{"message": {"content": content or "ok"}}],
    }).encode()
    return result


def input_for(name, partial=True):
    return TranslationInput.from_subtitles(
        name + ".srt",
        [Subtitle(i, "00:00:00,000", "00:00:01,000", f"{name} line {i}")
         for i in range(1, 4)],
        selected_ids=(2, 3) if partial else None,
        existing_translations={1: "已有译文"} if partial else {},
    )


def worker_for(names, limit, partial=True, dynamic=False):
    inputs = [input_for(name, partial) for name in names]
    return BatchTranslateWorker(
        [item.path for item in inputs],
        APIConfig(base_url="https://offline.invalid/v1", model="test"),
        TranslateConfig(
            batch=BatchConfig(mode="fixed_count", max_count=1, context_size=1),
            context_revision="disabled",
        ),
        task_inputs={item.path: item for item in inputs},
        max_workers=limit,
        accept_dynamic_inputs=dynamic,
    )


def payload_of(kwargs):
    prompt = kwargs["json"]["messages"][-1]["content"]
    return json.loads(prompt[prompt.index("{"):])


def translated(payload):
    return response(json.dumps({"tsl": [
        {"id": row["id"], "txt": f"译文{row['id']}"}
        for row in payload["subtitles_to_translate"]
    ]}))


@pytest.mark.parametrize("partial", [True, False])
def test_next_file_uses_freed_request_before_either_active_file_finishes(
    monkeypatch, qtbot, partial,
):
    worker = worker_for(["a", "b", "c"], 2, partial)
    lock = threading.Lock()
    first_reply = threading.Event()
    finish = threading.Event()
    calls = defaultdict(list)
    admitted = []
    active = peak = 0

    def post(self, url, **kwargs):
        nonlocal active, peak
        payload = payload_of(kwargs)
        row = payload["subtitles_to_translate"][0]
        name = row["text"].split()[0]
        with lock:
            active += 1
            peak = max(peak, active)
            first = not admitted
            admitted.append(name)
            calls[name].append(payload)
        try:
            assert (first_reply if first else finish).wait(5)
            return translated(payload)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(requests.Session, "post", post)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(admitted) == 2)
        qtbot.waitUntil(lambda: len(worker._request_limiter._waiting) == 1)
        first_reply.set()
        qtbot.waitUntil(lambda: len(set(admitted)) == 3)
        assert not worker.file_results, "a whole file must not have to finish first"
        assert peak == 2
    finally:
        first_reply.set()
        finish.set()
        assert worker.wait(5000)
    assert len(worker.file_results) == 3
    assert all(result["status"] == "success" for result in worker.file_results.values())
    for payloads in calls.values():
        assert [p["subtitles_to_translate"][0]["id"] for p in payloads] == (
            [2, 3] if partial else [1, 2, 3]
        )
        assert payloads[-1]["previous_context"][0]["txt"] == "译文2"
    if partial:
        assert all(r["translations"][1] == "已有译文" for r in worker.file_results.values())


def test_live_file_runs_during_another_files_retry_backoff(monkeypatch, qtbot):
    worker = worker_for(["a"], 1, dynamic=True)
    in_backoff = threading.Event()
    finish_backoff = threading.Event()
    b_requested = threading.Event()
    failed = False

    def backoff(self, *args):
        in_backoff.set()
        assert finish_backoff.wait(5)

    def post(self, url, **kwargs):
        nonlocal failed
        payload = payload_of(kwargs)
        name = payload["subtitles_to_translate"][0]["text"].split()[0]
        if name == "a" and not failed:
            failed = True
            return response(status=429)
        if name == "b":
            b_requested.set()
        return translated(payload)

    monkeypatch.setattr(Translator, "_wait_before_retry", backoff)
    monkeypatch.setattr(requests.Session, "post", post)
    worker.start()
    try:
        qtbot.waitUntil(in_backoff.is_set)
        assert worker.add_inputs([input_for("b")]) == 1
        qtbot.waitUntil(b_requested.is_set)
        assert not finish_backoff.is_set()
    finally:
        finish_backoff.set()
        worker.close_dynamic_inputs()
        assert worker.wait(5000)
    assert len(worker.file_results) == 2
    assert all(result["status"] == "success" for result in worker.file_results.values())


def test_stop_wakes_queued_requests_without_sending_them(monkeypatch, qtbot):
    worker = worker_for(["a", "b", "c"], 1)
    started = threading.Event()
    finish = threading.Event()
    requests_sent = []

    def post(self, url, **kwargs):
        requests_sent.append(url)
        started.set()
        assert finish.wait(5)
        return translated(payload_of(kwargs))

    monkeypatch.setattr(requests.Session, "post", post)
    worker.start()
    try:
        qtbot.waitUntil(started.is_set)
        qtbot.waitUntil(lambda: len(worker._request_limiter._waiting) == 2)
        worker.request_stop()
        finish.set()
        assert worker.wait(5000)
        assert len(requests_sent) == 1
        assert all(r["status"] == "stopped" for r in worker.file_results.values())
        assert len(worker.file_results) == 3
    finally:
        finish.set()
        worker.request_stop()
        assert worker.wait(5000)


def test_primary_backup_and_manual_check_share_physical_request_capacity(monkeypatch, qtbot):
    limiter = RequestLimiter(1)
    translator = Translator(
        APIConfig(base_url="https://primary.invalid", model="test", backup_enabled=True,
                  backup_base_url="https://backup.invalid", backup_model="test"),
        TranslateConfig(), request_limiter=limiter,
    )
    entered = []
    release = threading.Event()
    errors = []

    def request(self, url, **kwargs):
        entered.append(url)
        assert release.wait(5)
        return response()

    def run(call):
        try:
            call()
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(requests.Session, "post", request)
    monkeypatch.setattr(requests.Session, "get", request)
    threads = [threading.Thread(target=run, args=(call,)) for call in [
        lambda: translator._client.chat("", "", RequestOptions(force_json=False)),
        lambda: translator._backup_client.chat("", "", RequestOptions(force_json=False)),
        translator._client.check_connection,
    ]]
    try:
        for thread in threads:
            thread.start()
        qtbot.waitUntil(lambda: len(limiter._waiting) == 2)
        assert len(entered) == 1
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        translator._client.close()
        translator._backup_client.close()
    assert not errors
    assert len(entered) == 3


def test_cancelled_waiter_does_not_leak_request_permit(qtbot):
    limiter = RequestLimiter(1)
    cancel = threading.Event()
    stopped = threading.Event()

    def wait_for_request():
        try:
            with limiter.slot(cancel.is_set):
                pytest.fail("cancelled request acquired capacity")
        except TranslationStoppedError:
            stopped.set()

    with limiter.slot():
        thread = threading.Thread(target=wait_for_request)
        thread.start()
        qtbot.waitUntil(lambda: len(limiter._waiting) == 1)
        cancel.set()
        qtbot.waitUntil(stopped.is_set)
        thread.join(5)
    with limiter.slot():
        assert limiter._active == 1
    assert limiter._active == 0


def test_submit_failure_stops_admitted_work_outside_the_queue_lock(monkeypatch, qtbot):
    import gui.worker as module

    worker = worker_for(["a", "b"], 1)
    stop = threading.Event()

    class ActiveTranslator:
        def stop(self):
            stop.set()

    worker._register_translator("active", ActiveTranslator())
    original_submit = module._FileExecutor.submit
    submissions = 0

    def submit(self, *args):
        nonlocal submissions
        submissions += 1
        if submissions == 2:
            raise RuntimeError("cannot start file thread")
        return original_submit(self, *args)

    def translate(task_input, *args, **kwargs):
        assert stop.wait(5)
        return {"path": task_input.path, "status": "stopped", "stopped": True}

    monkeypatch.setattr(module._FileExecutor, "submit", submit)
    monkeypatch.setattr(worker, "_translate_one_file", translate)
    try:
        with qtbot.waitSignal(worker.error_signal, timeout=5000) as result:
            worker.start()
        assert result.args == ["cannot start file thread"]
        assert worker.wait(5000)
        assert len(worker.file_results) == 1
    finally:
        stop.set()
        assert worker.wait(5000)


def test_abandoned_http_request_keeps_capacity_until_it_really_returns(monkeypatch, qtbot):
    limiter = RequestLimiter(1)
    first = LLMClient(APIConfig(base_url="https://first.invalid", model="test"))
    second = LLMClient(APIConfig(base_url="https://second.invalid", model="test"))
    first.request_limiter = second.request_limiter = limiter
    cancel = threading.Event()
    first_started = threading.Event()
    first_return = threading.Event()
    second_started = threading.Event()
    errors = []
    replies = []

    def post(self, url, **kwargs):
        if "first.invalid" in url:
            first_started.set()
            assert first_return.wait(5)
        else:
            second_started.set()
        return response()

    def run(client, checker=None):
        try:
            replies.append(client.chat("", "", RequestOptions(
                force_json=False, stop_checker=checker,
            )))
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr("core.llm.client._ABANDON_JOIN_SECONDS", 0)
    a = threading.Thread(target=run, args=(first, cancel.is_set))
    b = threading.Thread(target=run, args=(second,))
    a.start()
    try:
        qtbot.waitUntil(first_started.is_set)
        cancel.set()
        a.join(5)
        assert not a.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], TranslationStoppedError)
        b.start()
        qtbot.waitUntil(lambda: len(limiter._waiting) == 1)
        assert not second_started.is_set()
        assert limiter._active == 1
        first_return.set()
        qtbot.waitUntil(second_started.is_set)
    finally:
        first_return.set()
        a.join(5)
        if b.ident is not None:
            b.join(5)
            assert not b.is_alive()
        first.close()
        second.close()
    assert replies == ["ok"]
    assert limiter._active == 0


def test_prioritize_file_moves_its_waiting_request_without_changing_snapshot(monkeypatch, qtbot):
    worker = worker_for(["a", "b", "c"], 1, dynamic=True)
    first_reply = threading.Event()
    finish = threading.Event()
    admitted = []

    def post(self, url, **kwargs):
        payload = payload_of(kwargs)
        name = payload["subtitles_to_translate"][0]["text"].split()[0]
        admitted.append(name)
        assert (first_reply if len(admitted) == 1 else finish).wait(5)
        return translated(payload)

    monkeypatch.setattr(requests.Session, "post", post)
    worker.start()
    try:
        qtbot.waitUntil(lambda: len(worker._request_limiter._waiting) == 2)
        with worker._request_limiter._condition:
            target = worker._request_limiter._waiting[-1][0]
        original_input = worker.task_inputs[target]
        assert worker.can_prioritize_input(target)
        assert worker.prioritize_input(TranslationInput(path=target, selected_ids=(1,)))
        assert worker.task_inputs[target] is original_input
        first_reply.set()
        qtbot.waitUntil(lambda: len(admitted) == 2)
        assert admitted[1] == Path(target).stem
    finally:
        first_reply.set()
        finish.set()
        worker.close_dynamic_inputs()
        assert worker.wait(5000)
    assert all(r["status"] == "success" for r in worker.file_results.values())
