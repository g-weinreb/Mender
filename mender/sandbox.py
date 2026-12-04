"""Code changes, tried on a separate git copy and merged only when the person clicks Apply.

Nothing here runs until the person asks for it:
- try_change(): new branch mender/<report id> in a git worktree beside the app (never the running
  copy). The edits are checked and applied in that copy, the app's own test command runs there,
  and only the changed files are committed. The tested commit is recorded.
- merge(): merge that exact tested commit into the app's current branch (refused if the app has
  uncommitted work or the branch moved since the test), after the adapter's before_code_apply hook.
  A merge that fails is backed out, so the app is never left half merged.
- revert(): undo the merge with git revert (backed out the same way if it cannot apply).

Commands are fixed lists, never a shell string. Git runs with hooks turned off. The only other program
is the adapter's own test command (and its preview), and code the AI wrote runs inside it, so both run
contained (see contained_env and contained_command): a stripped environment with no keys, and on macOS
the system sandbox with no network, no writes outside the copy and its temp folder, and no reads of the
app's private folders or the person's keys.
"""
from __future__ import annotations

import dataclasses
import os
import platform
import shutil
import subprocess
import threading
from pathlib import Path

from .adapter import Adapter
from .files import AccessDenied, FileAccess

TEST_TIMEOUT_SECONDS = 900
OUTPUT_TAIL = 4000
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
# The environment a contained run keeps from the app's own (everything else, keys included, is dropped).
KEEP_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM")
# Never readable by contained code (relative to the home folder), on top of the adapter's private_dirs.
HOME_PRIVATE = (".ssh", ".aws", ".gnupg", ".config", ".netrc", ".docker", ".kube", ".azure", ".claude",
                "Library/Keychains", "Library/Application Support", "Library/Mail", "Library/Messages",
                "Library/CloudStorage", "Documents", "Desktop", "Downloads")


class SandboxError(RuntimeError):
    pass


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
                            capture_output=True, text=True, timeout=120)
    if check and result.returncode != 0:
        raise SandboxError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[:400]}")
    return result


def _in_test_dirs(adapter: Adapter, relative: str) -> bool:
    rel = Path(os.path.normpath(relative)).as_posix()
    return any(rel.startswith(d.strip("/") + "/") for d in adapter.test_dirs)


def check_edits(adapter: Adapter, edits: list[dict], new_test: dict | None = None) -> list[str]:
    """Problems with a proposed code change, before anything is written. Each edit replaces one
    exact block of text ("find") that must appear exactly once in a readable file. Pass the adapter of
    the copy (root = the worktree) to check against exactly what will be changed."""
    files, errors = FileAccess(adapter), []
    if not adapter.allow_code_changes:
        return ["this app does not allow code changes from Mender"]
    if not edits:
        errors.append("the change has no edits")
    for n, edit in enumerate(edits or [], 1):
        if not isinstance(edit, dict):
            errors.append(f"edit {n}: not an edit")
            continue
        path, find = str(edit.get("path") or ""), edit.get("find")
        if not isinstance(find, str) or not find or not isinstance(edit.get("replace"), str):
            errors.append(f"edit {n}: find and replace must be text")
            continue
        try:
            target = files.resolve(path)
        except AccessDenied as exc:
            errors.append(f"edit {n}: {exc}")
            continue
        if not target.is_file():
            errors.append(f"edit {n}: {path} does not exist")
            continue
        count = target.read_text(encoding="utf-8", errors="replace").count(find)
        if count != 1:
            errors.append(f"edit {n}: the text to replace appears {count} times in {path}, it must appear once")
    if new_test:
        path = str(new_test.get("path") or "")
        if not _in_test_dirs(adapter, path):
            errors.append(f"new test {path} must be inside {', '.join(adapter.test_dirs)}")
        try:
            target = files.resolve(path)
            if target.exists():
                errors.append(f"new test {path} already exists")
        except AccessDenied as exc:
            errors.append(f"new test: {exc}")
        if not str(new_test.get("content") or "").strip():
            errors.append("new test is empty")
    return errors


# ── containment for code the AI wrote ──

def _real(path: Path | str) -> str:
    return os.path.realpath(str(path))


def sandbox_available() -> bool:
    return platform.system() == "Darwin" and os.path.exists(SANDBOX_EXEC)


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _subpaths(paths) -> str:
    return " ".join(f"(subpath {_quote(p)})" for p in sorted(set(paths)))


