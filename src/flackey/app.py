from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
import webbrowser
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import uvicorn
from telethon import TelegramClient

from . import __version__, telegram
from . import telemetry as usage
from .config import Settings, save_settings, secure_private_files
from .deezer import DeezerApi
from .events import EventBus, Status
from .inbox import Inbox
from .library import DriveMissing, make_dirs
from .logsetup import log_startup_banner
from .notify import LogNotifier, desktop_notify, drive_missing_note
from .sharing import Sharing
from .single_instance import DataDirInUse, claim_data_dir
from .slskd_binary import SlskdBinaryError
from .slskd_config import SlskdConfigError, read_listen_port, write_share
from .slskd_process import SlskdProcess, install_exit_guards
from .soulseek_link import SoulseekLink
from .source.deezer_bot import DeezerBotSource
from .source.lossless import LosslessProvider
from .source.slskd import SlskdClient, SoulseekProvider
from .store import Store
from .tag_lookup import default_lookup
from .telegram import TelegramLogin, probe_authorized
from .telemetry import errors as usage_errors
from .tools import resource_dir, tool_path
from .web import create_app
from .web.guard import MIN_TOKEN_CHARS, new_token
from .web.pick import Picker, native_picker
from .worker import Worker

log = logging.getLogger(__name__)
# Resolves to <repo>/web/dist under `uv sync` (editable install) and in the Docker image, which is how
# this project is run. A wheel install would resolve elsewhere; the static mount is guarded by
# `ui_dir.exists()` in create_app, so the failure mode is a 404 on `/`, never a crash.
UI_DIR = resource_dir() / "web" / "dist"
WEB_SERVER_START_TIMEOUT_S = 30
# How often the session watcher below looks at the Telethon client, and how much longer it waits after
# a probe that could not reach Telegram at all -- a machine with the wifi off would otherwise be dialling
# Telegram every few seconds for as long as it stays off.
SESSION_POLL_S = 5.0
SESSION_UNREACHABLE_FACTOR = 6
# A fixed API token for a server nobody launches a window for: Docker, where the printed address changes
# with every restart otherwise. Unset, each launch makes its own.
TOKEN_ENV = "FLACKEY_API_TOKEN"
# What `secrets.token_urlsafe` makes: nothing a URL or a form decoder would change on the way.
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


def api_token_from_env(environ=os.environ) -> str:
    """The token every `/api/` request must carry (see `web.guard`). Refuses to start on a fixed one that
    is short, because a guessable token reads as protection and is none, or that holds anything but
    letters, digits, `-` and `_`, because `+`, `%` or `&` can change in the link and lock the owner out."""
    fixed = (environ.get(TOKEN_ENV) or "").strip()
    if not fixed:
        return new_token()
    if len(fixed) < MIN_TOKEN_CHARS or not _TOKEN_CHARS.fullmatch(fixed):
        raise SystemExit(f"{TOKEN_ENV} must be at least {MIN_TOKEN_CHARS} characters, using only letters, "
                         "digits, - and _; `python -c 'import secrets; print(secrets.token_urlsafe(32))'` "
                         "makes one.")
    return fixed


@dataclass
class ServerHandle:
    """Filled in while the server starts so another thread (the desktop window in desktop.py) can learn the
    URL, learn that startup failed, and stop the server. `started` is set exactly once: on success (url
    set), on a startup error (error set), or when run() ends without ever starting."""
    on_started: Callable[[str], None] | None = None
    started: threading.Event = field(default_factory=threading.Event)
    url: str | None = None
    error: BaseException | None = None
    server: uvicorn.Server | None = None
    # Set by the desktop window once it exists, which is after the server has already started -- hence
    # a slot read at call time rather than a callback passed in at construction.
    on_quit: Callable[[], None] | None = None
    # The window's own folder dialog, registered by `desktop.run_in_window` off macOS -- the Mac keeps
    # its AppleScript dialog, which needs no window. A slot for the same reason as `on_quit`: the window
    # that owns the dialog is created after the server that serves `/api/pick-folder`.
    pick_folder: Callable[[Path | None], Path | None] | None = None
    # What every `/api/` request must carry. Kept apart from `url` on purpose: `url` is logged, and the log
    # ends up in bug reports.
    token: str | None = None
    # False until first-run setup is finished: the window then opens on the black Welcome page, and has to be
    # black itself before that page is drawn. Known before `started` is set.
    setup_done: bool = True

    def app_url(self, query: str = "") -> str:
        """The address that opens the UI already holding the token: in the fragment, which the browser
        never sends anywhere, and which the page reads and then strips from the address bar."""
        return f"{self.url}/{query}#t={quote(self.token or '', safe='')}"

    def find_picker(self) -> Picker | None:
        """The folder dialog a request should open right now: the window's, once there is one, and
        otherwise whatever this system can open by itself (AppleScript on macOS, nothing elsewhere)."""
        return self.pick_folder or native_picker()

    def stop(self) -> None:
        """Safe from any thread: uvicorn polls should_exit on its own loop."""
        if self.server is not None:
            self.server.should_exit = True

    def quit_app(self) -> None:
        """End the program from a request handler, the way the owner closing the window would.

        Falls back to stopping the server when there is no window: `flackey start --no-browser` has
        nothing to close."""
        if self.on_quit is not None:
            self.on_quit()
        else:
            self.stop()


