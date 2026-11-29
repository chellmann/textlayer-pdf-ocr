"""Debug mode helpers: log capture and a store for the last N documents.

Only used when DEBUG=true. In normal mode nothing here writes to disk.
"""

from __future__ import annotations

import contextvars
import json
import logging
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

# Id of the document being processed; asyncio.to_thread copies the context,
# so log records from the worker thread carry it too.
current_doc: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_doc", default=None)


class LogBuffer(logging.Handler):
    """Keeps the last ``size`` log lines in memory, each tagged with the
    document id that was being processed when it was logged."""

    def __init__(self, size: int = 2000) -> None:
        super().__init__()
        self.lines: deque[dict[str, Any]] = deque(maxlen=size)
        self.seq = 0
        self._lock = threading.Lock()
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:  # noqa: BLE001
            msg = record.getMessage()
        with self._lock:
            self.seq += 1
            self.lines.append({
                "seq": self.seq,
                "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "logger": record.name,
                "doc": getattr(record, "doc", None) or current_doc.get(),
                "message": msg,
            })

    def since(self, seq: int = 0, doc: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [l for l in self.lines if l["seq"] > seq and (doc is None or l["doc"] == doc)]

    def clear(self) -> None:
        with self._lock:
            self.lines.clear()


class DebugStore:
    """Keeps input, output and report of the last ``keep`` documents in
    ``root/<id>/``."""

    def __init__(self, root: Path, keep: int) -> None:
        self.root = root
        self.keep = max(1, keep)
        self._lock = threading.Lock()

    def _dir(self, doc_id: str) -> Path | None:
        if not doc_id or "/" in doc_id or "\\" in doc_id or doc_id.startswith("."):
            return None
        d = self.root / doc_id
        return d if d.is_dir() else None

    def save(self, doc_id: str, report: dict[str, Any], data: bytes, pdf: bytes | None) -> None:
        d = self.root / doc_id
        d.mkdir(parents=True, exist_ok=True)
        (d / "input.bin").write_bytes(data)
        if pdf is not None:
            (d / "output.pdf").write_bytes(pdf)
        (d / "report.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        self.prune()

    def prune(self) -> None:
        with self._lock:
            dirs = sorted((p for p in self.root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime_ns)
            for p in dirs[: max(0, len(dirs) - self.keep)]:
                shutil.rmtree(p, ignore_errors=True)

    def list(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        out = []
        for p in self.root.iterdir():
            rep = self.report(p.name)
            if rep is None:
                continue
            out.append({k: rep.get(k) for k in (
                "id", "created", "created_ts", "source", "filename", "status", "error", "seconds", "ocr_pages", "force_ocr")}
                | {"page_count": len(rep.get("pages") or [])})
        out.sort(key=lambda r: r.get("created_ts") or 0, reverse=True)
        return out

    def report(self, doc_id: str) -> dict[str, Any] | None:
        d = self._dir(doc_id)
        if d is None or not (d / "report.json").is_file():
            return None
        try:
            return json.loads((d / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def file(self, doc_id: str, name: str) -> Path | None:
        d = self._dir(doc_id)
        if d is None:
            return None
        p = d / name
        return p if p.is_file() else None
