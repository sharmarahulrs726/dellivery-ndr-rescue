"""TMS client (M2): retries with backoff, client-side rate limiting,
pagination, and idempotent write-backs.

Key design points
-----------------
* Retries: 5xx / network errors / 429 are retried with exponential backoff
  + jitter. ``Retry-After`` on 429 is honoured. Other 4xx are raised.
* Rate limit: token bucket mirroring the TMS limit (30 req/min/key);
  capacity = burst allowance, refill = limit/60 per second.
* Idempotency: the caller supplies a *deterministic* Idempotency-Key for a
  logical write (hash of conversation + action + canonical payload). The
  same key is reused for every retry of that write, and the agent reuses
  it if a write is re-attempted after a lost response. The TMS dedupes on
  the key, so a write whose response was lost can be safely retried --
  no double reschedule.
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

DEFAULT_BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"


class TMSClientError(Exception):
    def __init__(self, status, code, message, body=None):
        super().__init__(f"TMS {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.body = body or {}


def deterministic_key(conversation_id: str, awb: str, action: str, payload: dict) -> str:
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    h = hashlib.sha256(f"{conversation_id}|{awb}|{action}|{canon}".encode()).hexdigest()
    return f"{action}-{h[:24]}"


class _TokenBucket:
    def __init__(self, rate_per_min: int = 30, capacity: float | None = None):
        self.rate = rate_per_min / 60.0
        self.capacity = capacity or float(rate_per_min)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self):
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                wait = (1 - self.tokens) / self.rate
            time.sleep(min(wait, 5.0))


@dataclass
class TMSClient:
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    rate_per_min: int = 30
    max_retries: int = 5
    timeout: float = 15.0
    # injected in tests
    _opener: object = None

    def __post_init__(self):
        self.base_url = (self.base_url or DEFAULT_BASE_URL).rstrip("/")
        self._bucket = _TokenBucket(self.rate_per_min)
        self._pin_cache: dict[str, dict] = {}
        self._pin_lock = threading.Lock()

    # -- core request ---------------------------------------------------
    def request(self, method, path, body=None, idempotency_key=None, retries=None):
        retries = self.max_retries if retries is None else retries
        url = self.base_url + path
        last_exc = None
        for attempt in range(retries + 1):
            self._bucket.acquire()
            data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Content-Type", "application/json")
            req.add_header("Accept", "application/json")
            if self.api_key:
                req.add_header("Authorization", f"Bearer {self.api_key}")
            if idempotency_key:
                req.add_header("Idempotency-Key", idempotency_key)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    return json.loads(raw or b"{}")
            except urllib.error.HTTPError as e:
                raw = e.read() or b"{}"
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {"error": {"code": "UNPARSEABLE", "message": raw.decode(errors="ignore")[:200]}}
                err = payload.get("error", {}) if isinstance(payload, dict) else {}
                code, msg = err.get("code", "HTTP"), err.get("message", str(payload)[:200])
                if e.code == 429 and attempt < retries:
                    self._sleep_backoff(attempt, e.headers.get("Retry-After") if e.headers else None)
                    continue
                if e.code >= 500 and attempt < retries:
                    self._sleep_backoff(attempt, None)
                    continue
                raise TMSClientError(e.code, code, msg, payload)
            except Exception as e:  # network error incl. lost response
                last_exc = e
                if attempt < retries:
                    self._sleep_backoff(attempt, None)
                    continue
                raise TMSClientError(0, "NETWORK", str(e))
        raise TMSClientError(0, "NETWORK", str(last_exc))

    def _sleep_backoff(self, attempt, retry_after):
        if retry_after:
            try:
                delay = min(float(retry_after), 10.0)
                time.sleep(delay)
                return
            except ValueError:
                pass
        delay = min(0.25 * (2 ** attempt), 4.0) + random.uniform(0, 0.15)
        time.sleep(delay)

    # -- reads ----------------------------------------------------------
    def get_shipment(self, awb):
        return self.request("GET", f"/v1/shipments/{awb}")

    def get_ndr_for_awb(self, awb):
        """Return the NDR record for an AWB (data[0]) or None."""
        body = self.request("GET", f"/v1/ndr?awb={awb}")
        data = body.get("data") or []
        return data[0] if data else None

    def list_ndr_page(self, status="open", page=1, per_page=50):
        return self.request("GET", f"/v1/ndr?status={status}&page={page}&per_page={per_page}")

    def iter_all_ndr(self, status="open", per_page=50, limit=None):
        page, seen = 1, 0
        while True:
            body = self.list_ndr_page(status=status, page=page, per_page=per_page)
            for row in body.get("data") or []:
                yield row
                seen += 1
                if limit and seen >= limit:
                    return
            nxt = body.get("next_page")
            if not nxt:
                return
            page = nxt

    def check_pincode(self, pincode, use_cache=True):
        """Bonus: pincode serviceability (also used before address writes)."""
        pincode = str(pincode)
        if use_cache:
            with self._pin_lock:
                if pincode in self._pin_cache:
                    return dict(self._pin_cache[pincode])
        try:
            res = self.request("GET", f"/v1/pincodes/{pincode}", retries=2)
        except TMSClientError:
            # Local fallback: format-only validity. Never blocks the flow.
            res = {"pincode": pincode, "valid": len(pincode) == 6 and pincode.isdigit(),
                   "serviceable": len(pincode) == 6 and pincode.isdigit()}
        if use_cache:
            with self._pin_lock:
                self._pin_cache[pincode] = dict(res)
        return res

    # -- writes (all idempotent via deterministic key) -------------------
    def schedule_reattempt(self, awb, date, slot, note, idempotency_key):
        return self.request("POST", f"/v1/shipments/{awb}/reattempt",
                            {"date": date, "slot": slot, "note": (note or "")[:500]},
                            idempotency_key=idempotency_key)

    def update_address(self, awb, line1, landmark, city, pincode, idempotency_key):
        return self.request("POST", f"/v1/shipments/{awb}/address",
                            {"line1": line1, "landmark": landmark or "", "city": city or "", "pincode": pincode},
                            idempotency_key=idempotency_key)

    def set_prepaid(self, awb, idempotency_key):
        return self.request("POST", f"/v1/shipments/{awb}/payment-mode",
                            {"mode": "prepaid"}, idempotency_key=idempotency_key)

    def confirm_rto(self, awb, reason, idempotency_key):
        return self.request("POST", f"/v1/shipments/{awb}/rto",
                            {"reason": (reason or "customer confirmed return")[:500]},
                            idempotency_key=idempotency_key)

    def opt_out(self, awb, idempotency_key):
        return self.request("POST", f"/v1/shipments/{awb}/opt-out", {},
                            idempotency_key=idempotency_key)
