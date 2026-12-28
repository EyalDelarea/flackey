"""Search by track name. The text comes in a POST body, never a URL, so no address or access log holds it."""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..name_search import NameSearch

# What each problem answers: the HTTP status, and the sentence the page shows.
PROBLEMS = {
    "too_short": (400, "Type the artist and track name."),
    "too_long": (400, "That's too long. Type just the artist and track name."),
    "not_set_up": (409, "Soulseek isn't set up yet. Set it up in Settings to search by name."),
    "not_connected": (503, "Soulseek isn't connected right now. Try again in a moment."),
    "rate_limited": (429, "Soulseek is busy with another search. Try again in a moment."),
    "failed": (502, "The search didn't work. Try again."),
}


def router(names: NameSearch) -> APIRouter:
    r = APIRouter(prefix="/api/search")

    @r.post("")
    async def search(request: Request, body: dict) -> JSONResponse:
        """`{text, id?}`. `id` is the page's own name for this search, for `/cancel`. A page that goes away
        cancels its search, and a new search cancels the one before, which answers "cancelled"."""
        text, search_id = body.get("text"), body.get("id")
        answer = await names.search(text if isinstance(text, str) else "",
                                    search_id=search_id if isinstance(search_id, str) else None,
                                    gone=request.is_disconnected)
        if answer.status in PROBLEMS:
            code, detail = PROBLEMS[answer.status]
            return JSONResponse({"status": answer.status, "detail": detail}, code)
        return JSONResponse(asdict(answer))

    @r.post("/cancel")
    async def cancel(body: dict | None = None) -> dict:
        search_id = (body or {}).get("id")
        return {"cancelled": names.cancel(search_id if isinstance(search_id, str) else None)}

    return r
