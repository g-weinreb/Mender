"""Level 4 unlock: signed codes, the checks and warnings before unlocking, and full records.

Who gets level 4 is the app owner's choice, with full records kept for every change:

- Unlock codes. The owner keeps an Ed25519 private key on their own machine and signs a code per person
  (`python -m mender.unlock issue --app Notes --holder "Name" --days 90`). Each app ships only the public
  key (Mender(unlock_keys=[...])). A code names the app, the person, an id and an end date; a code for
  another app, an expired code, or a changed code is refused.
- Before unlocking, plain code checks that the copy can be trusted with code changes: the adapter allows
  it (never a shared or hosted copy), it is a git copy, its own tests pass, the app backs up its data before
  changes, the macOS sandbox is there, a monthly AI budget is set, and an owner passcode is chosen. Then
  every warning is ticked and "I understand" typed.
- Records. Every change on the copy, and every level 4 step, is appended to records.jsonl in Mender's
  folder: who (the code's holder and id), what, when, cost, the commit merged. Each line holds the
  SHA-256 of the line before, so an edited or deleted line shows (verify()). The person can export them.
  Nothing is sent anywhere.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import ed25519

CODE_PREFIX = "M4-"
WARNINGS_VERSION = "2026-12-01"
WARNINGS = [
    ("code", "A build changes {app}'s program code. It can break {app}, even when the tests pass."),
    ("review", "You review every change and you alone decide to merge it. You merge at your own risk; this is "
               "not tech support."),
    ("restore", "Your data is zipped before every merge, and Safe restore can always put the code back to the "
                "official release. That also removes your builds (they are kept only as a restore point)."),
    ("updates", "A later official update of {app} may clash with your builds."),
    ("cost", "Each build calls an AI and costs money (often $0.20 to $1.00), within the monthly budget you set."),
    ("records", "Every unlock, plan, build, review, merge and undo on this copy is recorded, with your name from "
                "the unlock code. The records stay on this computer."),
]
TYPED = "I understand"
MIN_PASSCODE = 10


class UnlockError(ValueError):
    """A plain reason the unlock cannot go ahead."""


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ── codes ──

def issue_code(private_key: bytes, app: str, holder: str, days: int = 90, today: date | None = None) -> str:
    today = today or date.today()
    payload = {"v": 1, "app": app, "holder": holder.strip(), "id": secrets.token_hex(4), "level": 4,
               "issued": today.isoformat(), "expires": (today + timedelta(days=int(days))).isoformat()}
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return CODE_PREFIX + _b64e(body) + "." + _b64e(ed25519.sign(private_key, body))


def read_code(code: str, app: str, public_keys: list[str], today: date | None = None) -> dict:
    """The code's payload when it is genuine, for this app, and not expired; UnlockError otherwise."""
    code = (code or "").strip()
    if not code.startswith(CODE_PREFIX) or "." not in code:
        raise UnlockError("That is not an unlock code.")
    if not public_keys:
        raise UnlockError("This copy has no unlock key, so it cannot be unlocked.")
    body_text, sig_text = code[len(CODE_PREFIX):].split(".", 1)
    try:
        body, sig = _b64d(body_text), _b64d(sig_text)
        payload = json.loads(body)
    except (ValueError, TypeError):
        raise UnlockError("That unlock code is damaged; copy it again.") from None
    if not any(ed25519.verify(bytes.fromhex(k), body, sig) for k in public_keys):
        raise UnlockError("That unlock code was not issued for this app's owner.")
    if payload.get("app") != app or payload.get("level") != 4:
        raise UnlockError(f"That unlock code is for {payload.get('app')}, not {app}.")
    if (today or date.today()).isoformat() > str(payload.get("expires")):
        raise UnlockError(f"That unlock code ended on {payload.get('expires')}. Ask for a new one.")
    return payload


# ── passcode (only a salted scrypt hash is stored) ──

def _hash(passcode: str, salt: bytes) -> str:
    return hashlib.scrypt(passcode.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1).hex()


