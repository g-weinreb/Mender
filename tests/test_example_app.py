"""The example notes app: a settings fix, a looks fix, a data fix and a health check, with a
scripted model (no AI calls)."""
import json
import shutil
from pathlib import Path

import pytest

from mender import COSMETIC, FIXES, FakeModel, Mender, MenderError
from mender.runner import RUNNERS

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "notes_app"


@pytest.fixture
def notes(tmp_path):
    from examples.notes_app.defaults import DEFAULT_NOTES, DEFAULT_SETTINGS
    from examples.notes_app.mender_adapter import build_adapter
    root = tmp_path / "notes_app"
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("data", "__pycache__"))
    notes_file, settings_file = tmp_path / "notes.json", tmp_path / "settings.json"
    notes_file.write_text(json.dumps(DEFAULT_NOTES))
    settings_file.write_text(json.dumps(DEFAULT_SETTINGS))
    adapter = build_adapter(notes_file, settings_file, root, DEFAULT_SETTINGS)
    adapter.files = (notes_file, settings_file)
    return adapter


def mender(adapter, tmp_path, answers, runner="plain", level=FIXES):
    m = Mender(adapter, FakeModel(answers), tmp_path / ".mender", runner=RUNNERS[runner](), level=level)
    m._map_thread.join(10)
    return m


def fast(action, params, kind="settings", level=1):
    return {"done": True, "kind": kind, "level": level, "confidence": "high", "summary": "x", "reason": "x",
            "evidence": [], "answer": "", "proposal": {"action": action, "params": params, "explanation": "x"}}


def read(path):
    return json.loads(Path(path).read_text())


@pytest.mark.parametrize("runner", list(RUNNERS))
def test_settings_fix_in_one_call_and_undo(notes, tmp_path, runner):
    m = mender(notes, tmp_path, [{"tool": "data.settings", "args": {}}, fast("add_tag", {"tag": "Travel"})], runner)
    report = m.report("my travel notes should be allowed")
    assert report["status"] == "proposed" and report["verification"]["summary"] == 'Allow the tag "Travel"'
    m.apply(report["id"])
    assert "travel" in read(notes.files[1])["tags"]
    m.undo(report["id"])
    assert read(notes.files[1])["tags"] == ["home", "work"]


def test_health_check_fix_needs_no_ai(notes, tmp_path):
    m = mender(notes, tmp_path, [])
    found = m.run_health_checks()["findings"]
    assert {f["entity"] for f in found} == {"tag:reading", "tag:health"}
    report = m.fix_finding(found[0]["id"])
    m.apply(report["id"])
    assert report["via"] == "rules" and m.ctx.model.calls == []
    assert m.run_health_checks()["count"] == 1


def test_data_fix_needs_level_three_and_its_pre_check(notes, tmp_path):
    m = mender(notes, tmp_path, [fast("restore_note", {"note_id": 3}, "data_fix", 3)])
    report = m.report("my dentist note disappeared", {"entity": "note:3"})
    assert report["status"] == "proposed"
    m.apply(report["id"])
    assert not next(n for n in read(notes.files[0])["notes"] if n["id"] == 3)["archived"]
    again = mender(notes, tmp_path / "b", [fast("restore_note", {"note_id": 3}, "data_fix", 3)])
    with pytest.raises(MenderError, match="that note is not archived"):
        again.apply(again.report("x")["id"])
    shared = mender(notes, tmp_path / "c", [fast("restore_note", {"note_id": 3}, "data_fix", 3)] * 2, level=COSMETIC)
    assert shared.report("x")["status"] == "escalated"  # a shared copy at level 2 never edits records


def test_reset_and_history_and_masking(notes, tmp_path):
    m = mender(notes, tmp_path, [fast("set_theme", {"theme": "dark"}, "cosmetic", 2),
                                 {"done": True, "kind": "rebuild", "level": 4, "confidence": "high", "proposal": None,
                                  "reason": "Groceries needs a new screen", "evidence": []}])
    m.apply(m.report("dark please")["id"])
    assert read(notes.files[1])["theme"] == "dark"
    m.reset_rules()
    assert read(notes.files[1])["theme"] == "light"
    assert [h["event"] for h in m.history()] == ["applied", "rules reset"]
    esc = m.report("add a calendar", {"entity": "note:1"})["escalation"]
    assert "Groceries" not in esc["payload"] and "<title>" in esc["payload"]
