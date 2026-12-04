"""Level 4 unlock: signed codes, the checks and warnings before unlocking, and tamper-evident
records of every change. Scripted model only, no AI calls."""
import json
import sys
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mender import FakeModel, Mender, MenderError, mender_router
from mender import ed25519
from mender.sandbox import sandbox_available
from mender.unlock import Records, UnlockError, WARNINGS, issue_code, read_code
from test_mender import FAST_ADD

KEY = bytes(range(32))
PUB = ed25519.public_key(KEY).hex()
ACKS = [w[0] for w in WARNINGS]
PASS = "a long owner passcode"
needs_sandbox = pytest.mark.skipif(not sandbox_available(), reason="level 4 unlock needs the macOS sandbox")


def code(app="ToyApp", days=30, today=None, key=KEY):
    return issue_code(key, app, "Pat Example", days, today)


def make(toy, tmp_path, answers=(), cap=5.0, approve=True, **kw):
    toy.allow_code_changes, toy.allow_unlock = True, True
    m = Mender(toy, FakeModel(list(answers)), tmp_path / "d", unlock_keys=[PUB],
               approve=(lambda step, report: None) if approve else None, **kw)
    m._map_thread.join(10)
    if cap is not None:
        m.set_spend_cap(cap)
    return m


# ── signatures and codes ──

def test_ed25519_matches_the_rfc_8032_test_vectors():
    sk = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    assert ed25519.public_key(sk).hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    sig = ed25519.sign(sk, b"")
    assert sig.hex().startswith("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e0652249015")
    assert ed25519.verify(ed25519.public_key(sk), b"", sig) and not ed25519.verify(ed25519.public_key(sk), b"x", sig)


def test_a_code_works_only_for_its_app_its_owner_and_its_dates():
    good = code()
    assert read_code(good, "ToyApp", [PUB])["holder"] == "Pat Example"
    with pytest.raises(UnlockError, match="for ToyApp, not Other"):
        read_code(good, "Other", [PUB])
    with pytest.raises(UnlockError, match="not issued"):
        read_code(code(key=bytes(32)), "ToyApp", [PUB])
    with pytest.raises(UnlockError, match="ended on"):
        read_code(code(days=1, today=date.today() - timedelta(days=10)), "ToyApp", [PUB])
    body, sig = good.split(".")
    import base64
    payload = json.loads(base64.urlsafe_b64decode(body[3:] + "=" * (-len(body[3:]) % 4)))
    payload["holder"] = "Someone Else"
    forged = "M4-" + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + "." + sig
    with pytest.raises(UnlockError, match="not issued"):
        read_code(forged, "ToyApp", [PUB])


# ── unlocking ──

@needs_sandbox
def test_unlock_raises_the_level_records_it_and_keeps_only_a_passcode_hash(toy, tmp_path):
    m = make(toy, tmp_path)
    assert m.ctx.level == 2 and not m.ctx.builder_on
    status = m.unlock_level4(code(), PASS, ACKS, "I understand")
    assert status["active"]["holder"] == "Pat Example" and m.ctx.level == 4 and m.ctx.builder_on
    m.check_owner(PASS)  # the passcode chosen at unlock is the owner passcode
    with pytest.raises(MenderError, match="owner"):
        m.check_owner("wrong passcode!")
    saved = (tmp_path / "d" / "unlock.json").read_text()
    assert PASS not in saved and "scrypt" not in saved and '"hash"' in saved
    first = m.records.all()[0]
    assert first["event"] == "level 4 unlocked" and first["acks"] == sorted(ACKS) and first["holder"] == "Pat Example"
    again = make(toy, tmp_path)  # survives a restart
    assert again.ctx.level == 4


@needs_sandbox
@pytest.mark.parametrize("change, message", [
    ({"acks": ACKS[:-1]}, "Tick every warning"),
    ({"typed": "ok"}, 'Type "I understand"'),
    ({"passcode": "short"}, "at least 10"),
    ({"code": "M4-nonsense.x"}, "damaged"),
])
def test_unlock_refuses_until_everything_is_done(toy, tmp_path, change, message):
    m = make(toy, tmp_path)
    args = {"code": code(), "passcode": PASS, "acks": ACKS, "typed": "I understand", **change}
    with pytest.raises(MenderError, match=message):
        m.unlock_level4(args["code"], args["passcode"], args["acks"], args["typed"])
    assert m.ctx.level == 2 and not m.records.all()


