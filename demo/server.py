"""Local demo server for the continuous behavioral biometrics system.

Standard library only - no extra dependencies. The browser captures raw
mouse/key/navigation events, posts a batch every 1 s, and the server runs the
composite risk engine and returns the numbers the dashboard draws.

    python run_demo.py

Binds to 127.0.0.1 only. This is a local demo, not a production service:
there is a single in-memory session and no authentication.

A loopback bind does not keep other *websites* out: any page open in the same
browser can send requests to 127.0.0.1. So every request must name a loopback
``Host`` (stops DNS rebinding), and every POST must be same-origin JSON (stops
another site from feeding telemetry in or resetting an escalated session).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

IDLE_ACTIVITY_THRESHOLD = 0.18  # treat a 1 s tick as idle if motion is too small
IDLE_MAX_EVENT_COUNT = 2

DEMO_DIR = Path(__file__).resolve().parent
INDEX_FILE = DEMO_DIR / "index.html"
MAX_BODY_BYTES = 1_000_000  # a 1 s mouse batch is a few KB; cap well above that

REQUEST_TIMEOUT_S = 10       # a stalled client must not hold a thread forever
MAX_NAV_PER_TICK = 200
MAX_KEYS_PER_TICK = 500
MAX_TEXT_CHARS = 64
MAX_ABS_NUMBER = 1e12        # large enough for epoch milliseconds

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_INLINE_SCRIPT = re.compile(rb"<script>(.*?)</script>", re.DOTALL)

_engine = None
_lock = threading.Lock()


def _is_loopback_host(host: str | None) -> bool:
    try:
        return urlsplit(f"//{host or ''}").hostname in LOOPBACK_HOSTS
    except ValueError:
        return False


def _content_security_policy(page: bytes) -> str:
    """Allow exactly the page's own inline script (by hash) and nothing else."""
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(body).digest()).decode("ascii") + "'"
        for body in _INLINE_SCRIPT.findall(page)
    )
    return (
        f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    )


def _valid_number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and abs(value) <= MAX_ABS_NUMBER
    )


def _telemetry_error(payload) -> str | None:
    """Why ``payload`` is not a well-formed tick, or None when it is.

    Rejecting bad batches here matters for detection, not just robustness: a
    module that raises drops out of the composite score, so malformed input
    would otherwise be a way to silence the module that is about to escalate.
    """
    if not isinstance(payload, dict):
        return "body must be a JSON object"

    # list field -> (max items, numeric fields, text fields)
    shapes = {
        "events": (MAX_BODY_BYTES, ("t", "x", "y"), ("button", "state")),
        "nav": (MAX_NAV_PER_TICK, ("dwell",), ("tab",)),
        "keys": (MAX_KEYS_PER_TICK, ("dwell", "flight"), ("key",)),
    }
    for name, (limit, numeric, text) in shapes.items():
        items = payload.get(name, [])
        if not isinstance(items, list) or len(items) > limit:
            return f"{name} must be a list of at most {limit} items"
        for item in items:
            if not isinstance(item, dict):
                return f"{name} items must be objects"
            if any(f in item and not _valid_number(item[f]) for f in numeric):
                return f"{name} has a non-numeric or out-of-range value"
            if any(
                f in item and not (isinstance(item[f], str) and len(item[f]) <= MAX_TEXT_CHARS)
                for f in text
            ):
                return f"{name} has an invalid text value"

    device = payload.get("device")
    if device is not None:
        if not isinstance(device, dict):
            return "device must be an object"
        if any(f in device and not _valid_number(device[f]) for f in ("blur_count", "resize_count")):
            return "device has an invalid count"
        screen = device.get("screen", "")
        if not isinstance(screen, str) or len(screen) > MAX_TEXT_CHARS:
            return "device has an invalid screen"
    return None


