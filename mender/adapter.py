"""The contract between Mender and one app.

An app gives Mender exactly what it may see and do, and nothing else:

- root and readable folders: which app files the Investigator may read (secrets never)
- data tools: read-only functions over the app's own data ("find records like this one")
- actions: data or setting fixes the app knows how to apply, snapshot and undo
- check: an optional function that says whether a reported problem still happens
- tests: the command that runs the app's own test suite, used only for code changes

Mender never calls anything that is not declared here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


# Access levels. Each fix is tagged with one; the install owner picks the
# highest level Mender may use there, and the engine refuses anything above it. A copy shared with
# other people defaults to COSMETIC.
SETTINGS, COSMETIC, FIXES, FULL_REBUILD = 1, 2, 3, 4
LEVELS = {SETTINGS: "Settings", COSMETIC: "Cosmetic", FIXES: "Fixes", FULL_REBUILD: "Full rebuild"}
DEFAULT_LEVEL = COSMETIC
# A code change is FIXES when it is small, FULL_REBUILD otherwise (the new test does not count).
SMALL_CHANGE_FILES = 3
SMALL_CHANGE_LINES = 80


def level_name(level: int) -> str:
    return f"{level} {LEVELS.get(level, '?')}"


def code_change_level(edits: list[dict], new_test: dict | None = None) -> int:
    """Fixes for a small change, Full rebuild otherwise. The new test counts too: it is code that runs."""
    files = {e.get("path") for e in edits or [] if isinstance(e, dict)}
    lines = sum(max(str(e.get("find", "")).count("\n"), str(e.get("replace", "")).count("\n")) + 1
                for e in edits or [] if isinstance(e, dict))
    if isinstance(new_test, dict):
        files.add(new_test.get("path"))
        lines += str(new_test.get("content") or "").count("\n") + 1
    return FIXES if len(files) <= SMALL_CHANGE_FILES and lines <= SMALL_CHANGE_LINES else FULL_REBUILD


def parse_level(value, default: int = DEFAULT_LEVEL) -> int:
    """An install's level from config text ("2", "fixes", "Full rebuild"); default when unknown."""
    text = str(value or "").strip().lower()
    if text.isdigit() and int(text) in LEVELS:
        return int(text)
    for number, name in LEVELS.items():
        if text == name.lower():
            return number
    return default


@dataclass
class Param:
    """One action parameter. type is one of: string, integer, number, boolean."""
    type: str = "string"
    description: str = ""
    required: bool = True
    enum: list | None = None


@dataclass
class Action:
    """A data or setting fix. snapshot() is taken before apply(); undo(snapshot) puts it back.
    describe(params) says in plain words what apply(params) would change."""
    name: str
    description: str
    params: dict[str, Param]
    apply: Callable[[dict], Any]
    snapshot: Callable[[dict], Any]
    undo: Callable[[Any], Any]
    describe: Callable[[dict], str] = lambda params: ""
    level: int = SETTINGS  # see LEVELS
    # verify(params) after apply: True fixed, False still wrong (rolls back), None cannot tell.
    # Used instead of the adapter-wide check when given.
    verify: Callable[[dict], bool | None] | None = None
    # preview(params) shows the change before Apply, without making it: {"rows": [{"label", "before",
    # "after"}], "page": anything the app's own page can use to show it live (sent in a "mender-preview"
    # event)}. Rows whose before or after is a #rrggbb color get a swatch in the panel.
    preview: Callable[[dict], dict] | None = None
    # pre(params) before apply: a plain reason why it must not run now, or "" / None when it may.
    pre: Callable[[dict], str | None] | None = None
    undoable: bool = True
    model: Any = None  # the Pydantic input model when declared with @Registry.action


@dataclass
class Finding:
    """One problem a health check found. entity is "type:id" (the same id the page puts in
    data-mender-entity). fix, when given, is {"action": name, "params": {...}}: a whitelisted fix the
    person can apply with one click, with no AI involved."""
    check: str
    title: str
    detail: str = ""
    entity: str = ""
    severity: str = "warning"  # info | warning | error
    fix: dict | None = None

    @property
    def id(self) -> str:
        import hashlib
        return hashlib.sha1(f"{self.check}|{self.entity}|{self.title}".encode()).hexdigest()[:12]


@dataclass
class HealthCheck:
    """A plain-code check (no AI, no cost). run() returns the problems found now."""
    name: str
    description: str
    run: Callable[[], list[Finding]]


@dataclass
class DataTool:
    """A read-only look at the app's data. Must never change anything."""
    name: str
    description: str
    params: dict[str, Param]
    run: Callable[..., Any]


