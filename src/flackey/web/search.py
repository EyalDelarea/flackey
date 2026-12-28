"""Search by track name. The text comes in a POST body, never a URL, so no address or access log holds it."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from types import SimpleNamespace

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..identify import classify, unsupported_link
from ..name_search import NameSearch
from ..picked import add_pick, read_typed
from ..store import Store
from .requests import request_added

# What each problem answers: the HTTP status, and the sentence the page shows.
PROBLEMS = {
    "too_short": (400, "Type the artist and track name."),
    "too_long": (400, "That's too long. Type just the artist and track name."),
    "not_set_up": (409, "Soulseek isn't set up yet. Set it up in Settings to search by name."),
    "not_connected": (503, "Soulseek isn't connected right now. Try again in a moment."),
    "rate_limited": (429, "Soulseek is busy with another search. Try again in a moment."),
    "failed": (502, "The search didn't work. Try again."),
    "expired": (410, "These results are too old to use. Search again."),
    "missing_name": (400, "Type the artist and the title."),
}


def _problem(status: str) -> JSONResponse:
    code, detail = PROBLEMS[status]
    return JSONResponse({"status": status, "detail": detail}, code)


def router(names: NameSearch, store: Store, soulseek_set_up: Callable[[], bool]) -> APIRouter:
    r = APIRouter(prefix="/api/search")

    @r.post("")
    async def search(request: Request, body: dict) -> JSONResponse:
        """`{text, id?}`. `id` is the page's own name for this search, for `/cancel`. A page that goes away
        cancels its search, and a new search cancels the one before, which answers "cancelled". Text that holds
        a link answers "link" and is not searched for: the page sends it to `POST /api/requests` instead."""
        typed, search_id = body.get("text"), body.get("id")
        text = typed if isinstance(typed, str) else ""
        if classify(text)[1] or unsupported_link(text):
            return JSONResponse({"status": "link"})
        answer = await names.search(text,
                                    search_id=search_id if isinstance(search_id, str) else None,
                                    gone=request.is_disconnected)
        if answer.status in PROBLEMS:
            return _problem(answer.status)
        return JSONResponse(asdict(answer))

    @r.post("/cancel")
    async def cancel(body: dict | None = None) -> dict:
        search_id = (body or {}).get("id")
        return {"cancelled": names.cancel(search_id if isinstance(search_id, str) else None)}

    @r.post("/pick")
    async def pick(body: dict) -> JSONResponse:
        """`{ref, artist, title, version?}`: fetch this very result and file it under the typed name. Answers
        `{status, request_id}`, the status "added", or "already_added" for a second click."""
        ref, artist, title, version = (v if isinstance(v := body.get(k), str) else ""
                                       for k in ("ref", "artist", "title", "version"))
        if not soulseek_set_up():
            return _problem("not_set_up")
        file = names.file_for(ref)
        if file is None:
            return _problem("expired")
        try:
            typed = read_typed(artist, title, version)
        except ValueError as e:
            return _problem(str(e))
        rid, new = add_pick(store, file, typed)
        if new:
            request_added(store, SimpleNamespace(request_ids=[rid], playlist_id=None, total=1), "ui")
        return JSONResponse({"status": "added" if new else "already_added", "request_id": rid})

    return r
