"""Per-run trace: runs/<run>/trace.jsonl, one JSON object per agent event (`t`, `event`, then the event's data)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path


class Trace:
    """Append-only JSONL log of every agent event (for debugging / replay)."""

    def __init__(self, path: Path, listener: Callable[[dict], None] | None = None):
        """`listener` gets every record after it is written (e.g. a UI streaming the run). An exception it
        raises propagates into the agent code that logged the event — e.g. to stop a run."""
        self.path, self.listener = path, listener
        path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **data) -> None:
        record = {"t": time.time(), "event": event, **data}
        # utf-8 explicitly: model text is written unescaped and the platform default (e.g. cp1252) can't encode it
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        if self.listener:
            self.listener(record)
