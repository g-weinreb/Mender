"""App map: a generated description of how an app is built, for any model to debug with.

Generic in Mender; the app only lists its own docs and hand-written notes in its adapter
(Adapter.docs, Adapter.notes). The map is built from the readable files only (same FileAccess
rules as the Investigator: never secrets, never data folders), cached in the app's Mender data
folder, and rebuilt when the code changes.

What the scanner records, without any AI:
- Python: module docstring, classes, functions (with first docstring line and line number), web
  routes (@app.get / @router.post ...), local imports, environment variable NAMES read (never
  values), SQLite tables (CREATE TABLE), JSON file names mentioned.
- JavaScript / HTML: named functions and components, API paths the page calls (fetch('/api/...')).
- Tests: which modules each test file imports, how many tests it has.
- Docs listed by the adapter: split into sections by heading.
- Notes from the adapter: key flows and known pitfalls, written by the app's owner.

Use: overview() is a short summary for every prompt; search() returns the few chunks relevant to
one report (keyword scoring, no embeddings, works offline with any model).
"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import math
import re
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapter import Adapter
from .files import AccessDenied, FileAccess

MAP_VERSION = 2
CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".html"}
MAX_FILE_BYTES = 2_000_000
DOC_SECTION_CHARS = 1800
OVERVIEW_CHARS = 5000
_ROUTE_RE = re.compile(r"@(?:\w+)\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)")
_FETCH_RE = re.compile(r"""fetch\(\s*(?:API\s*\+\s*)?[`"'](/[^`"'?$]*)""")
_JS_FUNC_RE = re.compile(r"(?:^|\n)\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(|(?:^|\n)\s*const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(")
_TABLE_RE = re.compile(r"CREATE\s+(?:VIRTUAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"']?(\w+)", re.IGNORECASE)
_JSON_RE = re.compile(r"[\"']([\w./-]+\.json)[\"']")
_ENV_RE = re.compile(r"(?:getenv|environ\.get|environ\[)\(?\s*[\"']([A-Z][A-Z0-9_]{2,})[\"']")
_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
# Removed from every doc and note before it enters the map: email addresses, phone numbers and
# anything shaped like a key or token, even placeholders.
_SCRUB = [
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"(?<![\w-])(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w-])"), "<phone>"),
    (re.compile(r"\b(?:sk-ant-|sk-|apify_api_|AIza|ghp_|gho_|xox[bap]-|hf_)[A-Za-z0-9_.-]*"), "<key>"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[=:]\s*\S+"), r"\1=<removed>"),
    # a person's home folder names them: /Users/<name>/..., /home/<name>/..., C:\Users\<name>\...
    (re.compile(r"(/Users/|/home/|[A-Za-z]:\\Users\\)[^/\\\s\"'`]+"), r"\1<user>"),
]


def scrub(text: str) -> str:
    for pattern, replacement in _SCRUB:
        text = pattern.sub(replacement, text)
    return text


def _first_line(text: str | None) -> str:
    return (text or "").strip().splitlines()[0][:200] if (text or "").strip() else ""


def _git_head(root: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _python(rel: str, text: str) -> dict:
    info: dict[str, Any] = {"path": rel, "lang": "python", "doc": "", "classes": [], "functions": [], "routes": [],
                            "imports": [], "env": sorted(set(_ENV_RE.findall(text))),
                            "tables": sorted(set(_TABLE_RE.findall(text))), "json_files": sorted(set(_JSON_RE.findall(text)))[:30]}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return info
    info["doc"] = _first_line(ast.get_docstring(tree))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [node.module] if isinstance(node, ast.ImportFrom) and node.module else [a.name for a in node.names]
            info["imports"].extend(n for n in names if n)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            info["classes"].append({"name": node.name, "line": node.lineno, "doc": _first_line(ast.get_docstring(node)),
                                    "methods": [n.name for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))][:40]})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["functions"].append({"name": node.name, "line": node.lineno, "doc": _first_line(ast.get_docstring(node))})
    for n, line in enumerate(text.splitlines(), 1):
        match = _ROUTE_RE.search(line)
        if match:
            info["routes"].append({"method": match.group(1).upper(), "path": match.group(2), "line": n})
    # nested route functions (e.g. inside install(app)): attach the handler name on the next def
    lines = text.splitlines()
    for route in info["routes"]:
        for nxt in lines[route["line"]:route["line"] + 4]:
            m = re.match(r"\s*(?:async\s+)?def\s+(\w+)", nxt)
            if m:
                route["handler"] = m.group(1)
                break
    info["imports"] = sorted(set(info["imports"]))
    return info