async def serve(server: uvicorn.Server, url: str, handle: ServerHandle,
                timeout_s: float = WEB_SERVER_START_TIMEOUT_S) -> None:
    """Run the server; once it is listening, publish the URL through `handle` and call on_started."""
    task = asyncio.create_task(server.serve())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        while not server.started:
            if task.done():
                await task  # re-raises the bind error (port taken, etc.)
                raise RuntimeError("web server did not start")  # serve() returned without ever starting
            if loop.time() >= deadline:
                task.cancel()
                raise RuntimeError("web server did not start")
            await asyncio.sleep(0.1)
    except BaseException as e:
        handle.error = e
        handle.started.set()
        raise
    handle.server = server
    handle.url = url
    handle.started.set()
    log.info("UI at %s", url)
    if handle.on_started is not None:
        handle.on_started(url)
    await task


# How long the browser has to read the launch file before it is deleted.
LAUNCH_FILE_TTL_S = 60.0


def _launch_file(address: str) -> Path:
    """A page, readable by this account only, that forwards the browser to `address`. Opening it puts only
    its path on the `open` command line, where any account on the machine can read it in `ps`; the token
    stays in the file. It is deleted after LAUNCH_FILE_TTL_S, by which time the browser has read it."""
    folder = Path(tempfile.mkdtemp(prefix="flackey-open-"))  # 0700
    page = folder / "open.html"
    target = html.escape(address, quote=True)
    fd = os.open(page, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={target}">'
                f'<title>Flackey</title><a href="{target}">Open Flackey</a>')
    timer = threading.Timer(LAUNCH_FILE_TTL_S, shutil.rmtree, args=(folder,), kwargs={"ignore_errors": True})
    timer.daemon = True
    timer.start()
    return page


def announce(handle: ServerHandle, open_browser: bool) -> None:
    """Browser mode's way in: there is no window to hand the token to, so whoever started the server gets
    the address on stdout -- never through the log -- and, when asked, in their browser, through a private
    launch file rather than on a command line."""
    address = handle.app_url()
    print(f"Flackey is running. Open it at:\n  {address}", flush=True)
    if open_browser:
        try:
            webbrowser.open(_launch_file(address).as_uri())
        except OSError:
            log.exception("could not write the browser launch file; open the printed address instead")


async def supervise_worker(worker, status: dict, poll_s: float = 1.0) -> None:
    """Keep the worker running: start it again after a crash. It used to be gated on Telegram as well,
    because the worker stopped itself when the session died -- and with it every Soulseek download,
    although Soulseek has nothing to do with Telegram. A signed-out Telegram now pauses the Deezer bot
    inside the worker (`Worker._bot_ready`), so there is nothing here to wait for."""
    while True:
        status["worker_running"] = True
        try:
            await worker.run_forever()
        except Exception as e:
            log.exception("worker crashed; retrying in %ss", poll_s)
            usage_errors.report("worker_loop", e)
        finally:
            status["worker_running"] = False
        await asyncio.sleep(poll_s)


