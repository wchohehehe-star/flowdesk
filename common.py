"""Shared helpers: JSON over HTTP, number parsing, a small TTL cache."""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.request
from datetime import timedelta, timezone

TW_TZ = timezone(timedelta(hours=8))
USER_AGENT = "Mozilla/5.0 (flowdesk)"
NETWORK_ERRORS = (OSError, ValueError, http.client.HTTPException, RuntimeError, KeyError, IndexError)


def fetch_json(url: str, timeout: float = 30):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def parse_number(value) -> float:
    if value is None:
        return 0.0
    text = str(value).strip().replace(",", "")
    if text in {"", "-", "--", "---", "X", "null", "None"}:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


class TtlCache:
    """Caches built values per key; concurrent callers for one key share a single build."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, object]] = {}
        self._key_locks: dict[str, threading.Lock] = {}

    def _fresh(self, key: str, ttl: float):
        hit = self._items.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit
        return None

    def get(self, key: str, ttl: float, build):
        with self._lock:
            hit = self._fresh(key, ttl)
            if hit:
                return hit[1]
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                hit = self._fresh(key, ttl)
                if hit:
                    return hit[1]
            value = build()
            with self._lock:
                self._items[key] = (time.time(), value)
            return value


CACHE = TtlCache()
