import json
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mender import FakeModel, Mender, MenderError, mender_router
from mender.files import AccessDenied, FileAccess
from mender.llm import ModelError, parse_json
from mender.runner import RUNNERS

INTAKE = {"summary": "Too senior is missing from the dismiss reasons", "screen": "New jobs", "item": "",
          "expected": "a too senior reason", "actual": "no such reason", "kind": "missing option"}
DONE = {"done": True, "cause": "The settings list has no 'too senior' reason.", "where": "data settings",
        "evidence": ["settings: reasons are wrong domain, contract"], "confidence": "high"}
ADD = {"kind": "action", "action": "add_reason", "params": {"reason": "too senior"}, "explanation": "Adds it."}


# The fast path's final answer: triage plus a listed fix, in one agent call.
FAST_ADD = {"done": True, "kind": "settings", "level": 1, "confidence": "high", "summary": "Too senior is missing",
            "reason": "The settings list has no such reason.", "evidence": ["settings: reasons are wrong domain, contract"],
            "answer": "", "proposal": {"action": "add_reason", "params": {"reason": "too senior"}, "explanation": "Adds it."}}
# The fast path sending a code bug to the step-by-step investigation.
CODE_ROUTE = {"done": True, "kind": "code_fix", "level": 3, "confidence": "medium", "summary": "Acme, Inc is not matched",
              "reason": "Looks like a matching bug.", "evidence": ["fast: names differ only by Inc"], "answer": "", "proposal": None}


def fast(**changes):
    out = dict(FAST_ADD)
    out.update(changes)
    return out


def engine(toy, tmp_path, answers, runner="plain", **kw):
    m = Mender(toy, FakeModel(list(answers)), tmp_path / "mender_data", runner=RUNNERS[runner](), **kw)
    m._map_thread.join(10)
    return m


def settings(toy):
    return json.loads(toy.settings.read_text())["reasons"]


# ── file access ──

def test_secrets_and_outside_paths_are_never_readable(toy):
    files = FileAccess(toy)
    for path in (".env", "../toyapp/.env", "/etc/passwd", "../../", ".git/config", "data/settings.json"):
        with pytest.raises(AccessDenied):
            files.read_file(path)
    listed = files.list_files()
    assert "app.py" in listed and ".env" not in listed and not any(p.startswith(".git/") for p in listed)
    assert not any("sk-secret" in hit for hit in files.search("sk-secret"))
    assert files.search("def same_company") == ["app.py:1: def same_company(a, b):"]