@dataclass
class Adapter:
    name: str
    root: Path
    description: str = ""
    readable: list[str] = field(default_factory=lambda: ["."])  # folders under root, relative
    # Extra names or globs never readable, on top of files.ALWAYS_DENIED.
    denied: list[str] = field(default_factory=list)
    data_tools: list[DataTool] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    # check(problem) -> True when the reported problem is gone, False when it still happens,
    # None when it cannot tell. Run after an action is applied; a False rolls the action back.
    check: Callable[[dict], bool | None] | None = None
    allow_code_changes: bool = False
    test_command: list[str] | None = None  # e.g. [".venv/bin/python", "-m", "pytest", "-q"]
    log_files: list[str] = field(default_factory=list)  # relative to root
    example: str = "For example: this item shows up although I already handled it."  # panel placeholder
    # App map (appmap.py): the app's own docs (globs under root, still subject to the readable rules)
    # and short hand-written notes on key flows and pitfalls, by area.
    docs: list[str] = field(default_factory=lambda: ["README.md", "CLAUDE.md", "RUNBOOK.md"])
    notes: dict[str, str] = field(default_factory=dict)
    # In plain words, what kinds of the app's data a report may send to the AI (shown as a privacy
    # warning next to each model choice).
    data_sent: str = "short excerpts of the app's code and the results of its read-only data tools"
    health_checks: list[HealthCheck] = field(default_factory=list)
    # Plain-words help for each kind of finding (by Finding.check), shown behind the Help button:
    # {"means": what it means, "how": [steps the person can take in the app themselves]}.
    health_help: dict[str, dict] = field(default_factory=dict)
    # Context collectors by entity type: collector(id) -> dict of safe, read-only facts about one item,
    # given to the AI when a report comes from an item's "Something wrong?" link.
    context: dict[str, Callable[[str], dict]] = field(default_factory=dict)
    # Personal data: field names whose values are masked in anything that leaves the app (bug reports,
    # Claude Code prompts, upstream issues), e.g. {"company", "title", "notes", "email"}.
    pii_fields: set[str] = field(default_factory=set)
    # "Reset rules to defaults": an Action with no parameters that puts every rule a fix can change back
    # to the app's defaults (undoable like any fix).
    reset_rules: Action | None = None
    # The order Mender tries things in: rules (health-check fixes for the reported item), the models
    # chosen per step (local first when chosen), then a person (bug report and handoff).
    cascade: list[str] = field(default_factory=lambda: ["rules", "ai", "human"])
    # Level 4 preview: preview(port, data_dir) -> (command, extra_env). Starts the app from a build's copy
    # on that port, on a copy of the data prepared in data_dir. None: no preview for this app.
    preview: Callable[[int, Path], tuple] | None = None
    # Folders (under root) where a new test may be written by a level 3 fix.
    test_dirs: list[str] = field(default_factory=lambda: ["tests"])
    # Extra environment for the test command and the preview. Both run with a stripped environment
    # (no keys or tokens from the app's own), so name here anything the tests really need.
    test_env: dict[str, str] = field(default_factory=dict)
    # Containment for code the AI wrote while it runs (tests, preview): "auto" uses the macOS sandbox
    # when available (no network, no writes outside the copy and temp, no reads of denied folders),
    # "macos" requires it, "off" runs with the stripped environment only.
    sandbox: str = "auto"
    # Folders outside the code (for example the app's data folder) the sandbox must never read.
    private_dirs: list[str] = field(default_factory=list)
    # Level 4 unlock with a signed code from the app's owner (unlock.py). Only for a person's own install:
    # keep False for shared, hosted or demo copies.
    allow_unlock: bool = False

    def __post_init__(self):
        self.root = Path(self.root).resolve()

    def action(self, name: str) -> Action | None:
        return next((a for a in self.actions if a.name == name), None)

    def data_tool(self, name: str) -> DataTool | None:
        return next((t for t in self.data_tools if t.name == name), None)

    def validate(self) -> None:
        """Raise MenderConfigError at startup for a mistake that would otherwise fail mid-report."""
        problems = []
        names = [a.name for a in self.actions] + [t.name for t in self.data_tools]
        for dup in sorted({n for n in names if names.count(n) > 1}):
            problems.append(f"the name {dup!r} is used twice")
        for a in self.actions + ([self.reset_rules] if self.reset_rules else []):
            if a.level not in LEVELS:
                problems.append(f"action {a.name}: level {a.level} is not one of {sorted(LEVELS)}")
            if a.undoable and (not callable(a.snapshot) or not callable(a.undo)):
                problems.append(f"action {a.name} is undoable but has no snapshot or undo")
            if not callable(a.apply):
                problems.append(f"action {a.name} has no apply")
            for pname, p in a.params.items():
                if not isinstance(p, Param) or p.type not in {"string", "integer", "number", "boolean"}:
                    problems.append(f"action {a.name}: parameter {pname} has an unknown type")
        for t in self.data_tools:
            if not callable(t.run):
                problems.append(f"data tool {t.name} has no run")
        for h in self.health_checks:
            if not callable(h.run):
                problems.append(f"health check {h.name} has no run")
        if self.reset_rules is not None and self.reset_rules.name in names:
            problems.append(f"the reset action name {self.reset_rules.name!r} is also used by another fix")
        for a in self.actions + ([self.reset_rules] if self.reset_rules else []):
            if not a.undoable:
                problems.append(f"action {a.name} is not undoable; Mender only runs fixes it can put back")
        for t in self.data_tools:
            for pname, p in t.params.items():
                if not isinstance(p, Param) or p.type not in {"string", "integer", "number", "boolean"}:
                    problems.append(f"data tool {t.name}: parameter {pname} has an unknown type")
        for folder in self.readable:
            real = (self.root / folder).resolve()
            if not (real == self.root or real.is_relative_to(self.root)):
                problems.append(f"readable folder {folder!r} points outside the app ({real})")
        if self.allow_code_changes and not self.test_command:
            problems.append("code changes are allowed but there is no test_command to check them")
        if self.sandbox not in {"auto", "macos", "off"}:
            problems.append(f"sandbox must be auto, macos or off, not {self.sandbox!r}")
        unknown = set(self.cascade) - {"rules", "ai", "human"}
        if unknown:
            problems.append(f"unknown cascade steps: {sorted(unknown)}")
        if not self.root.is_dir():
            problems.append(f"root {self.root} is not a folder")
        if problems:
            raise MenderConfigError(f"{self.name} adapter: " + "; ".join(problems))


