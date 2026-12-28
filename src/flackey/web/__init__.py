from __future__ import annotations

import dataclasses
import logging
import os
import sys
from enum import Enum
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..attempts import raw_size_bytes
from ..config import Settings, platform_name
from ..events import EventBus, Status
from ..fingerprint import fpcalc_available
from ..inbox import Inbox
from ..models import Request as TrackRequest
from ..models import RequestKind, RequestState, Verdict
from ..name_search import NameSearch, _shown
from ..picked import from_json, held_pick, was_discarded
from ..store import Store
from ..telegram import TelegramLogin
from ..worker import Worker, format_line
from .guard import (
    GuardMiddleware,
    from_the_app,
    new_salt,
    new_token,
    session_cookie_name,
    session_cookie_value,
)

log = logging.getLogger(__name__)
SETUP_DONE_KEY = "setup_done"
# Serves /docs, /redoc and /openapi.json from a source run on this machine when set to "1".
DOCS_ENV = "FLACKEY_API_DOCS"
NO_UI = ("<h1>flackey</h1><p>The UI is not built. Run <code>npm --prefix web install &amp;&amp; "
         "npm --prefix web run build</code>, then reload. API at <a href='/api/health'>/api/health</a>.</p>")
# Every route is `async def` on purpose: FastAPI runs plain `def` routes in a threadpool, and the Store's
# sqlite connection was created on the event-loop thread. The handlers do only sqlite reads of a few
# milliseconds, so they can stay on the loop.