async def watch_telegram_session(login: TelegramLogin, status: dict, poll_s: float = SESSION_POLL_S,
                                 probe: Callable[[Any], Awaitable[bool | None]] = probe_authorized) -> None:
    """Notice a revoked Telegram session while the queue is idle.

    Without this the app only finds out on the next request that fails, and a copy with nothing to do
    goes on saying "connected" indefinitely (issue #91). Telethon's update loop is what sees the
    revoke -- it catches the AuthKeyUnregisteredError on its next difference and disconnects the client
    itself -- so a client that has dropped its socket while the app believes it is signed in is the one
    thing worth asking Telegram about.

    Asking is the whole subtlety. Closing the app disconnects the client too, so does a wifi drop, and
    so does a sign-out; only a probe that reaches Telegram and is refused means the session is gone.
    Setting the flag is what publishes the `status` event (`events.Status.__setitem__`) that moves the
    banner and pauses the Deezer bot, which is why nothing less certain may set it."""
    while True:
        await asyncio.sleep(poll_s)
        # Re-read every time: log_out() and reconfigure() build a new client and reassign login.client,
        # and a verdict about the object that was thrown away says nothing about its replacement.
        client = login.client
        if not login.configured or not status.get("telegram_authorized", True) or client.is_connected():
            # Nothing to ask about: no keys at all, a session already known to be gone (the flag is what
            # stops this asking again and again), or a client that is perfectly happy.
            continue
        alive = await probe(client)
        if alive is None:
            # Telegram could not be reached, so the disconnect is still unexplained. Back off: this is
            # the state a machine with no network sits in, and a connect() every poll buys nothing.
            await asyncio.sleep(poll_s * SESSION_UNREACHABLE_FACTOR)
            continue
        if alive is False and login.client is client and status.get("telegram_authorized", True):
            status["telegram_authorized"] = False
            log.error("Telegram signed this app out; sign in again from the UI. The Deezer bot is "
                      "paused until then; Soulseek carries on")


async def connect_telegram(client, on_unreachable: Callable[[str], None] = lambda _code: None) -> bool | None:
    """Connect the saved Telegram session at startup and say whether it is signed in; None when
    Telegram could not be reached at all, and `on_unreachable` hears why as a fixed code.

    This runs before the server and the worker, and Telethon's connect() has no deadline: on a network
    that takes the connection and then answers nothing it waited for the handshake forever, so the app
    never opened and Soulseek -- which needs no Telegram -- never downloaded. Not reached is treated as
    signed out, which pauses only the Deezer bot; Reconnect asks Telegram again
    (`TelegramLogin.status`), so a session that was fine all along comes back without a restart.

    Whatever was cut short, the client is closed afterwards rather than judged by `is_connected()`:
    with a saved sign-in that says yes long before connect() has started the loop that delivers
    replies (`telegram.connect_or_close` has the details). Closed, every later attempt starts clean."""
    timeout_s = telegram.CONNECT_TIMEOUT_S   # read here, not imported: tests shorten it
    try:
        async with asyncio.timeout(timeout_s):
            await client.connect()
            telegram.watch_disconnect(client)
            return await client.is_user_authorized()
    except TimeoutError:
        log.warning("Telegram did not answer within %gs; starting with the Deezer bot paused", timeout_s)
        on_unreachable("timeout")
    except OSError as e:
        log.warning("Telegram is not reachable (%s); starting with the Deezer bot paused", e)
        on_unreachable("network")
    await client.disconnect()
    return None


async def close_streams_on_exit(server, bus: EventBus, poll_s: float = 0.2,
                                also: Callable[[], object] = lambda: None) -> None:
    """uvicorn's Ctrl-C handler only flips `should_exit`; its shutdown then awaits Server.wait_closed(), which
    on Python 3.12 waits for every open connection -- and the page's SSE stream never ends on its own. Closing
    the bus ends the streams, so the connections close and the shutdown completes. `also` ends whatever else
    holds a connection open: a typed search runs for up to a minute."""
    while not server.should_exit:
        await asyncio.sleep(poll_s)
    bus.close()
    also()


async def run_until_server_stops(serve: Coroutine, *loops: Coroutine) -> None:
    """Run the server with its endless background loops; when serve() returns (Ctrl-C), cancel the loops so
    the group finishes. A failing task still cancels the rest (TaskGroup semantics)."""
    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(c) for c in loops]
        tg.create_task(serve).add_done_callback(lambda _: [t.cancel() for t in tasks])


