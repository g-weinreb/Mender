"""A tiny notes app, the example for plugging Mender into an app.

Run it (from the repository root):

    pip install -e ".[fastapi,anthropic]" uvicorn
    ANTHROPIC_API_KEY=... uvicorn examples.notes_app.app:app --port 8100

Then open http://localhost:8100 and press "Fix it". Data lives in examples/notes_app/data
(created on first run, git-ignored).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from mender import AnthropicModel, Mender, mender_router, parse_level

from .defaults import DEFAULT_NOTES, DEFAULT_SETTINGS
from .mender_adapter import build_adapter

HERE = Path(__file__).resolve().parent
DATA = Path(os.getenv("NOTES_DATA_DIR") or HERE / "data")


def store(name: str, default: dict) -> Path:
    path = DATA / name
    if not path.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(default, indent=1), encoding="utf-8")
    return path


app = FastAPI(title="Notes")
notes_file = store("notes.json", DEFAULT_NOTES)
settings_file = store("settings.json", DEFAULT_SETTINGS)


@app.get("/api/notes")
def notes():
    data = json.loads(notes_file.read_text(encoding="utf-8"))
    return [n for n in data["notes"] if not n["archived"]]


@app.get("/api/settings")
def settings():
    return json.loads(settings_file.read_text(encoding="utf-8"))


@app.get("/")
def page():
    return FileResponse(HERE / "index.html")


# Mender: the adapter says what it may read and fix here; the model is any Mender Model.
engine = Mender(build_adapter(notes_file, settings_file, HERE, DEFAULT_SETTINGS),
                AnthropicModel(model="claude-sonnet-5-5"), DATA / ".mender",
                level=parse_level(os.getenv("NOTES_MENDER_LEVEL", "3")))
app.include_router(mender_router(engine))
