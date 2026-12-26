import pytest

from subforge_app.frontend_bridge.flow_control import EventOutbox
from subforge_app.frontend_bridge.protocol import ProtocolError


def test_progress_coalesces_without_sequence_gaps():
    outbox = EventOutbox("session-1", capacity=4, critical_reserve=1, progress_interval=0)
    for value in range(100):
        assert outbox.publish("tasks.progress", "task-1", {"completed": value}, critical=False)
    assert len(outbox) == 1
    message = outbox.pop()
    assert message["payload"]["completed"] == 99
    assert message["sequence"] == 1
    outbox.publish("tasks.progress", "task-1", {"completed": 100}, critical=False)
    assert outbox.pop()["sequence"] == 2
    assert outbox.pop() is None


def test_progress_has_reserved_capacity_for_critical_events():
    outbox = EventOutbox("session-1", capacity=3, critical_reserve=1)
    assert outbox.publish("tasks.progress", "task-1", {}, critical=False)
    assert outbox.publish("tasks.progress", "task-2", {}, critical=False)
    assert not outbox.publish("tasks.progress", "task-3", {}, critical=False)
    assert outbox.publish("tasks.completed", "task-3", {}, terminal=True)
    assert len(outbox) == 3
    assert outbox.pop()["event"] == "tasks.completed"


def test_terminal_clears_stale_progress_and_rejects_late_progress():
    outbox = EventOutbox("session-1")
    outbox.publish("tasks.progress", "task-1", {"completed": 9}, critical=False)
    outbox.publish("tasks.completed", "task-1", {"completed": 10}, terminal=True)
    assert len(outbox) == 1
    assert not outbox.publish("tasks.progress", "task-1", {"completed": 9}, critical=False)
    assert outbox.pop()["event"] == "tasks.completed"
    assert outbox.pop() is None


def test_new_critical_event_evicts_only_replaceable_progress():
    outbox = EventOutbox("session-1", capacity=2, critical_reserve=1)
    outbox.publish("tasks.progress", "task-1", {}, critical=False)
    outbox.publish("tasks.failed", "task-2", {})
    outbox.publish("documents.saved", "document-1", {})
    assert len(outbox) == 2
    assert [outbox.pop()["event"], outbox.pop()["event"]] == ["tasks.failed", "documents.saved"]


def test_critical_overflow_is_explicit_and_fails_connection():
    outbox = EventOutbox("session-1", capacity=2, critical_reserve=1)
    outbox.publish("tasks.failed", "task-1", {})
    outbox.publish("documents.saved", "document-1", {})
    with pytest.raises(ProtocolError) as caught:
        outbox.publish("decisions.required", "decision-1", {})
    assert caught.value.code == "event_overflow"
    assert outbox.failed
    assert len(outbox) == 2
    with pytest.raises(ProtocolError) as caught:
        outbox.publish("tasks.progress", "task-1", {}, critical=False)
    assert caught.value.code == "connection_failed"
    assert [outbox.pop()["event"], outbox.pop()["event"]] == ["tasks.failed", "documents.saved"]


def test_progress_rate_limit_uses_injected_clock_and_never_delays_critical():
    current = [10.0]
    outbox = EventOutbox("session-1", clock=lambda: current[0])
    outbox.publish("tasks.progress", "task-1", {"completed": 1}, critical=False)
    assert outbox.pop()["sequence"] == 1
    outbox.publish("tasks.progress", "task-1", {"completed": 2}, critical=False)
    assert outbox.pop() is None
    outbox.publish("decisions.required", "decision-1", {})
    assert outbox.pop()["event"] == "decisions.required"
    current[0] += 0.101
    assert outbox.pop()["sequence"] == 2


def test_stream_registry_is_bounded():
    outbox = EventOutbox("session-1", max_streams=1)
    outbox.publish("tasks.completed", "task-1", {}, terminal=True)
    outbox.pop()
    with pytest.raises(ProtocolError) as caught:
        outbox.publish("tasks.progress", "task-2", {}, critical=False)
    assert caught.value.code == "event_overflow"


def test_publish_copies_payload_before_application_mutates_it():
    outbox = EventOutbox("session-1")
    payload = {"status": {"state": "completed"}}
    outbox.publish("tasks.completed", "task-1", payload)
    payload["status"]["state"] = "changed"
    assert outbox.pop()["payload"]["status"]["state"] == "completed"


@pytest.mark.parametrize("capacity,reserve", [(0, 0), (1, 2), (True, 1), (2, False)])
def test_invalid_queue_limits(capacity, reserve):
    with pytest.raises(ValueError):
        EventOutbox("session-1", capacity=capacity, critical_reserve=reserve)