@needs_sandbox
def test_unlock_needs_a_backup_step_a_budget_and_passing_tests(toy, tmp_path):
    with pytest.raises(MenderError, match="back up its data"):
        make(toy, tmp_path / "a", approve=False).unlock_level4(code(), PASS, ACKS, "I understand")
    with pytest.raises(MenderError, match="monthly AI budget"):
        make(toy, tmp_path / "b", cap=None).unlock_level4(code(), PASS, ACKS, "I understand")
    (toy.root / "tests" / "test_broken.py").write_text("def test_no():\n    assert False\n")
    import subprocess
    subprocess.run(["git", "-C", str(toy.root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(toy.root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "broken"], check=True)
    with pytest.raises(MenderError, match="own tests do not pass"):
        make(toy, tmp_path / "c").unlock_level4(code(), PASS, ACKS, "I understand")


def test_shared_copies_can_never_be_unlocked(toy, tmp_path):
    m = make(toy, tmp_path)
    toy.allow_unlock = False
    with pytest.raises(MenderError, match="never can"):
        m.unlock_level4(code(), PASS, ACKS, "I understand")


@needs_sandbox
def test_lock_puts_the_level_back_and_is_recorded(toy, tmp_path):
    m = make(toy, tmp_path)
    m.unlock_level4(code(), PASS, ACKS, "I understand")
    m.lock_level4(PASS)
    assert m.ctx.level == 2 and not m.ctx.builder_on
    assert [r["event"] for r in m.records.all()] == ["level 4 unlocked", "level 4 locked"]


@needs_sandbox
def test_an_expired_unlock_stops_working_by_itself(toy, tmp_path):
    m = make(toy, tmp_path)
    old = code(days=1, today=date.today() - timedelta(days=5))
    payload = read_code(code(), "ToyApp", [PUB])
    m.unlock.save(old, payload, PASS, ACKS)
    assert make(toy, tmp_path).ctx.level == 2


# ── records ──

def test_every_change_is_recorded_and_the_chain_shows_any_edit(toy, tmp_path):
    m = make(toy, tmp_path, [FAST_ADD])
    report = m.apply(m.report("Too senior is missing")["id"])
    m.undo(report["id"])
    events = [r["event"] for r in m.records.all()]
    assert events == ["applied", "undone"] and m.records.verify()["ok"]
    path = tmp_path / "d" / "records.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0].replace("applied", "applied!"), lines[1]]) + "\n")
    check = m.records.verify()
    assert check["ok"] is False and check["broken_at"] == 2
    path.write_text(lines[1] + "\n")  # a deleted first line shows too
    assert m.records.verify()["ok"] is False


def test_unlock_api_and_records_export(toy, tmp_path):
    m = make(toy, tmp_path)
    app = FastAPI()
    app.include_router(mender_router(m))
    client = TestClient(app)
    status = client.get("/mender/unlock", headers={"X-Mender": "1"}).json()
    assert status["available"] and status["active"] is None and len(status["warnings"]) == len(WARNINGS)
    bad = client.post("/mender/unlock", json={"code": code(), "passcode": PASS, "acks": [], "typed": ""},
                      headers={"X-Mender": "1"})
    assert bad.status_code == 400 and "Tick every warning" in bad.json()["detail"]
    rec = client.get("/mender/records", headers={"X-Mender": "1"}).json()
    assert rec["check"]["ok"] and rec["records"] == []
    assert client.get("/mender/info").json()["can_unlock"] is True


def test_cli_makes_a_key_and_issues_a_code(tmp_path, capsys):
    from mender.unlock import _cli
    key = tmp_path / "owner.key"
    assert _cli(["keygen", "--out", str(key)]) == 0
    pub = capsys.readouterr().out.strip()
    assert oct(key.stat().st_mode)[-3:] == "600" and _cli(["keygen", "--out", str(key)]) == 1  # never replaced
    capsys.readouterr()
    assert _cli(["issue", "--key", str(key), "--app", "ToyApp", "--holder", "Pat", "--days", "30"]) == 0
    issued = capsys.readouterr().out.strip()
    assert read_code(issued, "ToyApp", [pub])["holder"] == "Pat"