def hash_passcode(passcode: str) -> dict:
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "hash": _hash(passcode, salt)}


def check_passcode(passcode: str, stored: dict) -> bool:
    try:
        return hmac.compare_digest(_hash(passcode, bytes.fromhex(stored["salt"])), stored["hash"])
    except (KeyError, ValueError):
        return False


# ── records: append-only, each line chained to the one before ──

class Records:
    def __init__(self, folder: Path):
        self.path = Path(folder) / "records.jsonl"
        self._lock = threading.Lock()

    def _last_hash(self) -> str:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return "0" * 64
        return hashlib.sha256(lines[-1].encode()).hexdigest() if lines else "0" * 64

    def add(self, event: str, **fields) -> dict:
        with self._lock:
            entry = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event,
                     **{k: v for k, v in fields.items() if v not in (None, "")}, "prev": self._last_hash()}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return entry

    def all(self) -> list[dict]:
        try:
            return [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line]
        except OSError:
            return []

    def verify(self) -> dict:
        """{"ok": True} when every line links to the one before; else where the chain breaks."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return {"ok": True, "count": 0}
        prev = "0" * 64
        for n, line in enumerate(lines, 1):
            try:
                entry = json.loads(line)
            except ValueError:
                return {"ok": False, "count": len(lines), "broken_at": n, "reason": "a line is not readable"}
            if entry.get("prev") != prev:
                return {"ok": False, "count": len(lines), "broken_at": n,
                        "reason": "a line before this one was changed or removed"}
            prev = hashlib.sha256(line.encode()).hexdigest()
        return {"ok": True, "count": len(lines)}


# ── the unlock itself ──

class Unlock:
    def __init__(self, folder: Path, app: str, public_keys: list[str] | None):
        self.path = Path(folder) / "unlock.json"
        self.app, self.public_keys = app, [k for k in (public_keys or []) if k]

    def state(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if data.get("app") == self.app else None

    def active(self, today: date | None = None) -> dict | None:
        """The unlock in force: present, still within its code's dates, and its code still genuine."""
        data = self.state()
        if not data:
            return None
        try:
            read_code(data["code"], self.app, self.public_keys, today)
        except (UnlockError, KeyError):
            return None
        return data

    def warnings(self) -> list[dict]:
        return [{"id": i, "text": t.format(app=self.app)} for i, t in WARNINGS]

    def save(self, code: str, payload: dict, passcode: str, acks: list[str]) -> dict:
        data = {"app": self.app, "code": code, "holder": payload["holder"], "code_id": payload["id"],
                "expires": payload["expires"], "unlocked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "passcode": hash_passcode(passcode), "warnings_version": WARNINGS_VERSION, "acks": sorted(acks)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        return data

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


# ── command line for the app owner: make a key, issue codes ──

def _cli(argv: list[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python -m mender.unlock", description="Level 4 unlock codes.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("keygen", help="make the signing key; prints the public key to give each app")
    k.add_argument("--out", required=True, help="file for the PRIVATE key (kept only on your machine, mode 600)")
    i = sub.add_parser("issue", help="issue an unlock code for one person")
    i.add_argument("--key", required=True, help="the private key file from keygen")
    i.add_argument("--app", required=True)
    i.add_argument("--holder", required=True, help="the person's name, written into their records")
    i.add_argument("--days", type=int, default=90)
    p = sub.add_parser("pub", help="print the public key of a private key file")
    p.add_argument("--key", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "keygen":
        out = Path(args.out).expanduser()
        if out.exists():
            print(f"{out} already exists; not replaced.", file=sys.stderr)
            return 1
        secret = secrets.token_bytes(32)
        out.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secret.hex() + "\n")
        print(ed25519.public_key(secret).hex())
        return 0
    secret = bytes.fromhex(Path(args.key).expanduser().read_text().strip())
    if args.cmd == "pub":
        print(ed25519.public_key(secret).hex())
        return 0
    print(issue_code(secret, args.app, args.holder, args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