def _script(rel: str, text: str) -> dict:
    funcs = sorted({a or b for a, b in _JS_FUNC_RE.findall(text) if (a or b)})
    return {"path": rel, "lang": "javascript", "functions": funcs[:300],
            "calls": sorted(set(_FETCH_RE.findall(text)))}


def _sections(rel: str, text: str) -> list[dict]:
    out, title, buf = [], rel, []
    for line in text.splitlines():
        if re.match(r"#{1,4}\s", line):
            if "".join(buf).strip():
                out.append({"title": title, "text": "\n".join(buf).strip()})
            title, buf = line.lstrip("# ").strip()[:160], []
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append({"title": title, "text": "\n".join(buf).strip()})
    return [{"doc": rel, "title": scrub(s["title"]), "text": scrub(s["text"])[:DOC_SECTION_CHARS]} for s in out]


def _fingerprint(files: list[Path], config: str = "") -> str:
    digest = hashlib.sha256(config.encode())
    for path in files:
        stat = path.stat()
        digest.update(f"{path}:{stat.st_size}:{int(stat.st_mtime)}".encode())
    return digest.hexdigest()[:16]


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower().replace("-", "_"))


class AppMap:
    """Build, cache and search an app map."""

    def __init__(self, adapter: Adapter, cache_dir: Path):
        self.adapter = adapter
        self.files = FileAccess(adapter)
        self.cache = Path(cache_dir) / "app_map.json"
        self._map: dict | None = None
        import threading
        self._lock = threading.Lock()

    # ── building ──
    def _sources(self) -> tuple[list[Path], list[Path]]:
        code = [p for p in self.files._walk(self.adapter.root)
                if p.suffix.lower() in CODE_SUFFIXES and p.stat().st_size <= MAX_FILE_BYTES]
        docs: list[Path] = []
        for pattern in self.adapter.docs:
            for path in sorted(self.adapter.root.glob(pattern)):
                try:
                    docs.append(self.files.resolve(path.relative_to(self.adapter.root).as_posix()))
                except AccessDenied:
                    continue
        return code, docs

    def _config_key(self) -> str:
        """The adapter's notes, docs and rules are part of the map: a change to them rebuilds it."""
        a = self.adapter
        return json.dumps([MAP_VERSION, sorted(a.notes.items()), list(a.docs), list(a.readable), list(a.denied),
                           a.description])

    def build(self) -> dict:
        code, docs = self._sources()
        root = self.adapter.root
        modules, scripts, tests = [], [], []
        for path in code:
            rel = path.relative_to(root).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.suffix == ".py":
                info = _python(rel, text)
                if re.search(r"(^|/)tests?/|(^|/)test_[^/]*\.py$", rel):
                    tests.append({"path": rel, "tests": len(re.findall(r"^\s*(?:async\s+)?def test_", text, re.M)),
                                  "imports": info["imports"]})
                else:
                    modules.append(info)
            else:
                scripts.append(_script(rel, text))
        doc_sections = []
        for path in docs:
            doc_sections += _sections(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8", errors="replace"))
        routes = [{**r, "module": m["path"]} for m in modules for r in m["routes"]]
        page_calls = sorted({c for s in scripts for c in s["calls"]})
        data = {"version": MAP_VERSION, "app": self.adapter.name, "description": self.adapter.description,
                "built": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "git": _git_head(root),
                "fingerprint": _fingerprint(code + docs, self._config_key()), "modules": modules, "scripts": scripts, "tests": tests,
                "routes": routes, "page_calls": page_calls, "docs": doc_sections,
                "notes": {area: scrub(text) for area, text in self.adapter.notes.items()}}
        data["chunks"] = self._chunks(data)
        return data

    @staticmethod
    def _chunks(data: dict) -> list[dict]:
        chunks = []
        for area, text in data["notes"].items():
            chunks.append({"id": f"note:{area}", "kind": "note", "title": area, "text": text})
        for m in data["modules"]:
            lines = [f"{m['path']}: {m['doc']}"]
            lines += [f"class {c['name']} (line {c['line']}): {c['doc']}" for c in m["classes"]]
            lines += [f"def {f['name']} (line {f['line']}): {f['doc']}" for f in m["functions"]]
            lines += [f"route {r['method']} {r['path']} -> {r.get('handler', '?')} (line {r['line']})" for r in m["routes"]]
            if m["env"]:
                lines.append("reads env: " + ", ".join(m["env"]))
            if m["tables"]:
                lines.append("SQLite tables: " + ", ".join(m["tables"]))
            if m["json_files"]:
                lines.append("JSON files: " + ", ".join(m["json_files"]))
            # big modules become several chunks so one report gets the relevant part
            for n in range(0, len(lines), 60):
                chunks.append({"id": f"module:{m['path']}:{n // 60}", "kind": "module", "title": m["path"],
                               "text": "\n".join(lines[n:n + 60])})
        for s in data["scripts"]:
            chunks.append({"id": f"script:{s['path']}", "kind": "script", "title": s["path"],
                           "text": f"{s['path']} functions: {', '.join(s['functions'][:200])}\nAPI calls: {', '.join(s['calls'])}"})
        for t in data["tests"]:
            chunks.append({"id": f"test:{t['path']}", "kind": "test", "title": t["path"],
                           "text": f"{t['path']}: {t['tests']} tests, imports {', '.join(t['imports'][:20])}"})
        for i, d in enumerate(data["docs"]):
            chunks.append({"id": f"doc:{d['doc']}:{i}", "kind": "doc", "title": f"{d['doc']} > {d['title']}", "text": d["text"]})
        return chunks

    # ── cache ──
    def load(self, refresh: bool = False) -> dict:
        """The map, rebuilt when the code or listed docs changed since it was saved. Mender calls this at
        startup; during a report the map already in memory is used as it is."""
        if self._map is not None and not refresh:
            return self._map
        with self._lock:
            if self._map is not None and not refresh:
                return self._map
            return self._load_locked(refresh)

    def _load_locked(self, refresh: bool) -> dict:
        code, docs = self._sources()
        current = _fingerprint(code + docs, self._config_key())
        if not refresh and self.cache.exists():
            try:
                cached = json.loads(self.cache.read_text(encoding="utf-8"))
                if cached.get("version") == MAP_VERSION and cached.get("fingerprint") == current:
                    self._map = cached
                    return cached
            except ValueError:
                pass
        data = self.build()
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps(data, indent=1), encoding="utf-8")
        self._map = data
        return data

    # ── use ──
    def overview(self) -> str:
        data = self.load()
        lines = [f"App: {data['app']}. {data['description']}", ""]
        if data["notes"]:
            lines.append("Owner's notes:")
            lines += [f"- {area}: {text}" for area, text in data["notes"].items()]
            lines.append("")
        lines.append("Code files (python):")
        for m in sorted(data["modules"], key=lambda m: -len(m["functions"]))[:25]:
            lines.append(f"- {m['path']} ({len(m['functions'])} functions, {len(m['routes'])} routes): {m['doc'][:120]}")
        if data["scripts"]:
            lines.append("Page code: " + ", ".join(s["path"] for s in data["scripts"][:10]))
        if data["tests"]:
            lines.append(f"Tests: {len(data['tests'])} files, {sum(t['tests'] for t in data['tests'])} tests")
        if data["docs"]:
            lines.append("Docs: " + ", ".join(sorted({d['doc'] for d in data['docs']})[:20]))
        lines.append(f"Routes: {len(data['routes'])}. Use the app_map tool to look up a module, route or topic.")
        return "\n".join(lines)[:OVERVIEW_CHARS]

    def search(self, query: str, k: int = 6) -> list[dict]:
        """The k chunks that best match the query (keyword scoring with rarity weights)."""
        chunks = self.load()["chunks"]
        words = set(_tokens(query))
        if not words:
            return []
        docs = [Counter(_tokens(c["title"] + " " + c["text"])) for c in chunks]
        df = Counter(w for d in docs for w in set(d) if w in words)
        n = len(chunks)
        scored = []
        for chunk, counts in zip(chunks, docs):
            score = sum((1 + math.log(counts[w])) * math.log(1 + n / df[w]) for w in words if counts.get(w))
            if chunk["kind"] == "note":
                score *= 1.5  # the owner's notes are the best first stop
            if score > 0:
                scored.append((score, chunk))
        scored.sort(key=lambda x: -x[0])
        return [{"id": c["id"], "kind": c["kind"], "title": c["title"], "text": c["text"][:DOC_SECTION_CHARS]}
                for _, c in scored[:k]]

    def find_route(self, path_fragment: str) -> list[dict]:
        return [r for r in self.load()["routes"] if path_fragment in r["path"]]

    def module(self, path: str) -> dict | None:
        return next((m for m in self.load()["modules"] if m["path"] == path or fnmatch.fnmatch(m["path"], path)), None)
