"""
DSS-App Local Web Dashboard & One-Click Launcher (Zero Third-Party Dependencies).

Security model:
- Binds strictly to 127.0.0.1 (never 0.0.0.0).
- Generates a random per-session token injected into ui/index.html and required
  via the X-DSS-Token header on every /api/* request.
- Validates Host header matches 127.0.0.1:<port> or localhost:<port>.
- Never returns the raw LLM_API_KEY to the browser; scrubs it from all log lines.
"""

from __future__ import annotations

import argparse
import datetime
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = BASE_DIR / ".env"
DEFAULT_SCHEDULE_PATH = BASE_DIR / "schedule.json"
DEFAULT_UI_PATH = BASE_DIR / "ui" / "index.html"
DEFAULT_BOT_SCRIPT = BASE_DIR / "duolingo_automation.py"

VALID_STREAK_MODES = ("safe", "practice_old", "progress")
SUPPORTED_ENV_KEYS = (
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_FALLBACK_MODELS",
    "STREAK_MODE",
)
TOKEN_PLACEHOLDER = "__DSS_SESSION_TOKEN__"
MAX_LOG_LINES = 500
DEFAULT_PORT = 8765
MAX_PORT_TRY = 8785


# ------------------------------------------------------------------------------
# 1. Secret Masking & Atomic .env Persistence
# ------------------------------------------------------------------------------
def mask_api_key(key: str) -> str:
    """Returns a non-reversible masked preview of an API key."""
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) > 10:
        return f"{k[:4]}...{k[-4:]}"
    return "••••"


