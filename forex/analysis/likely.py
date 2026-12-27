"""Cross-process snapshot of pre-signal ("likely") setups.

The ticks engine owns the forming candles, so only it can say what a setup
would look like if the current 15M bar closed now. It publishes those drafts
here; the web workers read them for the console. Same bridge pattern as
``forex.analysis.metrics``: a small JSON file, written atomically.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

LIKELY_PATH = os.environ.get("MICROLINK_LIKELY_FILE", "/app/market/likely.json")

# A pre-alert is meaningful for one 15M bar plus its lead time.
MAX_AGE_SECONDS = 25 * 60


def publish(items: list[dict], path: str | None = None) -> None:
    """Publish the current drafts for other processes. Best-effort, never raises."""
    target = Path(path or LIKELY_PATH)
    try:
        if not target.parent.is_dir():
            return
        now = time.time()
        payload = {"written_at": now, "items": [dict(i, written_at=now) for i in items]}
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(target)
    except OSError:
        pass


def read_likely(path: str | None = None, max_age: float = MAX_AGE_SECONDS) -> list[dict]:
    """Return still-valid drafts, newest first. ``[]`` when absent/stale."""
    target = Path(path or LIKELY_PATH)
    try:
        data = json.loads(target.read_text())
    except (OSError, ValueError):
        return []
    now = time.time()
    items = [
        item for item in data.get("items", [])
        if isinstance(item, dict) and now - float(item.get("written_at", 0)) <= max_age
    ]
    items.sort(key=lambda i: i.get("written_at", 0), reverse=True)
    return items