def _is_idle_tick(payload: dict) -> bool:
    """True when there is nothing worth scoring in this tick.

    Only mouse motion used to gate this used to drop the *entire* payload,
    including keystroke and tab-navigation telemetry, whenever the mouse did
    not move - but typing or switching tabs without also wiggling the mouse
    is completely normal, and doing so silently starved the keystroke and
    tab-navigation extensions of data. Any non-trivial key or nav activity
    keeps the tick alive regardless of mouse movement.
    """
    if payload.get("keys") or payload.get("nav"):
        return False

    events = payload.get("events", [])
    if len(events) > IDLE_MAX_EVENT_COUNT:
        return False
    if not events:
        return True

    total_distance = 0.0
    for item in events:
        try:
            x = float(item.get("x", 0.0))
            y = float(item.get("y", 0.0))
            total_distance += abs(x) + abs(y)
        except (TypeError, ValueError):
            continue
    return total_distance <= IDLE_ACTIVITY_THRESHOLD


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "BehavioralBiometricsDemo"
    sys_version = ""  # do not advertise the Python version
    timeout = REQUEST_TIMEOUT_S

    def do_GET(self):  # noqa: N802 - required by BaseHTTPRequestHandler
        if not self._host_allowed():
            return
        # Only two fixed routes are served; no path is ever joined with user
        # input, so directory traversal is not reachable.
        if self.path in ("/", "/index.html"):
            # Browsers hash scripts after normalising newlines, so a CRLF
            # checkout has to be normalised too or the CSP hash will not match.
            page = INDEX_FILE.read_bytes().replace(b"\r\n", b"\n")
            self._send_bytes(
                page, "text/html; charset=utf-8",
                headers={"Content-Security-Policy": _content_security_policy(page)},
            )
        elif self.path == "/api/config":
            self._send_json(self._config_payload())
        else:
            self._send_json({"error": "not found"}, status=404)

    def do_POST(self):  # noqa: N802
        if not self._host_allowed() or not self._post_allowed():
            return
        if self.path == "/api/tick":
            payload = self._read_json()
            if payload is None:
                return
            problem = _telemetry_error(payload)
            if problem is not None:
                self._send_json({"error": problem}, status=400)
                return
            if _is_idle_tick(payload):
                # Going quiet must not make an escalated session look clean.
                with _lock:
                    escalated = _engine.escalated
                    streak = _engine.streak
                    threshold = _engine.threshold
                self._send_json({
                    "idle": True,
                    "composite_risk": 0.0,
                    "verdict": "ESCALATE" if escalated else "IDLE",
                    "modules": [],
                    "session": {"status": "idle", "gallery_size": 0, "warmup_size": 0, "gallery_mode": ""},
                    "threshold": threshold,
                    "streak": streak,
                    "active_modules": 0,
                    "escalated": escalated,
                })
                return
            with _lock:
                result = _engine.update(payload)
                session = getattr(_engine, "session", None)
                response = result.to_dict()
                response["session"] = {
                    "status": session.status if session else "unknown",
                    "gallery_size": len(session.embeddings) if session else 0,
                    "warmup_size": session.warmup_size if session else 0,
                    "gallery_mode": session.gallery_mode if session else "",
                }
            self._send_json(response)
        elif self.path == "/api/reset":
            with _lock:
                _engine.reset()
            self._send_json({"ok": True})
        else:
            self._send_json({"error": "not found"}, status=404)

    # -- helpers ----------------------------------------------------------
    def _host_allowed(self) -> bool:
        if _is_loopback_host(self.headers.get("Host")):
            return True
        self._send_json({"error": "loopback access only"}, status=403)
        return False

    def _post_allowed(self) -> bool:
        """Same-origin JSON only.

        Requiring the JSON content type forces a CORS preflight on any
        cross-site caller, and this server never answers one.
        """
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{self.headers.get('Host', '')}".lower():
            self._send_json({"error": "cross-origin request refused"}, status=403)
            return False
        if self.headers.get_content_type() != "application/json":
            self._send_json({"error": "Content-Type must be application/json"}, status=415)
            return False
        return True

    def _config_payload(self) -> dict:
        with _lock:
            session = getattr(_engine, "session", None)
            return {
                "modules": _engine.describe(),
                "threshold": _engine.threshold,
                "cycles": _engine.cycles,
                "warmup_size": session.warmup_size if session else 0,
                "gallery_mode": session.gallery_mode if session else "",
                "smoothing": session.smoothing if session else 0,
            }

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._send_json({"error": "bad content length"}, status=400)
            return None
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_json({"error": "invalid body size"}, status=413)
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            self._send_json({"error": "invalid json"}, status=400)
            return None

    def _send_json(self, payload: dict, status: int = 200):
        self._send_bytes(
            json.dumps(payload).encode("utf-8"), "application/json", status=status
        )

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200,
                    headers: dict[str, str] | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        if "/api/tick" not in str(args[0] if args else ""):
            super().log_message(fmt, *args)


def serve(engine, host: str = "127.0.0.1", port: int = 8000) -> None:
    global _engine
    _engine = engine

    httpd = ThreadingHTTPServer((host, port), DemoHandler)
    print(f"\n  Demo running at  http://{host}:{port}")
    print("  Move the mouse in the dashboard to start the 60 s warm-up.")
    print("  Press Ctrl+C to stop.\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped.")
    finally:
        httpd.server_close()