def sandbox_profile(adapter: Adapter, workdir: Path, tmp: Path, listen_port: int | None = None) -> str:
    """A macOS sandbox profile: no network (except listening on the preview port), no keychain, no
    writes outside the copy and its temp folder, no reads of the person's private folders or the app's
    private data and .env. Later rules win, so the copy itself stays readable wherever it lives."""
    home = Path.home()
    app_private = [_real(adapter.root / p) for p in adapter.private_dirs] + [_real(adapter.root / ".env")]
    copy = [_real(workdir), _real(tmp)]
    lines = ["(version 1)", "(allow default)",
             "(deny network*)", "(allow network* (remote unix-socket))",
             '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd"))',
             f"(deny file-read* {_subpaths(_real(home / p) for p in HOME_PRIVATE)})",
             f"(allow file-read* {_subpaths([_real(adapter.root)])})",  # the app's code and its .venv
             f"(deny file-read* {_subpaths(app_private)})",
             f"(allow file-read* {_subpaths(copy)})",
             "(deny file-write*)",
             f'(allow file-write* {_subpaths(copy)} (subpath "/dev"))']
    if listen_port:
        lines.append(f'(allow network-bind (local ip "localhost:{int(listen_port)}"))')
        lines.append(f'(allow network-inbound (local ip "localhost:{int(listen_port)}"))')
    return "\n".join(lines)


def contained_env(adapter: Adapter, tmp: Path, extra: dict | None = None) -> dict:
    """A stripped environment: no keys or tokens from the app's own, home and temp in the copy's temp."""
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update({"HOME": str(tmp), "TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp),
                "PYTHONDONTWRITEBYTECODE": "1", "MENDER_SANDBOX": "1"})
    env.update({k: str(v) for k, v in (adapter.test_env or {}).items()})
    env.update({k: str(v) for k, v in (extra or {}).items()})
    return env


def contained_command(adapter: Adapter, command: list[str], workdir: Path, tmp: Path,
                      listen_port: int | None = None) -> tuple[list[str], bool]:
    """The command wrapped in the macOS sandbox when the adapter asks for it and it is available.
    Returns (command, contained)."""
    mode = adapter.sandbox
    if mode == "off":
        return command, False
    if not sandbox_available():
        if mode == "macos":
            raise SandboxError("the adapter requires the macOS sandbox, which is not available here")
        return command, False
    return [SANDBOX_EXEC, "-p", sandbox_profile(adapter, workdir, tmp, listen_port), *command], True


