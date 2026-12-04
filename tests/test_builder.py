"""Level 4: the supervised builder, with a scripted model on the toy app (no AI calls)."""
import sys
import time
import urllib.request

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mender import FakeModel, Mender, MenderError, mender_router
from mender.runner import RUNNERS

OWNER = "correct horse"
REBUILD = {"done": True, "kind": "rebuild", "level": 4, "confidence": "high", "summary": "Add a slug helper",
           "reason": "a new function", "proposal": None}
PLAN = {"summary": "A slugify helper with a test", "files": ["app.py", "tests/test_slug.py"],
        "steps": ["add slugify to app.py", "add a test"], "tests": ["slugify('A B') is 'a-b'"],
        "risks": [], "budget": {"usd": 1, "minutes": 5, "rounds": 3}}
READ = {"tool": "read_file", "args": {"path": "app.py"}}
EDITS = {"edits": [
    {"path": "app.py", "find": "def same_company(a, b):",
     "replace": "def slugify(s):\n    return s.strip().lower().replace(' ', '-')\n\n\ndef same_company(a, b):"},
    {"path": "tests/test_slug.py", "content": "from app import slugify\n\n\ndef test_slug():\n    assert slugify('A B') == 'a-b'\n"}],
    "why": "add the helper and its test"}
DONE = {"done": True, "summary": "slugify added"}


def builder(toy, tmp_path, answers, runner="plain", **kw):
    toy.allow_code_changes = True
    m = Mender(toy, FakeModel(answers), tmp_path / "d", runner=RUNNERS[runner](), level=4,
               owner_passcode=OWNER, **kw)
    m._map_thread.join(10)
    return m


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_plan_then_build_review_merge_and_undo(toy, tmp_path, runner):
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, EDITS, DONE], runner)
    report = m.report("I want a slug helper")
    assert report["status"] == "planned" and report["plan"]["budget"] == {"usd": 1.0, "minutes": 5.0, "rounds": 3}
    assert "slugify" not in (toy.root / "app.py").read_text()  # nothing before "Build it"
    built = m.build(report["id"], OWNER, wait=True)
    assert built["status"] == "tested" and built["build"]["state"] == "done"
    assert built["trial"]["passed"] and "test_slug.py" in built["trial"]["diff"]
    assert "slugify" not in (toy.root / "app.py").read_text()  # still only on the copy
    with pytest.raises(MenderError, match="owner"):
        m.apply(report["id"])  # merging a build needs the passcode
    merged = m.apply(report["id"], OWNER)
    assert merged["status"] == "applied" and "slugify" in (toy.root / "app.py").read_text()
    m.undo(report["id"])
    assert "slugify" not in (toy.root / "app.py").read_text()


def test_builder_is_off_without_a_passcode_or_level_four(toy, tmp_path):
    toy.allow_code_changes = True
    m = Mender(toy, FakeModel([]), tmp_path / "d", level=4)
    assert m.ctx.builder_on is False
    with pytest.raises(MenderError, match="builder is off"):
        m.check_owner("x")
    m3 = Mender(toy, FakeModel([]), tmp_path / "e", level=3, owner_passcode=OWNER)
    assert m3.ctx.builder_on is False


def test_wrong_passcode_is_refused(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN])
    report = m.report("I want a slug helper")
    with pytest.raises(MenderError, match="owner passcode"):
        m.build(report["id"], "guess", wait=True)
    assert m.get(report["id"])["status"] == "planned"


def test_round_budget_stops_a_build_that_never_passes(toy, tmp_path):
    failing = {"edits": [{"path": "tests/test_never.py", "content": "def test_no():\n    assert False\n"}]}
    m = builder(toy, tmp_path, [REBUILD, {**PLAN, "budget": {"usd": 1, "minutes": 5, "rounds": 2}},
                                failing, DONE, {"tool": "list_files", "args": {}}, {"edits": []}])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["build"]["state"] == "stopped" and "round budget" in built["build"]["reason"]
    assert built["status"] == "planned"  # can be tried again, nothing merged


def test_cost_budget_stops_a_build(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, READ, READ], app_price=(100000.0, 100000.0))
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["build"]["state"] == "stopped" and "cost budget" in built["build"]["reason"]


def test_edits_to_secrets_or_data_are_skipped(toy, tmp_path):
    bad = {"edits": [{"path": ".env", "find": "API_KEY", "replace": "X"},
                     {"path": "data/settings.json", "content": "{}"},
                     {"path": "../outside.py", "content": "x = 1"}]}
    m = builder(toy, tmp_path, [REBUILD, PLAN, bad, EDITS, DONE])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["status"] == "tested"
    log = " ".join(l["text"] for l in built["build"]["log"])
    assert "3 skipped" in log and ".env" not in built["trial"]["diff"] and "outside.py" not in built["trial"]["diff"]


def test_owner_can_stop_a_running_build(toy, tmp_path):
    m = builder(toy, tmp_path, [])
    def stop_then_read(system, messages):
        m._builds[report["id"]].stop_requested = True
        return READ
    m.ctx.model = FakeModel([REBUILD, PLAN, stop_then_read, READ])
    report = m.report("I want a slug helper")
    built = m.build(report["id"], OWNER, wait=True)
    assert built["build"]["state"] == "stopped" and "Stopped by the owner" in built["build"]["reason"]


def test_second_opinion_and_preview(toy, tmp_path):
    toy.preview = lambda port, data: ([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"], {})
    review = {"verdict": "looks good", "findings": [{"severity": "low", "file": "app.py", "text": "Fine."}]}
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, EDITS, DONE, review])
    report = m.report("I want a slug helper")
    m.build(report["id"], OWNER, wait=True)
    assert m.second_opinion(report["id"], OWNER)["review"]["verdict"] == "looks good"
    url = m.start_preview(report["id"], OWNER)["preview"]["url"]
    for _ in range(50):
        try:
            if urllib.request.urlopen(url + "app.py", timeout=1).status == 200:
                break
        except OSError:
            time.sleep(0.1)
    body = urllib.request.urlopen(url + "app.py", timeout=2).read().decode()
    assert "slugify" in body  # the preview serves the build's copy
    m.stop_preview(report["id"], OWNER)
    assert "preview" not in m.get(report["id"])


def test_build_api_needs_the_owner_header(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, EDITS, DONE])
    app = FastAPI()
    app.include_router(mender_router(m))
    client = TestClient(app)
    h = {"X-Mender": "1"}
    report = client.post("/mender/reports", json={"text": "I want a slug helper"}, headers=h).json()
    assert report["status"] == "planned" and client.get("/mender/info").json()["builder"] is True
    assert client.post(f"/mender/reports/{report['id']}/build", headers=h).status_code == 400
    started = client.post(f"/mender/reports/{report['id']}/build", headers={**h, "X-Mender-Owner": OWNER}).json()
    assert started["status"] in {"building", "tested"}
    for _ in range(100):
        if m.get(report["id"])["status"] == "tested":
            break
        time.sleep(0.1)
    assert m.get(report["id"])["status"] == "tested"


def test_lowering_the_level_after_a_build_blocks_the_merge(toy, tmp_path):
    m = builder(toy, tmp_path, [REBUILD, PLAN, READ, EDITS, DONE])
    report = m.report("I want a slug helper")
    m.build(report["id"], OWNER, wait=True)
    m.ctx.level = 3
    with pytest.raises(MenderError, match="builder is off"):
        m.apply(report["id"], OWNER)
    assert "slugify" not in (toy.root / "app.py").read_text()
