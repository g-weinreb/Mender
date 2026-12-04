"""The notes app's adapter: everything Mender needs to know that is specific to this app.

- Fixes (typed, undoable): add an allowed tag (settings), switch the theme (cosmetic), bring back
  an archived note (a data fix), and reset all rules to the defaults.
- Health check: a note whose tag is not allowed (its fix: allow that tag, one click, no AI).
- Look-ups and the facts of one note, for its "Something wrong?" link.
- Personal data: note titles and text are masked in anything that leaves the app.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from mender import (COSMETIC, FIXES, SETTINGS, Action, Adapter, DataTool, Finding, HealthCheck, Param,
                    Registry)


class AddTag(BaseModel):
    tag: str = Field(description="a short lowercase tag, for example travel")


class SetTheme(BaseModel):
    theme: Literal["light", "dark"] = Field(description="the page colors")


class RestoreNote(BaseModel):
    note_id: int = Field(description="the id of an archived note")


def build_adapter(notes_file: Path, settings_file: Path, root: Path, defaults: dict) -> Adapter:
    load = lambda path: json.loads(Path(path).read_text(encoding="utf-8"))
    save = lambda path, data: Path(path).write_text(json.dumps(data, indent=1), encoding="utf-8")
    reg = Registry()

    @reg.action(level=SETTINGS, snapshot=lambda p: load(settings_file), undo=lambda snap: save(settings_file, snap),
                describe=lambda p: f'Allow the tag "{p["tag"]}"',
                verify=lambda p: p["tag"].strip().lower() in load(settings_file)["tags"])
    def add_tag(params: AddTag) -> dict:
        """Allow one more tag on notes."""
        data = load(settings_file)
        tag = params.tag.strip().lower()
        if tag not in data["tags"]:
            data["tags"].append(tag)
        save(settings_file, data)
        return {"tags": data["tags"]}

    @reg.action(level=COSMETIC, snapshot=lambda p: load(settings_file), undo=lambda snap: save(settings_file, snap),
                describe=lambda p: f"Use the {p['theme']} theme")
    def set_theme(params: SetTheme) -> dict:
        """Choose light or dark page colors."""
        data = load(settings_file)
        data["theme"] = params.theme
        save(settings_file, data)
        return {"theme": params.theme}

    @reg.action(level=FIXES, snapshot=lambda p: load(notes_file), undo=lambda snap: save(notes_file, snap),
                describe=lambda p: f"Bring back archived note {p['note_id']}",
                pre=lambda p: "" if any(n["id"] == int(p["note_id"]) and n["archived"] for n in load(notes_file)["notes"])
                else "that note is not archived")
    def restore_note(params: RestoreNote) -> dict:
        """Bring back a note that was archived by mistake (a data fix)."""
        data = load(notes_file)
        for note in data["notes"]:
            if note["id"] == params.note_id:
                note["archived"] = False
        save(notes_file, data)
        return {"restored": params.note_id}

    def notes_like(query: str = "") -> list:
        q = query.lower()
        return [n for n in load(notes_file)["notes"] if q in (n["title"] + " " + n["text"] + " " + n["tag"]).lower()]

    def unknown_tags() -> list:
        allowed = set(load(settings_file)["tags"])
        found = sorted({n["tag"] for n in load(notes_file)["notes"] if n["tag"] not in allowed})
        return [Finding("unknown_tag", f'Some notes use the tag "{tag}", which is not allowed',
                        "Allow it, or retag those notes.", entity=f"tag:{tag}",
                        fix={"action": "add_tag", "params": {"tag": tag}}) for tag in found]

    def note_facts(note_id: str) -> dict:
        note = next((n for n in load(notes_file)["notes"] if str(n["id"]) == note_id), None)
        return note or {"error": f"no note {note_id}"}

    reset = Action("reset_rules", "Tags and theme back to the defaults.", {},
                   apply=lambda p: save(settings_file, json.loads(json.dumps(defaults))),
                   snapshot=lambda p: load(settings_file), undo=lambda snap: save(settings_file, snap),
                   describe=lambda p: "Tags and theme back to the defaults")

    return Adapter(
        name="Notes", root=root, description="A tiny notes app: notes with one tag each, allowed tags, a theme.",
        readable=["."], denied=["data"],
        data_tools=[DataTool("settings", "Allowed tags, theme and sort order.", {}, lambda: load(settings_file)),
                    DataTool("notes_like", "Notes (including archived ones) matching some words.",
                             {"query": Param("string", "words to look for", required=False)}, notes_like)],
        actions=reg.actions,
        health_checks=[HealthCheck("unknown_tag", "A note whose tag is not allowed", unknown_tags)],
        context={"note": note_facts},
        pii_fields={"title", "text"},
        reset_rules=reset,
        docs=["README.md"],
        notes={"tags": "Allowed tags are in data/settings.json; a note with any other tag still shows, "
                       "but the health check flags it.",
               "archive": "Archived notes are hidden from /api/notes; restore_note brings one back."},
        data_sent="note titles, tags and short text excerpts, and short excerpts of this app's code",
        example="For example: my travel notes are flagged, but travel should be an allowed tag.",
    )
