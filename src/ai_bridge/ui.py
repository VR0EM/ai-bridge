"""`bridge ui`: a small local settings panel in your browser.

Security:
- Listens on 127.0.0.1 only, on a random free port.
- Every API call needs a random token (sent as the X-Bridge-Token header).
  The token travels in the URL fragment (#token=...), which browsers never
  send to the server, so it does not end up in logs or history requests.
- The Host header must be 127.0.0.1:<port> (blocks DNS-rebinding tricks).
- No CORS headers, and writes require a JSON body plus the token header,
  so other websites cannot drive it.
"""
from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlsplit

from . import activity, config, doctor, installer, jobs, store

_models_cache: list[dict] | None = None
_models_lock = threading.Lock()


def gemini_models() -> list[dict]:
    """Gemini models from `agy models` (cached for the lifetime of the UI)."""
    global _models_cache
    with _models_lock:
        if _models_cache is None:
            found = []
            agy = installer.find("agy")
            if agy:
                try:
                    out = subprocess.run([agy, "models"], capture_output=True, text=True, timeout=30).stdout
                    for line in out.splitlines():
                        m = re.match(r"\s*(gemini-[a-z0-9._-]+)\s+(.*)", line)
                        if m:
                            found.append({"id": m.group(1), "name": m.group(2).strip()})
                except (OSError, subprocess.TimeoutExpired):
                    pass
            _models_cache = found
        return _models_cache


def state() -> dict:
    try:
        cfg, cfg_error = config.load(), None
    except ValueError as e:
        cfg, cfg_error = config._defaults(), str(e)
    return {
        "enabled": store.is_enabled(),
        "data_dir": str(store.HOME),
        "config": cfg,
        "config_error": cfg_error,
        "defaults": config.DEFAULTS,
        "ranges": config.RANGES,
        "models": gemini_models(),
        "jobs": jobs.list_jobs(30) if jobs.JOBS_DIR.exists() else [],
    }


HEALTH_TTL_S = 60
_health_cache: dict = {"at": 0.0, "checks": None}
_health_lock = threading.Lock()


def health(fresh: bool = False) -> dict:
    """doctor.checks() starts processes (agy, claude, on Linux bwrap): run it at most
    once a minute, not on every 5-second state poll."""
    with _health_lock:
        age = time.monotonic() - _health_cache["at"]
        if fresh or _health_cache["checks"] is None or age > HEALTH_TTL_S:
            _health_cache["checks"] = [list(c) for c in doctor.checks()]
            _health_cache["at"] = time.monotonic()
            age = 0.0
        return {"checks": _health_cache["checks"], "age_s": int(age)}


PAGES = {"/": "ui.html", "/live": "live.html"}
LIVE_SIZE = (420, 640)
# Browsers that can open a page as a small app window without tabs or address bar
APP_BROWSERS_MAC = ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium", "Arc")
APP_BROWSERS = ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser")