def test_symlink_out_of_the_app_is_refused(toy, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (toy.root / "link.txt").symlink_to(outside)
    with pytest.raises(AccessDenied):
        FileAccess(toy).read_file("link.txt")


def test_parse_json_finds_the_object():
    assert parse_json('Here:\n```json\n{"a": {"b": "}"}}\n```') == {"a": {"b": "}"}}
    with pytest.raises(ModelError):
        parse_json("no json here")


# ── fast path (every runner must pass these) ──

@pytest.mark.parametrize("runner", list(RUNNERS))
def test_fast_path_proposes_a_settings_fix_in_one_agent_call(toy, tmp_path, runner):
    m = engine(toy, tmp_path, [{"tool": "data.settings", "args": {}},
                               {"tool": "read_file", "args": {"path": "app.py"}},  # code reading is not a fast look-up
                               FAST_ADD], runner)
    report = m.report("Too senior is missing", {"screen": "New jobs"})
    assert report["status"] == "proposed" and report["verification"]["summary"] == 'Add the dismiss reason "too senior"'
    trail = report["route"]["trail"]
    assert "contract" in trail[0]["result"] and trail[1]["result"].startswith("error: read_file is not a look-up")
    assert len(m.ctx.model.calls) == 3 and "diagnosis" not in report  # one agent call, no investigation
    assert settings(toy) == ["wrong domain", "contract"]  # nothing changes before Apply
    assert m.apply(report["id"])["fixed"] is True and settings(toy)[-1] == "too senior"
    assert m.undo(report["id"])["status"] == "undone" and settings(toy) == ["wrong domain", "contract"]
    events = [e["event"] for e in m.get(report["id"])["history"]]
    assert events[:3] == ["reported", "triaged", "proposed"] and events[-1] == "undone"


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_calls_fast_path_against_the_old_pipeline(toy, tmp_path, runner):
    """Measured on scripted runs: a settings fix now takes 1 model call (before: router, intake,
    investigator and fixer, so at least 4). A code bug takes the fast call plus investigator and fixer."""
    m = engine(toy, tmp_path, [FAST_ADD], runner)
    assert m.report("Too senior is missing")["status"] == "proposed" and len(m.ctx.model.calls) == 1
    toy.allow_code_changes = True
    m2 = engine(toy, tmp_path / "b", [CODE_ROUTE, DONE, CODE], runner, level=3)
    assert m2.report("Acme, Inc is not matched")["status"] == "proposed" and len(m2.ctx.model.calls) == 3


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_fix_that_does_not_solve_it_is_rolled_back(toy, tmp_path, runner):
    m = engine(toy, tmp_path, [fast(proposal={**FAST_ADD["proposal"], "params": {"reason": "too old"}})], runner)
    report = m.apply(m.report("Too senior is missing")["id"])
    assert report["status"] == "escalated" and settings(toy) == ["wrong domain", "contract"]
    assert "put back" in report["escalation"]["reason"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_invalid_proposal_gets_one_retry_then_escalates(toy, tmp_path, runner):
    bad = fast(proposal={"action": "delete_everything", "params": {}})
    extra = fast(proposal={"action": "add_reason", "params": {"reason": "x", "extra": 1}})
    m = engine(toy, tmp_path, [bad, extra], runner)
    report = m.report("Too senior is missing")
    assert report["status"] == "escalated"
    assert "there is no fix named delete_everything" in m.ctx.model.calls[-1][1][0]["content"]
    bug = report["escalation"]["bug_report"]
    assert "settings: reasons are wrong domain, contract" in bug and "unknown parameters: extra" in bug
    assert "Never push" in report["escalation"]["claude_code_prompt"]
    with pytest.raises(MenderError):
        m.apply(report["id"])


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_model_failure_ends_as_failed_with_a_report(toy, tmp_path, runner):
    m = engine(toy, tmp_path, [CODE_ROUTE], runner)  # runs out of answers in the investigator
    report = m.report("Acme, Inc is not matched")
    assert report["status"] == "failed" and report["escalation"]["bug_report"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_investigator_stops_after_the_step_limit(toy, tmp_path, runner):
    loop = [{"tool": "list_files", "args": {}}] * 12
    m = engine(toy, tmp_path, [CODE_ROUTE, *loop, DONE, ADD], runner)
    report = m.report("Acme, Inc is not matched")
    assert len(report["diagnosis"]["trail"]) == 12 and report["status"] == "proposed"


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_no_code_changes_unless_the_app_allows_them(toy, tmp_path, runner):
    code = {"kind": "code", "edits": [{"path": "app.py", "find": "a", "replace": "b"}],
            "new_test": {"path": "tests/test_x.py", "content": "x"}}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, code, code], runner)
    report = m.report("Acme, Inc is not matched")
    assert report["status"] == "escalated"
    assert "does not allow code changes" in report["escalation"]["reason"]


# ── code changes ──

CODE = {"kind": "code", "explanation": "Ignore a trailing Inc.",
        "edits": [{"path": "app.py", "find": "    return a.strip().lower() == b.strip().lower()\n",
                   "replace": "    norm = lambda s: s.strip().lower().removesuffix(', inc').removesuffix(' inc')\n"
                              "    return norm(a) == norm(b)\n"}],
        "new_test": {"path": "tests/test_inc.py",
                     "content": "from app import same_company\n\n\ndef test_inc():\n    assert same_company('Acme, Inc', 'acme')\n"},
        "commit_message": "Ignore Inc in company names"}


def git_log(root):
    return subprocess.run(["git", "-C", str(root), "log", "--oneline"], capture_output=True, text=True).stdout


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_code_change_is_tried_on_a_copy_then_merged_and_reverted(toy, tmp_path, runner):
    toy.allow_code_changes = True
    restore = []
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, CODE], runner, before_code_apply=lambda: restore.append(1) or "rp-1", level=3)
    report = m.report("Acme, Inc is not matched")
    assert report["status"] == "proposed"
    with pytest.raises(MenderError, match="Try the code change first"):
        m.apply(report["id"])
    tried = m.try_code(report["id"])
    assert tried["trial"]["passed"] and "app.py" in tried["trial"]["diffstat"]
    assert "removesuffix" not in (toy.root / "app.py").read_text()  # the running copy is untouched
    applied = m.apply(report["id"])
    assert applied["status"] == "applied" and restore == [1]
    assert "removesuffix" in (toy.root / "app.py").read_text() and (toy.root / "tests/test_inc.py").exists()
    assert m.undo(report["id"])["status"] == "undone"
    assert "removesuffix" not in (toy.root / "app.py").read_text()
    assert "Revert" in git_log(toy.root)


def test_failing_tests_block_apply(toy, tmp_path):
    toy.allow_code_changes = True
    broken = {**CODE, "new_test": {"path": "tests/test_inc.py", "content": "def test_no():\n    assert False\n"}}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, broken], level=3)
    report = m.try_code(m.report("x")["id"])
    assert report["trial"]["passed"] is False
    with pytest.raises(MenderError, match="tests failed"):
        m.apply(report["id"])
    assert "removesuffix" not in (toy.root / "app.py").read_text()


def test_merge_refuses_when_the_app_has_uncommitted_work(toy, tmp_path):
    toy.allow_code_changes = True
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, CODE], level=3)
    report = m.try_code(m.report("x")["id"])
    (toy.root / "app.py").write_text((toy.root / "app.py").read_text() + "# local edit\n")
    with pytest.raises(MenderError, match="uncommitted"):
        m.apply(report["id"])


def test_code_edit_must_match_exactly_once_and_stay_readable(toy, tmp_path):
    toy.allow_code_changes = True
    bad = {**CODE, "edits": [{"path": ".env", "find": "API_KEY", "replace": "x"},
                             {"path": "app.py", "find": "nothing like this", "replace": "x"}]}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, bad, bad], level=3)
    report = m.report("x")
    assert report["status"] == "escalated"
    reason = report["escalation"]["reason"]
    assert "not readable" in reason and "appears 0 times" in reason


# ── API ──

def test_api_needs_the_header_and_hides_snapshots(toy, tmp_path):
    m = engine(toy, tmp_path, [FAST_ADD])
    app = FastAPI()
    app.include_router(mender_router(m))
    client = TestClient(app)
    assert client.post("/mender/reports", json={"text": "x"}).status_code == 403
    h = {"X-Mender": "1"}
    report = client.post("/mender/reports", json={"text": "Too senior is missing"}, headers=h).json()
    assert report["status"] == "proposed"
    applied = client.post(f"/mender/reports/{report['id']}/apply", headers=h).json()
    assert applied["status"] == "applied" and "snapshot" not in applied
    assert client.post(f"/mender/reports/{report['id']}/apply", headers=h).status_code == 400
    panel = client.get("/mender/panel.js")
    assert panel.status_code == 200 and "customElements.define" in panel.text
    assert client.get("/mender/info").json()["actions"] == ["add_reason"]
    assert client.get("/mender/reports/../../etc", headers=h).status_code in (400, 404)