def _atomic_write_text(target: Path, content: str) -> None:
    """Writes text atomically using a temporary file in the same directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_env_map(env_path: Path) -> Dict[str, str]:
    """Reads KEY=VALUE pairs from a .env file without modifying the environment."""
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def write_env_updates(
    env_path: Path,
    updates: Dict[str, str],
    remove_keys: Tuple[str, ...] = (),
) -> None:
    """
    Updates supported keys in .env atomically while preserving unrelated keys,
    blank lines, and comments.
    """
    existing_lines: List[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

    remove_set = set(remove_keys)
    written_keys: set[str] = set()
    new_lines: List[str] = []

    for raw_line in existing_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            new_lines.append(raw_line)
            continue

        key_part = raw_line.split("=", 1)[0].strip()
        if key_part in remove_set:
            continue
        if key_part in updates:
            new_lines.append(f"{key_part}={updates[key_part]}")
            written_keys.add(key_part)
        else:
            new_lines.append(raw_line)

    # Append any newly set keys not already present in the file
    for key, val in updates.items():
        if key not in written_keys and key not in remove_set:
            new_lines.append(f"{key}={val}")

    content = "\n".join(new_lines)
    if content and not content.endswith("\n"):
        content += "\n"
    _atomic_write_text(env_path, content)


def _valid_hhmm(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return False
    hh, mm = value.split(":", 1)
    if not (hh.isdigit() and mm.isdigit()):
        return False
    return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59


# ------------------------------------------------------------------------------
# 2. Automation Runner, Log Scrubber & Daily Scheduler
# ------------------------------------------------------------------------------
class AutomationManager:
    """Thread-safe controller for .env config, child process execution, logs, and timer."""

    def __init__(
        self,
        env_path: Path = DEFAULT_ENV_PATH,
        schedule_path: Path = DEFAULT_SCHEDULE_PATH,
        bot_script: Path = DEFAULT_BOT_SCRIPT,
        command_override: Optional[List[str]] = None,
    ) -> None:
        self.env_path = Path(env_path)
        self.schedule_path = Path(schedule_path)
        self.bot_script = Path(bot_script)
        self.command_override = command_override

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._running = False
        self._last_exit_code: Optional[int] = None
        self._last_run_at: Optional[str] = None
        self._active_mode: Optional[str] = None
        self._last_error: Optional[str] = None

        self._logs: deque[Dict[str, Any]] = deque(maxlen=MAX_LOG_LINES)
        self._next_log_id = 1
        self._stop_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None

        self._schedule: Dict[str, Any] = self._load_schedule()

    # -- Secret-safe helpers ---------------------------------------------------
    def _current_api_key(self) -> str:
        return read_env_map(self.env_path).get("LLM_API_KEY", "").strip()

    def _scrub_secret(self, text: str) -> str:
        key = self._current_api_key()
        if key and key in text:
            text = text.replace(key, "[REDACTED]")
        return text

    def append_log(self, text: str) -> None:
        clean = self._scrub_secret(text.rstrip("\r\n"))
        if not clean:
            return
        with self._lock:
            entry = {
                "id": self._next_log_id,
                "ts": datetime.datetime.now().strftime("%H:%M:%S"),
                "text": clean,
            }
            self._next_log_id += 1
            self._logs.append(entry)

    def get_logs(self, since_id: int = 0) -> Tuple[List[Dict[str, Any]], int]:
        with self._lock:
            items = [item for item in self._logs if item["id"] > since_id]
            last_id = self._next_log_id - 1
            return items, last_id

    # -- .env config -----------------------------------------------------------
    def get_public_config(self) -> Dict[str, Any]:
        env = read_env_map(self.env_path)
        api_key = env.get("LLM_API_KEY", "").strip()
        mode = env.get("STREAK_MODE", "safe").strip().lower()
        if mode not in VALID_STREAK_MODES:
            mode = "safe"
        return {
            "api_key_configured": bool(api_key),
            "api_key_masked": mask_api_key(api_key),
            "llm_base_url": env.get("LLM_BASE_URL", "https://openrouter.ai/api/v1"),
            "llm_model": env.get("LLM_MODEL", ""),
            "llm_fallback_models": env.get("LLM_FALLBACK_MODELS", ""),
            "streak_mode": mode,
        }

    def save_config(self, payload: Dict[str, Any]) -> Tuple[bool, int, Dict[str, Any]]:
        if not isinstance(payload, dict):
            return False, 400, {"error": "Invalid JSON body."}

        mode = str(payload.get("streak_mode") or "safe").strip().lower()
        if mode not in VALID_STREAK_MODES:
            return False, 400, {"error": f"streak_mode must be one of: {', '.join(VALID_STREAK_MODES)}"}

        updates: Dict[str, str] = {
            "LLM_BASE_URL": str(payload.get("llm_base_url") or "").strip(),
            "LLM_MODEL": str(payload.get("llm_model") or "").strip(),
            "LLM_FALLBACK_MODELS": str(payload.get("llm_fallback_models") or "").strip(),
            "STREAK_MODE": mode,
        }
        remove_keys: List[str] = []

        clear_api_key = bool(payload.get("clear_api_key", False))
        new_api_key = str(payload.get("api_key") or "").strip()
        if clear_api_key:
            remove_keys.append("LLM_API_KEY")
        elif new_api_key:
            updates["LLM_API_KEY"] = new_api_key
        # If empty and clear_api_key is False: preserve existing LLM_API_KEY untouched.

        write_env_updates(self.env_path, updates, remove_keys=tuple(remove_keys))
        self.append_log("[Launcher] Settings saved to .env.")
        return True, 200, {"ok": True, "config": self.get_public_config()}

    # -- Daily schedule persistence --------------------------------------------
    def _default_schedule(self) -> Dict[str, Any]:
        return {
            "enabled": False,
            "time_hhmm": "09:00",
            "streak_mode": "safe",
            "headless": False,
            "last_run_date": "",
        }

    def _load_schedule(self) -> Dict[str, Any]:
        data = self._default_schedule()
        if not self.schedule_path.exists():
            return data
        try:
            raw = json.loads(self.schedule_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data["enabled"] = bool(raw.get("enabled", False))
                t = str(raw.get("time_hhmm") or "09:00").strip()
                data["time_hhmm"] = t if _valid_hhmm(t) else "09:00"
                m = str(raw.get("streak_mode") or "safe").strip().lower()
                data["streak_mode"] = m if m in VALID_STREAK_MODES else "safe"
                data["headless"] = bool(raw.get("headless", False))
                data["last_run_date"] = str(raw.get("last_run_date") or "").strip()
        except Exception:
            pass
        return data

    def _persist_schedule(self) -> None:
        _atomic_write_text(self.schedule_path, json.dumps(self._schedule, indent=2) + "\n")

    def get_schedule(self) -> Dict[str, Any]:
        with self._lock:
            sched = dict(self._schedule)
        sched["countdown_seconds"] = self.compute_next_run_seconds()
        return sched

    def save_schedule(self, payload: Dict[str, Any]) -> Tuple[bool, int, Dict[str, Any]]:
        if not isinstance(payload, dict):
            return False, 400, {"error": "Invalid JSON body."}
        time_hhmm = str(payload.get("time_hhmm") or "09:00").strip()
        if not _valid_hhmm(time_hhmm):
            return False, 400, {"error": "time_hhmm must be valid 24-hour HH:MM format."}
        mode = str(payload.get("streak_mode") or "safe").strip().lower()
        if mode not in VALID_STREAK_MODES:
            return False, 400, {"error": f"streak_mode must be one of: {', '.join(VALID_STREAK_MODES)}"}

        with self._lock:
            self._schedule["enabled"] = bool(payload.get("enabled", False))
            self._schedule["time_hhmm"] = time_hhmm
            self._schedule["streak_mode"] = mode
            self._schedule["headless"] = bool(payload.get("headless", False))
            self._persist_schedule()
        self.append_log(
            f"[Scheduler] Saved daily timer: enabled={self._schedule['enabled']}, time={time_hhmm}, mode={mode}."
        )
        return True, 200, {"ok": True, "schedule": self.get_schedule()}

    def compute_next_run_seconds(self, now: Optional[datetime.datetime] = None) -> Optional[int]:
        with self._lock:
            if not self._schedule.get("enabled"):
                return None
            hh, mm = [int(p) for p in self._schedule["time_hhmm"].split(":", 1)]
            last_date = self._schedule.get("last_run_date", "")

        cur = now or datetime.datetime.now()
        target = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
        today_str = cur.strftime("%Y-%m-%d")
        if target <= cur or last_date == today_str:
            target = target + datetime.timedelta(days=1)
        return max(0, int((target - cur).total_seconds()))

    def check_schedule_tick(self, now: Optional[datetime.datetime] = None) -> bool:
        """
        Checks if the daily timer should fire right now.
        Persists last_run_date immediately before launching to prevent double-firing.
        Returns True if a run was triggered.
        """
        cur = now or datetime.datetime.now()
        today = cur.strftime("%Y-%m-%d")
        hhmm = cur.strftime("%H:%M")

        with self._lock:
            if not self._schedule.get("enabled"):
                return False
            if self._running:
                return False
            if self._schedule.get("last_run_date") == today:
                return False
            if self._schedule.get("time_hhmm") != hhmm:
                return False

            mode = self._schedule.get("streak_mode", "safe")
            headless = bool(self._schedule.get("headless", False))
            self._schedule["last_run_date"] = today
            self._persist_schedule()

        self.append_log(f"[Scheduler] Triggering scheduled daily run ({hhmm}, mode={mode}).")
        ok, _, resp = self.start_run(streak_mode=mode, headless=headless)
        if not ok:
            self.append_log(f"[Scheduler] Could not start scheduled run: {resp.get('error', 'unknown error')}")
        return ok

    def start_scheduler(self) -> None:
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.check_schedule_tick()
                except Exception as exc:
                    self.append_log(f"[Scheduler] Error: {exc}")
                self._stop_event.wait(5.0)

        self._scheduler_thread = threading.Thread(target=_loop, daemon=True, name="dss-scheduler")
        self._scheduler_thread.start()

    # -- Subprocess runner -----------------------------------------------------
    def start_run(
        self,
        streak_mode: Optional[str] = None,
        headless: bool = False,
        require_api_key: bool = True,
    ) -> Tuple[bool, int, Dict[str, Any]]:
        cfg = self.get_public_config()
        if require_api_key and not cfg["api_key_configured"]:
            return False, 400, {"error": "No LLM_API_KEY configured. Save your API key before running."}

        mode = (streak_mode or cfg["streak_mode"] or "safe").strip().lower()
        if mode not in VALID_STREAK_MODES:
            return False, 400, {"error": f"Invalid streak_mode: {mode}"}

        with self._lock:
            if self._running and self._proc is not None and self._proc.poll() is None:
                return False, 409, {"error": "Automation is already running."}

            if self.command_override is not None:
                cmd = list(self.command_override)
            else:
                cmd = [sys.executable, "-u", str(self.bot_script), "--streak-mode", mode]
                if headless:
                    cmd.append("--headless")

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            env["STREAK_MODE"] = mode

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.bot_script.parent if self.bot_script.parent.exists() else BASE_DIR),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
            except Exception as exc:
                self._last_error = str(exc)
                return False, 500, {"error": f"Failed to start process: {exc}"}

            self._proc = proc
            self._running = True
            self._active_mode = mode
            self._last_run_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._last_error = None

        self.append_log(f"[Launcher] Started run (mode={mode}, headless={headless}, cli=--streak-mode {mode}).")
        threading.Thread(target=self._stream_process_output, args=(proc,), daemon=True, name="dss-log-reader").start()
        return True, 200, {"ok": True, "status": self.get_status()}

    def _stream_process_output(self, proc: subprocess.Popen[str]) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    self.append_log(line)
        except Exception as exc:
            self.append_log(f"[Launcher] Log stream error: {exc}")
        finally:
            rc = proc.wait()
            with self._lock:
                self._running = False
                self._last_exit_code = rc
                self._proc = None
                if rc != 0:
                    self._last_error = f"Exited with code {rc}"
            self.append_log(f"[Launcher] Process finished with exit code {rc}.")

    def stop_run(self, wait_sec: float = 4.0) -> Tuple[bool, int, Dict[str, Any]]:
        with self._lock:
            proc = self._proc
            if not proc or proc.poll() is not None:
                self._running = False
                self._proc = None
                return True, 200, {"ok": True, "message": "No active run to stop."}

        self.append_log("[Launcher] Stopping active run...")
        try:
            proc.terminate()
            try:
                proc.wait(timeout=wait_sec)
            except subprocess.TimeoutExpired:
                self.append_log("[Launcher] Process did not stop gracefully; forcing termination.")
                proc.kill()
                proc.wait(timeout=2.0)
        except Exception as exc:
            return False, 500, {"error": f"Error stopping process: {exc}"}

        return True, 200, {"ok": True, "status": self.get_status()}

    def shutdown(self) -> None:
        self._stop_event.set()
        self.stop_run(wait_sec=2.0)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            running = self._running
            last_exit_code = self._last_exit_code
            last_run_at = self._last_run_at
            active_mode = self._active_mode
            last_error = self._last_error
            sched_enabled = bool(self._schedule.get("enabled", False))
            sched_time = self._schedule.get("time_hhmm", "09:00")
            sched_mode = self._schedule.get("streak_mode", "safe")
            sched_headless = bool(self._schedule.get("headless", False))
            last_run_date = self._schedule.get("last_run_date", "")

        if running:
            state = "Running"
        elif last_error:
            state = "Error"
        elif sched_enabled:
            state = "Scheduled"
        else:
            state = "Idle"

        return {
            "state": state,
            "running": running,
            "last_exit_code": last_exit_code,
            "last_run_at": last_run_at,
            "active_mode": active_mode,
            "last_error": last_error,
            "schedule": {
                "enabled": sched_enabled,
                "time_hhmm": sched_time,
                "streak_mode": sched_mode,
                "headless": sched_headless,
                "last_run_date": last_run_date,
                "countdown_seconds": self.compute_next_run_seconds(),
            },
        }


# ------------------------------------------------------------------------------
# 3. Local HTTP Server (Strict Localhost + Token Auth + Host Check)
# ------------------------------------------------------------------------------
def make_handler(
    manager: AutomationManager,
    session_token: str,
    allowed_hosts: set[str],
    ui_path: Path = DEFAULT_UI_PATH,
):
    class DSSRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy per-poll stdout request logs
            return

        def _send_json(self, status_code: int, data: Dict[str, Any]) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            return host in allowed_hosts

        def _check_token(self) -> bool:
            provided = (self.headers.get("X-DSS-Token") or "").strip()
            return bool(provided) and hmac.compare_digest(provided, session_token)

        def _read_json_body(self) -> Tuple[bool, Dict[str, Any]]:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len or "0")
            except ValueError:
                return False, {}
            if length < 0 or length > 65536:
                return False, {}
            if length == 0:
                return True, {}
            try:
                raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                return isinstance(data, dict), data if isinstance(data, dict) else {}
            except Exception:
                return False, {}

        def _guard_request(self, is_api: bool) -> bool:
            if not self._check_host():
                self._send_json(403, {"error": "Invalid Host header."})
                return False
            if is_api and not self._check_token():
                self._send_json(403, {"error": "Missing or invalid X-DSS-Token."})
                return False
            return True

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            is_api = path.startswith("/api/")
            if not self._guard_request(is_api=is_api):
                return

            if path in ("/", "/index.html"):
                if not ui_path.exists():
                    self._send_json(404, {"error": "UI file not found."})
                    return
                html = ui_path.read_text(encoding="utf-8").replace(TOKEN_PLACEHOLDER, session_token)
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/config":
                self._send_json(200, manager.get_public_config())
                return

            if path == "/api/status":
                self._send_json(200, manager.get_status())
                return

            if path == "/api/schedule":
                self._send_json(200, manager.get_schedule())
                return

            if path == "/api/logs":
                qs = parse_qs(parsed.query)
                try:
                    since = int((qs.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                lines, last_id = manager.get_logs(since_id=max(0, since))
                self._send_json(200, {"lines": lines, "last_id": last_id})
                return

            self._send_json(404, {"error": "Not found."})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            if not self._guard_request(is_api=path.startswith("/api/")):
                return

            ok_body, payload = self._read_json_body()
            if not ok_body:
                self._send_json(400, {"error": "Invalid JSON body."})
                return

            if path == "/api/config":
                _, code, resp = manager.save_config(payload)
                self._send_json(code, resp)
                return

            if path == "/api/schedule":
                _, code, resp = manager.save_schedule(payload)
                self._send_json(code, resp)
                return

            if path == "/api/run":
                mode = payload.get("streak_mode")
                headless = bool(payload.get("headless", False))
                _, code, resp = manager.start_run(streak_mode=mode, headless=headless)
                self._send_json(code, resp)
                return

            if path == "/api/stop":
                _, code, resp = manager.stop_run()
                self._send_json(code, resp)
                return

            self._send_json(404, {"error": "Not found."})

    return DSSRequestHandler


class LocalThreadingHTTPServer(ThreadingHTTPServer):
    # Disable SO_REUSEADDR so occupied ports properly fall back to the next port on Windows
    allow_reuse_address = False


def bind_local_server(
    manager: AutomationManager,
    start_port: int = DEFAULT_PORT,
    end_port: int = MAX_PORT_TRY,
    ui_path: Path = DEFAULT_UI_PATH,
) -> Tuple[ThreadingHTTPServer, int, str]:
    """Binds ThreadingHTTPServer strictly to 127.0.0.1 on the first available port."""
    token = secrets.token_urlsafe(24)
    last_err: Optional[OSError] = None
    for port in range(start_port, end_port + 1):
        allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        handler = make_handler(manager, token, allowed_hosts, ui_path=ui_path)
        try:
            server = LocalThreadingHTTPServer(("127.0.0.1", port), handler)
            return server, port, token
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Could not bind to 127.0.0.1:{start_port}-{end_port}: {last_err}")


def main() -> None:
    parser = argparse.ArgumentParser(description="DSS-App Local Web Dashboard & Launcher")
    parser.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Preferred port (default: {DEFAULT_PORT}).")
    args = parser.parse_args()

    manager = AutomationManager()
    server, port, _ = bind_local_server(manager, start_port=args.port, end_port=max(args.port, MAX_PORT_TRY))
    url = f"http://127.0.0.1:{port}/"

    manager.start_scheduler()
    print("=" * 60)
    print("  DSS-App — Duolingo Streak Saver Local Dashboard")
    print("=" * 60)
    print(f"[+] Dashboard running at: {url}")
    print("[*] Bound strictly to localhost (127.0.0.1).")
    print("[*] Keep this window open while using the daily timer. Press Ctrl+C to quit.")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Shutting down launcher...")
    finally:
        manager.shutdown()
        server.server_close()
        print("[+] Launcher closed cleanly.")


if __name__ == "__main__":
    main()
