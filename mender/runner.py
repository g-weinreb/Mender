"""Runners wire the steps together. They decide order and retries only; what each step does lives
in steps.py and is shared, so the plain runner and the LangGraph runner behave the same and run
the same tests.

Order:
1. Fast path: ONE agent call (a short look-up loop) triages the report and, for a settings or data
   problem, proposes a listed fix. Questions and "works as designed" are answered here; a fix that
   clearly needs a higher level than the copy allows stops here.
2. The proposed fix is checked by the independent verifier (steps.check_proposal). If it fails, the
   fast path gets one more try with the reasons (on the fallback model when one is chosen).
3. Only for a code bug or rebuild (or when no listed fix fits): the step-by-step investigation, the
   fixer and the verifier, as before.
4. Anything left goes to a person: the bug report and prompts for coding tools.
"""
from __future__ import annotations

from typing import Protocol

from . import steps
from .llm import ModelError
from .steps import StepContext

MAX_FIX_ATTEMPTS = 2


class Runner(Protocol):
    def diagnose(self, ctx: StepContext, report: dict, save) -> dict: ...


def _record_route(report: dict, fast: dict, save) -> None:
    report["route"] = {k: v for k, v in fast.items() if k != "proposal"}
    save(report, "triaged", f"{fast['kind']} (level {fast['level']}, {fast['confidence']}): {fast['reason']}")


def _escalate(ctx: StepContext, report: dict, reason: str, save) -> dict:
    report["escalation"] = steps.escalate(ctx, report, reason or "No fix was found.")
    report["status"] = "escalated"
    save(report, "escalated", reason or "")
    return report


def _plan(ctx: StepContext, report: dict, save) -> dict:
    """Level 4: a plan for the owner to approve. Nothing is built before their click."""
    from .builder import plan
    report["plan"] = plan(ctx, report, ctx.build_limits)
    report["status"] = "planned"
    save(report, "planned", report["plan"]["summary"])
    return report


def _failed(ctx: StepContext, report: dict, exc: Exception, save) -> dict:
    report["status"] = "failed"
    report["error"] = str(exc)
    report["escalation"] = steps.escalate(ctx, report, f"Mender could not finish: {exc}")
    save(report, "failed", str(exc))
    return report


class PlainRunner:
    name = "plain"

    def diagnose(self, ctx: StepContext, report: dict, save) -> dict:
        try:
            fast = steps.fast_path(ctx, report)
            _record_route(report, fast, save)
            outcome = steps.triage_outcome(ctx, fast)
            if outcome in {"answer", "too_high"}:
                return steps.finish_early(ctx, report, outcome, save)
            if outcome == "plan":
                return _plan(ctx, report, save)
            report["problem"] = steps.problem_from(fast, report)
            if outcome == "propose":
                for attempt in range(MAX_FIX_ATTEMPTS):
                    report["proposal"] = fast["proposal"]
                    check = steps.check_proposal(ctx, report["proposal"])
                    report["verification"] = check
                    if check["ok"]:
                        report["status"] = "proposed"
                        save(report, "proposed", check.get("summary", ""))
                        return report
                    save(report, "proposal rejected by checks", "; ".join(check["errors"]))
                    if attempt + 1 < MAX_FIX_ATTEMPTS:
                        fast = steps.fast_path(ctx, report, feedback=check["errors"], attempt=attempt + 1)
                        if fast["proposal"] is None:
                            break
                return _escalate(ctx, report, "The proposed fix did not pass the checks: " + "; ".join(check["errors"]), save)
            # code bug, rebuild, or no listed fix fits: the step-by-step investigation
            report["diagnosis"] = steps.investigate(ctx, report["problem"], known=fast["evidence"])
            save(report, "investigated", report["diagnosis"].get("cause", ""))
            feedback = None
            for _ in range(MAX_FIX_ATTEMPTS):
                proposal = steps.fix(ctx, report["problem"], report["diagnosis"], feedback)
                report["proposal"] = proposal
                if proposal.get("kind") == "none":
                    return _escalate(ctx, report, proposal.get("explanation") or "", save)
                check = steps.check_proposal(ctx, proposal)
                report["verification"] = check
                if check["ok"]:
                    report["status"] = "proposed"
                    save(report, "proposed", check.get("summary", ""))
                    return report
                feedback = check["errors"]
                save(report, "proposal rejected by checks", "; ".join(feedback))
            return _escalate(ctx, report, "The proposed fix did not pass the checks: " + "; ".join(feedback or []), save)
        except ModelError as exc:
            return _failed(ctx, report, exc, save)
        except Exception as exc:  # anything unexpected ends the report cleanly, never half way
            return _failed(ctx, report, RuntimeError(f"{type(exc).__name__}: {str(exc)[:300]}"), save)


RUNNERS = {"plain": PlainRunner}
try:  # optional: only for apps that have LangGraph (pip install "mender[langgraph]")
    from .langgraph_runner import LangGraphRunner
    RUNNERS["langgraph"] = LangGraphRunner
except ImportError:
    pass