def open_app_window(url: str) -> bool:
    """Open `url` as a small app window in a Chromium browser, if there is one."""
    size = f"--window-size={LIVE_SIZE[0]},{LIVE_SIZE[1]}"
    try:
        if sys.platform == "darwin":
            for app in APP_BROWSERS_MAC:
                if subprocess.run(["open", "-Ra", app], capture_output=True, timeout=10).returncode == 0:
                    # `open` returns once the app has the URL, so this waits briefly and is reaped
                    return subprocess.run(["open", "-na", app, "--args", f"--app={url}", size],
                                          capture_output=True, timeout=20).returncode == 0
        else:
            for name in APP_BROWSERS:
                exe = shutil.which(name)
                if exe:
                    subprocess.Popen([exe, f"--app={url}", size], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
                    return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


def make_handler(token: str, port_holder: dict):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ai-bridge-ui"

        def log_message(self, *_args):  # keep the terminal quiet
            pass

        def _send(self, code: int, body, ctype: str = "application/json") -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; connect-src 'self'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _guard(self, need_token: bool) -> bool:
            if self.headers.get("Host") != f"127.0.0.1:{port_holder['port']}":
                self._send(HTTPStatus.FORBIDDEN, {"error": "bad host"})
                return False
            if need_token and not secrets.compare_digest(self.headers.get("X-Bridge-Token", ""), token):
                self._send(HTTPStatus.UNAUTHORIZED, {"error": "missing or wrong token"})
                return False
            return True

        def _body(self) -> dict:
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise ValueError("expected application/json")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                raise ValueError("body too large")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in PAGES:
                if self._guard(False):
                    html = resources.files("ai_bridge").joinpath(PAGES[path]).read_bytes()
                    self._send(HTTPStatus.OK, html, "text/html; charset=utf-8")
                return
            if not self._guard(True):
                return
            try:
                if path == "/api/state":
                    self._send(HTTPStatus.OK, state())
                elif path == "/api/live":
                    self._send(HTTPStatus.OK, activity.live())
                elif path == "/api/report":
                    days = parse_qs(urlsplit(self.path).query).get("days", ["30"])[0]
                    self._send(HTTPStatus.OK, activity.report(activity.check_days(days)))
                elif path == "/api/health":
                    self._send(HTTPStatus.OK, health(fresh="fresh=1" in self.path))
                elif path == "/api/log":
                    since = int((self.path.split("since=") + ["0"])[1].split("&")[0] or 0)
                    entries = [e for e in store.read_all() if e.get("id", 0) > since][-300:]
                    self._send(HTTPStatus.OK, {"entries": entries})
                else:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except ValueError as e:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:  # never crash the panel
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})

        def do_POST(self):
            if not self._guard(True):
                return
            path = self.path.split("?")[0]
            try:
                body = self._body()
                if path == "/api/on":
                    store.set_enabled(True)
                    self._send(HTTPStatus.OK, {"ok": True})
                elif path == "/api/off":
                    store.set_enabled(False)
                    stopped = jobs.cancel_all("Bridge was switched off.")
                    self._send(HTTPStatus.OK, {"ok": True, "stopped": len(stopped)})
                elif path == "/api/config":
                    self._send(HTTPStatus.OK, {"config": config.save(body)})
                elif path == "/api/config/reset":
                    store.atomic_write(config.CONFIG_FILE, "{}")
                    self._send(HTTPStatus.OK, {"config": config.load()})
                elif path.startswith("/api/jobs/") and path.endswith("/cancel"):
                    job = jobs.cancel(path.split("/")[3])
                    self._send(HTTPStatus.OK, {"job": job})
                elif path == "/api/clean":
                    days = config.load()["retention_days"]
                    r = jobs.clean(days, dry_run=bool(body.get("dry_run")))
                    self._send(HTTPStatus.OK, {**r, "days": days})
                elif path == "/api/doctor/deep":
                    self._send(HTTPStatus.OK, {"checks": [list(c) for c in doctor.deep_checks()]})
                else:
                    self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except ValueError as e:
                self._send(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except Exception as e:
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})

    return Handler


def make_server(port: int = 0) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(24)
    holder = {"port": 0}
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(token, holder))
    holder["port"] = srv.server_address[1]
    return srv, token


def serve(open_browser: bool = True, port: int = 0, live: bool = False) -> None:
    store.ensure_home()
    srv, token = make_server(port)
    url = f"http://127.0.0.1:{srv.server_address[1]}/{'live' if live else ''}#token={token}"
    print(f"ai-bridge {'live window' if live else 'panel'}: {url}")
    print("Only reachable from this computer. Press Ctrl+C to stop.")
    if open_browser:
        opener = (lambda u: open_app_window(u) or webbrowser.open(u)) if live else webbrowser.open
        threading.Timer(0.5, opener, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nPanel stopped.")
    finally:
        srv.server_close()
