"""Mender: one object per app. Holds the adapter, the model, the report store and the runner,
and carries out the person's clicks (apply, undo, try a code change, dismiss, reset rules, fix or
ignore a health finding).

State lives in one folder the app gives (keep it git-ignored, e.g. <data>/.mender/): reports/,
app_map.json, models.json, health.json, fix_history.json, worktrees/.

No unattended coding agent runs inside the app.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import steps
from .adapter import Adapter
from .llm import Model
from .runner import PlainRunner, Runner
from .sandbox import CodeSandbox, SandboxError
from .steps import StepContext
from .store import ReportStore


def _comparable(value):
    """A snapshot as plain JSON, so two can be compared."""
    try:
        return json.loads(json.dumps(value, sort_keys=True, default=str))
    except (TypeError, ValueError):
        return repr(value)


def _what_changed(before, now) -> str:
    if isinstance(before, dict) and isinstance(now, dict):
        keys = sorted(k for k in set(before) | set(now) if before.get(k) != now.get(k))
        if keys:
            return ", ".join(str(k) for k in keys[:5]) + (" and more" if len(keys) > 5 else "")
    return "the same setting"


class MenderError(RuntimeError):
    """A click that cannot be carried out, with a plain reason for the person."""


class Mender:
    def __init__(self, adapter: Adapter, model: Model, data_dir: Path, runner: Runner | None = None,
                 worktrees: Path | None = None, before_code_apply: Callable[[], Any] | None = None,
                 audit: Callable[[str, dict], Any] | None = None,
                 approve: Callable[[str, dict], Any] | None = None, level: int | None = None,
                 app_price: tuple[float, float] | None = None,
                 on_escalate: Callable[[dict], Any] | None = None, owner_passcode: str | None = None,
                 build_limits: dict | None = None, report_days: int | None = 90,
                 unlock_keys: list[str] | None = None):
        from .adapter import DEFAULT_LEVEL, LEVELS, MenderConfigError
        adapter.validate()  # a setup mistake fails when the app starts, not during a report
        if level is not None and int(level) not in LEVELS:
            raise MenderConfigError(f"level {level} is not one of {sorted(LEVELS)}")
        self.adapter = adapter
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        from .appmap import AppMap
        from .catalog import ModelChoices
        self.app_map = AppMap(adapter, Path(data_dir))
        self.ctx = StepContext(adapter, model, DEFAULT_LEVEL if level is None else int(level), app_map=self.app_map)
        self.app_model = model
        from .spend import SpendMeter
        self.meter = SpendMeter(Path(data_dir))
        self.ctx.meter = self.meter
        # The app's own model price per million tokens (input, output), when the app knows it.
        self.app_price = tuple(app_price) if app_price else None
        # on_escalate(report) runs when a report ends with a person (e.g. the app's own wish list).
        self.on_escalate = on_escalate
        # Level 4: only the owner can build, with this passcode; no passcode set means no builder.
        self._owner = owner_passcode or None
        from .builder import DEFAULT_BUDGET, Preview
        self.ctx.build_limits = {**DEFAULT_BUDGET, **(build_limits or {})}
        # Level 4 unlock (signed code from the app's owner) and the records kept for every change.
        from .unlock import Records, Unlock
        self._base_level = self.ctx.level
        self.records = Records(self.data_dir)
        self.unlock = Unlock(self.data_dir, adapter.name, unlock_keys)
        self._refresh_level()
        self._builds: dict = {}
        self.preview = Preview()
        self.choices = ModelChoices(Path(data_dir))
        self._apply_choices()
        self.store = ReportStore(Path(data_dir))
        self.runner = runner or PlainRunner()
        self.sandbox = CodeSandbox(adapter, worktrees or Path(data_dir) / "worktrees")
        if adapter.allow_code_changes and adapter.sandbox != "off":
            from .adapter import MenderConfigError
            real = Path(self.sandbox.worktrees).resolve()
            for private in adapter.private_dirs:
                p = (adapter.root / private).resolve()
                if real == p or real.is_relative_to(p):
                    raise MenderConfigError(
                        f"{adapter.name}: Mender's worktrees ({real}) are inside the private folder {p}; the sandbox "
                        "cannot run tests from there. Pass Mender(worktrees=...) outside it (for example "
                        "~/.cache/mender/<app>).")
            if real == adapter.root or real.is_relative_to(adapter.root):
                raise MenderConfigError(
                    f"{adapter.name}: Mender's worktrees ({real}) are inside the app ({adapter.root}); a copy there can "
                    "find the app's real data and files around it. Pass Mender(worktrees=...) outside the app.")
        self.before_code_apply = before_code_apply
        self.audit = audit  # audit(event, {"report", "detail", "fix"}) for every change the person causes
        # approve(step, report) runs right before every change (apply, undo, try, merge) and may
        # raise to refuse it, e.g. an app's own approval gate. The person's click is the request.
        self.approve = approve
        self._health_lock = threading.Lock()
        self._health_timer: threading.Timer | None = None
        self._health_generation = 0
        self._report_locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()
        # Reports are kept report_days (default 90), then deleted; None keeps them.
        if report_days:
            self.store.purge(int(report_days))
        self._recover_after_restart()
        # The app map is built (or read from its cache) at startup, in the background, never during a report.
        self._map_thread = threading.Thread(target=self._warm_map, daemon=True, name="mender-app-map")
        self._map_thread.start()

    def _unlocked(self) -> dict | None:
        if not (self.adapter.allow_unlock and self.adapter.allow_code_changes):
            return None
        return self.unlock.active()

    def _refresh_level(self) -> None:
        """The install's level, raised to 4 while a valid unlock is in force on a copy that allows it."""
        active = self._unlocked()
        self.ctx.level = 4 if active else self._base_level
        self.ctx.builder_on = (self.adapter.allow_code_changes and self.ctx.level >= 4
                               and bool(self._owner or active))

    def _lock_for(self, report_id: str) -> threading.Lock:
        """One click at a time per report: a double click cannot apply, merge or undo twice."""
        with self._locks_lock:
            return self._report_locks.setdefault(report_id, threading.Lock())

    def _recover_after_restart(self) -> None:
        """A build that was running when the app stopped is marked stopped, so it can be built again."""
        for report in self.store.all(10_000):
            if report.get("status") == "building":
                report["status"] = "planned"
                report.setdefault("build", {}).update(state="stopped", reason="The app restarted during the build.")
                self.sandbox.cleanup(report["id"], delete_branch=True)
                self.store.event(report, "build stopped", "the app restarted during the build")

    def _warm_map(self) -> None:
        try:
            self.app_map.load()
        except Exception:  # a broken map must not stop the app; reports then run without it
            self.app_map._failed = True

    def _map_for_report(self, wait: float = 10.0):
        """The cached map, waiting briefly for the startup build; None when it is not ready."""
        self._map_thread.join(timeout=wait)
        return self.app_map if self.app_map._map is not None else None

    # ── AI choice per step ──
    def _apply_choices(self) -> None:
        from . import catalog
        from .llm import CascadeModel, LazyModel

        def lazy(choice):
            entry = catalog.BY_ID[choice["id"]]
            return LazyModel(lambda e=entry, n=choice.get("model", ""): catalog.build_model(e, n, self.app_model), entry.label)
        models = {}
        for step, choice in self.choices.load().items():
            chain = [c for c in (choice, choice.get("then")) if c]
            if [c["id"] for c in chain] == ["app"]:
                continue
            built = [self.app_model if c["id"] == "app" else lazy(c) for c in chain]
            models[step] = CascadeModel(built, [catalog.BY_ID[c["id"]].label for c in chain])
        self.ctx.models = models
        def price(choice):
            entry = catalog.BY_ID[choice["id"]]
            if entry.id == "app":
                return self.app_price
            if entry.price_in is not None and entry.price_out is not None:
                return (entry.price_in, entry.price_out)
            return None
        # per step: one price per model in the chain, so a fallback is charged at its own price
        self.ctx.prices = {step: [price(c) for c in (choice, choice.get("then")) if c]
                           for step, choice in self.choices.load().items()}
        self.ctx.default_price = self.app_price

    def models_info(self) -> dict:
        from .catalog import describe
        return describe(self.choices.load(), self.ctx.level, self.adapter.data_sent)

    def choose_model(self, step: str, model_id: str, model_name: str = "", then_id: str = "", then_model: str = "") -> dict:
        try:
            self.choices.set(step, model_id, model_name, then_id, then_model)
        except ValueError as exc:
            raise MenderError(str(exc)) from exc
        self._apply_choices()
        return self.models_info()

    def test_model(self, model_id: str, model_name: str = "") -> dict:
        """One tiny call to check a model works (it may cost a fraction of a cent)."""
        from .catalog import BY_ID, build_model
        from .llm import LazyModel, ModelError, ask_json
        if model_id not in BY_ID:
            raise MenderError(f"unknown model {model_id}")
        from .spend import MeteredModel
        entry = BY_ID[model_id]
        price = self.app_price if entry.id == "app" else (
            (entry.price_in, entry.price_out) if entry.price_in is not None and entry.price_out is not None else None)
        try:
            model = MeteredModel(LazyModel(lambda: build_model(entry, model_name, self.app_model), entry.label),
                                 self.meter, "model test", price)  # counted, and refused over the cap
            answer = ask_json(model, "Answer with one JSON object only.", [{"role": "user", "content": 'Reply {"ok": true}'}])
        except ModelError as exc:
            return {"ok": False, "message": str(exc)}
        except Exception as exc:  # e.g. the anthropic package is not installed
            return {"ok": False, "message": f"{type(exc).__name__}: {str(exc)[:200]}"}
        return {"ok": bool(answer.get("ok")), "message": "It answered." if answer.get("ok") else "It answered, but not as asked."}

    def _approve(self, step: str, report: dict) -> None:
        if self.approve is None:
            return
        try:
            note = self.approve(step, report)
        except Exception as exc:
            self._save(report, "refused by the app", f"{step}: {exc}")
            raise MenderError(f"The app refused this change: {exc}") from exc
        # The hook may say what it did first in plain words (for example "Backup saved: <file>"); the panel shows it.
        if isinstance(note, str) and note.strip():
            report["safety_note"] = note.strip()[:300]
            self._save(report, "before the change", report["safety_note"])

    AUDITED = {"applied", "undone", "dismissed", "apply failed, put back", "applied, problem still there, put back",
               "restore point taken", "tried on a separate copy", "code change applied", "rules reset"}
    HISTORY = {"applied", "undone", "code change applied", "rules reset"}
    # Level 4 steps kept in the records too (with every change in AUDITED).
    RECORDED = {"planned", "build started", "build finished", "second opinion", "preview started", "preview stopped",
                "refused by the app", "try failed"}

    def _record(self, report: dict, event: str, detail: str) -> None:
        proposal = report.get("proposal") or {}
        active = self.unlock.active() if self.adapter.allow_unlock else None
        cost = round(sum(x.get("cost_usd", 0.0) for x in report.get("build_spend") or [])
                     + (report.get("spend") or {}).get("cost_usd", 0.0), 4)
        try:
            self.records.add(event, report=report["id"], fix=proposal.get("action") or proposal.get("kind") or "",
                             build=bool(proposal.get("build") or report.get("plan")), detail=str(detail)[:300],
                             level=self.ctx.level, holder=(active or {}).get("holder"),
                             code_id=(active or {}).get("code_id"), cost_usd=cost or None,
                             commit=report.get("merged") if event == "code change applied" else None)
        except OSError:
            pass  # a full disk must not stop the change log in the report itself

    def _save(self, report: dict, event: str, detail: str = "") -> dict:
        saved = self.store.event(report, event, detail)
        if event in {"escalated", "needs a higher level"} and self.on_escalate is not None:
            try:
                self.on_escalate(report)
            except Exception:
                pass  # the app's own list failing must not lose the report
        if event in self.HISTORY:
            self._history(report, event, detail)
            self.health_changed(0.2)  # a fix can clear a finding: the count on the page follows
        if event in self.AUDITED or event in self.RECORDED:
            self._record(report, event, detail)
        if self.audit is not None and event in self.AUDITED:
            proposal = report.get("proposal") or {}
            self.audit(event, {"report": report["id"], "detail": detail,
                               "fix": proposal.get("action") or proposal.get("kind") or ""})
        return saved

    # ── report ──
    def report(self, text: str, context: dict | None = None) -> dict:
        """Cascade: rules first (a health-check fix for the reported item, no AI), then the AI steps,
        then a person (bug report and handoff)."""
        text = (text or "").strip()
        if not text:
            raise MenderError("Say what is wrong first.")
        context = dict(context or {})
        report = self.store.create(text[:4000], context)
        entity = str(context.get("entity") or "")
        findings = [f for f in self.findings() if entity and f["entity"] == entity]
        if entity:
            kind, _, item = entity.partition(":")
            collector = self.adapter.context.get(kind)
            if collector is not None:
                try:
                    report["item_context"] = collector(item)
                except Exception as exc:
                    report["item_context"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        if findings:
            report["health"] = findings
        if "rules" in self.adapter.cascade:
            for finding in findings:
                if finding.get("fix") and self._propose_rule_fix(report, finding):
                    return report
        if "ai" not in self.adapter.cascade:
            report["escalation"] = steps.escalate(self.ctx, report, "This app hands reports to a person without AI.")
            report["status"] = "escalated"
            self._save(report, "escalated", "no AI in the cascade")
            return report
        if self.meter.over_cap():
            report["escalation"] = steps.escalate(self.ctx, report, "This month's AI budget for Fix it is used up, so "
                                                  "no AI was called. Raise the cap on the AI models page, or hand it over.")
            report["status"] = "escalated"
            self._save(report, "escalated", "monthly AI budget reached")
            return report
        self.ctx.app_map = self._map_for_report()
        self.meter.start()
        try:
            report = self.runner.diagnose(self.ctx, report, self._save)
        finally:
            report["spend"] = self.meter.finish()
            self.store.save(report)
        return report

    def spend(self) -> dict:
        return self.meter.summary()

    def set_spend_cap(self, cap_usd) -> dict:
        try:
            return self.meter.set_cap(None if cap_usd in (None, "") else float(cap_usd))
        except (TypeError, ValueError) as exc:
            raise MenderError(f"The cap must be a number of dollars: {exc}") from exc

    def _propose_rule_fix(self, report: dict, finding: dict) -> bool:
        proposal = {"kind": "action", "action": finding["fix"].get("action"), "params": dict(finding["fix"].get("params") or {}),
                    "explanation": f"Health check {finding['check']}: {finding['title']}"}
        check = steps.check_proposal(self.ctx, proposal)
        if not check["ok"]:
            return False
        report.update(proposal=proposal, verification=check, status="proposed", via="rules",
                      problem={"summary": finding["title"], "item": finding["entity"]})
        self._save(report, "proposed", f"by a health check, no AI: {check.get('summary', '')}")
        return True

    def get(self, report_id: str) -> dict:
        try:
            return self.store.get(report_id)
        except KeyError:
            raise MenderError("That report does not exist.") from None

    # ── data and setting fixes ──
    def apply(self, report_id: str, passcode: str | None = None) -> dict:
        with self._lock_for(report_id):
            return self._apply(report_id, passcode)

    def _apply(self, report_id: str, passcode: str | None) -> dict:
        report = self.get(report_id)
        proposal = report.get("proposal") or {}
        if proposal.get("build"):
            self.check_owner(passcode)
            self.preview.stop(report_id, self.data_dir / "previews" / report_id)
        if report.get("status") not in {"proposed", "tested"}:
            raise MenderError(f"This report is {report.get('status')}, so there is nothing to apply.")
        if proposal.get("kind") == "code":
            return self._apply_code(report)
        action = self.adapter.action(proposal.get("action", ""))
        check = steps.check_proposal(self.ctx, proposal)  # check again: data may have changed
        if action is None or not check["ok"]:
            raise MenderError("The fix no longer passes its checks: " + "; ".join(check.get("errors", [])))
        params = proposal["params"]
        if action.pre is not None:
            blocked = action.pre(params)
            if blocked:
                raise MenderError(f"Not applied: {blocked}")
        self._approve("apply", report)
        report["snapshot"] = action.snapshot(params)
        self._save(report, "snapshot taken")
        try:
            report["result"] = action.apply(params)
        except Exception as exc:
            action.undo(report["snapshot"])
            report["status"] = "failed"
            self._save(report, "apply failed, put back", f"{type(exc).__name__}: {exc}")
            raise MenderError(f"The fix failed and nothing was changed: {exc}") from exc
        fixed = steps.check_applied(self.ctx, report.get("problem") or {}, proposal)
        report["fixed"] = fixed
        if fixed is False:
            action.undo(report["snapshot"])
            report["status"] = "escalated"
            report["escalation"] = steps.escalate(
                self.ctx, report, "The fix was applied but the problem still happens, so it was put back.")
            self._save(report, "applied, problem still there, put back")
            return report
        report["after"] = _comparable(action.snapshot(params))  # what the fix left, to spot later edits at Undo
        report["status"] = "applied"
        self._save(report, "applied", check.get("summary", ""))
        return report

    def undo(self, report_id: str, force: bool = False) -> dict:
        with self._lock_for(report_id):
            return self._undo(report_id, force)

    def _undo(self, report_id: str, force: bool = False) -> dict:
        report = self.get(report_id)
        if report.get("status") != "applied":
            raise MenderError("Only an applied fix can be undone.")
        proposal = report.get("proposal") or {}
        self._approve("undo", report)
        if proposal.get("kind") == "code":
            try:
                report["reverted_to"] = self.sandbox.revert(report["merged"])
            except SandboxError as exc:
                raise MenderError(str(exc)) from exc
        else:
            name = proposal.get("action", "")
            reset = self.adapter.reset_rules
            action = reset if reset is not None and name == reset.name else self.adapter.action(name)
            if action is None:
                raise MenderError("This app no longer has that fix, so it cannot be undone here.")
            if "after" in report and not force:
                now = _comparable(action.snapshot(proposal.get("params") or {}))
                if now != report["after"]:
                    raise MenderError(f"Undo stopped: {_what_changed(report['after'], now)} changed after this fix. "
                                      "Undo anyway puts everything back to before the fix and drops those later "
                                      "changes.")
            action.undo(report["snapshot"])
        report["status"] = "undone"
        self._save(report, "undone")
        return report

    def dismiss(self, report_id: str, passcode: str | None = None) -> dict:
        with self._lock_for(report_id):
            return self._dismiss(report_id, passcode)

    def _dismiss(self, report_id: str, passcode: str | None) -> dict:
        report = self.get(report_id)
        if (report.get("plan") or (report.get("proposal") or {}).get("build")) and self.ctx.builder_on:
            self.check_owner(passcode)  # a build is the owner's: only they stop its preview or discard it
        self.preview.stop(report_id, self.data_dir / "previews" / report_id)
        if report.get("status") == "applied":
            raise MenderError("Undo the fix first.")
        if report.get("status") == "building":
            raise MenderError("Stop the build first.")
        if (report.get("proposal") or {}).get("kind") == "code" or report.get("plan"):
            self.sandbox.cleanup(report_id, delete_branch=True)
        report["status"] = "dismissed"
        self._save(report, "dismissed")
        return report

    # ── code changes ──
    def try_code(self, report_id: str) -> dict:
        with self._lock_for(report_id):
            return self._try_code(report_id)

    def _try_code(self, report_id: str) -> dict:
        report = self.get(report_id)
        proposal = report.get("proposal") or {}
        if proposal.get("kind") != "code" or report.get("status") not in {"proposed", "tested"}:
            raise MenderError("This report has no code change to try.")
        check = steps.check_proposal(self.ctx, proposal)  # the level may have been lowered since
        if not check["ok"]:
            raise MenderError("; ".join(check["errors"]))
        self._approve("try", report)
        try:
            result = self.sandbox.try_change(report_id, proposal.get("edits") or [], proposal.get("new_test"),
                                             proposal.get("commit_message") or f"Mender fix for report {report_id}")
        except SandboxError as exc:
            self._save(report, "try failed", str(exc))
            raise MenderError(str(exc)) from exc
        report["trial"] = result
        report["status"] = "tested"
        self._save(report, "tried on a separate copy", "tests passed" if result["passed"] else "tests failed")
        return report

    def _apply_code(self, report: dict) -> dict:
        trial = report.get("trial") or {}
        if report.get("status") != "tested":
            raise MenderError("Try the code change first, then apply it.")
        if not trial.get("passed"):
            raise MenderError("The tests failed on the separate copy, so this change cannot be applied.")
        if (report.get("proposal") or {}).get("build"):
            if not self.ctx.builder_on or self.ctx.level < 4:  # the level may have been lowered since the build
                raise MenderError("Merging a build needs access level 4 and the builder on.")
        else:
            check = steps.check_proposal(self.ctx, report.get("proposal") or {})
            if not check["ok"]:
                raise MenderError("; ".join(check["errors"]))
        self._approve("merge", report)
        if self.before_code_apply is not None:
            report["restore_point"] = self.before_code_apply()
            self._save(report, "restore point taken", str(report["restore_point"]))
        try:
            report["merged"] = self.sandbox.merge(report["id"], trial.get("commit"))
        except SandboxError as exc:
            raise MenderError(str(exc)) from exc
        report["status"] = "applied"
        self._save(report, "code change applied", report["merged"])
        return report

    # ── reset rules to defaults (undoable like any fix) ──
    def reset_rules(self) -> dict:
        action = self.adapter.reset_rules
        if action is None:
            raise MenderError("This app has no rules to reset.")
        if action.level > self.ctx.level:
            raise MenderError(f"Resetting needs access level {action.level}; this copy allows {self.ctx.level}.")
        report = self.store.create("Reset rules to defaults", {"screen": "Fix it"})
        report["proposal"] = {"kind": "action", "action": action.name, "params": {},
                              "explanation": "Put every rule a fix can change back to the defaults."}
        report["verification"] = {"ok": True, "errors": [], "summary": action.describe({}) or "Reset rules to defaults"}
        self._approve("reset", report)
        report["snapshot"] = action.snapshot({})
        self._save(report, "snapshot taken")  # saved before anything changes, so Undo always has it
        try:
            action.apply({})
            report["after"] = _comparable(action.snapshot({}))
        except Exception as exc:
            action.undo(report["snapshot"])
            report["status"] = "failed"
            self._save(report, "apply failed, put back", f"{type(exc).__name__}: {exc}")
            raise MenderError(f"The reset failed and nothing was changed: {exc}") from exc
        report["status"] = "applied"
        self._save(report, "rules reset", report["verification"]["summary"])
        return report

    # ── fix history: a readable changelog of every applied fix and why ──
    @property
    def _history_path(self) -> Path:
        return self.data_dir / "fix_history.json"

    def _history(self, report: dict, event: str, detail: str) -> None:
        proposal = report.get("proposal") or {}
        entry = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event,
                 "report": report["id"], "fix": proposal.get("action") or proposal.get("kind") or "",
                 "change": (report.get("verification") or {}).get("summary") or detail,
                 "because": report.get("text", "")[:300], "via": report.get("via", "ai")}
        with self._health_lock:
            items = self.history()
            items.append(entry)
            tmp = self._history_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(items[-500:], indent=1), encoding="utf-8")
            tmp.replace(self._history_path)

    def history(self) -> list[dict]:
        try:
            return json.loads(self._history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []

    # ── health checks: plain code, no AI, no cost ──
    @property
    def _health_path(self) -> Path:
        return self.data_dir / "health.json"

    def _health_state(self) -> dict:
        try:
            return json.loads(self._health_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"run_at": None, "findings": [], "ignored": []}

    def _write_health(self, state: dict) -> None:
        tmp = self._health_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        tmp.replace(self._health_path)  # whole file at once: a reader never sees half of it

    def run_health_checks(self) -> dict:
        from .adapter import Finding
        with self._health_lock:
            self._health_generation += 1
            generation = self._health_generation
        findings = []
        for check in self.adapter.health_checks:
            started = time.time()
            try:
                found = list(check.run() or [])
            except Exception as exc:  # a broken check is itself a finding
                found = [Finding(check.name, f"The check {check.name} failed", f"{type(exc).__name__}: {str(exc)[:200]}",
                                 severity="error")]
            for f in found:
                findings.append({"id": f.id, "check": f.check, "title": f.title, "detail": f.detail, "entity": f.entity,
                                 "severity": f.severity, "fix": f.fix, "ms": int((time.time() - started) * 1000)})
        with self._health_lock:
            if generation == self._health_generation:  # a newer scan started meanwhile: its result wins
                state = self._health_state()
                state.update(run_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), findings=findings)
                self._write_health(state)
        return self.health()

    def health_changed(self, delay: float = 2.0) -> None:
        """Call after a search, sync or save: runs the checks in the background, at most once per delay."""
        with self._health_lock:
            if self._health_timer is not None:
                self._health_timer.cancel()
            self._health_timer = threading.Timer(delay, self._safe_run)
            self._health_timer.daemon = True
            self._health_timer.start()

    def _safe_run(self) -> None:
        try:
            self.run_health_checks()
        except Exception:
            pass

    def findings(self) -> list[dict]:
        state = self._health_state()
        ignored = set(state.get("ignored") or [])
        return [f for f in state.get("findings") or [] if f["id"] not in ignored]

    def health(self) -> dict:
        state = self._health_state()  # one read: the count and the list always agree
        ignored = set(state.get("ignored") or [])
        found = [f for f in state.get("findings") or [] if f["id"] not in ignored]
        helps = self.adapter.health_help or {}
        found = [{**f, "help": helps.get(f.get("check"))} if helps.get(f.get("check")) else f for f in found]
        return {"run_at": state.get("run_at"), "count": len(found), "findings": found,
                "ignored": len(state.get("ignored") or [])}

    def ignore_finding(self, finding_id: str) -> dict:
        with self._health_lock:
            state = self._health_state()
            state["ignored"] = sorted(set(state.get("ignored") or []) | {finding_id})
            self._write_health(state)
        return self.health()

    def unignore_all(self) -> dict:
        """Ignored items come back (they show again while the problem is still there)."""
        with self._health_lock:
            state = self._health_state()
            state["ignored"] = []
            self._write_health(state)
        return self.health()

    def fix_finding(self, finding_id: str) -> dict:
        """A report with the finding's own fix proposed (no AI). Apply it like any proposal."""
        finding = next((f for f in self.findings() if f["id"] == finding_id), None)
        if finding is None or not finding.get("fix"):
            raise MenderError("That finding has no fix to apply.")
        report = self.store.create(f"Health check: {finding['title']}", {"entity": finding["entity"], "screen": "Fix it"})
        report["health"] = [finding]
        if not self._propose_rule_fix(report, finding):
            raise MenderError("The finding's fix does not pass the checks at this access level.")
        return report

    # ── level 4: plan, build, review, merge (owner only) ──
    def check_owner(self, passcode: str | None) -> None:
        import hmac
        if not self.ctx.builder_on or self.ctx.level < 4:
            raise MenderError("The builder is off here: it needs access level 4, code changes allowed, and an owner "
                              "passcode set in the app's settings.")
        from .unlock import check_passcode
        given = str(passcode or "")
        ok = bool(given) and bool(self._owner) and hmac.compare_digest(given.encode("utf-8"), str(self._owner).encode("utf-8"))
        active = self._unlocked()
        if not ok and given and active:
            ok = check_passcode(given, active.get("passcode") or {})
        if not ok:
            raise MenderError("Only the owner can do this: enter the owner passcode.")

    # ── level 4 unlock (signed code from the app's owner) ──
    def unlock_status(self) -> dict:
        from .unlock import TYPED
        active = self._unlocked()
        return {"available": bool(self.adapter.allow_unlock and self.adapter.allow_code_changes
                                  and self.unlock.public_keys),
                "active": {k: active[k] for k in ("holder", "code_id", "expires", "unlocked_at")} if active else None,
                "level": self.ctx.level, "warnings": self.unlock.warnings(), "typed": TYPED}

    def unlock_level4(self, code: str, passcode: str, acks: list, typed: str) -> dict:
        """Checks everything, cheapest first, then unlocks and records it. Raises MenderError with the reason."""
        from .sandbox import sandbox_available
        from .unlock import MIN_PASSCODE, TYPED, UnlockError, read_code
        if not (self.adapter.allow_unlock and self.adapter.allow_code_changes):
            raise MenderError("This copy cannot be unlocked. Shared, hosted and demo copies never can.")
        try:
            payload = read_code(code, self.adapter.name, self.unlock.public_keys)
        except UnlockError as exc:
            raise MenderError(str(exc)) from exc
        missing = sorted({w["id"] for w in self.unlock.warnings()} - {str(a) for a in acks or []})
        if missing:
            raise MenderError("Tick every warning first (" + ", ".join(missing) + ").")
        if (typed or "").strip().lower() != TYPED.lower():
            raise MenderError(f'Type "{TYPED}" to confirm.')
        if len(passcode or "") < MIN_PASSCODE:
            raise MenderError(f"Choose an owner passcode of at least {MIN_PASSCODE} characters.")
        if self.approve is None:
            raise MenderError("This app does not back up its data before changes, so it cannot be unlocked.")
        if not sandbox_available() or self.adapter.sandbox == "off":
            raise MenderError("Level 4 needs the macOS sandbox to run the app's tests safely; it is not available here.")
        cap = self.meter.summary().get("cap_usd")
        if not cap:
            raise MenderError("Set a monthly AI budget first (AI models page).")
        try:
            self.sandbox._require_git()
            workdir = self.sandbox.start_copy("unlock-check")
            passed, output = self.sandbox.run_tests(workdir)
        except SandboxError as exc:
            raise MenderError(str(exc)) from exc
        finally:
            self.sandbox.cleanup("unlock-check", delete_branch=True)
        if not passed:
            from .builder import test_summary
            raise MenderError("This copy's own tests do not pass, so a build could not be checked"
                              f"{test_summary(output, False)}. Fix that first, or use Safe restore.")
        saved = self.unlock.save(code.strip(), payload, passcode, [str(a) for a in acks])
        self._refresh_level()
        self.records.add("level 4 unlocked", holder=payload["holder"], code_id=payload["id"],
                         expires=payload["expires"], warnings_version=saved["warnings_version"], acks=saved["acks"],
                         monthly_cap_usd=cap)
        return self.unlock_status()

    def lock_level4(self, passcode: str | None) -> dict:
        self.check_owner(passcode)
        active = self._unlocked()
        self.unlock.clear()
        self._refresh_level()
        self.records.add("level 4 locked", holder=(active or {}).get("holder"), code_id=(active or {}).get("code_id"))
        return self.unlock_status()

    def export_records(self) -> dict:
        """Every recorded change on this copy, and whether the chain of records is intact. The records are
        the person's own: no passcode needed to read them, and no step can change them."""
        return {"app": self.adapter.name, "check": self.records.verify(), "records": self.records.all()}

    def build(self, report_id: str, passcode: str | None, wait: bool = False) -> dict:
        """Starts the approved plan on a separate copy (in the background unless wait=True)."""
        from .builder import Build
        self.check_owner(passcode)
        with self._lock_for(report_id):
            report = self.get(report_id)
            if report.get("status") != "planned" or not report.get("plan"):
                raise MenderError("Only a planned report can be built.")
            if report_id in self._builds and self._builds[report_id].state.get("state") == "running":
                raise MenderError("This build is already running.")
            report["status"] = "building"  # claimed before the lock is released: a second click is refused
            self.store.save(report)
        try:
            self._approve("build", report)
        except MenderError:
            report["status"] = "planned"
            self.store.save(report)
            raise
        self.ctx.app_map = self._map_for_report()
        report["build"] = {"state": "queued", "round": 0, "log": [], "cost_usd": 0.0}
        report["status"] = "building"
        self._save(report, "build started", report["plan"]["summary"])
        job = Build(self.ctx, self.sandbox, report, self._save, self.meter)
        self._builds[report_id] = job
        if wait:
            return job.run()
        threading.Thread(target=job.run, daemon=True, name=f"mender-build-{report_id}").start()
        return report

    def stop_build(self, report_id: str, passcode: str | None) -> dict:
        self.check_owner(passcode)
        job = self._builds.get(report_id)
        if job is None:
            raise MenderError("No build is running for this report.")
        job.stop_requested = True
        return self.get(report_id)

    def second_opinion(self, report_id: str, passcode: str | None) -> dict:
        from .builder import second_opinion
        from .llm import ModelError
        self.check_owner(passcode)
        report = self.get(report_id)
        if not (report.get("proposal") or {}).get("build") or report.get("status") != "tested":
            raise MenderError("A second opinion needs a finished build.")
        self.ctx.app_map = self._map_for_report()
        self.meter.start()
        try:
            report["review"] = second_opinion(self.ctx, report)
        except ModelError as exc:
            raise MenderError(str(exc)) from exc
        finally:
            report.setdefault("build_spend", []).append(self.meter.finish())
        self._save(report, "second opinion", report["review"]["verdict"])
        return report

    def start_preview(self, report_id: str, passcode: str | None) -> dict:
        from .builder import BuildError
        self.check_owner(passcode)
        report = self.get(report_id)
        trial = report.get("trial") or {}
        if report.get("status") != "tested" or not trial.get("worktree"):
            raise MenderError("A preview needs a finished build.")
        try:
            report["preview"] = self.preview.start(report_id, Path(trial["worktree"]), self.adapter,
                                                   self.data_dir / "previews" / report_id)
        except BuildError as exc:
            raise MenderError(str(exc)) from exc
        self._save(report, "preview started", report["preview"]["url"])
        return report

    def stop_preview(self, report_id: str, passcode: str | None) -> dict:
        self.check_owner(passcode)
        self.preview.stop(report_id, self.data_dir / "previews" / report_id)
        report = self.get(report_id)
        report.pop("preview", None)
        self._save(report, "preview stopped")
        return report
