"""Reports and their history, one JSON file per report in the app's data folder.

A report moves through: new -> proposed | escalated | failed -> applied -> undone, or
proposed -> tested -> applied for code changes, or dismissed at any point before applying.
Every step is appended to report["history"], so nothing is silent.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReportStore:
    def __init__(self, folder: Path):
        self.folder = Path(folder) / "reports"
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, report_id: str) -> Path:
        if not report_id or not all(c.isalnum() or c == "-" for c in report_id):
            raise KeyError(report_id)
        return self.folder / f"{report_id}.json"

    def create(self, text: str, context: dict | None = None) -> dict:
        report = {"id": uuid.uuid4().hex[:12], "created": now(), "status": "new", "text": text,
                  "context": context or {}, "history": []}
        self.event(report, "reported", text)
        return report

    def get(self, report_id: str) -> dict:
        path = self._path(report_id)
        if not path.exists():
            raise KeyError(report_id)
        return json.loads(path.read_text(encoding="utf-8"))

    def save(self, report: dict) -> dict:
        with self._lock:
            path = self._path(report["id"])
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
            tmp.replace(path)
        return report

    def event(self, report: dict, kind: str, detail: str = "") -> dict:
        report.setdefault("history", []).append({"at": now(), "event": kind, "detail": detail})
        return self.save(report)

    def purge(self, days: int) -> int:
        """Deletes reports older than days (a running build is kept). Returns how many."""
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        removed = 0
        with self._lock:
            for path in self.folder.glob("*.json"):
                try:
                    report = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if report.get("created", "9") < cutoff and report.get("status") != "building":
                    path.unlink(missing_ok=True)
                    removed += 1
        return removed

    def all(self, limit: int = 100) -> list[dict]:
        reports = [json.loads(p.read_text(encoding="utf-8")) for p in self.folder.glob("*.json")]
        reports.sort(key=lambda r: r.get("created", ""), reverse=True)
        return reports[:limit]
