"""On-demand localhost-only llama-server process manager (standard library only).

Designed for 4 GB RAM CPU-only Linux Mint XFCE and Windows 11 machines:
- Never starts at import or __init__; spawns llama-server only when requested.
- Strictly binds to and communicates with http://127.0.0.1:8081 (loopback only).
- Auto-terminates after idle timeout via daemon watchdog + atexit cleanup.
"""

from __future__ import annotations

import atexit
import fnmatch
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import weakref

from core.paths import get_models_dir, get_project_root

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_LLAMA_PORT = 8081
DEFAULT_IDLE_TIMEOUT_SEC = 180.0
DEFAULT_CTX_SIZE = 2048
DEFAULT_BATCH_SIZE = 256


class LocalAIUnavailableError(RuntimeError):
    """Raised when the local llama-server binary, GGUF model, or daemon is unavailable."""


def _validate_loopback_endpoint(host: str, port: int) -> str:
    """Strictly enforce http://127.0.0.1:<port> — reject 0.0.0.0 or any remote host."""
    cleaned_host = (host or "").strip()
    if cleaned_host != LOOPBACK_HOST:
        raise ValueError(
            f"Air-gap violation: local AI host must be {LOOPBACK_HOST!r}, got {host!r}."
        )
    if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
        raise ValueError(f"Invalid local AI port: {port!r}.")
    base_url = f"http://{cleaned_host}:{port}"
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK_HOST:
        raise ValueError(f"Air-gap violation: unsafe endpoint URL {base_url!r}.")
    return base_url


def find_llama_binary() -> Path | None:
    """Locate ``llama-server`` in ``models/bin/``, project root ``bin/``, or system ``PATH``."""
    is_windows = platform.system().lower().startswith("win")
    candidate_names = ["llama-server.exe", "llama-server"] if is_windows else ["llama-server"]

    search_dirs = [
        get_models_dir() / "bin",
        get_project_root() / "bin",
    ]
    for directory in search_dirs:
        for name in candidate_names:
            candidate = directory / name
            if candidate.is_file():
                return candidate.resolve()

    for name in candidate_names:
        found = shutil.which(name)
        if found:
            resolved = Path(found).resolve()
            if resolved.is_file():
                return resolved

    return None


def find_gguf_model(models_dir: Path | None = None) -> Path | None:
    """Find a ``.gguf`` model in ``models/``, preferring Qwen 1.5B or 1.7B models."""
    target_dir = Path(models_dir) if models_dir is not None else get_models_dir()
    if not target_dir.exists():
        return None

    gguf_files = [
        p.resolve()
        for p in target_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".gguf"
    ]
    if not gguf_files:
        return None

    def _preference_key(path: Path) -> tuple[int, str]:
        lower_name = path.name.lower()
        if fnmatch.fnmatch(lower_name, "*qwen*1.5b*"):
            return (0, lower_name)
        if fnmatch.fnmatch(lower_name, "*qwen*1.7b*"):
            return (1, lower_name)
        if "qwen" in lower_name:
            return (2, lower_name)
        return (3, lower_name)

    gguf_files.sort(key=_preference_key)
    return gguf_files[0]


def _atexit_stop(manager_ref: weakref.ReferenceType[LlamaServerManager]) -> None:
    manager = manager_ref()
    if manager is not None:
        manager.stop()