def test_action_verify_wins_over_the_app_check(toy, tmp_path):
    toy.actions[0].verify = lambda params: params["reason"] == "too old"
    m = engine(toy, tmp_path, [fast(proposal={**FAST_ADD["proposal"], "params": {"reason": "too old"}})])
    assert m.apply(m.report("x")["id"])["status"] == "applied"


def test_both_runners_are_available():
    assert {"plain", "langgraph"} <= set(RUNNERS)


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_every_change_the_person_causes_is_audited(toy, tmp_path, runner):
    log = []
    m = engine(toy, tmp_path, [FAST_ADD], runner, audit=lambda event, info: log.append((event, info["fix"])))
    report = m.report("Too senior is missing")
    assert log == []  # diagnosing changes nothing, so nothing to audit
    m.apply(report["id"])
    m.undo(report["id"])
    assert log == [("applied", "add_reason"), ("undone", "add_reason")]


def test_investigator_tools_as_langchain_tools(toy, tmp_path):
    from mender.langgraph_runner import as_langchain_tools
    m = engine(toy, tmp_path, [])
    tools = {t.name: t for t in as_langchain_tools(m.ctx)}
    assert {"list_files", "search_code", "read_file", "read_log", "data_settings"} <= set(tools)
    assert tools["read_file"].invoke({"path": ".env"}).startswith("error:")
    assert "def same_company" in tools["read_file"].invoke({"path": "app.py"})


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_the_app_can_refuse_a_change(toy, tmp_path, runner):
    asked = []

    def gate(step, report):
        asked.append(step)
        if step == "apply":
            raise PermissionError("no approver")
    m = engine(toy, tmp_path, [FAST_ADD], runner, approve=gate)
    report = m.report("Too senior is missing")
    with pytest.raises(MenderError, match="refused"):
        m.apply(report["id"])
    assert asked == ["apply"] and settings(toy) == ["wrong domain", "contract"]
    assert m.get(report["id"])["status"] == "proposed"


# ── access levels ──

from mender import COSMETIC, FIXES, FULL_REBUILD, LEVELS, SETTINGS, parse_level  # noqa: E402
from mender.adapter import code_change_level  # noqa: E402


def test_levels_and_defaults():
    assert LEVELS == {1: "Settings", 2: "Cosmetic", 3: "Fixes", 4: "Full rebuild"}
    assert parse_level(None) == COSMETIC and parse_level("4") == FULL_REBUILD and parse_level("fixes") == FIXES
    assert parse_level("everything") == COSMETIC  # unknown text falls back to the shared-copy default


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_shared_copy_default_hides_and_refuses_higher_fixes(toy, tmp_path, runner):
    toy.actions[0].level = FIXES
    m = engine(toy, tmp_path, [FAST_ADD, FAST_ADD], runner)  # no level given: shared-copy default
    assert m.ctx.level == COSMETIC
    report = m.report("Too senior is missing")
    fast_prompt = m.ctx.model.calls[0][0]
    assert '"add_reason"' not in fast_prompt and "(none at this level)" in fast_prompt
    assert report["status"] == "escalated" and "needs access level 3 Fixes" in report["escalation"]["reason"]
    assert settings(toy) == ["wrong domain", "contract"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_lowering_the_level_after_a_proposal_blocks_apply(toy, tmp_path, runner):
    toy.actions[0].level = FIXES
    m = engine(toy, tmp_path, [FAST_ADD], runner, level=FIXES)
    report = m.report("Too senior is missing")
    assert report["status"] == "proposed"
    m.ctx.level = SETTINGS
    with pytest.raises(MenderError, match="needs access level 3 Fixes"):
        m.apply(report["id"])
    assert settings(toy) == ["wrong domain", "contract"]


def test_small_code_change_is_fixes_big_one_is_full_rebuild():
    small = [{"path": "a.py", "find": "x", "replace": "y"}]
    big = [{"path": f"f{n}.py", "find": "x", "replace": "y"} for n in range(4)]
    long_edit = [{"path": "a.py", "find": "x", "replace": "\n".join(["line"] * 90)}]
    assert code_change_level(small) == FIXES
    assert code_change_level(big) == FULL_REBUILD and code_change_level(long_edit) == FULL_REBUILD


@pytest.mark.parametrize("level,ok", [(COSMETIC, False), (FIXES, True)])
def test_code_changes_need_level_three(toy, tmp_path, level, ok):
    toy.allow_code_changes = True
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, CODE, CODE], level=level)
    assert (m.report("x")["status"] == "proposed") is ok


def test_big_code_change_needs_full_rebuild(toy, tmp_path):
    toy.allow_code_changes = True
    big = {**CODE, "edits": [{**CODE["edits"][0], "replace": CODE["edits"][0]["replace"] + "# pad\n" * 90}]}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, big, big], level=FIXES)
    report = m.report("x")
    assert report["status"] == "escalated" and "4 Full rebuild" in report["escalation"]["reason"]
    # even at level 4, a change this big never takes the quick route: it goes through the owner-only builder
    m2 = engine(toy, tmp_path / "b", [CODE_ROUTE, DONE, big, big], level=FULL_REBUILD)
    report = m2.report("x")
    assert report["status"] == "escalated" and "level 4 builder" in report["escalation"]["reason"]


def test_info_reports_the_level_and_only_allowed_fixes(toy, tmp_path):
    toy.actions[0].level = FIXES
    app = FastAPI()
    app.include_router(mender_router(engine(toy, tmp_path, [])))
    info = TestClient(app).get("/mender/info").json()
    assert (info["level"], info["level_name"], info["actions"], info["code_changes"]) == (2, "Cosmetic", [], False)


