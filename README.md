# Mender, the Handyman Agent

**A pluggable agent that fixes the Python web app it is attached to.** Mender is not an app; the app and Mender together make a self-fixing app. A person says what is wrong in plain words
("my travel notes are flagged, but travel should be an allowed tag"). Mender reads the app, finds
the cause, and proposes one checked fix. The person applies it with one click and can undo it with
one more.

Most problems people report are not broken code. They are a missing option, a matching rule, a
threshold, a default, a wrong record. Mender turns those into safe, reversible changes the app
already knows how to make, and keeps real code bugs for a person and their own coding tools.

**No unattended coding agent runs inside the app.**

More about the project: https://gabriel.jobi-one.com/projects/mender

## How a report is handled

Cheapest first:

1. **Rules and health checks, no AI.** The app declares plain-code checks. They run in the
   background after saves and searches, and the app shows a count. A finding can carry its own
   fix: one click, no AI. A report about an item that has such a finding gets that fix at once.
2. **The fast path: one AI call.** Triage, a few read-only look-ups (the app's data, the app map,
   the reported item's own facts) and one fix from the list the app allows. Questions get an
   answer. A fix that clearly needs more access than the app allows stops here.
3. **Code bugs only:** a step-by-step investigation of the code and logs, a small change plus a
   test, tried on a separate git copy with the app's own tests, merged only after a second click.
4. **A person:** a bug report with personal data masked, shown exactly as it would be shared, and
   ready prompts for Claude Code, Codex CLI, Aider or OpenHands.

Every proposal is checked by plain code before anyone sees it, and again before it is applied.

## Safety rules

What Mender promises, stated as exactly as the code does it. An independent code audit checked these
rules; every finding it made has its own test in `tests/test_audit_fixes.py`.

- **Clicks.** A data, setting or small code fix changes nothing until the person clicks Apply, and
  every one can be undone. One click at a time per report: a double click cannot apply twice.
  "Reset rules to defaults" saves its restore point before it changes anything, and can be undone.
  If the setting changed after the fix, Undo stops and says what changed; "Undo anyway" is the
  person's choice. Reports are deleted after 90 days (`Mender(report_days=...)`).
  A level 4 build is one approval for the plan; it then works on a separate copy, and nothing
  reaches the app until the owner clicks Merge.
- **The AI never runs commands.** It can only use the look-ups and fixes the app declares, and (at
  level 4) read, search and propose edits on the separate copy. Git runs with hooks turned off.
- **Code the AI wrote does run, contained.** The app's tests (and a level 4 preview) execute the
  changed code. They run with a stripped environment (no keys or tokens), and on macOS inside the
  system sandbox: no network, no writes outside the copy and its temp folder, no reads of the
  person's private folders (keys, mail, documents, cloud drives), the app's `.env` or the folders
  the app marks private. Elsewhere only the stripped environment applies; use a container there.
- **Secrets are never readable** by the AI: `.env`, keys, certificates, tokens, git internals,
  virtual environments, and any folder the app marks private. The deny list is checked on the name
  asked for and on the file it really points to, so `../` and symlinks cannot get round it.
- **The change tested is the change merged.** Edits are checked on the copy itself, only the files
  the change wrote are committed, and the merge refuses a branch that moved after its test. A merge
  or undo that cannot apply cleanly is backed out, so the app is never left half changed. Nothing
  is ever pushed.
- **Size and owner.** A code change bigger than 3 files or 80 lines (the new test counts) is level 4
  and only the owner-only builder can make it. Every builder step, including discarding a build,
  needs the owner passcode, kept in the page's memory only.
- **Requests.** Every API call needs the `X-Mender` header, and a call a browser marks as coming
  from another web page is refused. These apps run on the person's own machine; there is no login.
- **Budget.** Every model call, including the model test, is metered and refused over the monthly
  cap; running reports count before they are saved. A fallback model is charged at its own price.
  Costs are estimates.
- **Privacy.** Bug reports mask the app's personal-data fields (in any letter case, and their short
  forms), emails, phone numbers, home folder names and anything key-shaped. Nothing is sent
  anywhere; the person copies what they choose. What the AI sees is listed per app (`data_sent`).
- An app can put every change through its own approval gate and audit log (`approve` and `audit`
  hooks). Every applied fix is written to a readable history with the report that caused it.

## Access levels

Each fix carries a level. The owner of a copy picks the highest level Mender may use there.

