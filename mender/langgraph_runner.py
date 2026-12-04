"""LangGraph runner: the same steps as PlainRunner, wired as a LangGraph StateGraph, for apps that
already use LangGraph. Optional: install with `pip install "mender[langgraph]"`; apps
without LangGraph use PlainRunner and never import this file. The steps are steps.py functions
unchanged, so both runners behave the same and pass the same tests.

    START -> fast --answer--> answered -> END
                  --needs a higher level--> too_high -> END
                  --listed fix proposed--> check_fast --ok--> proposed -> END
                                                       --rejected, first try--> fast_retry -> check_fast
                                                       --rejected again--> escalate -> END
                  --code bug or rebuild--> investigate -> fix --none--> escalate
                                                           -> check --ok--> proposed
                                                                    --rejected, first try--> fix
                                                                    --rejected again--> escalate

as_langchain_tools(ctx) also offers the Investigator's read-only tools as LangChain tools, for an
app that wants to hand them to its own agent.
"""
from __future__ import annotations

from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from . import steps
from .llm import ModelError
from .runner import MAX_FIX_ATTEMPTS, _escalate, _failed, _plan, _record_route
from .steps import StepContext


class MenderState(TypedDict, total=False):
    report: dict
    fast: dict
    feedback: list[str]
    attempts: int


