"""In-memory store with JSON persistence, timeline, and PII masking (M6).

Masking applies to *logs* and to timeline details persisted for ops:
phone numbers are redacted and street addresses are summarised.
The customer's own chat view still shows what they typed (they are the
party to the conversation); no third-party LLM is called at all, so no
PII ever leaves this process in prompts (there are no prompts).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid

_PHONE_RE = re.compile(r"\b(?:\+?91[\s-]?)?\d{10}\b")
_PIN_RE = re.compile(r"\b\d{6}\b")


def mask_pii(text: str) -> str:
    if not text:
        return ""
    text = _PHONE_RE.sub("[phone]", str(text))
    return text


def mask_address(line1: str) -> str:
    return "[address on file]" if line1 else ""


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Store:
    def __init__(self, path=None):
        self.path = path or os.environ.get("STORE_PATH", "data/store.json")
        self.lock = threading.RLock()
        self.conversations: dict[str, dict] = {}
        self.brand_config: dict[str, dict] = {
            "_default": {"tone": "friendly",
                         "allowed_actions": ["reattempt", "address_update", "prepaid", "rto"],
                         "languages": ["en", "hinglish", "hi", "ta"]},
        }
        self._load()

    # persistence --------------------------------------------------------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.conversations = data.get("conversations", {})
            if data.get("brand_config"):
                self.brand_config.update(data["brand_config"])
        except Exception:
            pass

    def save(self):
        with self.lock:
            snapshot = {"conversations": self.conversations, "brand_config": self.brand_config}
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception:
            pass

    # conversations ------------------------------------------------------
    def new_id(self):
        return "C" + uuid.uuid4().hex[:10]

    def put(self, conv):
        with self.lock:
            self.conversations[conv["id"]] = conv
        self.save()
        return conv

    def get(self, cid):
        with self.lock:
            c = self.conversations.get(cid)
            return c

    def find_by_awb(self, awb):
        with self.lock:
            for c in self.conversations.values():
                if c.get("awb") == awb:
                    return c
        return None

    def all(self):
        with self.lock:
            return list(self.conversations.values())

    # brand config (G2) ----------------------------------------------------
    def brand_cfg(self, brand):
        cfg = dict(self.brand_config.get("_default", {}))
        cfg.update(self.brand_config.get(brand or "", {}))
        return cfg

    def set_brand_cfg(self, brand, cfg):
        with self.lock:
            cur = dict(self.brand_config.get(brand, {}))
            cur.update(cfg)
            self.brand_config[brand] = cur
        self.save()
        return self.brand_cfg(brand)


def add_timeline(conv, event, detail=""):
    conv.setdefault("timeline", []).append(
        {"at": now_iso(), "event": event, "detail": mask_pii(str(detail))[:300]})


def add_message(conv, role, text):
    msg = {"role": role, "text": text, "at": now_iso()}
    conv.setdefault("messages", []).append(msg)
    conv["updated_at"] = msg["at"]
    return msg
