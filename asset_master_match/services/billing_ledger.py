"""One JSON log line per paid call. No prompts, asset names, vectors, or secrets."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

_lock = threading.Lock()
_events: list[dict[str, Any]] = []
_context = threading.local()


def set_context(**fields: Any) -> None:
    """Attach scenario labels to calls made on this worker thread."""
    _context.fields = {key: value for key, value in fields.items() if value is not None}


def clear_context() -> None:
    _context.fields = {}


def record(**fields: Any) -> None:
    extra = dict(getattr(_context, "fields", {}) or {})
    event = {key: value for key, value in {**extra, **fields}.items() if value is not None}
    with _lock:
        _events.append(event)
    logging.info("BILLING %s", json.dumps(event, separators=(",", ":")))


def snapshot() -> list[dict[str, Any]]:
    with _lock:
        return list(_events)


def reset() -> None:
    with _lock:
        _events.clear()