class LlamaServerManager:
    """Manages on-demand start, localhost chat completions, and idle auto-kill for ``llama-server``."""

    def __init__(
        self,
        *,
        host: str = LOOPBACK_HOST,
        port: int = DEFAULT_LLAMA_PORT,
        idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
        startup_timeout_sec: float = 30.0,
        poll_interval_sec: float | None = None,
        binary_path: Path | str | None = None,
        model_path: Path | str | None = None,
    ) -> None:
        self.base_url: str = _validate_loopback_endpoint(host, port)
        self.host: str = LOOPBACK_HOST
        self.port: int = port

        if isinstance(idle_timeout_sec, bool) or not isinstance(idle_timeout_sec, (int, float)) or idle_timeout_sec <= 0:
            raise ValueError("idle_timeout_sec must be a positive number.")
        if isinstance(startup_timeout_sec, bool) or not isinstance(startup_timeout_sec, (int, float)) or startup_timeout_sec <= 0:
            raise ValueError("startup_timeout_sec must be a positive number.")

        self.idle_timeout_sec: float = float(idle_timeout_sec)
        self.startup_timeout_sec: float = float(startup_timeout_sec)
        self._poll_interval_sec: float | None = float(poll_interval_sec) if poll_interval_sec is not None else None
        self._explicit_binary: Path | None = Path(binary_path) if binary_path is not None else None
        self._explicit_model: Path | None = Path(model_path) if model_path is not None else None

        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._last_used_at: float | None = None
        self._stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        # Bypass any environment proxies so localhost traffic never leaves loopback
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        atexit.register(_atexit_stop, weakref.ref(self))

    def _resolve_binary(self) -> Path | None:
        if self._explicit_binary is not None:
            return self._explicit_binary if self._explicit_binary.is_file() else None
        return find_llama_binary()

    def _resolve_model(self) -> Path | None:
        if self._explicit_model is not None:
            return self._explicit_model if self._explicit_model.is_file() else None
        return find_gguf_model()

    def build_launch_command(self, binary: Path, model: Path) -> list[str]:
        """Build CPU-only 4 GB RAM optimized ``llama-server`` CLI flags."""
        threads = min(4, max(1, os.cpu_count() or 1))
        return [
            str(binary),
            "--model",
            str(model),
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--ctx-size",
            str(DEFAULT_CTX_SIZE),
            "--threads",
            str(threads),
            "--n-gpu-layers",
            "0",
            "--batch-size",
            str(DEFAULT_BATCH_SIZE),
        ]

    def _is_process_alive_locked(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _check_health(self, timeout: float = 1.0) -> bool:
        url = f"{self.base_url}/health"
        req = urllib.request.Request(url, method="GET")
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)) == 200
        except (urllib.error.URLError, TimeoutError, OSError):
            return False

    def _start_watchdog_locked(self) -> None:
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._stop_event.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="brew-llama-idle-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        interval = (
            self._poll_interval_sec
            if self._poll_interval_sec is not None
            else min(1.0, max(0.02, self.idle_timeout_sec / 4.0))
        )
        while not self._stop_event.wait(interval):
            with self._lock:
                if not self._is_process_alive_locked():
                    self._process = None
                    self._last_used_at = None
                    return
                if self._last_used_at is not None:
                    elapsed = time.monotonic() - self._last_used_at
                    if elapsed >= self.idle_timeout_sec:
                        self._terminate_locked()
                        return

    def _terminate_locked(self) -> None:
        proc = self._process
        self._process = None
        self._last_used_at = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass

    def ensure_running(self) -> bool:
        """Start ``llama-server`` on demand if not running and wait until healthy."""
        with self._lock:
            if self._is_process_alive_locked():
                self._last_used_at = time.monotonic()
                return True

            binary = self._resolve_binary()
            if binary is None:
                raise LocalAIUnavailableError(
                    "Local AI unavailable: llama-server binary not found in models/bin/, bin/, or PATH."
                )

            model = self._resolve_model()
            if model is None:
                raise LocalAIUnavailableError(
                    "Local AI unavailable: no .gguf model file found in models/ directory."
                )

            cmd = self.build_launch_command(binary, model)
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if platform.system().lower().startswith("win"):
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if creationflags:
                    popen_kwargs["creationflags"] = creationflags

            try:
                self._process = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as exc:
                self._process = None
                raise LocalAIUnavailableError(f"Failed to start llama-server: {exc}") from exc

            deadline = time.monotonic() + self.startup_timeout_sec
            while time.monotonic() < deadline:
                if not self._is_process_alive_locked():
                    exit_code = self._process.poll() if self._process else None
                    self._process = None
                    raise LocalAIUnavailableError(
                        f"llama-server exited prematurely during startup (code={exit_code})."
                    )
                if self._check_health(timeout=0.5):
                    self._last_used_at = time.monotonic()
                    self._start_watchdog_locked()
                    return True
                time.sleep(0.05)

            self._terminate_locked()
            raise LocalAIUnavailableError(
                f"llama-server did not become healthy within {self.startup_timeout_sec:.1f}s."
            )

    def stop(self) -> None:
        """Gracefully terminate the running ``llama-server`` subprocess (with kill fallback)."""
        self._stop_event.set()
        with self._lock:
            self._terminate_locked()

    def chat_completion(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.1,
        max_tokens: int = 512,
        json_mode: bool = False,
    ) -> str:
        """Send a chat completion request strictly to ``http://127.0.0.1:8081/v1/chat/completions``."""
        self.ensure_running()
        with self._lock:
            self._last_used_at = time.monotonic()

        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": float(temperature),
            "max_tokens": int(max_tokens),
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        body = json.dumps(payload).encode("utf-8")
        url = f"{self.base_url}/v1/chat/completions"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with self._opener.open(req, timeout=60.0) as resp:
                raw = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LocalAIUnavailableError(f"Local llama-server request failed: {exc}") from exc

        with self._lock:
            self._last_used_at = time.monotonic()

        try:
            parsed = json.loads(raw)
            content = parsed["choices"][0]["message"]["content"]
            return str(content).strip()
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LocalAIUnavailableError(
                f"Unexpected response format from local llama-server: {exc}"
            ) from exc

    def get_status(self) -> dict[str, Any]:
        """Return current availability and runtime status without starting the server."""
        binary = self._resolve_binary()
        model = self._resolve_model()
        with self._lock:
            running = self._is_process_alive_locked()
            idle_seconds: float | None = None
            if running and self._last_used_at is not None:
                idle_seconds = round(max(0.0, time.monotonic() - self._last_used_at), 2)
        return {
            "binary_found": binary is not None,
            "model_found": model is not None,
            "model_name": model.name if model is not None else None,
            "is_running": running,
            "idle_seconds": idle_seconds,
        }
