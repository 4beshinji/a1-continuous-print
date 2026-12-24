"""Sample routine telemetry and retain bounded events in memory only."""

from __future__ import annotations

import argparse
from collections import deque
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import socketserver
import sys
import threading
import time
from typing import TextIO

MAX_EVENT_BYTES = 5_000_000
STATUS_INTERVAL = 600


class MemoryEvents:
    """Keep at most 5 MB of serialized events and latest state, without files."""

    def __init__(self, *, max_bytes: int = MAX_EVENT_BYTES, interval: float = STATUS_INTERVAL):
        if max_bytes < 4096 or interval <= 0:
            raise ValueError("event capacity must be at least 4096 bytes and interval positive")
        self.max_bytes, self.interval = max_bytes, interval
        self.records: deque[bytes] = deque()
        self.record_bytes = 0
        self.latest = b""
        self.latest_status = b""
        self.last_key: tuple | None = None
        self.last_signature: tuple | None = None
        self.last_time: float | None = None
        self.lock = threading.Lock()

    @property
    def used_bytes(self) -> int:
        signature_size = sys.getsizeof(self.last_signature) + sys.getsizeof(self.last_key)
        for values in (self.last_signature, self.last_key):
            if values:
                signature_size += sum(sys.getsizeof(value) for value in values)
        return (self.record_bytes + sys.getsizeof(self.latest) + sys.getsizeof(self.latest_status)
                + sys.getsizeof(self.records) + signature_size)

    def append(self, record: dict) -> bool:
        """Refresh live state each report; retain periodic samples every 10 minutes."""
        payload = json.dumps({"time": datetime.now(timezone.utc).isoformat(), **record},
                             ensure_ascii=False).encode("utf-8")
        if len(payload) > self.max_bytes // 4:
            record = {"event": "oversized_event", "original_event": record.get("event"),
                      "bytes": len(payload)}
            payload = json.dumps(record).encode("utf-8")
        with self.lock:
            self.latest = payload
            if "status" in record:
                self.latest_status = payload
            retain = True
            now = time.monotonic()
            if record.get("event") == "status" and record.get("operation") is not None:
                state = record.get("status", {})
                key = (record.get("operation"), record.get("index"))
                signature = tuple(state.get(k) for k in
                                  ("subtask_name", "gcode_state", "print_error", "spd_lvl", "spd_mag"))
                retain = (key != self.last_key or signature != self.last_signature
                          or self.last_time is None or now - self.last_time >= self.interval)
                if retain:
                    self.last_key, self.last_signature, self.last_time = key, signature, now
            elif record.get("event") != "status":
                self.last_key = self.last_signature = self.last_time = None
            if retain:
                self.records.append(payload)
                self.record_bytes += sys.getsizeof(payload)
            while self.records and self.used_bytes > self.max_bytes:
                self.record_bytes -= sys.getsizeof(self.records.popleft())
            return retain

    def snapshot(self, limit: int = 100) -> dict:
        with self.lock:
            records = list(self.records)[-limit:] if limit else []
            return {"capacity_bytes": self.max_bytes, "used_bytes": self.used_bytes,
                    "event_count": len(self.records), "status_interval_seconds": self.interval,
                    "latest": json.loads(self.latest) if self.latest else None,
                    "latest_status": json.loads(self.latest_status) if self.latest_status else None,
                    "events": [json.loads(item) for item in records]}


def event_request(path: Path, request: dict) -> dict:
    """Exchange one bounded message with the owner-only local memory collector."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(path))
        connection.sendall(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
        with connection.makefile("rb") as response:
            return json.loads(response.readline(MAX_EVENT_BYTES * 2))


class EventLogger:
    """Use a bounded in-process buffer, or a memory-only local collector."""

    def __init__(self, *, stream: TextIO | None = None, event_socket: Path | None = None,
                 memory_only: bool = False):
        self.stream = stream if stream is not None else sys.stdout
        self.event_socket, self.memory_only = event_socket, memory_only
        self.memory = MemoryEvents() if event_socket is None else None

    def __call__(self, record: dict) -> None:
        if self.event_socket is not None:
            try:
                event_request(self.event_socket, {"action": "append", "record": record})
            except (OSError, ValueError):
                # Logging failure must not stop monitoring or replay a print start.
                pass
            return
        retain = self.memory.append(record)
        if retain and not self.memory_only:
            print(json.dumps(record, ensure_ascii=False), file=self.stream, flush=True)

    def close(self) -> None:
        """There are no files or persistent connections to close."""


class EventServer(socketserver.ThreadingUnixStreamServer):
    """An owner-only Unix socket keeps memory readable after a queue worker exits."""

    daemon_threads = True

    def __init__(self, path: Path):
        self.memory = MemoryEvents()
        super().__init__(str(path), EventHandler)
        path.chmod(0o600)


class EventHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(2)
        try:
            raw = self.rfile.readline(MAX_EVENT_BYTES + 1)
            if len(raw) > MAX_EVENT_BYTES or not raw.endswith(b"\n"):
                return
            request = json.loads(raw)
            if request.get("action") == "append" and isinstance(request.get("record"), dict):
                result = {"retained": self.server.memory.append(request["record"])}
            elif request.get("action") == "snapshot":
                limit = request.get("limit", 100)
                if type(limit) is not int or not 0 <= limit <= 1000:
                    raise ValueError("snapshot limit must be 0–1000")
                result = self.server.memory.snapshot(limit)
            else:
                result = {"error": "unknown action"}
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
        except (OSError, ValueError, AttributeError, TypeError):
            return


def main() -> None:
    parser = argparse.ArgumentParser(description="5 MB in-memory event collector; no printer operations")
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args()
    args.socket.parent.mkdir(parents=True, exist_ok=True)
    with EventServer(args.socket) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            args.socket.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
