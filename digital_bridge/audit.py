"""Append-only JSON-lines audit trail: one line to stderr and to a file, never stdout."""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: str, **fields: object) -> None:
        record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        line = json.dumps(record, default=str)
        with self._lock:
            print(line, file=sys.stderr, flush=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
