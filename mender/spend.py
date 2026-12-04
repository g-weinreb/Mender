"""What reports cost: every model call is metered, per report and per month, with an optional
monthly cap. When the cap is reached, Mender stops calling models (rules and handoff still work).

Token counts come from the model when it reports them (AnthropicModel does); otherwise they are
estimated at about 4 characters per token. Cost uses the catalog price of the model chosen for the
step, or the app's own price when the app gives one; with no known price only tokens are counted.
Everything here is an estimate, and the panel says so.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

from .llm import ModelError

CHARS_PER_TOKEN = 4


def _month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class SpendMeter:
    def __init__(self, folder: Path):
        self.path = Path(folder) / "spend.json"
        self._lock = threading.Lock()
        self._local = threading.local()
        # Cost of reports still running, by thread: counted against the cap before it is saved.
        self._inflight: dict[int, float] = {}

    # ── storage ──
    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("cap_usd", None)
        data.setdefault("months", {})
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def set_cap(self, cap_usd: float | None) -> dict:
        if cap_usd is not None and float(cap_usd) < 0:
            raise ValueError("the cap cannot be negative")
        with self._lock:
            data = self._load()
            data["cap_usd"] = None if cap_usd is None else round(float(cap_usd), 2)
            self._save(data)
        return self.summary()

    def summary(self) -> dict:
        data = self._load()
        month = data["months"].get(_month(), {"cost_usd": 0.0, "calls": 0, "tokens_in": 0, "tokens_out": 0,
                                               "reports": 0, "unpriced_calls": 0})
        cap = data["cap_usd"]
        return {"month": _month(), **month, "cap_usd": cap,
                "cap_reached": cap is not None and month["cost_usd"] >= cap,
                "note": "Estimates. Token counts are exact only where the model reports them."}

    def over_cap(self) -> bool:
        """True when this month's saved cost plus the cost of reports still running reaches the cap."""
        data = self._load()
        cap = data["cap_usd"]
        if cap is None:
            return False
        saved = data["months"].get(_month(), {}).get("cost_usd", 0.0)
        with self._lock:
            running = sum(self._inflight.values())
        return saved + running >= cap

    # ── per report ──
    def start(self) -> None:
        self._local.report = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "unpriced_calls": 0,
                              "steps": {}}

    def finish(self) -> dict:
        report = getattr(self._local, "report", None) or {}
        self._local.report = None
        with self._lock:
            self._inflight.pop(threading.get_ident(), None)
        if report.get("calls"):
            with self._lock:
                data = self._load()
                month = data["months"].setdefault(_month(), {"cost_usd": 0.0, "calls": 0, "tokens_in": 0,
                                                             "tokens_out": 0, "reports": 0, "unpriced_calls": 0})
                for key in ("calls", "tokens_in", "tokens_out", "unpriced_calls"):
                    month[key] += report[key]
                month["cost_usd"] = round(month["cost_usd"] + report["cost_usd"], 6)
                month["reports"] += 1
                self._save(data)
        report["cost_usd"] = round(report.get("cost_usd", 0.0), 6)
        return report

    def current_cost(self) -> float:
        report = getattr(self._local, "report", None)
        return float(report["cost_usd"]) if report else 0.0

    def record(self, step: str, tokens_in: int, tokens_out: int, price: tuple | None) -> None:
        report = getattr(self._local, "report", None)
        if report is None:  # a call outside a report (e.g. the model test): month only
            self.start()
            self.record(step, tokens_in, tokens_out, price)
            self.finish()
            return
        cost = (tokens_in / 1e6 * price[0] + tokens_out / 1e6 * price[1]) if price else 0.0
        report["calls"] += 1
        report["tokens_in"] += tokens_in
        report["tokens_out"] += tokens_out
        report["cost_usd"] += cost
        with self._lock:
            self._inflight[threading.get_ident()] = report["cost_usd"]
        report["unpriced_calls"] += 0 if price else 1
        s = report["steps"].setdefault(step, {"calls": 0, "cost_usd": 0.0})
        s["calls"] += 1
        s["cost_usd"] = round(s["cost_usd"] + cost, 6)


class MeteredModel:
    """Wraps a model for one step: refuses calls over the monthly cap, then records each call.
    price is (in, out) per million tokens, or a list of them for a chain (local first, then cloud):
    the call is priced at the model in the chain that actually answered."""

    def __init__(self, model, meter: SpendMeter, step: str, price):
        self.model, self.meter, self.step, self.price = model, meter, step, price

    def starting_at(self, attempt: int) -> "MeteredModel":
        inner = self.model.starting_at(attempt) if hasattr(self.model, "starting_at") else self.model
        return MeteredModel(inner, self.meter, self.step, self.price)

    def _price(self) -> tuple | None:
        if isinstance(self.price, list):
            index = getattr(self.model, "last_index", 0) or 0
            return self.price[index] if index < len(self.price) else None
        return self.price

    def complete(self, system: str, messages: list[dict]) -> str:
        if self.meter.over_cap():
            raise ModelError("This month's AI budget for Fix it is used up. Raise the cap on the AI models page, "
                             "or wait for next month.")
        text = self.model.complete(system, messages)
        usage = getattr(self.model, "last_usage", None)
        if usage:
            tokens_in, tokens_out = usage
        else:
            sent = len(system) + sum(len(str(m.get("content", ""))) for m in messages)
            tokens_in, tokens_out = sent // CHARS_PER_TOKEN, len(text or "") // CHARS_PER_TOKEN
        self.meter.record(self.step, tokens_in, tokens_out, self._price())
        return text
