"""Read-only access to an app's files, inside the folders its adapter allows.

Secrets are never readable, whatever the adapter says: .env files, keys, certificates,
tokens, credentials, virtual environments and git internals. Every path is resolved and must
stay inside an allowed folder, so "../" and symlinks out of the app cannot escape. The deny list is
checked on both the name asked for and the file it really points to, so a link with an innocent
name cannot reach a secret.
"""
from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from .adapter import Adapter

ALWAYS_DENIED = [
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.crt", "id_rsa*", "id_ed25519*",
    "*secret*", "*token*", "*credential*", "*password*", ".netrc", ".npmrc", ".pypirc",
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".DS_Store", "*.sqlite-journal",
]
MAX_READ_CHARS = 20000
MAX_LIST = 400
MAX_HITS = 60
TEXT_SUFFIXES = {".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".md", ".txt", ".json", ".toml", ".ini",
                 ".cfg", ".yaml", ".yml", ".sql", ".sh", ".log", ".csv"}


class AccessDenied(Exception):
    pass


class FileAccess:
    def __init__(self, adapter: Adapter):
        self.root = adapter.root
        self.allowed = [(self.root / r).resolve() for r in adapter.readable]
        self.denied = ALWAYS_DENIED + list(adapter.denied)

    def _denied_name(self, path: Path) -> bool:
        rel = path.relative_to(self.root) if path.is_relative_to(self.root) else path
        for part in rel.parts:
            low = part.lower()
            if any(fnmatch.fnmatch(low, pat.lower()) for pat in self.denied):
                return True
        rel_text = rel.as_posix().lower()
        return any("/" in pat and fnmatch.fnmatch(rel_text, pat.lower()) for pat in self.denied)

    def _is_denied(self, path: Path) -> bool:
        """Denied by the name asked for or by the file it really is (a link can hide either)."""
        return self._denied_name(path) or self._denied_name(path.resolve())

    def _allowed(self, real: Path) -> bool:
        return any(real == a or real.is_relative_to(a) for a in self.allowed)

    def resolve(self, relative: str) -> Path:
        asked = self.root / str(relative or ".").lstrip("/")
        path = asked.resolve()
        if not self._allowed(path):
            raise AccessDenied(f"{relative} is outside the folders this app allows")
        if self._denied_name(path) or self._denied_name(Path(os.path.normpath(asked))):
            raise AccessDenied(f"{relative} is not readable (secrets and system folders never are)")
        return path

    def _walk(self, start: Path):
        for path in sorted(start.rglob("*")):
            if path.is_file() and not self._is_denied(path) and self._allowed(path.resolve()):
                yield path

    def list_files(self, folder: str = ".", pattern: str = "*") -> list[str]:
        start = self.resolve(folder)
        out = []
        for path in self._walk(start):
            rel = path.relative_to(self.root).as_posix()
            if fnmatch.fnmatch(path.name, pattern) or fnmatch.fnmatch(rel, pattern):
                out.append(rel)
                if len(out) >= MAX_LIST:
                    out.append(f"... more than {MAX_LIST} files, narrow the pattern")
                    break
        return out

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> str:
        target = self.resolve(path)
        if not target.is_file():
            raise AccessDenied(f"{path} is not a file")
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line) if end_line else len(lines))
        text = "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1))
        if len(text) > MAX_READ_CHARS:
            text = text[:MAX_READ_CHARS] + f"\n... cut at {MAX_READ_CHARS} characters, read a smaller line range"
        return text

    def search(self, query: str, pattern: str = "*", regex: bool = False) -> list[str]:
        """Lines matching query (case-insensitive), as "path:line: text"."""
        rx = re.compile(query if regex else re.escape(query), re.IGNORECASE)
        hits = []
        for path in self._walk(self.allowed[0] if len(self.allowed) == 1 else self.root):
            if path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            rel = path.relative_to(self.root).as_posix()
            if not (fnmatch.fnmatch(path.name, pattern) or fnmatch.fnmatch(rel, pattern)):
                continue
            try:
                for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{rel}:{n}: {line.strip()[:240]}")
                        if len(hits) >= MAX_HITS:
                            return hits + [f"... more than {MAX_HITS} hits, narrow the search"]
            except OSError:
                continue
        return hits

    def tail(self, path: str, lines: int = 80) -> str:
        target = self.resolve(path)
        text = target.read_text(encoding="utf-8", errors="replace").splitlines()[-int(lines):]
        return "\n".join(text)[-MAX_READ_CHARS:]