| Level | Name | Allows | Example |
|---|---|---|---|
| 1 | Settings | Options and rules the app already has | Allow a new tag |
| 2 | Cosmetic | Also how the app looks | Light or dark theme |
| 3 | Fixes | Also data records and small code changes (up to 3 files, 80 lines) | Bring back a note archived by mistake |
| 4 | Full rebuild | Also larger code changes, built by the supervised builder | A new screen |

A copy shared with other people defaults to level 2. The level is checked when a fix is chosen,
before it is shown, and again before it is tried and applied.

## Building on the app (level 4)

With level 4, the person can ask for something new ("add a calendar tab"), not only fix what is
there. It stays supervised:

1. **Plan first.** One AI call writes a short plan: files, steps, the tests it will add, risks and a
   budget (dollars, minutes, rounds). Nothing is built until the owner clicks "Build it".
2. **Build on a separate copy, in rounds.** The model has three tools: read a file, search, and
   propose edits. Mender writes the edits in a git worktree and runs only the app's test command,
   then shows the model the result. It stops when the tests pass, when the budget or the size limit
   runs out, or when the owner presses Stop.
3. **Review.** The plan, every change as a diff, the test results, the build log, the cost; an
   optional second opinion from another model; an optional preview of the app started from the copy
   on another port, on a copy of its data.
4. **Merge only on the owner's click**, after the app's restore point; Undo reverts it. Nothing is
   pushed.

Owner only: every builder step needs the owner passcode (`Mender(owner_passcode=...)`, sent in the
`X-Mender-Owner` header). Without a passcode there is no builder. The builder never changes stored
data formats; a request that needs that stops and hands over.

### Granting level 4 to other people

Level 4 on someone else's install needs an unlock code from the app's owner. The owner makes a signing key once
(`python -m mender.unlock keygen --out ~/.mender/owner_signing.key`, which prints the public key to put in the
app: `Mender(unlock_keys=[...])`) and issues a code per person (`python -m mender.unlock issue --key ... --app
<App> --holder "<name>" --days 90`). On the "Level 4" page the person pastes the code, ticks every warning, types
"I understand" and chooses an owner passcode. Mender checks the copy first: a git copy whose own tests pass, a
backup step before changes, the macOS sandbox, a monthly AI budget. Only installs with `Adapter.allow_unlock`
can be unlocked (never shared, hosted or demo copies).

Every change and every level 4 step is written to `records.jsonl` (who, what, when, cost, the commit merged),
each line chained to the one before so any edit shows. The person can export the records; nothing is sent
anywhere.

## Plug Mender into your app, step by step

Mender works with any Python web app. The FastAPI router and the panel are ready made; with another
framework, call the same `Mender` methods from your own routes. `examples/notes_app` is a complete,
working version of every step below.

### 1. Install

Mender is not on PyPI yet. Clone this repository next to your app and install it into your app's
virtual environment:

```bash
git clone https://github.com/g-weinreb/Mender.git mender
your-app/.venv/bin/pip install -e "./mender[fastapi]"                # add ,anthropic and/or ,langgraph if you need them
```

| Extra | Adds |
|---|---|
| (none) | the engine, the steps, snapshots and Undo, health checks, the app map, the connectors |
| `fastapi` | the `/mender` router and the `<mender-panel>` web component |
| `anthropic` | Claude through the official SDK (other providers need nothing extra) |
| `langgraph` | the LangGraph runner, for apps that already use LangGraph |

### 2. Write the adapter

The adapter is the one file that is specific to your app. It says what Mender may read, what it may
change and how to put each change back. Mender never calls anything that is not declared here.

```python
# your_app/mender_adapter.py
import json
from pathlib import Path
from pydantic import BaseModel, Field
from mender import Adapter, DataTool, Finding, HealthCheck, Param, Registry, SETTINGS

SETTINGS_FILE = Path("data/settings.json")
load = lambda: json.loads(SETTINGS_FILE.read_text())
save = lambda data: SETTINGS_FILE.write_text(json.dumps(data, indent=1))

def build_adapter(root: Path) -> Adapter:
    reg = Registry()

    class AddTag(BaseModel):
        tag: str = Field(description="a short lowercase tag")

    @reg.action(level=SETTINGS,
                snapshot=lambda p: load(),            # taken before the fix
                undo=lambda snap: save(snap),         # puts the snapshot back
                describe=lambda p: f'Allow the tag "{p["tag"]}"',
                verify=lambda p: p["tag"] in load()["tags"])
    def add_tag(params: AddTag) -> dict:
        """Allow one more tag."""
        data = load(); data["tags"].append(params.tag.lower()); save(data)
        return {"tags": data["tags"]}

    def unknown_tags() -> list[Finding]:
        return []  # plain code, no AI: return a Finding per problem, optionally with a one-click fix

    return Adapter(
        name="My app", root=root, description="What the app does, in one line.",
        readable=["."],                      # folders under root the AI may read
        denied=["data"],                     # never readable (secrets and .env are always denied)
        data_tools=[DataTool("settings", "The current settings.", {}, load)],
        actions=reg.actions,
        health_checks=[HealthCheck("unknown_tag", "A note whose tag is not allowed", unknown_tags)],
        pii_fields={"title", "text", "email"},   # masked in anything that leaves the app
        docs=["README.md"],                      # your own docs, for the app map
        notes={"tags": "Allowed tags live in data/settings.json."},
    )
```