def to_dict(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj):
        return {f.name: to_dict(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, list):
        return [to_dict(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_dict(v) for k, v in obj.items()}
    return obj


class Bundles:
    """Everything the page needs about one request, in one JSON object."""

    def __init__(self, store: Store):
        self.store = store

    def request(self, rid: int) -> dict:
        r = self.store.get_request(rid)  # KeyError propagates
        catalog = self.store.get_catalog_track(r.catalog_track_id) if r.catalog_track_id else None
        track = None
        if r.track_id:
            try:
                track = self.track(r.track_id)
            except KeyError:
                track = None
        return {"request": to_dict(r), "candidates": to_dict(self.store.get_candidates(rid)),
                "catalog": to_dict(catalog), "track": track,
                "rejection": to_dict(self.store.get_rejection_for_request(rid)),
                "held": to_dict(self.store.held_lossless(rid)),
                "attempt": self.attempt(rid),
                "reference": self.reference(rid),
                "picked": self.picked(r) if r.kind == RequestKind.TEXT else None}

    def picked(self, req: TrackRequest) -> dict | None:
        """The file a person picked by hand for this request, as the page shows it; None for any other.
        `held` is there while a check doubts the file and the person has not decided, `discarded` once
        they discarded it."""
        raw = self.store.picked_file(req.id)
        if raw is None:
            return None
        try:
            f = from_json(raw)
        except ValueError:
            return None
        f = dataclasses.replace(f, path=_shown(f.path))
        h = held_pick(self.store, req.id) if req.state == RequestState.REJECTED else None
        held = None if h is None else {"rejection_id": h.rejection.id, "warnings": h.warnings, "listened": h.listened,
                                       "audio": f"/api/rejections/{h.rejection.id}/audio"}
        return {"filename": f.name, "folder": f.folder.replace("\\", "/").rsplit("/", 1)[-1], "extension": f.extension,
                "size": f.size, "length_s": f.length_s, "sample_rate": f.sample_rate, "bit_depth": f.bit_depth,
                "held": held,
                "discarded": h is None and was_discarded(self.store, req.id)}

    def attempt(self, rid: int) -> dict | None:
        """The latest lossless attempt, its `outcome` being what the whole pass concluded
        (`Store.lossless_outcome`). The page words that outcome; worded from the last row alone it said
        "nothing matched" for a pass whose earlier spelling found a different recording, while the worker
        was already waiting on the different recording."""
        attempt, outcome = self.store.lossless_outcome(rid)
        if attempt is None:
            return None
        # A filed track is about the attempt that filed it. A later search for that track's extended mix
        # (issue #187) adds attempt rows of its own, and one that missed says nothing about the file.
        filing = self._filing_attempt(rid)
        if filing is not None and filing.id != attempt.id:
            return {**to_dict(filing), "no_results": False}
        # `no_results`: the `no_pick` was an empty search, which the page words as such (`models.miss_reason`).
        # Stored with the verdict when the pass ended, so drawing the queue reads one column, not every row.
        return {**to_dict(dataclasses.replace(attempt, outcome=outcome)),
                "no_results": self.store.lossless_no_results(rid, outcome)}

    def _filing_attempt(self, rid: int):
        r = self.store.get_request(rid)
        if not r.track_id:
            return None
        for e in self.store.list_evidence(r.track_id):
            if e.kind == "source" and e.value.get("attempt_id"):
                try:
                    a = self.store.get_attempt(int(e.value["attempt_id"]))
                except KeyError:
                    return None
                return a if a.request_id == rid else None
        return None

    def reference(self, rid: int) -> dict | None:
        """What this request was fingerprinted against, as the page needs it: which audio, and where in it
        the excerpt was taken from. Not the fingerprints themselves -- those are tens of kilobytes of
        integers per request, and no page has anything to do with them.

        It is here because a rejected row now has to say what "a different recording" was different *from*
        (issue #92). A Deezer preview it can play; a YouTube video it links to, at the second the excerpt
        started, because that audio is the owner's own link and nothing local holds a copy of it."""
        stored = self.store.get_reference(rid)
        if stored is None:
            return None
        return {"kind": stored["kind"], "ref": str(stored["ref"]),
                "excerpt_start_s": stored.get("excerpt_start_s")}

    def track(self, tid: int) -> dict:
        t = self.store.get_track(tid)
        d = to_dict(t)
        d["catalog"] = to_dict(self.store.get_catalog_track(t.catalog_track_id)) if t.catalog_track_id else None
        verdict = Verdict(True, t.fmt, t.bitrate_kbps, t.cutoff_hz, "", bit_depth=t.bit_depth, sample_rate=t.sample_rate)
        d["format"] = {"fmt": t.fmt, "bit_depth": t.bit_depth, "sample_rate": t.sample_rate, "source": t.source,
                       "source_fmt": t.source_fmt, "label": format_line(verdict, t.source, t.source_fmt)}
        d["evidence"] = [{"kind": e.kind, "value": e.value} for e in self.store.list_evidence(tid)]
        return d


def create_app(store: Store, worker: Worker, inbox: Inbox, settings: Settings, ui_dir: Path | None = None,
               status: Status | dict | None = None, bus: EventBus | None = None, opener=None, picker=None,
               login: TelegramLogin | None = None, link=None, sharing=None,
               quit_app=None, find_picker=None, api_token: str | None = None) -> FastAPI:
    """`picker` is one fixed folder dialog (the tests hand in a fake); `find_picker` is asked on every
    request instead, which is how the desktop window's dialog reaches a server that was built before the
    window existed. With neither, the platform's own: AppleScript on macOS, none elsewhere.

    `api_token` is what every `/api/` request must present (see `web.guard`); without one the app makes
    its own, which nothing outside this process can then know. It is kept on `app.state.api_token` for
    the code that started the server, and is never part of any response."""
    # here, not at module top: the routers import `Bundles` from this module
    from . import library, lossless, pick, report, requests, search, stream, telegram, update
    from . import sharing as sharing_web  # aliased: `sharing` here is the service, not the module
    from . import telemetry as telemetry_web

    bus = bus if bus is not None else EventBus()
    if status is None:
        status = Status(bus, telegram_authorized=True, worker_running=False,
                        setup_done=store.get_setting(SETUP_DONE_KEY) == "1")
    elif isinstance(status, Status) and status.bus is None:
        status.bus = bus
    bundles = Bundles(store)

    def on_change(kind: str, oid: int) -> None:
        if kind == "request":
            bus.publish("request", bundles.request(oid))
        elif kind == "track":
            bus.publish("track", bundles.track(oid))
        else:
            bus.publish("queue", None)

    store.listeners.append(on_change)

    # The API map is for a developer running from source who asks for it (FLACKEY_API_DOCS=1). The packaged
    # app has no use for it, and a server listening beyond this machine (Docker) would hand it to the
    # network without the token.
    docs = (os.environ.get(DOCS_ENV) == "1" and not getattr(sys, "frozen", False)
            and settings.web_host in library.LOOPBACK)
    app = FastAPI(title="flackey", version=__version__, **({} if docs else
                  {"docs_url": None, "redoc_url": None, "openapi_url": None}))
    token = api_token or new_token()
    app.state.api_token = token
    salt = new_salt()        # this launch's: the media cookie from an earlier one is not taken
    # No CORS middleware on purpose: the UI is served from this origin, and the Vite dev server proxies
    # `/api`, so no other origin has a reason to read or drive the API.
    app.add_middleware(GuardMiddleware, token=token, allowed_hosts=settings.allowed_hosts,
                       port=settings.web_port, salt=salt)

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code >= 500:
            log.error("%s %s -> %d %s", request.method, request.url.path, exc.status_code, exc.detail)
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Something went wrong. The log has the details."})

    @app.post("/api/session")
    async def session(request: Request, response: Response) -> dict:
        """Give the page's media elements a way in: `<audio>`, `<img>` and `EventSource` cannot send the
        token header, so the page calls this once with it and they ride on the cookie it sets. Strict and
        HttpOnly, so no other site sends it and no script reads it; the guard lets it open reads only."""
        from_the_app(request)
        response.set_cookie(session_cookie_name(settings.web_port), session_cookie_value(token, salt),
                            httponly=True, samesite="strict", path="/api")
        return {"ok": True}

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True, "version": __version__,
                # Which system the app is running on, so the page can draw a Mac title bar or a Windows
                # one and word "Finder" or "File Explorer" -- the page cannot tell from inside WebView2.
                "platform": platform_name(),
                "telegram_authorized": bool(status.get("telegram_authorized", True)),
                # Signed in as far as anyone knows, but Telegram did not answer (app.connect_telegram):
                # the page says "can't reach Telegram" rather than "signed out".
                "telegram_unreachable": bool(status.get("telegram_unreachable", False)),
                "worker_running": bool(status.get("worker_running", False)),
                "setup_done": bool(status.get("setup_done", False)),
                "telegram_configured": settings.telegram_configured,
                # From `status`, so a sign-in or a skip reaches the page on the event that follows it;
                # the setting is the fallback for a process that never puts the flag in `status`.
                "source_enabled": bool(status.get("source_enabled", settings.source_enabled)),
                "sharing": status.get("sharing"),
                # Whether the library's drive is plugged in, and how many tracks wait for it (the worker's
                # `_drive_changed`). None before the worker's first look.
                "library_drive": status.get("library_drive"),
                "lossless": {"enabled": settings.lossless_enabled, "provider": status.get("lossless_provider"),
                             "fpcalc": fpcalc_available(), "attempts_24h": store.attempt_counts(24),
                             "raw_mb": round(raw_size_bytes(settings.lossless_raw_dir) / 1e6, 1)}}


    def soulseek_set_up() -> bool:
        return bool(getattr(worker, "providers", []))

    app.include_router(requests.router(store, worker, inbox, bundles, settings, soulseek_set_up))
    app.include_router(stream.router(bus, status))
    app.include_router(library.router(store, settings, status, bundles, link=link,
                                      **({"opener": opener} if opener else {})))
    app.include_router(telegram.router(login, status, settings))
    app.include_router(pick.router((lambda: picker) if picker is not None
                                   else find_picker or pick.native_picker))
    app.include_router(lossless.router(store, worker))
    app.state.name_search = NameSearch(store, lambda: getattr(worker, "providers", []))
    app.include_router(search.router(app.state.name_search, store, soulseek_set_up))
    app.include_router(sharing_web.router(sharing))
    app.include_router(update.router(status, settings, quit_app=quit_app))
    app.include_router(telemetry_web.router())
    app.include_router(report.router(settings, status, store=store, api_token=token,
                                     **({"opener": opener} if opener else {})))

    if ui_dir is not None and ui_dir.exists():
        app.mount("/", StaticFiles(directory=str(ui_dir), html=True), name="ui")
    else:
        @app.get("/", response_class=HTMLResponse)
        async def no_ui() -> str:
            return NO_UI
    return app
