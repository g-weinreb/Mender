"""FastAPI router. An app mounts it with:

    app.include_router(mender_router(mender))

and adds the panel to its page with <script src="/mender/panel.js"></script>.

Every request needs the header X-Mender: 1, so a link or form on another web page cannot trigger it
(a browser cannot add custom headers to a cross-site form or image request). On top of that, a request
that a browser marks as coming from another web page (its Origin is not this app's own address) is
refused, even when an app's CORS settings would let that page add the header.
"""
from __future__ import annotations

from importlib import resources

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response

from .engine import Mender, MenderError

PANEL = resources.files("mender") / "static" / "panel.js"


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:  # not sent by a browser page (or a same-origin GET): nothing to compare
        return True
    host = request.headers.get("host", "")
    return urlsplit(origin).netloc.lower() == host.lower()


def _require_header(request: Request, x_mender: str | None = Header(default=None)) -> None:
    if x_mender != "1":
        raise HTTPException(status_code=403, detail="Missing X-Mender header")
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="Requests from another web page are refused")


# What the page gets of a report: an allowlist, so a new internal field is never shown by accident.
PUBLIC_FIELDS = {"id", "created", "status", "text", "context", "history", "route", "problem", "diagnosis",
                 "proposal", "verification", "result", "fixed", "escalation", "error", "via", "health", "spend",
                 "trial", "merged", "reverted_to", "restore_point", "plan", "build", "build_spend", "review",
                 "preview", "safety_note", "answer"}


def _public(report: dict) -> dict:
    """What the page shows: no snapshots or item facts (they can hold the app's data)."""
    return {k: v for k, v in report.items() if k in PUBLIC_FIELDS}


def mender_router(mender: Mender, prefix: str = "/mender") -> APIRouter:
    router = APIRouter(prefix=prefix)
    guard = [Depends(_require_header)]

    def run(fn, *args):
        try:
            return _public(fn(*args))
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/panel.js", include_in_schema=False)
    def panel():
        # served from inside the package (importlib.resources); no-cache so an update shows after a restart
        return Response(PANEL.read_text(encoding="utf-8"), media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @router.get("/info")
    def info():
        from .adapter import LEVELS
        return {"app": mender.adapter.name, "example": mender.adapter.example,
                "can_reset": mender.adapter.reset_rules is not None, "health_count": mender.health()["count"],
                "builder": mender.ctx.builder_on, "can_preview": mender.adapter.preview is not None,
                "can_unlock": bool(mender.adapter.allow_unlock and mender.adapter.allow_code_changes
                                   and mender.unlock.public_keys),
                "level": mender.ctx.level, "level_name": LEVELS[mender.ctx.level],
                "runner": getattr(mender.runner, "name", "custom"),
                "actions": [a.name for a in mender.adapter.actions if a.level <= mender.ctx.level],
                "code_changes": mender.ctx.code_allowed}

    @router.get("/reports", dependencies=guard)
    def reports(limit: int = 50):
        return {"reports": [_public(r) for r in mender.store.all(limit)]}

    @router.get("/reports/{report_id}", dependencies=guard)
    def report(report_id: str):
        return run(mender.get, report_id)

    @router.post("/reports", dependencies=guard)
    def create(req: dict):
        return run(mender.report, str((req or {}).get("text") or ""), (req or {}).get("context") or {})

    @router.post("/reports/{report_id}/apply", dependencies=guard)
    def apply(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.apply, report_id, x_mender_owner)

    # Level 4 builder: owner only. The passcode travels in the X-Mender-Owner header, never in a URL.
    @router.post("/reports/{report_id}/build", dependencies=guard)
    def build(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.build, report_id, x_mender_owner)

    @router.post("/reports/{report_id}/stop", dependencies=guard)
    def stop(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.stop_build, report_id, x_mender_owner)

    @router.post("/reports/{report_id}/second-opinion", dependencies=guard)
    def review(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.second_opinion, report_id, x_mender_owner)

    @router.post("/reports/{report_id}/preview", dependencies=guard)
    def preview(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.start_preview, report_id, x_mender_owner)

    @router.post("/reports/{report_id}/preview/stop", dependencies=guard)
    def preview_stop(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.stop_preview, report_id, x_mender_owner)

    @router.post("/reports/{report_id}/undo", dependencies=guard)
    def undo(report_id: str, req: dict | None = None):
        return run(mender.undo, report_id, bool((req or {}).get("force")))

    @router.post("/reports/{report_id}/try", dependencies=guard)
    def try_code(report_id: str):
        return run(mender.try_code, report_id)

    @router.get("/models", dependencies=guard)
    def models():
        return mender.models_info()

    @router.post("/models", dependencies=guard)
    def choose(req: dict):
        try:
            return mender.choose_model(str(req.get("step") or ""), str(req.get("id") or ""), str(req.get("model") or ""),
                                       str(req.get("then") or ""), str(req.get("then_model") or ""))
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/models/test", dependencies=guard)
    def test(req: dict):
        try:
            return mender.test_model(str(req.get("id") or ""), str(req.get("model") or ""))
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/health", dependencies=guard)
    def health():
        return mender.health()

    @router.post("/health/run", dependencies=guard)
    def health_run():
        return mender.run_health_checks()

    @router.post("/health/unignore", dependencies=guard)
    def health_unignore():
        return mender.unignore_all()

    @router.post("/health/{finding_id}/ignore", dependencies=guard)
    def health_ignore(finding_id: str):
        return mender.ignore_finding(finding_id)

    @router.post("/health/{finding_id}/fix", dependencies=guard)
    def health_fix(finding_id: str):
        return run(mender.fix_finding, finding_id)

    @router.get("/spend", dependencies=guard)
    def spend():
        return mender.spend()

    @router.post("/spend/cap", dependencies=guard)
    def spend_cap(req: dict):
        try:
            return mender.set_spend_cap((req or {}).get("cap_usd"))
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Level 4 unlock with a signed code from the app's owner, and the records of every change.
    @router.get("/unlock", dependencies=guard)
    def unlock_status():
        return mender.unlock_status()

    @router.post("/unlock", dependencies=guard)
    def unlock(req: dict):
        req = req or {}
        try:
            return mender.unlock_level4(str(req.get("code") or ""), str(req.get("passcode") or ""),
                                        list(req.get("acks") or []), str(req.get("typed") or ""))
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/lock", dependencies=guard)
    def lock(x_mender_owner: str | None = Header(default=None)):
        try:
            return mender.lock_level4(x_mender_owner)
        except MenderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/records", dependencies=guard)
    def records():
        return mender.export_records()

    @router.get("/history", dependencies=guard)
    def history():
        return {"history": list(reversed(mender.history()))}

    @router.post("/reset", dependencies=guard)
    def reset():
        return run(mender.reset_rules)

    @router.post("/reports/{report_id}/dismiss", dependencies=guard)
    def dismiss(report_id: str, x_mender_owner: str | None = Header(default=None)):
        return run(mender.dismiss, report_id, x_mender_owner)

    return router
