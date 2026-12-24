"""LAN MQTT control with a fresh, job-specific completion check."""

from __future__ import annotations

import json
import queue
import ssl
import threading
from pathlib import Path

import paho.mqtt.client as mqtt

from .config import PrinterConfig
from .ftps import upload
from .filament import FilamentSettings
from .monitor import Monitor
from .speed import speed_level


def build_start_payload(remote: str, plate: str, *, use_ams: bool = False,
                        ams_mapping: tuple[int, ...] = ()) -> dict:
    """Supply an explicit, full palette mapping for AMS Lite print jobs."""
    FilamentSettings(use_ams, ams_mapping)
    if use_ams and (not ams_mapping or all(slot < 0 for slot in ams_mapping)):
        raise ValueError("AMS Lite start requires an assigned filament")
    return {"print": {
        "sequence_id": "0", "command": "project_file", "param": plate,
        "url": f"file:///sdcard/{remote}", "subtask_name": remote.removesuffix(".gcode.3mf"),
        "use_ams": use_ams, "ams_mapping": list(ams_mapping), "bed_type": "auto", "bed_leveling": True,
        "flow_cali": False, "vibration_cali": False, "timelapse": False,
        "layer_inspect": False,
    }}


class Printer:
    def __init__(self, config: PrinterConfig):
        self.config = config
        self.reports: queue.Queue[dict] = queue.Queue()
        self.ready = threading.Event()
        self.lost = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, reconnect_on_failure=False)
        self.client.connect_timeout = 10
        self.client.username_pw_set("bblp", config.access_code)
        context = ssl.create_default_context()
        # A1's LAN interface uses a self-signed device certificate.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        self.client.tls_set_context(context)
        self.client.on_connect = self._on_connect
        self.client.on_subscribe = self._on_subscribe
        self.client.on_disconnect = lambda *args: self.lost.set()
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self.lost.set()
        else:
            client.subscribe(f"device/{self.config.serial}/report")

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties):
        if any(code.is_failure for code in reason_codes):
            self.lost.set()
        else:
            self.ready.set()

    def _on_message(self, client, userdata, message):
        try:
            data = json.loads(message.payload)
            report = data.get("print") if isinstance(data, dict) else None
            if isinstance(report, dict):
                self.reports.put(report)
        except (ValueError, UnicodeError):
            pass

    def connect(self) -> None:
        self.ready.clear()
        self.lost.clear()
        self.client.connect(self.config.host, self.config.mqtt_port, keepalive=30)
        self.client.loop_start()
        if not self.ready.wait(10) or self.lost.is_set():
            raise ConnectionError("MQTT connection/subscription failed")

    def disconnect(self) -> None:
        try:
            self.client.disconnect()
        finally:
            self.client.loop_stop()

    def reconnect_for_monitoring(self) -> None:
        """Replace the connection; never repeat an upload, start or speed command."""
        self.disconnect()
        self._drain()
        self.connect()

    def _send(self, payload: dict) -> None:
        if self.lost.is_set():
            raise ConnectionError("MQTT disconnected")
        # QoS 0 and no reconnect: a start is never automatically replayed.
        info = self.client.publish(f"device/{self.config.serial}/request",
                                   json.dumps(payload), qos=0)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError("MQTT command was not published")
        info.wait_for_publish(timeout=10)
        if info.rc != mqtt.MQTT_ERR_SUCCESS or not info.is_published():
            raise ConnectionError("MQTT command was not published")

    def _pushall(self) -> None:
        self._send({"pushing": {"sequence_id": "0", "command": "pushall"}})

    def _drain(self) -> None:
        while True:
            try:
                self.reports.get_nowait()
            except queue.Empty:
                return

    def _read(self) -> dict:
        if self.lost.is_set():
            raise ConnectionError("MQTT disconnected")
        try:
            return self.reports.get(timeout=1)
        except queue.Empty:
            return {}

    def reset_reports(self) -> None:
        self._drain()

    def request_status(self) -> None:
        self._pushall()

    def read_report(self) -> dict:
        return self._read()

    def ensure_idle(self) -> None:
        Monitor(self).idle()

    def upload(self, archive: Path, remote_name: str) -> None:
        _, size = upload(self.config.host, self.config.ftps_port, "bblp",
                         self.config.access_code, archive, remote_name)
        if size != archive.stat().st_size:
            raise IOError("uploaded archive size does not match")

    def start(self, remote_name: str, plate: str, *, use_ams: bool = False,
              ams_mapping: tuple[int, ...] = ()) -> None:
        """Submit a print once, leaving completion monitoring to the caller."""
        self._send(build_start_payload(remote_name, plate, use_ams=use_ams,
                                       ams_mapping=ams_mapping))

    def start_swap(self, remote_name: str, plate: str) -> None:
        """The supplied Swap job has its own positioning; skip print calibration."""
        payload = build_start_payload(remote_name, plate)
        payload["print"]["bed_leveling"] = False
        self._send(payload)

    def set_speed(self, percent: int) -> None:
        """Use Studio's speed-mode command without rewriting the archive."""
        self._send({"print": {"sequence_id": "0", "command": "print_speed",
                              "param": str(speed_level(percent))}})