What each part is for:

- **Actions** are the fixes. Each one has a level (step 3), a typed input (a Pydantic model or
  `Param`s), `snapshot` and `undo`, and a plain-words `describe`. Optional: `verify` (did it work?
  False rolls it back), `pre` (a reason it must not run now) and `preview` (show the change before
  Apply). Every action must be undoable.
- **Data tools** are read-only look-ups the AI may call ("find records like this one"). They must
  never change anything.
- **Health checks** are plain code that runs in the background. A `Finding` can carry
  `fix={"action": ..., "params": ...}`, which the person applies with one click and no AI.
- **`context`** maps an item type to a function that returns safe facts about one item, used when a
  report starts from that item's "Something wrong?" link.
- **`reset_rules`** is an optional `Action` with no parameters that puts every rule back to the
  defaults.
- **Code changes** are off unless you set `allow_code_changes=True` and a `test_command`
  (for example `[".venv/bin/python", "-m", "pytest", "-q"]`). Also list `private_dirs` (your data
  folder) so the sandbox never reads them, and `test_env` for anything your tests need, because they
  run with a stripped environment.

The adapter is checked when the app starts. A fix without an undo, a duplicate name, an unknown
parameter type or a readable folder outside the app stops the app with a clear message.

### 3. Choose the access level

Pick the highest level Mender may use on this install (the table is under "Access levels" above)
and read it from config, so each copy can set its own:

```python
from mender import parse_level
level = parse_level(os.getenv("MYAPP_MENDER_LEVEL"))   # "1".."4" or "settings", "fixes", ...; default 2
```

Level 3 also needs `allow_code_changes=True` for code fixes (data fixes work without it). Level 4 also
needs `Mender(owner_passcode=...)`; without a passcode there is no builder.

### 4. Connect a model and set the API key

Mender talks to a model only through `complete(system, messages) -> str`, so you can use the AI
connection your app already has:

```python
from mender import AnthropicModel, CallableModel

model = AnthropicModel(model="claude-sonnet-5-5")      # reads ANTHROPIC_API_KEY

# or wrap your app's own chat function (any provider, including a LangChain chat model):
def complete(system: str, messages: list[dict]) -> str:
    return my_llm_call(system, messages)               # messages: {"role": "user"|"assistant", "content": str}
model = CallableModel(complete)
```