async def start_sidecar(process: SlskdProcess | None) -> None:
    """Start the boot-time slskd alongside the server instead of ahead of it. The window gives the server
    `WEB_SERVER_START_TIMEOUT_S` to answer, and a slskd starting slowly -- the first start of a freshly
    downloaded one waits on the antivirus -- used to spend all of it, so the app died with "web server
    did not start" before any window. Until slskd answers, Soulseek reads as unreachable, the same as a
    sidecar still booting at any other time. Never raises: Soulseek is one provider among several, and
    this task failing would take the whole server down with it."""
    if process is None:
        return
    try:
        await process.start()
    except SlskdBinaryError as exc:
        log.warning("slskd not started: %s", exc)
        usage_errors.report("slskd_start", exc)
    except Exception as exc:
        log.exception("slskd not started")
        usage_errors.report("slskd_start", exc)


def build_providers(settings: Settings, http: httpx.AsyncClient) -> list[LosslessProvider]:
    """One provider per configured network (spec §10). Only the sidecar URL and folder are logged, never the key."""
    providers: list[LosslessProvider] = []
    if settings.soulseek_enabled:
        settings.slskd_downloads.mkdir(parents=True, exist_ok=True)
        client = SlskdClient(settings.slskd_url, settings.slskd_api_key or "", http)
        providers.append(SoulseekProvider(client, settings.slskd_downloads))
        log.info("Soulseek on: slskd at %s, downloads in %s", settings.slskd_url, settings.slskd_downloads)
    return providers


def repair_share(settings: Settings) -> None:
    """Every start: make sure slskd is still sharing the library folder. Idempotent, and a no-op when
    there is no slskd.yml, so a fresh or Telegram-only install pays nothing for it. It is here for the
    copies set up before flackey wrote a share at all -- they would otherwise offer peers nothing (and
    be refused uploads for it) until the owner happened to move their library folder."""
    if not settings.soulseek_enabled:
        return
    try:
        write_share(settings.data_dir, settings.library_root, saved=True)
    except SlskdConfigError as e:
        log.warning("could not point the Soulseek share at the library folder: %s", e)


def make_on_authorized(settings: Settings, status: dict) -> Callable[[], None]:
    """What a finished Telegram sign-in changes. `source_enabled` goes into `status` beside
    `telegram_authorized`, in one update, so the single event that follows carries both: the page reads
    the source flag from health, and a sign-in that published only "authorized" left the sidebar saying
    "Telegram off" until the next full refresh."""
    def on_authorized() -> None:
        status.update(telegram_authorized=True, telegram_unreachable=False, source_enabled=True)
        if not settings.source_enabled or settings.telegram_skipped:
            # A sign-in after a skipped setup step: the bot is a source again.
            save_settings(settings, source_enabled=True, telegram_skipped=False)
    return on_authorized


# -- opt-in usage stats (spec PR #196). Everything below is a no-op until the owner opts in. -------------

USAGE_WATCH_S = 15.0
PORT_SETTLE_S = 600.0


def telegram_state(settings: Settings, status) -> str:
    if not settings.source_enabled:
        return "off"
    if not settings.telegram_configured:
        return "not_set_up"
    return "connected" if status.get("telegram_authorized", True) else "signed_out"


def soulseek_state(settings: Settings, status) -> str:
    if not settings.soulseek_enabled:
        return "off"
    got = (status.get("lossless_provider") or {}).get("status")
    return got if got in ("ok", "not_logged_in") else "unreachable"


def telegram_health(settings: Settings, status) -> tuple[str | None, str | None]:
    """The bot's connection as the source events name it, and why it is down; (None, None) when not in use
    or never signed in (`telegram_skipped`).
    Unlike `telegram_state` it tells an unreachable Telegram from a sign-in that is gone."""
    state = telegram_state(settings, status)
    if state in ("off", "not_set_up"):
        return None, None
    if state == "connected":
        return "ok", None
    if settings.telegram_skipped:
        return None, None
    if status.get("telegram_unreachable"):
        return "unreachable", status.get("telegram_unreachable_reason") or "unknown"
    return "signed_out", "not_logged_in"


def soulseek_health(settings: Settings, status) -> tuple[str | None, str | None]:
    state = soulseek_state(settings, status)
    if state == "off":
        return None, None
    if state == "ok":
        return "ok", None
    if state == "not_logged_in":
        return state, state
    return state, (status.get("lossless_provider") or {}).get("reason") or "unknown"