# ── triage outcomes ──

@pytest.mark.parametrize("runner", list(RUNNERS))
def test_a_question_is_answered_without_fixing(toy, tmp_path, runner):
    question = {"done": True, "kind": "question", "level": 0, "confidence": "high", "reason": "how-to",
                "answer": "Open Settings and pick a reason.", "proposal": None}
    m = engine(toy, tmp_path, [question], runner)
    report = m.report("How do I add a reason?")
    assert report["status"] == "answered" and report["answer"] == "Open Settings and pick a reason."
    assert len(m.ctx.model.calls) == 1 and settings(toy) == ["wrong domain", "contract"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_the_panel_gets_the_answer_to_a_question(toy, tmp_path, runner):
    """Regression: the API's field list left "answer" out, so the panel showed an empty Answer box."""
    question = {"done": True, "kind": "question", "level": 0, "confidence": "high", "reason": "how-to",
                "answer": "Open Settings and pick a reason.", "proposal": None}
    app = FastAPI()
    app.include_router(mender_router(engine(toy, tmp_path, [question], runner)))
    client = TestClient(app, headers={"X-Mender": "1"})
    report = client.post("/mender/reports", json={"text": "How do I add a reason?"}).json()
    assert report["status"] == "answered" and report["answer"] == "Open Settings and pick a reason."
    assert client.get(f"/mender/reports/{report['id']}").json()["answer"] == report["answer"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_triage_stops_early_when_the_level_is_clearly_too_high(toy, tmp_path, runner):
    rebuild = {"done": True, "kind": "rebuild", "level": 4, "confidence": "high", "reason": "a new screen", "proposal": None}
    m = engine(toy, tmp_path, [rebuild], runner)  # install level 2 by default
    report = m.report("Add a calendar screen")
    assert report["status"] == "escalated" and len(m.ctx.model.calls) == 1  # no investigation spent
    reason = report["escalation"]["reason"]
    assert "needs access level 4 Full rebuild" in reason and "allows up to 2 Cosmetic" in reason
    assert set(report["escalation"]["handoff"]) == {"claude_code", "codex", "aider", "openhands"}


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_unsure_triage_does_not_block(toy, tmp_path, runner):
    unsure = {**CODE_ROUTE, "confidence": "medium"}
    m = engine(toy, tmp_path, [unsure, DONE, ADD], runner)
    report = m.report("Too senior is missing")
    assert report["status"] == "proposed"  # the fixer found an allowed settings fix after investigating
    assert report["problem"]["route"]["kind"] == "code_fix"


def test_unknown_kind_is_treated_as_code_fix(toy, tmp_path):
    from mender import steps
    m = engine(toy, tmp_path, [{"done": True, "kind": "banana", "level": 1}])
    assert steps.fast_path(m.ctx, {"text": "x"})["kind"] == "code_fix"


# ── app map ──

def test_app_map_describes_the_code_without_secrets_or_data(toy, tmp_path):
    (toy.root / "app.py").write_text('"""Matching helpers."""\nimport os\nfrom fastapi import FastAPI\napp = FastAPI()\n'
                                     'KEY = os.getenv("API_KEY")\n\n@app.get("/api/match")\ndef match():\n'
                                     '    """Compare two company names."""\n    return 1\n')
    toy.docs = ["README.md"]
    (toy.root / "README.md").write_text("# Toy\nIntro.\n## Matching\nCompanies are compared in app.py.\n")
    toy.notes = {"dedup": "Duplicates are decided by same_company in app.py."}
    m = engine(toy, tmp_path, [])
    data = m.app_map.load()
    module = next(x for x in data["modules"] if x["path"] == "app.py")
    assert module["doc"] == "Matching helpers." and module["env"] == ["API_KEY"]
    assert data["routes"][0]["path"] == "/api/match" and data["routes"][0]["handler"] == "match"
    assert any(t["path"] == "tests/test_app.py" for t in data["tests"])
    text = json.dumps(data)
    assert "sk-secret-value" not in text and "settings.json" not in text and "wrong domain" not in text
    assert m.app_map.search("compare company names")[0]["kind"] in {"note", "module", "doc"}
    assert "Owner's notes" in m.app_map.overview()


def test_app_map_rebuilds_only_when_code_changes(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    first = m.app_map.load()["built"]
    from mender.appmap import AppMap
    again = AppMap(toy, tmp_path / "mender_data").load()
    assert again["built"] == first  # read from the cache
    import os, time
    (toy.root / "app.py").write_text((toy.root / "app.py").read_text() + "\ndef extra():\n    return 2\n")
    os.utime(toy.root / "app.py", (time.time() + 5, time.time() + 5))
    rebuilt = AppMap(toy, tmp_path / "mender_data").load()
    assert any(f["name"] == "extra" for m_ in rebuilt["modules"] for f in m_["functions"])


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_investigator_gets_the_map(toy, tmp_path, runner):
    toy.notes = {"reasons": "Dismiss reasons live in data/settings.json and the add_reason fix."}
    about_reasons = {**CODE_ROUTE, "summary": "The too senior dismiss reason is missing"}
    m = engine(toy, tmp_path, [about_reasons, {"tool": "app_map", "args": {"query": "dismiss reasons"}}, DONE, ADD], runner)
    report = m.report("Too senior is missing")
    first_prompt = [c for c in m.ctx.model.calls if "investigate" in c[0]][0]
    assert "Owner's notes" in first_prompt[0] and "From the app map" in first_prompt[1][0]["content"]
    assert "add_reason fix" in report["diagnosis"]["trail"][0]["result"]


# ── AI choice per step ──

from mender import catalog  # noqa: E402
from mender.llm import GeminiModel, OpenAICompatibleModel  # noqa: E402


class FakeHTTP:
    def __init__(self, status=200, payload=None):
        self.status, self.payload, self.sent = status, payload, []

    def post(self, url, **kw):
        self.sent.append((url, kw))
        return SimpleNamespace(status_code=self.status, json=lambda: self.payload)


from types import SimpleNamespace  # noqa: E402


def test_every_step_defaults_to_the_app_and_every_model_is_listed(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    info = m.models_info()
    assert {s: v["choice"]["id"] for s, v in info["steps"].items()} == {s: "app" for s in catalog.STEPS}
    kinds = {e["kind"] for e in info["catalog"]}
    assert kinds == {"app", "paid", "free tier", "local"} and len(info["catalog"]) == len(catalog.CATALOG)
    assert info["steps"]["fixer"]["recommended"][0] in {"claude-sonnet-5-5", "openai-strong", "gemini-pro", "claude-opus-5-5"}
    assert catalog.BY_ID[info["steps"]["fast"]["recommended"][0]].model_class in {"mid", "strong"}
    assert set(info["steps"]) == {"fast", "investigator", "fixer", "builder", "reviewer"}


def test_warnings_cover_cost_keys_privacy_and_reliability(toy, tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr(catalog, "key_present", lambda e: not e.key_env or bool(__import__("os").getenv(e.key_env)))
    toy.data_sent = "job titles and company names"
    free = {w["kind"]: w["text"] for w in catalog.warnings(catalog.BY_ID["groq-free"], "fixer", 3, toy.data_sent)}
    assert "train" in free["privacy"] and "job titles and company names" in free["privacy"]
    assert "GROQ_API_KEY (missing)" in free["needs"] and free["cost"] == "No per-use charge."
    local = [w["text"] for w in catalog.warnings(catalog.BY_ID["ollama-small"], "investigator", 2, "x")]
    assert any("Stays on this Mac" in t for t in local) and any("expect more failed" in t for t in local)
    opus = {w["kind"]: w["text"] for w in catalog.warnings(catalog.BY_ID["claude-opus-5-5"], "fixer", 4, "x")}
    assert opus["cost"].startswith("About $") and "estimate" in opus["cost"] and "does not include API access" in opus["needs"]
    assert catalog.estimate_cost(catalog.BY_ID["claude-haiku-5-5"]) < catalog.estimate_cost(catalog.BY_ID["claude-opus-5-5"])


def test_choosing_a_model_per_step_is_saved_and_used(toy, tmp_path, monkeypatch):
    m = engine(toy, tmp_path, [])
    fast_model = FakeModel([FAST_ADD])
    monkeypatch.setattr(catalog, "build_model", lambda entry, name, app: fast_model if entry.id != "app" else app)
    # (models are built lazily, on first use, through catalog.build_model)
    m.choose_model("fast", "ollama-qwen-coder-32b")
    assert m.choices.load()["fast"]["id"] == "ollama-qwen-coder-32b"
    report = m.report("Too senior is missing")
    assert report["status"] == "proposed" and len(fast_model.calls) == 1 and len(m.ctx.model.calls) == 0
    with pytest.raises(MenderError):
        m.choose_model("fast", "no-such-model")


def test_openai_compatible_connector_sends_the_key_in_a_header():
    http = FakeHTTP(payload={"choices": [{"message": {"content": '{"ok": true}'}}]})
    model = OpenAICompatibleModel("http://localhost:11434/v1/", "qwen2.5-coder:32b", api_key="k1", http=http)
    assert model.complete("sys", [{"role": "user", "content": "hi"}]) == '{"ok": true}'
    url, kw = http.sent[0]
    assert url == "http://localhost:11434/v1/chat/completions" and "k1" not in url
    assert kw["headers"]["authorization"] == "Bearer k1" and kw["json"]["messages"][0] == {"role": "system", "content": "sys"}
    with pytest.raises(ModelError, match="free limit"):
        OpenAICompatibleModel("http://x", "m", http=FakeHTTP(429)).complete("s", [])


def test_gemini_connector_keeps_the_key_out_of_the_url():
    http = FakeHTTP(payload={"candidates": [{"content": {"parts": [{"text": "hello"}]}}]})
    model = GeminiModel("gemini-2.5-flash", "secret-key", http=http)
    assert model.complete("sys", [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]) == "hello"
    url, kw = http.sent[0]
    assert "secret-key" not in url and kw["headers"]["x-goog-api-key"] == "secret-key"
    assert [c["role"] for c in kw["json"]["contents"]] == ["user", "model"]
    with pytest.raises(ModelError, match="rejected"):
        GeminiModel("m", "k", http=FakeHTTP(403)).complete("s", [])


def test_models_api_needs_the_header_and_never_returns_keys(toy, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-appear")
    app = FastAPI()
    app.include_router(mender_router(engine(toy, tmp_path, [])))
    client = TestClient(app)
    assert client.get("/mender/models").status_code == 403
    body = client.get("/mender/models", headers={"X-Mender": "1"}).text
    assert "sk-should-never-appear" not in body and '"key_present":true' in body.replace(" ", "")
    saved = client.post("/mender/models", json={"step": "fast", "id": "claude-haiku-5-5"}, headers={"X-Mender": "1"}).json()
    assert saved["steps"]["fast"]["choice"]["id"] == "claude-haiku-5-5"


def test_missing_sdk_gives_a_plain_message(toy, tmp_path, monkeypatch):
    m = engine(toy, tmp_path, [])

    def boom(entry, name, app):
        raise ModuleNotFoundError("No module named 'anthropic'", name="anthropic")
    monkeypatch.setattr(catalog, "build_model", boom)
    assert m.test_model("claude-haiku-5-5") == {"ok": False, "message": "Claude Haiku 5.5 needs a Python package that is not installed (anthropic)."}


def test_app_map_scrubs_emails_phones_and_keys_from_docs(toy, tmp_path):
    from mender.appmap import scrub
    toy.docs = ["NOTES.md"]
    (toy.root / "NOTES.md").write_text("# Setup\nMail me at someone@example.com or 919-555-0123.\n"
                                       "APIFY_API_KEY=apify_api_abc123\nKey sk-ant-xyz and token: hunter2\n")
    toy.notes = {"contact": "owner@example.org"}
    text = json.dumps(engine(toy, tmp_path, []).app_map.load(refresh=True))
    for leaked in ("someone@example.com", "919-555-0123", "apify_api_abc123", "sk-ant-xyz", "hunter2", "owner@example.org"):
        assert leaked not in text
    assert scrub("version 1.2.3 on port 8001") == "version 1.2.3 on port 8001"


# ── review improvements ──

from mender import Finding, HealthCheck, MenderConfigError, Registry  # noqa: E402
from mender.llm import CascadeModel  # noqa: E402


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_health_check_fix_needs_no_ai(toy, tmp_path, runner):
    m = engine(toy, tmp_path, [], runner)  # no model answers at all
    health = m.run_health_checks()
    assert health["count"] == 1 and health["findings"][0]["entity"] == "reason:too senior"
    report = m.fix_finding(health["findings"][0]["id"])
    assert report["status"] == "proposed" and report["via"] == "rules" and m.ctx.model.calls == []
    m.apply(report["id"])
    assert settings(toy)[-1] == "too senior" and m.run_health_checks()["count"] == 0


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_rules_come_before_the_ai_for_a_reported_item(toy, tmp_path, runner):
    m = engine(toy, tmp_path, [], runner)
    m.run_health_checks()
    report = m.report("this one is missing", {"entity": "reason:too senior"})
    assert report["status"] == "proposed" and report["via"] == "rules" and m.ctx.model.calls == []


def test_ignored_findings_stay_hidden_and_broken_checks_are_findings(toy, tmp_path):
    toy.health_checks.append(HealthCheck("broken", "always fails", lambda: 1 / 0))
    m = engine(toy, tmp_path, [])
    found = m.run_health_checks()["findings"]
    assert {f["check"] for f in found} == {"reasons", "broken"}
    assert any("ZeroDivisionError" in f["detail"] for f in found)
    first = next(f for f in found if f["check"] == "reasons")
    assert m.ignore_finding(first["id"])["count"] == 1
    assert m.run_health_checks()["count"] == 1  # still ignored after a new run


def test_health_runs_in_the_background_after_an_event(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    m.health_changed(delay=0.05)
    import time
    for _ in range(40):
        if m.health()["run_at"]:
            break
        time.sleep(0.05)
    assert m.health()["count"] == 1


def test_fix_history_and_reset_rules_are_undoable(toy, tmp_path):
    m = engine(toy, tmp_path, [FAST_ADD])
    report = m.report("Too senior is missing")
    m.apply(report["id"])
    reset = m.reset_rules()
    assert settings(toy) == ["wrong domain", "contract"] and reset["status"] == "applied"
    history = m.history()
    assert [h["event"] for h in history] == ["applied", "rules reset"]
    assert history[0]["because"] == "Too senior is missing" and history[0]["change"] == 'Add the dismiss reason "too senior"'
    m.undo(reset["id"])
    assert settings(toy)[-1] == "too senior" and m.history()[-1]["event"] == "undone"


def test_bad_adapter_fails_at_startup_not_mid_report(toy, tmp_path):
    from mender import Action
    toy.actions.append(Action("broken", "no undo", {}, apply=lambda p: None, snapshot=None, undo=None))
    with pytest.raises(MenderConfigError, match="broken is undoable but has no snapshot or undo"):
        Mender(toy, FakeModel([]), tmp_path / "d")
    toy.actions.pop()
    toy.cascade = ["rules", "magic"]
    with pytest.raises(MenderConfigError, match="unknown cascade"):
        Mender(toy, FakeModel([]), tmp_path / "d")


def test_registry_builds_typed_fixes_from_pydantic_models(toy, tmp_path):
    from typing import Literal
    from pydantic import BaseModel, Field
    reg = Registry()

    class SetMode(BaseModel):
        mode: Literal["chat", "assignment"] = Field(description="the start mode")
        size: int = 3

    seen = []

    @reg.action(level=SETTINGS, snapshot=lambda p: None, undo=lambda s: None, describe=lambda p: f"Start in {p['mode']}")
    def set_mode(params: SetMode) -> dict:
        """Choose the start mode."""
        seen.append(params)
        return {"ok": True}

    action = reg.actions[0]
    assert action.description == "Choose the start mode." and action.params["mode"].enum == ["chat", "assignment"]
    assert action.params["size"].type == "integer" and action.params["size"].required is False
    toy.actions = reg.actions
    m = engine(toy, tmp_path, [fast(proposal={"action": "set_mode", "params": {"mode": "chat"}})])
    report = m.report("x")
    assert report["status"] == "proposed"
    m.apply(report["id"])
    assert seen[0].mode == "chat" and seen[0].size == 3

    @reg.action(level=SETTINGS)  # undoable but no snapshot or undo
    def careless(params: SetMode) -> None:
        pass
    toy.actions = reg.actions
    with pytest.raises(MenderConfigError):
        toy.validate()


def test_pre_check_blocks_apply(toy, tmp_path):
    toy.actions[0].pre = lambda params: "a sync is running" if params["reason"] == "too senior" else ""
    m = engine(toy, tmp_path, [FAST_ADD])
    report = m.report("Too senior is missing")
    with pytest.raises(MenderError, match="a sync is running"):
        m.apply(report["id"])
    assert settings(toy) == ["wrong domain", "contract"]


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_escalation_masks_personal_fields_and_shows_the_exact_payload(toy, tmp_path, runner):
    toy.data_tools.append(__import__("mender").DataTool("company_lookup", "A company record.", {},
                                                         lambda: {"company": "Secret Corp", "status": "applied"}))
    rebuild = {"done": True, "kind": "rebuild", "level": 4, "confidence": "high", "proposal": None,
               "reason": "Secret Corp needs a new screen", "evidence": ["company_lookup: Secret Corp is applied"]}
    m = engine(toy, tmp_path, [{"tool": "data.company_lookup", "args": {}}, rebuild], runner)
    report = m.report("Secret Corp shows twice, mail me at me@example.com", {"entity": "company:Acme Labs"})
    esc = report["escalation"]
    assert "Secret Corp" not in esc["payload"] and "<company>" in esc["payload"]
    assert "me@example.com" not in esc["payload"] and "Acme Labs" not in esc["payload"]
    assert esc["payload"] == esc["bug_report"] and "<company>" in esc["redacted"]
    for tool in esc["handoff"].values():
        assert "Secret Corp" not in tool["prompt"] and tool["how"]


def test_item_context_reaches_the_fast_path(toy, tmp_path):
    m = engine(toy, tmp_path, [FAST_ADD])
    m.report("this company is wrong", {"entity": "company:Acme Labs"})
    assert "seen in the inbox" in m.ctx.model.calls[0][1][0]["content"]


def test_cascade_falls_back_when_the_first_model_fails(toy, tmp_path):
    first = FakeModel([])  # fails at once
    second = FakeModel([FAST_ADD])
    m = engine(toy, tmp_path, [])
    m.ctx.models = {"fast": CascadeModel([first, second], ["local", "cloud"])}
    assert m.report("Too senior is missing")["status"] == "proposed" and len(second.calls) == 1


def test_retry_after_failed_checks_moves_to_the_fallback_model(toy, tmp_path):
    local = FakeModel([fast(proposal={"action": "nope", "params": {}})])
    cloud = FakeModel([FAST_ADD])
    m = engine(toy, tmp_path, [])
    m.ctx.models = {"fast": CascadeModel([local, cloud], ["local", "cloud"])}
    report = m.report("Too senior is missing")
    assert report["status"] == "proposed" and len(local.calls) == 1 and len(cloud.calls) == 1


def test_app_map_is_built_at_startup_not_during_a_report(toy, tmp_path):
    m = engine(toy, tmp_path, [FAST_ADD])
    built = m.app_map.load()["built"]
    (toy.root / "app.py").write_text((toy.root / "app.py").read_text() + "\ndef later():\n    return 1\n")
    m.report("Too senior is missing")
    assert m.app_map.load()["built"] == built  # the report used the startup map; no rebuild mid-report


def test_choosing_a_fallback_shows_its_warnings_too(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    info = m.choose_model("fast", "ollama-qwen-coder-32b", then_id="claude-sonnet-5-5")
    texts = " ".join(w["text"] for w in info["steps"]["fast"]["warnings"])
    assert "Stays on this Mac" in texts and "Fallback (Claude Sonnet 5.5)" in texts
    assert m.choices.load()["fast"]["then"]["id"] == "claude-sonnet-5-5"


# ── spend ──

def test_each_report_records_its_calls_and_cost(toy, tmp_path):
    m = Mender(toy, FakeModel([{"tool": "data.settings", "args": {}}, FAST_ADD]), tmp_path / "d", app_price=(2.0, 10.0))
    report = m.report("Too senior is missing")
    spend = report["spend"]
    assert spend["calls"] == 2 and spend["tokens_in"] > 0 and spend["cost_usd"] > 0
    assert m.get(report["id"])["spend"]["calls"] == 2  # saved with the report
    month = m.spend()
    assert month["reports"] == 1 and month["calls"] == 2 and month["cost_usd"] == spend["cost_usd"]


def test_real_token_counts_are_used_when_the_model_reports_them(toy, tmp_path):
    class Counted(FakeModel):
        def complete(self, system, messages):
            self.last_usage = (1000, 100)
            return super().complete(system, messages)
    m = Mender(toy, Counted([FAST_ADD]), tmp_path / "d", app_price=(1.0, 10.0))
    spend = m.report("Too senior is missing")["spend"]
    assert (spend["tokens_in"], spend["tokens_out"]) == (1000, 100) and spend["cost_usd"] == 0.002


def test_unknown_price_counts_tokens_only(toy, tmp_path):
    m = engine(toy, tmp_path, [FAST_ADD])
    spend = m.report("Too senior is missing")["spend"]
    assert spend["cost_usd"] == 0 and spend["unpriced_calls"] == 1


def test_monthly_cap_stops_ai_but_not_rules(toy, tmp_path):
    m = Mender(toy, FakeModel([FAST_ADD, FAST_ADD]), tmp_path / "d", app_price=(2.0, 10.0))
    m.report("Too senior is missing")
    m.set_spend_cap(0.000001)
    assert m.spend()["cap_reached"] is True
    blocked = m.report("Too senior is missing")
    assert blocked["status"] == "escalated" and "budget" in blocked["escalation"]["reason"]
    assert len(m.ctx.model.calls) == 1  # no second AI call
    m.run_health_checks()
    assert m.report("x", {"entity": "reason:too senior"})["via"] == "rules"  # rules still work
    with pytest.raises(MenderError):
        m.set_spend_cap("lots")


def test_spend_api(toy, tmp_path):
    app = FastAPI()
    app.include_router(mender_router(engine(toy, tmp_path, [])))
    client = TestClient(app)
    assert client.get("/mender/spend").status_code == 403
    assert client.post("/mender/spend/cap", json={"cap_usd": 5}, headers={"X-Mender": "1"}).json()["cap_usd"] == 5
    assert client.post("/mender/spend/cap", json={"cap_usd": -1}, headers={"X-Mender": "1"}).status_code == 400


def test_on_escalate_hands_the_report_to_the_app(toy, tmp_path):
    seen = []
    rebuild = {"done": True, "kind": "rebuild", "level": 4, "confidence": "high", "reason": "new screen", "proposal": None}
    m = Mender(toy, FakeModel([rebuild]), tmp_path / "d", on_escalate=lambda r: seen.append(r["text"]))
    m.report("add a calendar screen")
    assert seen == ["add a calendar screen"]


def test_price_for_known_app_models():
    assert catalog.price_for("claude-sonnet-4-6") == (3.0, 15.0) and catalog.price_for("unknown-model") is None


# ── say when a fix is not exactly the request; show the change before Apply ──

@pytest.mark.parametrize("runner", list(RUNNERS))
def test_a_fix_that_is_not_exactly_the_request_says_so(toy, tmp_path, runner):
    near = fast(proposal={**FAST_ADD["proposal"], "exact": False, "difference": "Adds 'too senior', not 'overqualified'."})
    m = engine(toy, tmp_path, [near], runner)
    report = m.report("Add an overqualified reason")
    assert report["proposal"]["exact"] is False and "not 'overqualified'" in report["proposal"]["difference"]
    blank = fast(proposal={**FAST_ADD["proposal"], "exact": "false"})  # no reason given: a plain warning still shows
    r2 = engine(toy, tmp_path / "b", [blank], runner).report("Add an overqualified reason")
    assert r2["proposal"]["exact"] is False and r2["proposal"]["difference"]
    r3 = engine(toy, tmp_path / "c", [FAST_ADD], runner).report("Too senior is missing")
    assert r3["proposal"]["exact"] is True and r3["proposal"]["difference"] == ""


def test_the_prompts_ask_for_exactness():
    from mender import steps
    for template in (steps.FAST_SYSTEM, steps.FIX_SYSTEM):
        assert '"exact"' in template and "never quietly change something else" in template


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_preview_shows_before_and_after_and_changes_nothing(toy, tmp_path, runner):
    action = toy.action("add_reason")
    action.preview = lambda p: {"rows": [{"label": "Dismiss reasons", "before": ", ".join(settings(toy)),
                                          "after": ", ".join(settings(toy) + [p["reason"]])}], "page": {"add": p["reason"]}}
    report = engine(toy, tmp_path, [FAST_ADD], runner).report("Too senior is missing")
    pv = report["verification"]["preview"]
    assert pv["rows"][0]["after"].endswith("too senior") and pv["page"] == {"add": "too senior"}
    assert settings(toy) == ["wrong domain", "contract"]
    action.preview = lambda p: 1 / 0  # a broken preview never blocks the fix
    broken = engine(toy, tmp_path / "b", [FAST_ADD], runner).report("Too senior is missing")
    assert broken["status"] == "proposed" and broken["verification"]["preview"]["error"].startswith("no preview")


def test_panel_has_no_unlabeled_counts_and_a_clear_submit():
    from pathlib import Path
    js = (Path(__file__).resolve().parents[1] / "mender" / "static" / "panel.js").read_text()
    assert 'textContent: "Send"' not in js and "Show me the change" in js
    assert "Health checks: ${n} to look at" in js and "Not exactly what you asked" in js
    assert "mender-preview" in js and "dataset.title" in js
    # a change the page can show is previewed there first, full screen, with Apply / Go back
    assert "Mender, the handyman agent" in js and "Mender preview: not saved yet" in js
    assert "return previewMode(r)" in js and '"Go back"' in js and "Show it on the page" not in js


def test_health_items_carry_help_and_ignored_ones_can_come_back(toy, tmp_path):
    """A health item must say what it means, what can be done, and what each button does."""
    toy.health_help = {"reasons": {"means": "A dismiss reason is missing.", "how": ["Open Settings", "Add it"]}}
    m = engine(toy, tmp_path, [])
    found = m.run_health_checks()["findings"]
    assert found[0]["help"]["how"] == ["Open Settings", "Add it"]
    m.ignore_finding(found[0]["id"])
    assert m.health()["count"] == 0 and m.health()["ignored"] == 1
    assert m.unignore_all()["count"] == 1
    js = (__import__("pathlib").Path(__file__).resolve().parents[1] / "mender" / "static" / "panel.js").read_text()
    for text in ("What it means", "What you can do yourself", "What each button does", "Show ignored items again"):
        assert text in js


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_the_apps_approve_hook_can_say_what_it_saved_first(toy, tmp_path, runner):
    """Apply says "Backup saved" in plain words; Undo says what was put back."""
    m = engine(toy, tmp_path, [FAST_ADD], runner, approve=lambda step, report: f"Backup saved before {step}: data.zip")
    report = m.report("Too senior is missing")
    applied = m.apply(report["id"])
    assert applied["safety_note"] == "Backup saved before apply: data.zip"
    assert any(e["event"] == "before the change" for e in m.get(report["id"])["history"])
    assert m.undo(report["id"])["safety_note"] == "Backup saved before undo: data.zip"
    from mender.api import PUBLIC_FIELDS
    assert "safety_note" in PUBLIC_FIELDS
    js = (__import__("pathlib").Path(__file__).resolve().parents[1] / "mender" / "static" / "panel.js").read_text()
    assert "Undone: put back as it was" in js and '"Was", "Back to"' in js and 'className: "box why"' in js