Keys come from environment variables (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`,
`OPENROUTER_API_KEY`, `GROQ_API_KEY`). If the optional `keyring` package is installed, Mender also
looks in the system keychain under the service name `mender`. The panel's "AI models" page can then
pick a different model per step; by default every step uses the model you pass here.

### 5. Create the engine and mount the routes

```python
from fastapi import FastAPI
from mender import Mender, mender_router
from your_app.mender_adapter import build_adapter

app = FastAPI()
engine = Mender(
    build_adapter(APP_ROOT), model,
    data_dir=APP_ROOT / "data" / ".mender",   # all of Mender's state; keep it out of git
    level=level,
)
app.include_router(mender_router(engine))   # everything under /mender
engine.health_changed(delay=5.0)            # first health check shortly after startup
```

Call `engine.health_changed()` after your own saves, syncs and searches, so the checks rerun in the
background (at most once per delay).

Useful options on `Mender(...)`:

- `runner=LangGraphRunner()` (from `mender.langgraph_runner`, needs the `langgraph` extra) runs the
  same steps as a LangGraph graph, for apps that already use LangGraph. The default is plain Python.
- `approve=lambda step, report: ...` runs right before every change (apply, undo, try, merge) and
  may raise to refuse it: hook your app's own approval gate in here.
- `audit=lambda event, detail: ...` is called for every change the person causes: write it to your
  app's audit log.
- `before_code_apply=lambda: ...` runs right before a code change is merged: make your app's own
  backup there and return a restore point (shown in the report).
- `on_escalate=lambda report: ...` receives reports that end with a person (for example your app's
  wish list).
- `worktrees=` sets where code-change copies go. It must be outside the app and outside
  `private_dirs`, for example `~/.cache/mender/<app>`.
- `report_days=90` (reports are deleted after that), `owner_passcode=` and `unlock_keys=` for level 4.

If Mender is optional in your app, wrap the setup in `try/except` so a Mender problem never stops the
app from starting.

### 6. Add the panel to your page

```html
<script src="/mender/panel.js" data-title="Fix it"></script>
<button onclick="Mender.open()">Fix it</button>
<div data-mender-entity="note:42" data-mender-label="Groceries">...</div>
```

- `Mender.open()` opens the report box; `Mender.page("health")`, `"history"` or `"models"` opens
  those pages.
- Any element with `data-mender-entity="type:id"` gets a "Something wrong?" link that opens the
  panel with that item filled in (the type is the key you used in the adapter's `context`).
- Events on `window`: `mender-health` (`detail.count`, for a badge), `mender-preview` (show a proposed
  change live before Apply) and `mender-changed` (after an apply or undo, for example to reload data).
- Every request carries an `X-Mender: 1` header, and requests a browser marks as coming from another
  site are refused. If your UI runs on a different port or host than the Python API (for example a
  separate Next.js or Vite dev server), proxy `/mender` through the UI's own server so the panel and
  the API share one origin, and set `data-base` on the script tag if the path differs.

With another framework, call the engine directly: `engine.report(text, context)`, `engine.apply(id)`,
`engine.undo(id)`, `engine.health()`, `engine.history()`.

### 7. Test it

Your adapter can be tested without any AI calls. `FakeModel` replays scripted answers, one per model
call. In the fast path the model first may call a data tool, then answers with one proposal:

```python
from mender import FakeModel, Mender

def proposal(action, params, kind="settings", level=1):
    return {"done": True, "kind": kind, "level": level, "confidence": "high", "summary": "x",
            "reason": "x", "evidence": [], "answer": "",
            "proposal": {"action": action, "params": params, "explanation": "x"}}

def test_add_tag_fix_and_undo(tmp_path):
    answers = [{"tool": "data.settings", "args": {}}, proposal("add_tag", {"tag": "travel"})]
    engine = Mender(build_adapter(APP_ROOT), FakeModel(answers), tmp_path / ".mender", level=3)
    report = engine.report("my travel notes should be allowed")
    assert report["status"] == "proposed"
    engine.apply(report["id"])
    assert "travel" in load()["tags"]
    engine.undo(report["id"])
    assert "travel" not in load()["tags"]
```

`tests/test_example_app.py` has more: a health-check fix with no AI, a data fix that needs level 3,
and both runners. Then start your app, open the panel, and report a problem in plain words.

## The app map

Mender builds a description of how the app is built, so any model can debug it without reading
the whole codebase: modules, classes and functions with their docstrings, web routes and their
handlers, which page calls which route, data stores, environment variable names (never values),
tests, the app's own docs and the owner's notes. It is built when the app starts, cached until the
code changes, scrubbed of emails, phone numbers and keys, and searched per report so each AI call
gets only the parts that matter.

## Choosing the AI

Mender talks to models through one small interface and ships connectors for Anthropic (official
SDK), any OpenAI-compatible service (OpenAI, OpenRouter, Groq, Ollama, LM Studio) and Google Gemini.
Keys travel in headers, never in URLs, and are never shown back.

Each step (the fast path, the code investigator, the code fixer) can use a different model, and a
fallback chain such as a local model first, then a cloud model. The panel's "AI models" page lists
every model with recommendations and warnings: estimated cost per report, the key it needs (a
chat subscription does not include API access), privacy (free tiers may train on what is sent, and
each app states what a report sends), and expected reliability. By default every step uses the
app's own AI connection.

## Try the example

`examples/notes_app` is a tiny notes app with an adapter that shows a settings fix (allow a tag), a
looks fix (theme), a data fix (bring back an archived note), a health check and a reset.

```bash
pip install -e ".[fastapi,anthropic]" uvicorn
ANTHROPIC_API_KEY=... uvicorn examples.notes_app.app:app --port 8100
```

## Develop

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

157 tests. They use a scripted model, so they make no AI calls. Every flow test runs on both
runners (plain Python and LangGraph). The sandbox tests run only on macOS.

## Status

Alpha. Mender runs day to day inside one personal web app, and an adapter for a second app (using
the LangGraph runner) is built and tested there but not merged yet. The API may change.

## License

Apache License 2.0. See `LICENSE` and `NOTICE`.