class LangGraphRunner:
    name = "langgraph"

    def _graph(self, ctx: StepContext, save):
        def fast(state: MenderState) -> MenderState:
            report = state["report"]
            result = steps.fast_path(ctx, report)
            _record_route(report, result, save)
            if steps.triage_outcome(ctx, result) not in {"answer", "too_high"}:
                report["problem"] = steps.problem_from(result, report)
            return {"report": report, "fast": result, "attempts": 0}

        def planned(state: MenderState) -> MenderState:
            return {"report": _plan(ctx, state["report"], save)}

        def answered(state: MenderState) -> MenderState:
            return {"report": steps.finish_early(ctx, state["report"], "answer", save)}

        def too_high(state: MenderState) -> MenderState:
            return {"report": steps.finish_early(ctx, state["report"], "too_high", save)}

        def check_fast(state: MenderState) -> MenderState:
            report = state["report"]
            report["proposal"] = state["fast"]["proposal"]
            result = steps.check_proposal(ctx, report["proposal"])
            report["verification"] = result
            if not result["ok"]:
                save(report, "proposal rejected by checks", "; ".join(result["errors"]))
            return {"report": report, "feedback": result["errors"], "attempts": state.get("attempts", 0) + 1}

        def fast_retry(state: MenderState) -> MenderState:
            result = steps.fast_path(ctx, state["report"], feedback=state.get("feedback"), attempt=state.get("attempts", 1))
            return {"fast": result}

        def investigate(state: MenderState) -> MenderState:
            report = state["report"]
            report["diagnosis"] = steps.investigate(ctx, report["problem"], known=state["fast"]["evidence"])
            save(report, "investigated", report["diagnosis"].get("cause", ""))
            return {"report": report, "attempts": 0, "feedback": None}

        def fix(state: MenderState) -> MenderState:
            report = state["report"]
            report["proposal"] = steps.fix(ctx, report["problem"], report["diagnosis"], state.get("feedback"))
            return {"report": report, "attempts": state.get("attempts", 0) + 1}

        def check(state: MenderState) -> MenderState:
            report = state["report"]
            result = steps.check_proposal(ctx, report["proposal"])
            report["verification"] = result
            if not result["ok"]:
                save(report, "proposal rejected by checks", "; ".join(result["errors"]))
            return {"report": report, "feedback": result["errors"]}

        def proposed(state: MenderState) -> MenderState:
            report = state["report"]
            report["status"] = "proposed"
            save(report, "proposed", report["verification"].get("summary", ""))
            return {"report": report}

        def escalate(state: MenderState) -> MenderState:
            report = state["report"]
            proposal = report.get("proposal") or {}
            reason = (proposal.get("explanation") if proposal.get("kind") == "none"
                      else "The proposed fix did not pass the checks: " + "; ".join(state.get("feedback") or []))
            return {"report": _escalate(ctx, report, reason or "", save)}

        def after_fast(state: MenderState) -> str:
            return {"answer": "answered", "too_high": "too_high", "propose": "check_fast", "plan": "planned"}.get(
                steps.triage_outcome(ctx, state["fast"]), "investigate")

        def after_check_fast(state: MenderState) -> str:
            if state["report"]["verification"]["ok"]:
                return "proposed"
            return "fast_retry" if state.get("attempts", 0) < MAX_FIX_ATTEMPTS else "escalate"

        def after_fast_retry(state: MenderState) -> str:
            return "check_fast" if state["fast"]["proposal"] is not None else "escalate"

        def after_fix(state: MenderState) -> str:
            return "escalate" if state["report"]["proposal"].get("kind") == "none" else "check"

        def after_check(state: MenderState) -> str:
            if state["report"]["verification"]["ok"]:
                return "proposed"
            return "fix" if state.get("attempts", 0) < MAX_FIX_ATTEMPTS else "escalate"

        graph = StateGraph(MenderState)
        for name, node in (("fast", fast), ("planned", planned), ("answered", answered), ("too_high", too_high), ("check_fast", check_fast),
                           ("fast_retry", fast_retry), ("investigate", investigate), ("fix", fix), ("check", check),
                           ("proposed", proposed), ("escalate", escalate)):
            graph.add_node(name, node)
        graph.add_edge(START, "fast")
        graph.add_conditional_edges("fast", after_fast, {"answered": "answered", "too_high": "too_high", "planned": "planned",
                                                         "check_fast": "check_fast", "investigate": "investigate"})
        graph.add_conditional_edges("check_fast", after_check_fast, {"proposed": "proposed", "fast_retry": "fast_retry",
                                                                     "escalate": "escalate"})
        graph.add_conditional_edges("fast_retry", after_fast_retry, {"check_fast": "check_fast", "escalate": "escalate"})
        graph.add_edge("investigate", "fix")
        graph.add_conditional_edges("fix", after_fix, {"check": "check", "escalate": "escalate"})
        graph.add_conditional_edges("check", after_check, {"proposed": "proposed", "fix": "fix", "escalate": "escalate"})
        for end in ("answered", "too_high", "planned", "proposed", "escalate"):
            graph.add_edge(end, END)
        return graph.compile()

    def diagnose(self, ctx: StepContext, report: dict, save) -> dict:
        try:
            return self._graph(ctx, save).invoke({"report": report, "attempts": 0})["report"]
        except ModelError as exc:
            return _failed(ctx, report, exc, save)
        except Exception as exc:  # anything unexpected ends the report cleanly, never half way
            return _failed(ctx, report, RuntimeError(f"{type(exc).__name__}: {str(exc)[:300]}"), save)


def as_langchain_tools(ctx: StepContext) -> list[Any]:
    """The Investigator's read-only tools (files, logs, the adapter's data tools) as LangChain
    StructuredTools, each going through steps.run_tool and the same access rules."""
    from langchain_core.tools import StructuredTool

    def schema(args: dict) -> dict:
        props = {}
        for arg, spec in args.items():
            if isinstance(spec, dict):  # a data tool parameter
                kind = {"integer": "integer", "number": "number", "boolean": "boolean"}.get(spec.get("type"), "string")
                props[arg] = {"type": kind, "description": spec.get("description", "")}
            else:
                props[arg] = {"type": "integer" if str(spec).startswith("int") else "string", "description": str(spec)}
        return {"type": "object", "properties": props}

    def make(name: str, spec: dict):
        def call(**kwargs) -> str:
            return steps.run_tool(ctx, name, {k: v for k, v in kwargs.items() if v is not None})
        return StructuredTool.from_function(func=call, name=name.replace(".", "_"), description=spec["about"],
                                            args_schema=schema(spec["args"]))

    return [make(name, spec) for name, spec in steps.tool_catalog(ctx).items()]