class MenderConfigError(ValueError):
    """The adapter is set up wrong; raised when the app starts, not during a report."""


class Registry:
    """Declare fixes as typed functions:

        reg = Registry()

        class AddReason(BaseModel):
            reason: str = Field(description="short, lowercase")

        @reg.action(level=SETTINGS, snapshot=..., undo=..., describe=lambda p: f"Add {p['reason']}")
        def add_reason(params: AddReason) -> dict: ...

    Parameters come from the Pydantic model (types, descriptions, Literal choices, defaults), and
    the model validates the input before apply runs. reg.actions is a list of Action for the Adapter.
    """

    def __init__(self):
        self.actions: list[Action] = []

    def action(self, level: int = SETTINGS, undoable: bool = True, snapshot=None, undo=None, describe=None,
               verify=None, pre=None, name: str | None = None, preview=None):
        def wrap(fn):
            import inspect
            hints = inspect.get_annotations(fn, eval_str=True)
            model = next(iter(v for k, v in hints.items() if k != "return"), None)
            params = _params_from_model(model) if model is not None else {}

            def apply(p: dict, fn=fn, model=model):
                return fn(model(**p)) if model is not None else fn()
            self.actions.append(Action(
                name=name or fn.__name__, description=(inspect.getdoc(fn) or "").strip(), params=params,
                apply=apply, snapshot=snapshot or (lambda p: None), undo=undo or (lambda s: None),
                describe=describe or (lambda p: ""), level=level, verify=verify, pre=pre,
                undoable=undoable, model=model, preview=preview))
            if undoable and (snapshot is None or undo is None):
                self.actions[-1].snapshot = None  # caught by Adapter.validate() at startup
            return fn
        return wrap


def _params_from_model(model) -> dict[str, Param]:
    import typing
    out = {}
    for fname, info in model.model_fields.items():
        ann = info.annotation
        origin = typing.get_origin(ann)
        enum = list(typing.get_args(ann)) if origin is typing.Literal else None
        base = type(enum[0]) if enum else (typing.get_args(ann)[0] if origin is typing.Union else ann)
        kind = {int: "integer", float: "number", bool: "boolean"}.get(base, "string")
        out[fname] = Param(kind, info.description or "", info.is_required(), enum)
    return out


def validate_params(spec: dict[str, Param], params: Any) -> tuple[dict, list[str]]:
    """Keep only declared parameters, coerce simple types, report every problem."""
    errors: list[str] = []
    if not isinstance(params, dict):
        return {}, ["parameters must be an object"]
    clean: dict = {}
    for name, p in spec.items():
        if name not in params or params[name] in (None, ""):
            if p.required:
                errors.append(f"missing {name}")
            continue
        value = params[name]
        try:
            if p.type == "integer":
                value = int(value)
            elif p.type == "number":
                value = float(value)
            elif p.type == "boolean":
                value = value if isinstance(value, bool) else str(value).lower() in {"1", "true", "yes"}
            else:
                value = str(value).strip()
        except (TypeError, ValueError):
            errors.append(f"{name} must be a {p.type}")
            continue
        if p.enum is not None and value not in p.enum:
            errors.append(f"{name} must be one of {p.enum}")
            continue
        clean[name] = value
    unknown = sorted(set(params) - set(spec))
    if unknown:
        errors.append(f"unknown parameters: {', '.join(unknown)}")
    return clean, errors