def port_closed_reason(status) -> str:
    """With a mapping held the router said yes, so what blocks the port is past it (a VPN, a second router)."""
    return "port_blocked" if (status.get("sharing") or {}).get("mapping") else "port_not_mapped"


class SourcesAtLaunch:
    """`source_at_launch`: what was already wrong when the app started, which `source_status_changed` never
    says because it reports changes only. At most one event per source per run of the app; an opt-in mid-run
    counts as the launch (`started`), and a second one does not say it all again.

    Nothing at all in a run that was in first-time setup: the question is asked on Welcome, before there is an
    account to be signed in to, so every new install would read as a Telegram failure. The next launch says it."""

    def __init__(self, clock: Callable[[], float], status):
        self._clock = clock
        self._in_setup = not status.get("setup_done")
        self._said: set[str] = set()
        self._port_due = False           # nothing to say before `app_started`
        self._since = clock()

    def started(self, settings: Settings, status) -> None:
        """With `app_started`, which already covers a source that is fine."""
        self._in_setup = self._in_setup or not status.get("setup_done")      # setup can be run again
        if self._in_setup:
            return
        self._port_due, self._since = "port" not in self._said, self._clock()
        for source, (state, reason) in (("telegram", telegram_health(settings, status)),
                                        ("soulseek", soulseek_health(settings, status))):
            if state not in (None, "ok"):
                self._say(source, state, reason)

    def port(self, settings: Settings, status) -> None:
        """The port's first settled state: open at once, closed only once a second check agrees (the first can
        be a false alarm), unknown when neither came within PORT_SETTLE_S of the launch, or of Soulseek being
        switched on if that was later."""
        if not self._port_due or not status.get("setup_done"):
            return
        if not settings.soulseek_enabled:
            self._since = self._clock()
            return
        sharing = status.get("sharing") or {}
        if sharing.get("reachable") is True:
            state, reason = "open", None
        elif sharing.get("closed_confirmed"):
            state, reason = "closed", port_closed_reason(status)
        elif self._clock() - self._since >= PORT_SETTLE_S:
            state, reason = "unknown", "port_check_failed" if sharing.get("error") else "unknown"
        else:
            return
        self._port_due = False
        self._say("port", state, reason)

    def _say(self, source: str, state: str, reason: str | None) -> None:
        if source not in self._said:
            self._said.add(source)
            usage.emit("source_at_launch", source=source, state=state, reason=reason)


def port_state(status) -> str:
    reachable = (status.get("sharing") or {}).get("reachable")
    return {True: "yes", False: "no"}.get(reachable, "unknown")


