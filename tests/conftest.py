import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mender import Action, Adapter, DataTool, Param  # noqa: E402

APP_PY = '''def same_company(a, b):
    return a.strip().lower() == b.strip().lower()
'''
APP_TEST = '''from app import same_company


def test_exact():
    assert same_company("Acme", "acme")
'''


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def toy(tmp_path):
    """A tiny app: git repo with code and tests, a secret .env, and a settings.json data file."""
    root = tmp_path / "toyapp"
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text(APP_PY)
    (root / "tests" / "test_app.py").write_text(APP_TEST)
    (root / "tests" / "conftest.py").write_text("import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n")
    (root / ".env").write_text("API_KEY=sk-secret-value\n")
    (root / "server.log").write_text("started\nERROR something broke\n")
    (root / ".gitignore").write_text(".env\ndata/\n")
    data = root / "data"
    data.mkdir()
    settings = data / "settings.json"
    settings.write_text(json.dumps({"reasons": ["wrong domain", "contract"]}))
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")

    load = lambda: json.loads(settings.read_text())
    save = lambda d: settings.write_text(json.dumps(d))

    def add_reason(params):
        d = load()
        d["reasons"].append(params["reason"])
        save(d)
        return {"reasons": d["reasons"]}

    from mender import Finding, HealthCheck

    def missing_reason():
        if "too senior" in load()["reasons"]:
            return []
        return [Finding("reasons", 'The dismiss reason "too senior" is missing', entity="reason:too senior",
                        fix={"action": "add_reason", "params": {"reason": "too senior"}})]

    defaults = {"reasons": ["wrong domain", "contract"]}
    adapter = Adapter(
        name="ToyApp", root=root, description="A toy app with dismiss reasons.",
        readable=["."], denied=["data"], log_files=["server.log"],
        data_tools=[DataTool("settings", "The current settings.", {}, lambda: load())],
        actions=[Action("add_reason", "Add a dismiss reason.", {"reason": Param("string", "the reason")},
                        apply=add_reason, snapshot=lambda p: load(), undo=lambda snap: save(snap),
                        describe=lambda p: f'Add the dismiss reason "{p["reason"]}"')],
        check=lambda problem: "too senior" in load()["reasons"],
        test_command=[sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        health_checks=[HealthCheck("reasons", "Every expected dismiss reason exists", missing_reason)],
        context={"company": lambda item: {"company": item, "note": "seen in the inbox"}},
        pii_fields={"company"},
        reset_rules=Action("reset_rules", "Put the reasons back to the defaults.", {}, apply=lambda p: save(dict(defaults)),
                           snapshot=lambda p: load(), undo=lambda snap: save(snap),
                           describe=lambda p: "Dismiss reasons back to the defaults"),
    )
    adapter.settings = settings  # for assertions
    return adapter
