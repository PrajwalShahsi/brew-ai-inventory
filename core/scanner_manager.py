"""Cross-platform dual async USB-COM barcode scanner controller (Windows COM* + Linux /dev/ttyACM* / /dev/ttyUSB*)."""

from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # pragma: no cover - graceful degradation if pyserial unavailable
    serial = None  # type: ignore[assignment]
    list_ports = None  # type: ignore[assignment]

try:
    from PyQt5.QtCore import QObject, pyqtSignal

    class _QtScannerBridge(QObject):
        scan_received = pyqtSignal(int, str)

    _QT_AVAILABLE = True
except ImportError:  # pragma: no cover
    _QtScannerBridge = None  # type: ignore[assignment,misc]
    _QT_AVAILABLE = False

DEFAULT_DEBOUNCE_MS = 300


class DualScannerManager:
    """Runs two independent daemon listener threads for simultaneous dual-lane USB-COM scanning.

    - Per-lane debounce (default 300 ms) prevents double-triggers on the same scanner
      while allowing Lane 1 and Lane 2 to scan simultaneously at the exact same millisecond
      with zero character collision.
    - Gracefully degrades if no physical serial scanners are connected.
    """

    def __init__(
        self,
        *,
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
        on_scan: Callable[[int, str], None] | None = None,
    ) -> None:
        if isinstance(debounce_ms, bool) or not isinstance(debounce_ms, (int, float)) or debounce_ms < 0:
            raise ValueError("debounce_ms must be >= 0.")

        self.debounce_sec: float = float(debounce_ms) / 1000.0
        self._on_scan = on_scan
        self.scan_queue: queue.Queue[tuple[int, str]] = queue.Queue()

        self._debounce_lock = threading.Lock()
        self._last_scan_per_lane: dict[int, tuple[str, float]] = {}

        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._threads: dict[int, threading.Thread] = {}
        self._ports: dict[int, Any] = {}
        self._active_port_names: dict[int, str | None] = {1: None, 2: None}

        self._qt_bridge: Any = _QtScannerBridge() if _QT_AVAILABLE else None

    @property
    def scan_received(self) -> Any:
        """Qt ``pyqtSignal(int, str)`` bridge emitting ``(lane_id, barcode)`` when PyQt5 is available."""
        if self._qt_bridge is None:
            return None
        return self._qt_bridge.scan_received

    @staticmethod
    def list_available_ports() -> list[dict[str, str]]:
        """Enumerate candidate USB-COM serial ports on Windows (COM*) and Linux (/dev/ttyACM*, /dev/ttyUSB*)."""
        if list_ports is None:
            return []
        results: list[dict[str, str]] = []
        for info in list_ports.comports():
            device = str(getattr(info, "device", "") or "")
            if not device:
                continue
            upper = device.upper()
            if (
                upper.startswith("COM")
                or device.startswith("/dev/ttyACM")
                or device.startswith("/dev/ttyUSB")
                or device.startswith("/dev/cu.usb")
            ):
                results.append(
                    {
                        "device": device,
                        "description": str(getattr(info, "description", "") or ""),
                        "hwid": str(getattr(info, "hwid", "") or ""),
                    }
                )
        results.sort(key=lambda item: item["device"])
        return results

    def _emit_scan(self, lane_id: int, raw_code: str) -> bool:
        cleaned = (raw_code or "").strip()
        if lane_id not in (1, 2) or not cleaned:
            return False

        now = time.monotonic()
        with self._debounce_lock:
            prev = self._last_scan_per_lane.get(lane_id)
            if prev is not None and prev[0] == cleaned and (now - prev[1]) < self.debounce_sec:
                return False
            self._last_scan_per_lane[lane_id] = (cleaned, now)

        self.scan_queue.put((lane_id, cleaned))
        if self._qt_bridge is not None:
            self._qt_bridge.scan_received.emit(lane_id, cleaned)
        if self._on_scan is not None:
            self._on_scan(lane_id, cleaned)
        return True

    def inject_scan(self, lane_id: int, code: str) -> bool:
        """Inject a barcode scan directly for a lane (ideal for automated concurrency testing)."""
        if lane_id not in (1, 2):
            raise ValueError(f"lane_id must be 1 or 2, got {lane_id!r}.")
        return self._emit_scan(lane_id, code)

    def _listener_loop(self, lane_id: int, port_name: str, baudrate: int) -> None:
        if serial is None:
            return
        ser = None
        try:
            ser = serial.Serial(port=port_name, baudrate=baudrate, timeout=0.2)
            with self._state_lock:
                self._ports[lane_id] = ser
            while not self._stop_event.is_set():
                try:
                    raw = ser.readline()
                except Exception:
                    break
                if raw:
                    decoded = raw.decode("utf-8", errors="ignore").strip()
                    if decoded:
                        self._emit_scan(lane_id, decoded)
        except Exception:
            # Graceful degradation when physical scanner is absent or unplugged
            return
        finally:
            if ser is not None:
                try:
                    ser.close()
                except Exception:
                    pass
            with self._state_lock:
                self._ports.pop(lane_id, None)

    def start(
        self,
        port_lane1: str | None = None,
        port_lane2: str | None = None,
        baudrate: int = 9600,
    ) -> dict[int, bool]:
        """Start independent daemon listener threads for Lane 1 and/or Lane 2."""
        self.stop()
        self._stop_event.clear()

        started: dict[int, bool] = {1: False, 2: False}
        assignments = {
            1: (port_lane1 or "").strip() or None,
            2: (port_lane2 or "").strip() or None,
        }

        with self._state_lock:
            self._active_port_names = dict(assignments)
            for lane_id, port_name in assignments.items():
                if not port_name or serial is None:
                    continue
                thread = threading.Thread(
                    target=self._listener_loop,
                    args=(lane_id, port_name, baudrate),
                    name=f"brew-scanner-lane-{lane_id}",
                    daemon=True,
                )
                self._threads[lane_id] = thread
                thread.start()
                started[lane_id] = True

        return started

    def get_active_ports(self) -> dict[int, str | None]:
        with self._state_lock:
            return dict(self._active_port_names)

    def stop(self) -> None:
        """Stop both daemon scanner threads and close serial ports cleanly."""
        self._stop_event.set()
        with self._state_lock:
            ports_to_close = list(self._ports.values())
            threads_to_join = list(self._threads.values())
            self._ports.clear()
            self._threads.clear()

        for ser in ports_to_close:
            try:
                ser.close()
            except Exception:
                pass

        for thread in threads_to_join:
            if thread.is_alive():
                thread.join(timeout=1.0)