def library_size(store: Store) -> int:
    try:
        return int(store.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
    except sqlite3.Error:
        return 0


def emit_app_started(settings: Settings, status, store: Store, session: dict, opted_in: str | None) -> None:
    from datetime import UTC, date, datetime

    from .fingerprint import fpcalc_available
    from .telemetry import buckets

    days = None
    if opted_in:
        try:
            days = (datetime.now(UTC).date() - date.fromisoformat(opted_in)).days
        except ValueError:
            days = None
    usage.emit("app_started", telegram=telegram_state(settings, status),
               soulseek=soulseek_state(settings, status), filing_format=settings.lossless_filing_format,
               library_layout=settings.library_layout, extended_mixes=settings.extended_mixes,
               auto_update_check=settings.auto_update_check, has_ffmpeg=tool_path("ffmpeg") is not None,
               has_fpcalc=fpcalc_available(), library_tracks=buckets.n(library_size(store)),
               port_reachable=port_state(status), days_since_opt_in=buckets.days_since(days),
               previous_exit=session.get("previous_exit"), updated_from=session.get("updated_from"))


async def watch_usage(tel: usage.Telemetry, worker, status, settings: Settings, store: Store,
                      session: dict, poll_s: float = USAGE_WATCH_S,
                      at_launch: SourcesAtLaunch | None = None) -> None:
    """Sample the sources for the day's health and their transitions, and send `app_started` once the
    sidecar and Telegram have had a moment to settle. Reads only; never raises out."""
    at_launch = at_launch or SourcesAtLaunch(tel.clock, status)
    last = tel.clock()
    while True:
        await asyncio.sleep(poll_s)
        try:
            if not tel.enabled:
                last = tel.clock()
                continue
            if session:     # the launch's own start; an opt-in mid-run sends its own (`on_opt_in`)
                emit_app_started(settings, status, store, session, tel.opted_in)
                session.clear()
                at_launch.started(settings, status)
            at_launch.port(settings, status)
            now = tel.clock()
            tg, sk = telegram_state(settings, status), soulseek_state(settings, status)
            tel.health_tick(now - last,
                            soulseek=None if sk == "off" else sk == "ok",
                            telegram=None if tg in ("off", "not_set_up") else tg == "connected")
            last = now
            for source, (state, reason) in (("telegram", telegram_health(settings, status)),
                                            ("soulseek", soulseek_health(settings, status))):
                if state is not None:
                    tel.source_status(source, state, reason)
            port = port_state(status)
            if port != "unknown":
                tel.source_status("port", "open" if port == "yes" else "closed", port_closed_reason(status))
        except Exception:
            log.debug("usage stats watcher tick failed", exc_info=True)


def start_usage(settings: Settings) -> tuple[usage.Telemetry, dict]:
    """The usage-stats client and how the last session ended. Never raises: a broken setting, a full disk or
    a read-only data folder costs the stats for this launch, never the launch."""
    try:
        tel = usage.from_settings(settings, __version__)
    except Exception:
        log.debug("usage stats unavailable this launch", exc_info=True)
        tel = usage.Telemetry(settings.data_dir, version=__version__, mode="off")
    usage.install(tel)
    try:
        session = tel.start_session()
    except Exception:
        log.debug("usage stats could not start the session", exc_info=True)
        session = {}
    return tel, session


def end_usage(tel: usage.Telemetry) -> None:
    """Save and close the stats at quit. Never raises: slskd still has to stop and the port go back after."""
    try:
        tel.end_session()
    except Exception:
        log.debug("usage stats could not close the session", exc_info=True)
    finally:
        usage.uninstall()


async def run_usage_sender(tel: usage.Telemetry, retry_s: float = 30.0) -> None:
    """The sender, restarted after a failure: it must never take the app down with it."""
    while True:
        try:
            await tel.run()
        except Exception:
            log.debug("usage stats sender stopped; restarting", exc_info=True)
        await asyncio.sleep(retry_s)


# Threads only for name lookups. asyncio resolves host names on the loop's default executor, which is
# also where every `asyncio.to_thread` runs -- yt-dlp downloads, fingerprinting, verifying, converting. With
# a playlist's worth of those going, a lookup waited behind them until its connect timeout ran out: every
# call to Deezer, Discogs and the update check failed with an empty `ConnectTimeout`, while slskd, reached
# by IP address with no lookup, kept answering (0.8 QA bug 8: 10 of 14 tracks filed with no genre or label).
DNS_THREADS = 4


def resolve_names_on_own_threads(loop: asyncio.AbstractEventLoop,
                                 pool: ThreadPoolExecutor | None = None) -> ThreadPoolExecutor:
    """Make `loop` look host names up on a small pool of its own instead of the default executor. Returns
    the pool, which the caller shuts down with the loop."""
    pool = pool or ThreadPoolExecutor(max_workers=DNS_THREADS, thread_name_prefix="dns")

    async def getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        return await loop.run_in_executor(pool, socket.getaddrinfo, host, port, family, type, proto, flags)

    loop.getaddrinfo = getaddrinfo   # type: ignore[method-assign]
    return pool


async def _run(settings: Settings, handle: ServerHandle) -> None:
    dns = resolve_names_on_own_threads(asyncio.get_running_loop())
    try:
        await _run_app(settings, handle)
    finally:
        dns.shutdown(wait=False)


async def _run_app(settings: Settings, handle: ServerHandle) -> None:
    for d in (settings.data_dir, settings.tmp_dir, settings.spectrogram_dir, settings.rejected_dir,
              settings.lossless_raw_dir):
        d.mkdir(parents=True, exist_ok=True)
    # Not on a drive that is unplugged: that would put its mount point on the boot disk, or on a Mac fail and
    # stop the app from opening at all. The worker files nothing there until it is back (`_watch_drive`).
    try:
        make_dirs(settings.library_root)
    except DriveMissing as e:
        log.warning("library folder %s: %s; tracks will wait for it", settings.library_root, e)
    # Before anything that touches the database or the sidecar. The window claims this already; this is
    # for `flackey start` in a terminal, which would otherwise fail on the port beside a running app and
    # stop that app's slskd on its way out (the exit guard below finds it by pid file).
    if not claim_data_dir(settings.data_dir):
        raise DataDirInUse(f"Flackey is already running on {settings.data_dir}")
    repair_share(settings)
    log_startup_banner(settings, __version__)
    store = Store(settings.db_path)
    tel, session = start_usage(settings)
    usage_errors.install_hooks()
    asyncio.get_running_loop().set_exception_handler(usage_errors.asyncio_handler)
    bus = EventBus()
    # `telegram_unreachable` tells "signed out" from "signed in, as far as anyone knows, but Telegram
    # did not answer": both pause the Deezer bot, only one of them is fixed by signing in.
    status = Status(bus, telegram_authorized=True, telegram_unreachable=False, worker_running=False,
                    setup_done=store.get_setting("setup_done") == "1",
                    source_enabled=settings.source_enabled)
    handle.setup_done = bool(status["setup_done"])
    on_authorized = make_on_authorized(settings, status)

    def on_answer(signed_in: bool) -> None:
        if signed_in and not status.get("telegram_authorized", True):
            status.update(telegram_authorized=True, telegram_unreachable=False)
            log.info("Telegram answered and the session is signed in; the Deezer bot is back on")
        elif not signed_in and status.get("telegram_unreachable"):
            status["telegram_unreachable"] = False   # reached after all, and signed out: say so

    # Telethon's constructor rejects a falsy api_id/api_hash outright (`not api_id or not api_hash`
    # raises ValueError before any network use), so `0`/`""` would crash right here -- verified against
    # telethon/client/telegrambaseclient.py. Placeholder non-empty values satisfy that check; they are
    # never used to talk to Telegram because `client.connect()` is skipped below when unconfigured.
    def make_client() -> TelegramClient:
        secure_private_files(settings)  # a sign-out deletes the session; the next one must start private too
        return TelegramClient(str(settings.session_path), settings.telegram_api_id or 1,
                              settings.telegram_api_hash or "unconfigured")

    client = make_client()
    if not settings.telegram_configured:
        status["telegram_authorized"] = False
        log.info("Telegram keys not configured: the setup screen asks for them, or set them in Settings")
        login = TelegramLogin(client, False, on_authorized=on_authorized, make_client=make_client,
                              on_answer=on_answer)
    else:
        authorized = await connect_telegram(
            client, lambda code: status.update(telegram_unreachable_reason=code))
        if authorized is None:
            status.update(telegram_authorized=False, telegram_unreachable=True)
        elif not authorized:
            status["telegram_authorized"] = False
            log.error("Telegram login required, sign in from the setup screen in the UI; the Deezer bot is "
                      "paused until then")
        login = TelegramLogin(client, True, on_authorized=on_authorized, make_client=make_client,
                              on_answer=on_answer)

    http = httpx.AsyncClient(timeout=20)
    providers = build_providers(settings, http)

    # Lazy by design: this only ever starts an *already-installed* slskd (start() never downloads). The
    # download itself is triggered from the setup wizard's `POST /api/setup/slskd` (web/library.py), never
    # from here or at import time -- a first run with no slskd installed must still start the app. It is
    # started by `start_sidecar` below, beside the server rather than before it.
    slskd_process: SlskdProcess | None = None
    if settings.soulseek_enabled:
        slskd_process = SlskdProcess(settings.data_dir, settings.slskd_url, settings.slskd_api_key or "")
        # A backstop for exits that skip the `finally` below. No signal handlers from here: in browser
        # mode uvicorn already turns Ctrl-C/SIGTERM into a clean stop, and the desktop sets its own.
        install_exit_guards(settings.data_dir, signals=())
    # Sign-out (TelegramLogin.log_out) rebuilds the client and reassigns login.client; the source must
    # dereference it fresh on every call rather than hold the object that was just made unusable.
    source = DeezerBotSource(client, settings.source_bot_username, DeezerApi(http), get_client=lambda: login.client)
    worker = Worker(store, source, LogNotifier(), settings, status=status,
                    providers=providers, http=http, tag_lookup=default_lookup(http, settings.data_dir))
    worker.on_found = lambda track: desktop_notify("Flackey found a track you were waiting for",
                                                   f"{track} is in your library now.")
    worker.on_drive_missing = lambda drive: desktop_notify(*drive_missing_note(drive))
    inbox = Inbox(store, prefer_extended=lambda: settings.prefer_extended,
                  library_root=lambda: settings.library_root)

    if not UI_DIR.exists():
        log.warning("UI not built: run `npm --prefix web run build`")
    # The wizard's Soulseek step drives this: saving credentials restarts the sidecar under them and
    # rebuilds `worker.providers`, so the owner learns on the spot whether the account signed in --
    # which, on Soulseek, is also the only confirmation that a new account now exists.
    # The port has to come from the sidecar's own config: the owner may have changed it, and
    # opening a different one than slskd listens on would look like it worked and share nothing.
    sharing = Sharing(settings, status, http, port=read_listen_port(settings.data_dir))
    link = SoulseekLink(settings, worker, http, build_providers=build_providers,
                        on_connected=sharing.start_refresh)
    link.adopt(slskd_process)
    api = create_app(store, worker, inbox, settings, ui_dir=UI_DIR, status=status, bus=bus, login=login,
                     link=link, sharing=sharing, quit_app=handle.quit_app,
                     find_picker=handle.find_picker, api_token=handle.token)
    # No `loop=` choice matters here: uvicorn's loop factory is only consulted by `Server.run()`, and this
    # awaits `Server.serve()` inside the loop the caller's `asyncio.run` already made -- which on Windows
    # is the Proactor loop that the slskd subprocess needs (a selector loop cannot spawn one there).
    server = uvicorn.Server(uvicorn.Config(api, host=settings.web_host, port=settings.web_port,
                                           log_level="warning", log_config=None))

    # Must match `settings.web_host` exactly, not just resolve to the same machine: "localhost" can
    # resolve to the IPv6 loopback first, and if anything else is listening on this port over IPv6 (a
    # stray dev server, say), the window silently loads that instead of failing to connect. The
    # exception is a wildcard bind (Docker's web_host="0.0.0.0"): nothing there is directly connectable,
    # so the desktop-window/browser-opening and log-message cases both want "localhost" instead --
    # and open_browser is never true in that mode anyway (`flackey start --no-browser`).
    display_host = "localhost" if settings.web_host in ("0.0.0.0", "::") else settings.web_host
    url = f"http://{display_host}:{settings.web_port}"

    # Opting in mid-run counts as this launch's start: the session begins at that click.
    at_launch = SourcesAtLaunch(tel.clock, status)

    def on_opt_in(info: dict) -> None:
        emit_app_started(settings, status, store, info, tel.opted_in)
        at_launch.started(settings, status)

    tel.on_opt_in = on_opt_in

    log.info("flackey started, worker running")
    try:
        await run_until_server_stops(
            serve(server, url, handle),
            start_sidecar(slskd_process),
            supervise_worker(worker, status),
            link.supervise(),
            close_streams_on_exit(server, bus, also=api.state.name_search.cancel),
            api.state.name_search.remove_leftovers(),
            watch_telegram_session(login, status),
            sharing.run_forever(),
            run_usage_sender(tel),
            watch_usage(tel, worker, status, settings, store, session, at_launch=at_launch))
    finally:
        server.should_exit = True
        end_usage(tel)
        await api.state.name_search.close()     # while the sidecar that keeps the search still runs
        await sharing.release()       # give the port back before the sidecar that used it goes away
        if link.process is not None:      # the link owns the handle after adopt(); it may have replaced it
            await link.process.stop()
        await http.aclose()
        await login.client.disconnect()


async def run(settings: Settings, open_browser: bool = True, handle: ServerHandle | None = None) -> None:
    """With no `handle` this is browser mode, which prints the address with the token in it; the desktop
    window passes its own handle and opens that address itself."""
    if handle is None:
        handle = ServerHandle()
        handle.on_started = lambda _url: announce(handle, open_browser)
    try:
        if handle.token is None:
            handle.token = api_token_from_env()
        # Read once; slskd, ffmpeg and PowerShell inherit the environment and have no use for the API's key.
        os.environ.pop(TOKEN_ENV, None)
        await _run(settings, handle)
    finally:
        handle.started.set()  # wakes a waiting thread even when startup died before the server existed
