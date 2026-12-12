"""Thin HTTP client for the Space Race company plane.

Rules from SKILL.md baked in: gzip, retry idempotent GETs once on transport
errors, never auto-retry POSTs except /actions with an idempotency_key, and
never retry metered test-stand runs.
"""
import gzip
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

BASE = os.environ.get("SPACERACE_API_URL", "https://space-race.durableintel.com")


def load_token():
    tok = os.environ.get("SPACERACE_API_TOKEN")
    if tok:
        return tok
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("SPACERACE_API_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("SPACERACE_API_TOKEN not set (env or .env)")


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status, self.body = status, body


class Client:
    def __init__(self, token=None, base=BASE, timeout=60):
        self.token = token or load_token()
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _req(self, method, path, body=None, timeout=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json",
                     "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw.decode(errors="replace")
            raise ApiError(e.code, body) from None

    def get(self, path):
        try:
            return self._req("GET", path)
        except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
            if isinstance(e, ApiError):
                raise
            time.sleep(0.5)
            return self._req("GET", path)

    def post(self, path, body, timeout=None):
        return self._req("POST", path, body, timeout)

    # --- company plane -------------------------------------------------
    def whoami(self):
        return self.get("/v1/company/whoami")

    def telemetry(self, compact=True):
        return self.get(f"/v1/company/telemetry?compact={1 if compact else 0}")

    def stream(self, after_seq=0, limit=1000):
        return self.get(f"/v1/company/stream?after_seq={after_seq}&limit={limit}")

    def ws_ticket(self):
        return self.post("/v1/company/ws-ticket", {})["ticket"]

    def actions(self, actions, idempotency_key=None):
        """Queue actions. Safe to retry once because an idempotency key is always sent."""
        body = {"actions": actions, "idempotency_key": idempotency_key or f"gs-{uuid.uuid4()}"}
        try:
            return self.post("/v1/company/actions", body)
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if isinstance(e, ApiError):
                raise
            time.sleep(0.5)
            return self.post("/v1/company/actions", body)

    def flight_stand(self, body):
        """$2,000 per completed run. Never retried."""
        return self.post("/v1/company/test-stand/flight", body, timeout=300)

    def autonomy_stand(self, body):
        """$750 per completed run. Never retried."""
        return self.post("/v1/company/test-stand/autonomy", body, timeout=300)

    # --- public ----------------------------------------------------------
    def catalog(self):
        return self.get("/v1/catalog")

    def event(self):
        return self.get("/v1/event")
