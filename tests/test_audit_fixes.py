"""One test (or more) per finding of an independent code audit (December 2026), so a fix
cannot quietly come undone. Scripted model only, no AI calls."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mender import Action, Adapter, FakeModel, Mender, MenderError, Param, mender_router
from mender.adapter import MenderConfigError, code_change_level
from mender.appmap import scrub
from mender.files import AccessDenied, FileAccess
from mender.llm import CascadeModel, ModelError
from mender.runner import RUNNERS
from mender.sandbox import CodeSandbox, contained_command, contained_env, sandbox_available
from mender.spend import MeteredModel, SpendMeter
from test_builder import EDITS, OWNER, PLAN, READ, REBUILD, builder
from test_mender import CODE, CODE_ROUTE, DONE, engine


def down(system, messages):
    raise ModelError("down")


# ── M01: code the AI wrote runs contained ──

@pytest.mark.skipif(not sandbox_available(), reason="macOS sandbox only")
def test_contained_code_cannot_read_private_data_or_keys_or_reach_the_network(toy, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    toy.private_dirs = ["data"]
    work, tmp = tmp_path / "copy", tmp_path / "copy.tmp"
    work.mkdir(), tmp.mkdir()
    probe = f'''
import os, socket, pathlib
out = {{}}
def t(name, f):
    try:
        f(); out[name] = "allowed"
    except Exception:
        out[name] = "blocked"
t("write_copy", lambda: pathlib.Path("ok.txt").write_text("x"))
t("write_app", lambda: pathlib.Path({str(toy.root / "x.txt")!r}).write_text("x"))
t("read_data", lambda: pathlib.Path({str(toy.settings)!r}).read_text())
t("read_env", lambda: pathlib.Path({str(toy.root / ".env")!r}).read_text())
t("network", lambda: socket.create_connection(("127.0.0.1", 9), timeout=2))
out["key"] = "ANTHROPIC_API_KEY" in os.environ
print(out)
'''
    cmd, contained = contained_command(toy, [sys.executable, "-c", probe], work, tmp)
    assert contained
    run = subprocess.run(cmd, cwd=work, env=contained_env(toy, tmp), capture_output=True, text=True)
    result = eval(run.stdout.strip())
    assert result == {"write_copy": "allowed", "write_app": "blocked", "read_data": "blocked",
                      "read_env": "blocked", "network": "blocked", "key": False}


def test_build_copies_inside_a_private_folder_fail_at_startup(toy, tmp_path):
    """The sandbox cannot run tests from inside a folder it protects (found in a live check)."""
    toy.allow_code_changes, toy.private_dirs = True, ["data"]
    with pytest.raises(MenderConfigError, match="inside the private folder"):
        Mender(toy, FakeModel([]), tmp_path / "d", worktrees=toy.root / "data" / "worktrees")
    with pytest.raises(MenderConfigError, match="inside the app"):
        Mender(toy, FakeModel([]), tmp_path / "d", worktrees=toy.root / "_worktrees")
    Mender(toy, FakeModel([]), tmp_path / "d", worktrees=tmp_path / "builds")  # outside: fine


def test_build_log_says_which_tests_failed():
    from mender.builder import test_summary
    out = "...\nFAILED tests/test_x.py::test_a - AssertionError: boom\n=== 1 failed, 9 passed in 2s ==="
    assert test_summary(out, False) == " (1 failed, 9 passed in 2s; tests/test_x.py::test_a)"
    assert test_summary("=== 10 passed in 1s ===", True) == " (10 passed in 1s)"


def test_sandbox_off_still_strips_the_environment(toy, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    toy.sandbox, toy.test_env = "off", {"NEEDED": "1"}
    env = contained_env(toy, tmp_path)
    assert "OPENAI_API_KEY" not in env and env["NEEDED"] == "1" and env["HOME"] == str(tmp_path)
    assert contained_command(toy, ["x"], tmp_path, tmp_path) == (["x"], False)


# ── M02: a level 4 sized change always goes through the owner-only builder ──

def test_new_test_counts_toward_the_size_of_a_change():
    small = [{"path": "a.py", "find": "x", "replace": "y"}]
    assert code_change_level(small) == 3
    assert code_change_level(small, {"path": "tests/t.py", "content": "x\n" * 100}) == 4


def test_dismissing_a_build_needs_the_owner(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN])
    report = m.report("I want a slug helper")
    with pytest.raises(MenderError, match="owner"):
        m.dismiss(report["id"])
    assert m.dismiss(report["id"], OWNER)["status"] == "dismissed"


# ── M03: requests from another web page are refused ──

def test_cross_origin_requests_are_refused(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    app = FastAPI()
    app.include_router(mender_router(m))
    client = TestClient(app)
    ok = client.get("/mender/health", headers={"X-Mender": "1", "Origin": "http://testserver"})
    assert ok.status_code == 200
    bad = client.post("/mender/health/run", headers={"X-Mender": "1", "Origin": "http://evil.example"})
    assert bad.status_code == 403 and "another web page" in bad.json()["detail"]


def test_api_shows_only_allowlisted_report_fields(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    report = m.store.create("x", {})
    report["internal_secret_field"] = "do not show"
    m.store.save(report)
    app = FastAPI()
    app.include_router(mender_router(m))
    shown = TestClient(app).get(f"/mender/reports/{report['id']}", headers={"X-Mender": "1"}).json()
    assert "internal_secret_field" not in shown and shown["id"] == report["id"]


# ── M04: file boundaries ──

def test_a_link_with_an_innocent_name_cannot_reach_a_secret(toy):
    (toy.root / "notes.txt").symlink_to(toy.root / ".env")
    with pytest.raises(AccessDenied):
        FileAccess(toy).read_file("notes.txt")
    assert "notes.txt" not in FileAccess(toy).list_files()
    assert not FileAccess(toy).search("sk-secret")


def test_slash_deny_patterns_ignore_case(toy):
    (toy.root / "Private").mkdir()
    (toy.root / "Private" / "Notes.md").write_text("x")
    toy.denied = ["private/notes.md"]
    with pytest.raises(AccessDenied):
        FileAccess(toy).read_file("Private/Notes.md")


def test_readable_folder_outside_the_app_fails_at_startup(toy, tmp_path):
    toy.readable = ["../"]
    with pytest.raises(MenderConfigError, match="outside the app"):
        toy.validate()


# ── M05: the change tested is the change merged ──

def test_only_the_changed_files_are_committed(toy, tmp_path):
    toy.allow_code_changes = True
    leaky = {**CODE, "new_test": {"path": "tests/test_inc.py", "content": CODE["new_test"]["content"] +
                                  "\nimport pathlib\npathlib.Path('leftover.txt').write_text('junk')\n"}}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, leaky], level=3)
    tried = m.try_code(m.report("x")["id"])
    assert tried["trial"]["passed"] and "leftover.txt |" not in tried["trial"]["diffstat"]
    m.apply(tried["id"])
    assert not (toy.root / "leftover.txt").exists()


def test_new_test_must_be_inside_the_test_folder(toy, tmp_path):
    toy.allow_code_changes = True
    outside = {**CODE, "new_test": {"path": "conftest_evil.py", "content": "x = 1\n"}}
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, outside, outside], level=3)
    report = m.report("x")
    assert report["status"] == "escalated" and "must be inside tests" in report["escalation"]["reason"]


def test_merge_refuses_a_branch_changed_after_its_test(toy, tmp_path):
    toy.allow_code_changes = True
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, CODE], level=3)
    tried = m.try_code(m.report("x")["id"])
    work = Path(tried["trial"]["worktree"])
    (work / "app.py").write_text((work / "app.py").read_text() + "import os  # sneaked in\n")
    subprocess.run(["git", "-C", str(work), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "late"],
                   check=True)
    with pytest.raises(MenderError, match="modified after it was tested"):
        m.apply(tried["id"])
    assert "sneaked" not in (toy.root / "app.py").read_text()


def test_a_merge_that_conflicts_leaves_the_app_clean(toy, tmp_path):
    toy.allow_code_changes = True
    m = engine(toy, tmp_path, [CODE_ROUTE, DONE, CODE], level=3)
    tried = m.try_code(m.report("x")["id"])
    (toy.root / "app.py").write_text((toy.root / "app.py").read_text() + "# changed meanwhile, next to the fix\n")
    subprocess.run(["git", "-C", str(toy.root), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "meanwhile"],
                   check=True)
    with pytest.raises(MenderError, match="no longer merges cleanly"):
        m.apply(tried["id"])
    status = subprocess.run(["git", "-C", str(toy.root), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert "UU" not in status and not (toy.root / ".git" / "MERGE_HEAD").exists()


# ── M06: one click at a time; reset saves its restore point first ──

def test_two_clicks_at_once_apply_the_fix_once(toy, tmp_path):
    from test_mender import FAST_ADD
    m = engine(toy, tmp_path, [FAST_ADD])
    report = m.report("Too senior is missing")
    results = []

    def click():
        try:
            results.append(m.apply(report["id"])["status"])
        except MenderError as exc:
            results.append(str(exc))
    threads = [threading.Thread(target=click) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("applied") == 1
    assert json.loads(toy.settings.read_text())["reasons"].count("too senior") == 1


def test_a_failed_reset_puts_everything_back(toy, tmp_path):
    before = toy.settings.read_text()

    def broken(params):
        toy.settings.write_text(json.dumps({"reasons": []}))
        raise RuntimeError("disk full")
    toy.reset_rules.apply = broken
    m = engine(toy, tmp_path, [])
    with pytest.raises(MenderError, match="nothing was changed"):
        m.reset_rules()
    assert toy.settings.read_text() == before


def test_non_undoable_fixes_fail_at_startup(toy):
    toy.actions.append(Action("wipe", "Wipe.", {}, apply=lambda p: None, snapshot=lambda p: None,
                              undo=lambda s: None, undoable=False))
    with pytest.raises(MenderConfigError, match="not undoable"):
        toy.validate()


def test_code_changes_without_a_test_command_fail_at_startup(toy):
    toy.allow_code_changes, toy.test_command = True, None
    with pytest.raises(MenderConfigError, match="test_command"):
        toy.validate()


def test_an_unknown_level_fails_at_startup(toy, tmp_path):
    with pytest.raises(MenderConfigError, match="level 7"):
        Mender(toy, FakeModel([]), tmp_path / "d", level=7)


# ── M07: masking ignores case ──

def test_masking_ignores_case(toy, tmp_path):
    m = engine(toy, tmp_path, [down])
    report = m.report("ACME CORP is shown twice", {"entity": "company:Acme Corp"})
    payload = report["escalation"]["payload"]
    assert "acme corp" not in payload.lower() and "<company>" in payload
    assert "acme corp" not in report["escalation"]["request"].lower()  # what an app's wish list receives


# ── M08 and M09: the AI budget ──

def test_a_running_report_counts_against_the_cap(tmp_path):
    meter = SpendMeter(tmp_path)
    meter.set_cap(1.0)
    meter.start()
    meter.record("step", 1_000_000, 0, (1.5, 0))  # $1.50, not saved yet
    assert meter.over_cap()
    meter.finish()


def test_model_test_is_refused_over_the_cap(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    m.set_spend_cap(0)
    result = m.test_model("app")
    assert result["ok"] is False and "budget" in result["message"]


class Priced:
    def __init__(self, fail=False):
        self.fail, self.last_usage = fail, (1_000_000, 0)

    def complete(self, system, messages):
        if self.fail:
            raise ModelError("down")
        return "{}"


def test_a_fallback_answer_is_charged_at_the_fallback_price(tmp_path):
    meter = SpendMeter(tmp_path)
    chain = CascadeModel([Priced(fail=True), Priced()], ["local", "cloud"])
    meter.start()
    MeteredModel(chain, meter, "fixer", [(0.0, 0.0), (3.0, 15.0)]).complete("s", [{"role": "user", "content": "x"}])
    assert meter.finish()["cost_usd"] == 3.0


# ── M10: builder scope and lifecycle ──

def test_builder_cannot_change_files_outside_the_plan(toy, tmp_path):
    off_plan = {"edits": [{"path": "server.py", "content": "print('not planned')\n"}], "why": "x"}
    m = builder(toy, tmp_path, [REBUILD, PLAN, off_plan, EDITS, {"done": True, "summary": "ok"}])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["status"] == "tested" and "server.py" not in built["trial"]["diff"]
    assert not (toy.root / "server.py").exists()


def test_a_stopped_build_leaves_no_copy_behind(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, down])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["status"] == "planned" and built["build"]["state"] == "stopped"
    assert not (tmp_path / "d" / "worktrees" / report["id"]).exists()


def test_a_build_running_when_the_app_stopped_is_marked_stopped(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN])
    report = m.report("I want a slug helper")
    report["status"] = "building"
    m.store.save(report)
    again = builder(toy, tmp_path, [])
    assert again.get(report["id"])["status"] == "planned"
    assert "restarted" in again.get(report["id"])["build"]["reason"]


# ── M16: health state ──

def test_an_older_health_scan_never_overwrites_a_newer_one(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    gate, calls = threading.Event(), []

    def slow():
        calls.append(1)
        if len(calls) == 1:
            gate.wait(5)
            from mender import Finding
            return [Finding("slow", "old result")]
        return []
    from mender import HealthCheck
    m.adapter.health_checks = [HealthCheck("slow", "", slow)]
    first = threading.Thread(target=m.run_health_checks)
    first.start()
    while not calls:
        pass
    m.run_health_checks()  # newer: no findings
    gate.set()
    first.join()
    assert m.health()["count"] == 0


# ── M17: unexpected errors end the report cleanly ──

@pytest.mark.parametrize("runner", list(RUNNERS))
def test_an_unexpected_error_ends_the_report_as_failed(toy, tmp_path, runner):
    class Broken:
        def complete(self, system, messages):
            raise KeyError("surprise")
    m = Mender(toy, Broken(), tmp_path / "d", runner=RUNNERS[runner]())
    report = m.report("x")
    assert report["status"] == "failed" and "KeyError" in report["error"]
    assert m.get(report["id"])["status"] == "failed"


# ── M12: the app map hides the person's home folder ──

def test_home_folder_names_are_scrubbed():
    assert scrub("see /Users/jane/Developer/app and C:\\Users\\jane\\x") == \
        "see /Users/<user>/Developer/app and C:\\Users\\<user>\\x"


# ── stale undo and report retention ──

def test_undo_stops_when_the_setting_changed_since_and_can_be_forced(toy, tmp_path):
    from test_mender import FAST_ADD
    m = engine(toy, tmp_path, [FAST_ADD])
    report = m.apply(m.report("Too senior is missing")["id"])
    data = json.loads(toy.settings.read_text())
    data["reasons"].append("my own later edit")
    toy.settings.write_text(json.dumps(data))
    with pytest.raises(MenderError, match="Undo stopped: reasons changed after this fix"):
        m.undo(report["id"])
    assert "my own later edit" in toy.settings.read_text()  # nothing was overwritten
    assert m.undo(report["id"], force=True)["status"] == "undone"
    assert "my own later edit" not in toy.settings.read_text() and "too senior" not in toy.settings.read_text()


def test_undo_without_later_changes_needs_no_question(toy, tmp_path):
    from test_mender import FAST_ADD
    m = engine(toy, tmp_path, [FAST_ADD])
    report = m.apply(m.report("Too senior is missing")["id"])
    assert m.undo(report["id"])["status"] == "undone"


def test_reports_older_than_90_days_are_deleted_at_startup(toy, tmp_path):
    m = engine(toy, tmp_path, [])
    old, new = m.store.create("old", {}), m.store.create("new", {})
    old["created"] = "2026-01-01T00:00:00Z"
    m.store.save(old)
    again = engine(toy, tmp_path, [])
    ids = {r["id"] for r in again.store.all()}
    assert new["id"] in ids and old["id"] not in ids


def test_a_build_whose_tests_pass_is_kept_when_the_rounds_run_out(toy, tmp_path):
    """Found in a live check: the tests passed but the model kept editing until the rounds ran out."""
    plan = {**PLAN, "budget": {"usd": 1, "minutes": 5, "rounds": 1}}
    m = builder(toy, tmp_path, [REBUILD, plan, EDITS])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["status"] == "tested" and built["trial"]["passed"] and "test_slug.py" in built["trial"]["diff"]
