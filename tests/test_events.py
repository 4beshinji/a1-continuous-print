from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from a1print import events
from a1print.events import EventHandler, EventLogger, MemoryEvents


def status(percent=1, **fields):
    return {"event": "status", "operation": "print", "index": 2,
            "status": {"subtask_name": "job", "gcode_state": "RUNNING", "mc_percent": percent,
                       "spd_lvl": 1, "spd_mag": 50, **fields}}


def test_periodic_samples_are_ten_minutes_but_live_state_is_fresh(monkeypatch):
    clock = [0]
    monkeypatch.setattr(events.time, "monotonic", lambda: clock[0])
    memory = MemoryEvents()
    assert memory.append(status())
    clock[0] = 599
    assert not memory.append(status(20, nozzle_temper=244.7))
    snapshot = memory.snapshot()
    assert snapshot["latest_status"]["status"]["mc_percent"] == 20
    assert snapshot["event_count"] == 1
    clock[0] = 600
    assert memory.append(status(21))
    assert memory.snapshot()["event_count"] == 2


@pytest.mark.parametrize("change", [
    {"gcode_state": "FINISH"}, {"spd_lvl": 2}, {"spd_mag": 100}, {"print_error": 42},
    {"subtask_name": "other"},
])
def test_important_state_changes_are_retained_immediately(change):
    memory = MemoryEvents()
    memory.append(status())
    assert memory.append(status(**change))
    assert memory.snapshot()["event_count"] == 2


def test_lifecycle_and_errors_are_always_retained():
    memory = MemoryEvents()
    for event in ["starting", "finished", "swap_starting", "swap_finished", "error"]:
        assert memory.append({"event": event})
    assert [r["event"] for r in memory.snapshot()["events"]] == [
        "starting", "finished", "swap_starting", "swap_finished", "error"]


def test_memory_cap_evicts_oldest_records_including_byte_overhead():
    memory = MemoryEvents(max_bytes=4096)
    for i in range(1000):
        memory.append({"event": "finished", "index": i, "message": "フィラメント" * 4})
        assert memory.used_bytes <= 4096
    snapshot = memory.snapshot()
    assert snapshot["events"][-1]["index"] == 999
    assert snapshot["events"][0]["index"] > 0
    assert snapshot["capacity_bytes"] == 4096


def test_oversized_record_cannot_break_the_memory_limit():
    memory = MemoryEvents(max_bytes=4096)
    memory.append(status())
    memory.append({"event": "error", "detail": "x" * 20_000})
    snapshot = memory.snapshot()
    assert snapshot["used_bytes"] <= 4096
    assert snapshot["latest"]["event"] == "oversized_event"
    assert snapshot["latest_status"]["status"]["gcode_state"] == "RUNNING"


def test_memory_only_logger_writes_no_stream_output():
    stream = io.StringIO()
    logger = EventLogger(stream=stream, memory_only=True)
    logger({"event": "starting"})
    logger(status())
    logger.close()
    assert stream.getvalue() == ""
    assert logger.memory.snapshot()["event_count"] == 2


def test_collector_failure_does_not_stop_print_coordination(monkeypatch):
    def fail(*args):
        raise OSError("collector unavailable")
    monkeypatch.setattr(events, "event_request", fail)
    stream = io.StringIO()
    logger = EventLogger(event_socket=Path("unused.sock"), stream=stream)
    logger({"event": "finished"})
    assert stream.getvalue() == ""


def handler_request(memory, request):
    handler = object.__new__(EventHandler)
    handler.server = SimpleNamespace(memory=memory)
    handler.request = SimpleNamespace(settimeout=lambda value: None)
    handler.rfile = io.BytesIO(json.dumps(request).encode() + b"\n")
    handler.wfile = io.BytesIO()
    handler.handle()
    return handler.wfile.getvalue()


def test_local_collector_api_has_only_event_append_and_snapshot():
    memory = MemoryEvents()
    assert json.loads(handler_request(memory, {"action": "append", "record": status()}))["retained"]
    snapshot = json.loads(handler_request(memory, {"action": "snapshot", "limit": 0}))
    assert snapshot["events"] == [] and snapshot["latest_status"]["index"] == 2
    assert json.loads(handler_request(memory, {"action": "start"})) == {"error": "unknown action"}
    assert handler_request(memory, {"action": "snapshot", "limit": -1}) == b""