class CodeSandbox:
    def __init__(self, adapter: Adapter, worktrees: Path):
        self.adapter = adapter
        self.worktrees = Path(worktrees)
        self._lock = threading.RLock()  # one change to the app's checkout at a time

    def _require_git(self) -> None:
        if shutil.which("git") is None:
            raise SandboxError("git is not installed, so code changes cannot be tried safely")
        if _git(self.adapter.root, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
            raise SandboxError("this app is not a git checkout, so code changes cannot be tried safely")

    def _command(self, workdir: Path) -> list[str]:
        cmd = list(self.adapter.test_command or [])
        if not cmd:
            raise SandboxError("this app has no test command, so a code change cannot be checked")
        first = Path(cmd[0])
        if not first.is_absolute() and (self.adapter.root / first).exists() and not (workdir / first).exists():
            cmd[0] = str(self.adapter.root / first)  # e.g. the app's .venv, which a worktree does not copy
        return cmd

    def copy_adapter(self, workdir: Path) -> Adapter:
        return dataclasses.replace(self.adapter, root=workdir)

    def tmp_for(self, workdir: Path) -> Path:
        tmp = workdir.parent / f"{workdir.name}.tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        return tmp

    def start_copy(self, report_id: str) -> Path:
        """A fresh git worktree on branch mender/<report id>, from the app's current commit."""
        with self._lock:
            self._require_git()
            branch = f"mender/{report_id}"
            workdir = self.worktrees / report_id
            if workdir.exists():
                _git(self.adapter.root, "worktree", "remove", "--force", str(workdir), check=False)
            _git(self.adapter.root, "branch", "-D", branch, check=False)
            self.worktrees.mkdir(parents=True, exist_ok=True)
            _git(self.adapter.root, "worktree", "add", "-b", branch, str(workdir), "HEAD")
            return workdir

    def run_tests(self, workdir: Path) -> tuple[bool, str]:
        """The app's own test command, in the copy, contained."""
        tmp = self.tmp_for(workdir)
        command, contained = contained_command(self.adapter, self._command(workdir), workdir, tmp)
        try:
            run = subprocess.run(command, cwd=workdir, capture_output=True, text=True,
                                 timeout=TEST_TIMEOUT_SECONDS, env=contained_env(self.adapter, tmp))
            note = "" if contained else "[not sandboxed: stripped environment only]\n"
            return run.returncode == 0, note + (run.stdout + run.stderr)[-OUTPUT_TAIL:]
        except subprocess.TimeoutExpired:
            return False, f"tests did not finish within {TEST_TIMEOUT_SECONDS} seconds"

    def commit_copy(self, report_id: str, workdir: Path, message: str, passed: bool, output: str,
                    paths: list[str] | None = None) -> dict:
        """Commits only the given paths (the files the change wrote), never what the tests left behind."""
        if paths:
            _git(workdir, "add", "--", *sorted(set(paths)))
        _git(workdir, "-c", "user.name=Mender", "-c", "user.email=mender@localhost", "commit", "-q",
             "--allow-empty", "-m", message)
        base = _git(workdir, "rev-parse", "HEAD~1").stdout.strip()
        tested = _git(workdir, "rev-parse", "HEAD").stdout.strip()
        stat = _git(workdir, "diff", "--stat", base, tested).stdout.strip()
        diff = _git(workdir, "diff", base, tested).stdout
        return {"branch": f"mender/{report_id}", "worktree": str(workdir), "passed": passed, "output": output,
                "base": base, "commit": tested, "diffstat": stat, "diff": diff[:60000]}

    def try_change(self, report_id: str, edits: list[dict], new_test: dict | None, message: str) -> dict:
        workdir = self.start_copy(report_id)
        copy = self.copy_adapter(workdir)
        errors = check_edits(copy, edits, new_test)  # checked on the copy itself, the exact base changed
        if errors:
            self.cleanup(report_id, delete_branch=True)
            raise SandboxError("; ".join(errors))
        files, written = FileAccess(copy), []
        for edit in edits:
            target = files.resolve(edit["path"])
            text = target.read_text(encoding="utf-8")
            target.write_text(text.replace(edit["find"], edit["replace"], 1), encoding="utf-8")
            written.append(target.relative_to(copy.root).as_posix())
        if new_test:
            target = files.resolve(new_test["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(new_test["content"], encoding="utf-8")
            written.append(target.relative_to(copy.root).as_posix())
        passed, output = self.run_tests(workdir)
        return self.commit_copy(report_id, workdir, message, passed, output, paths=written)

    def merge(self, report_id: str, tested_commit: str | None = None) -> str:
        with self._lock:
            self._require_git()
            root = self.adapter.root
            if _git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip():
                raise SandboxError("the app has uncommitted changes; commit or set them aside first")
            branch = f"mender/{report_id}"
            head = _git(root, "rev-parse", "--verify", branch, check=False)
            if head.returncode != 0:
                raise SandboxError("there is no tried change to apply; try it first")
            if tested_commit and head.stdout.strip() != tested_commit:
                raise SandboxError("the change was modified after it was tested; try it again")
            result = _git(root, "-c", "user.name=Mender", "-c", "user.email=mender@localhost",
                          "merge", "--no-ff", "-m", f"Mender: apply fix for report {report_id}",
                          tested_commit or branch, check=False)
            if result.returncode != 0:
                _git(root, "merge", "--abort", check=False)
                raise SandboxError("the change no longer merges cleanly with the app, so nothing was changed: "
                                   + (result.stderr or result.stdout).strip()[:300])
            merged = _git(root, "rev-parse", "HEAD").stdout.strip()
            self.cleanup(report_id)
            return merged

    def revert(self, merge_commit: str) -> str:
        with self._lock:
            self._require_git()
            root = self.adapter.root
            if _git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip():
                raise SandboxError("the app has uncommitted changes; commit or set them aside first")
            result = _git(root, "-c", "user.name=Mender", "-c", "user.email=mender@localhost",
                          "revert", "-m", "1", "--no-edit", merge_commit, check=False)
            if result.returncode != 0:
                _git(root, "revert", "--abort", check=False)
                raise SandboxError("later changes touch the same lines, so this cannot be undone automatically; "
                                   "nothing was changed. Undo it by hand or with a coding tool.")
            return _git(root, "rev-parse", "HEAD").stdout.strip()

    def cleanup(self, report_id: str, delete_branch: bool = False) -> None:
        with self._lock:
            workdir = self.worktrees / report_id
            if workdir.exists():
                _git(self.adapter.root, "worktree", "remove", "--force", str(workdir), check=False)
            shutil.rmtree(self.worktrees / f"{report_id}.tmp", ignore_errors=True)
            if delete_branch:
                _git(self.adapter.root, "branch", "-D", f"mender/{report_id}", check=False)
