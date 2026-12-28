import asyncio
import os
import sys
import time
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest

from flackey.app import start_sidecar, supervise_worker
from flackey.slskd_binary import SlskdBinaryError


async def test_supervisor_runs_the_worker_however_telegram_comes_and_goes():
    """Telegram used to gate the worker, and with it every Soulseek download: signed out at launch, it
    never started. A signed-out account now only pauses the Deezer bot inside the worker, so the
    supervisor starts it signed out and neither a sign-in nor a sign-out stops or restarts it."""
    status = {"telegram_authorized": False, "worker_running": False}
    runs = []
    cancelled = []

    class W:
        async def run_forever(self):
            runs.append(status["worker_running"])
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(1)
                raise

    task = asyncio.create_task(supervise_worker(W(), status, poll_s=0.01))
    await asyncio.sleep(0.05)
    assert runs == [True] and status["worker_running"] is True    # started while signed out
    for signed_in in (True, False):
        status["telegram_authorized"] = signed_in
        await asyncio.sleep(0.05)
    assert runs == [True] and cancelled == [] and status["worker_running"] is True   # the same run throughout
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert status["worker_running"] is False


async def test_supervisor_keeps_running_after_worker_crash():
    status = {"telegram_authorized": True, "worker_running": False}
    runs = []

    class CrashingW:
        async def run_forever(self):
            runs.append(status["worker_running"])
            if len(runs) == 1:
                raise RuntimeError("worker crashed")
            await asyncio.Event().wait()   # the restart is proven; stay up until cancelled

    task = asyncio.create_task(supervise_worker(CrashingW(), status, poll_s=0.01))
    loop = asyncio.get_event_loop()
    deadline = loop.time() + 2.0
    while len(runs) < 2 and loop.time() < deadline:
        await asyncio.sleep(0.01)
    assert runs == [True, True]            # a genuine restart happened, not just the first crash
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert status["worker_running"] is False


async def test_streams_close_once_the_server_is_told_to_exit():
    from flackey.app import close_streams_on_exit
    from flackey.events import EventBus

    class FakeServer:
        should_exit = False

    server, bus = FakeServer(), EventBus()
    q = bus.subscribe()
    stopped = []
    task = asyncio.create_task(close_streams_on_exit(server, bus, poll_s=0.01, also=lambda: stopped.append(1)))
    await asyncio.sleep(0.03)
    assert q.empty() and not stopped
    server.should_exit = True
    await asyncio.wait_for(task, 1.0)
    assert stopped
    assert q.get_nowait() is None


async def test_background_loops_stop_when_the_server_returns():
    """Ctrl-C makes uvicorn's serve() return; the supervisor loop is endless and must be cancelled with it."""
    from flackey.app import run_until_server_stops

    async def serve():
        await asyncio.sleep(0.01)

    async def endless():
        while True:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(run_until_server_stops(serve(), endless()), 1.0)


async def test_serve_publishes_the_url_once_the_server_is_listening():
    from flackey.app import ServerHandle, serve

    class FakeServer:
        started = False
        should_exit = False

        async def serve(self):
            await asyncio.sleep(0.01)
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.01)

    opened = []
    server, handle = FakeServer(), ServerHandle(on_started=opened.append)
    task = asyncio.create_task(serve(server, "http://localhost:1", handle))
    await asyncio.wait_for(asyncio.to_thread(handle.started.wait, 1.0), 2.0)
    assert handle.url == "http://localhost:1" and handle.error is None and opened == ["http://localhost:1"]
    handle.stop()                      # what the desktop window does when it closes
    await asyncio.wait_for(task, 1.0)  # serve() returns because should_exit was set


async def test_serve_reports_a_startup_failure_through_the_handle():
    from flackey.app import ServerHandle, serve

    class FailingServer:
        started = False
        should_exit = False

        async def serve(self):
            raise OSError("address already in use")

    handle = ServerHandle()
    try:
        await serve(FailingServer(), "http://localhost:1", handle)
    except OSError:
        pass
    else:
        raise AssertionError("bind error must propagate")
    assert handle.started.is_set() and isinstance(handle.error, OSError) and handle.url is None


async def test_run_wakes_a_waiting_thread_even_when_startup_fails_before_the_server_exists(tmp_path):
    from unittest.mock import patch

    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    handle = ServerHandle()
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib")

    # Simulate startup failure before the server exists by raising from log_startup_banner
    with patch("flackey.app.log_startup_banner", side_effect=RuntimeError("boom")):
        try:
            await run(settings, handle=handle)
        except RuntimeError as e:
            assert str(e) == "boom"
        else:
            raise AssertionError("error must propagate")

    # The guarantee: even though the server was never created, the waiting thread wakes up
    assert handle.started.is_set()


async def test_a_fixed_token_is_not_handed_down_to_child_processes(tmp_path, monkeypatch):
    """Security review 2026-11-24: slskd, ffmpeg and PowerShell inherit the environment, and none of them
    has any use for the key to the app's API. It is read once at start and then taken out."""
    from unittest.mock import patch

    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    monkeypatch.setenv("FLACKEY_API_TOKEN", "k" * 40)
    handle = ServerHandle()
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib")
    with patch("flackey.app.log_startup_banner", side_effect=RuntimeError("stop here")), \
            pytest.raises(RuntimeError):
        await run(settings, handle=handle)
    assert handle.token == "k" * 40
    assert "FLACKEY_API_TOKEN" not in os.environ


def test_build_providers_follows_the_api_key_and_never_logs_it(tmp_path, caplog):
    import httpx

    from flackey.app import build_providers
    from flackey.config import Settings
    from flackey.source.slskd import SoulseekProvider

    caplog.set_level("DEBUG")
    http = httpx.AsyncClient()
    off = Settings(_env_file=None, data_dir=tmp_path)
    assert build_providers(off, http) == []
    on = Settings(_env_file=None, data_dir=tmp_path, slskd_api_key="very-secret-key")
    providers = build_providers(on, http)
    assert len(providers) == 1 and isinstance(providers[0], SoulseekProvider)
    assert providers[0].downloads == tmp_path / "slskd" / "downloads" and providers[0].downloads.is_dir()
    assert "very-secret-key" not in caplog.text


def test_boot_points_the_soulseek_share_at_the_library_folder(tmp_path):
    """A copy set up before flackey wrote shares at all has a slskd.yml with no `shares` key, so it
    offers peers nothing. Starting the app repairs that rather than waiting for a library move."""
    import yaml

    from flackey.app import repair_share
    from flackey.config import Settings
    from flackey.slskd_config import config_path, write_credentials

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        slskd_api_key="k")
    write_credentials(settings.data_dir, "digger", "not-a-real-password")   # no share: the old shape
    repair_share(settings)
    data = yaml.safe_load(config_path(settings.data_dir).read_text())
    assert data["shares"]["directories"] == [str(settings.library_root)]
    assert data["soulseek"]["username"] == "digger"      # the repair touches nothing else

    repair_share(settings)                               # every boot, so it has to stay a no-op
    data = yaml.safe_load(config_path(settings.data_dir).read_text())
    assert data["shares"]["directories"] == [str(settings.library_root)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths")
def test_boot_keeps_sharing_a_saved_whole_drive_and_warns(tmp_path, caplog):
    """An update must not quietly stop sharing a library folder that the newer rules would refuse."""
    import yaml

    from flackey.app import repair_share
    from flackey.config import Settings
    from flackey.slskd_config import config_path, write_credentials

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=Path("/Volumes/MyDrive"),
                        slskd_api_key="k")
    write_credentials(settings.data_dir, "digger", "not-a-real-password")
    caplog.set_level("WARNING")
    repair_share(settings)
    assert yaml.safe_load(config_path(settings.data_dir).read_text())["shares"]["directories"] == [
        "/Volumes/MyDrive"]
    assert "would not be accepted" in caplog.text


def test_boot_stops_sharing_a_saved_library_that_holds_the_home_folder(tmp_path, monkeypatch, caplog):
    """The startup repair takes a refused library out of the share rather than leaving it shared."""
    import yaml

    from flackey.app import repair_share
    from flackey.config import Settings
    from flackey.slskd_config import config_path, write_credentials

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=home, slskd_api_key="k")
    write_credentials(settings.data_dir, "digger", "not-a-real-password")
    path = config_path(settings.data_dir)
    config = yaml.safe_load(path.read_text())
    config["shares"] = {"directories": [str(home)]}       # written by a build that let it through
    path.write_text(yaml.safe_dump(config))
    caplog.set_level("WARNING")

    repair_share(settings)

    assert yaml.safe_load(path.read_text())["shares"]["directories"] == []
    assert "Soulseek share" in caplog.text


def test_boot_writes_no_config_when_soulseek_was_never_set_up(tmp_path, caplog):
    """Neither an install without Soulseek nor one whose slskd.yml cannot be parsed may stop a boot."""
    from flackey.app import repair_share
    from flackey.config import Settings
    from flackey.slskd_config import config_path

    off = Settings(_env_file=None, data_dir=tmp_path / "off", library_root=tmp_path / "lib")
    repair_share(off)
    assert not config_path(off.data_dir).exists()

    on = Settings(_env_file=None, data_dir=tmp_path / "on", library_root=tmp_path / "lib",
                  slskd_api_key="k")
    repair_share(on)                                     # Soulseek on, but nothing written yet
    assert not config_path(on.data_dir).exists()

    path = config_path(on.data_dir)
    path.parent.mkdir(parents=True)
    path.write_text("- not\n- a mapping\n")
    caplog.set_level("WARNING")
    repair_share(on)                                     # must warn, not raise
    assert "Soulseek share" in caplog.text


def test_on_authorized_turns_the_source_back_on_in_status_and_on_disk(tmp_path):
    """Signing in after a skipped Telegram step is what makes the bot a source again. The page reads
    `source_enabled` from health, so the flag has to reach `status` -- and in the same event as
    `telegram_authorized`, or the sidebar keeps saying "Telegram off"."""
    import json

    from flackey.app import make_on_authorized
    from flackey.config import Settings
    from flackey.events import EventBus, Status

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        source_enabled=False)
    published: list[dict] = []

    class Recorder(EventBus):
        def publish(self, name, data):
            published.append(data)

    status = Status(Recorder(), telegram_authorized=False, source_enabled=False)
    make_on_authorized(settings, status)()

    assert status["source_enabled"] is True and status["telegram_authorized"] is True
    assert published == [{"telegram_authorized": True, "telegram_unreachable": False, "source_enabled": True}]
    assert settings.source_enabled is True
    assert json.loads(settings.settings_path.read_text())["source_enabled"] is True


async def test_desktop_window_url_uses_the_exact_host_the_server_bound_to(tmp_path):
    """"localhost" can resolve to the IPv6 loopback before 127.0.0.1 -- if anything else on the machine
    is listening on the same port over IPv6, a webview pointed at "localhost" silently loads that instead
    of Flackey. The URL handed to the window (and to `webbrowser.open`) must name the literal host the
    server bound to, `settings.web_host`, not a hostname that can resolve to a different address."""
    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        web_host="127.0.0.1", web_port=0, source_enabled=False)
    handle = ServerHandle()
    task = asyncio.create_task(run(settings, open_browser=False, handle=handle))
    await asyncio.wait_for(asyncio.to_thread(handle.started.wait, 10.0), 15.0)
    try:
        assert handle.error is None
        assert handle.url is not None and handle.url.startswith(f"http://{settings.web_host}:")
        assert "localhost" not in handle.url
    finally:
        handle.stop()
        await asyncio.wait_for(task, 5.0)


@pytest.mark.parametrize("setup_done", [False, True])
async def test_the_window_learns_whether_setup_is_done_before_it_opens(tmp_path, setup_done):
    from flackey.app import ServerHandle, run
    from flackey.config import Settings
    from flackey.store import Store

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        web_port=0, source_enabled=False)
    if setup_done:
        settings.data_dir.mkdir()
        Store(settings.db_path).set_setting("setup_done", "1")
    handle = ServerHandle()
    task = asyncio.create_task(run(settings, open_browser=False, handle=handle))
    try:
        assert await asyncio.to_thread(handle.started.wait, 10)
        assert handle.setup_done is setup_done
    finally:
        handle.stop()
        await asyncio.wait_for(task, timeout=10)


async def test_desktop_window_url_falls_back_to_localhost_for_a_wildcard_bind(tmp_path):
    """Docker binds web_host="0.0.0.0"; nothing is directly connectable at that address, so the URL
    handed to on_started (and logged) should still say "localhost", not the wildcard itself."""
    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        web_host="0.0.0.0", web_port=0, source_enabled=False)
    handle = ServerHandle()
    task = asyncio.create_task(run(settings, open_browser=False, handle=handle))
    await asyncio.wait_for(asyncio.to_thread(handle.started.wait, 10.0), 15.0)
    try:
        assert handle.error is None
        assert handle.url is not None and handle.url.startswith("http://localhost:")
    finally:
        handle.stop()
        await asyncio.wait_for(task, 5.0)


# ---- the session watcher (issue #91) ------------------------------------
class FakeLogin:
    """What the watcher reads: the live client and whether keys are configured at all. `client` is a
    plain attribute because log_out() and reconfigure() reassign it -- the watcher must re-read it."""

    def __init__(self, connected=False, configured=True):
        self.client = FakeTelethon(connected)
        self.configured = configured


class FakeTelethon:
    def __init__(self, connected):
        self.connected = connected

    def is_connected(self):
        return self.connected


def _probe(*answers):
    """A probe that answers the given list in order and repeats the last answer after that."""
    seen = []

    async def probe(client):
        seen.append(client)
        return answers[min(len(seen), len(answers)) - 1]

    probe.seen = seen
    return probe


async def _until(predicate, timeout=1.0):
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while not predicate() and loop.time() < deadline:
        await asyncio.sleep(0.005)
    return predicate()


async def test_a_revoked_session_flips_the_flag_with_no_request_in_flight():
    """Acceptance criterion 1 of issue #91. Telethon disconnects itself when Telegram revokes the key;
    with an idle queue nothing calls the source, so nothing else would ever notice."""
    from flackey.app import watch_telegram_session

    status = {"telegram_authorized": True}
    login, probe = FakeLogin(connected=False), _probe(False)
    task = asyncio.create_task(watch_telegram_session(login, status, poll_s=0.01, probe=probe))

    assert await _until(lambda: status["telegram_authorized"] is False)
    await asyncio.sleep(0.05)
    assert len(probe.seen) == 1, "the flag is the guard: the watcher must not keep probing after it flips"
    task.cancel()


async def test_a_disconnect_with_a_healthy_or_unknown_session_does_not_sign_the_owner_out():
    """Closing the app disconnects the client too, and so does a wifi drop. Neither is a revoked
    session, and reporting one would pause the worker and cover the app in a sign-in banner."""
    from flackey.app import watch_telegram_session

    for answer in (True, None):
        status = {"telegram_authorized": True}
        login = FakeLogin(connected=False)
        task = asyncio.create_task(
            watch_telegram_session(login, status, poll_s=0.01, probe=_probe(answer)))
        await asyncio.sleep(0.08)
        assert status["telegram_authorized"] is True, f"a probe answering {answer} signed the owner out"
        task.cancel()


async def test_the_watcher_leaves_a_connected_client_alone():
    from flackey.app import watch_telegram_session

    status = {"telegram_authorized": True}
    login, probe = FakeLogin(connected=True), _probe(False)
    task = asyncio.create_task(watch_telegram_session(login, status, poll_s=0.01, probe=probe))
    await asyncio.sleep(0.08)
    assert probe.seen == [] and status["telegram_authorized"] is True
    task.cancel()


async def test_the_watcher_says_nothing_about_a_copy_with_no_telegram_keys():
    """An unconfigured client was never connected and never signed in; calling it would raise rather
    than answer, which is why status() does not either."""
    from flackey.app import watch_telegram_session

    status = {"telegram_authorized": False}
    login, probe = FakeLogin(connected=False, configured=False), _probe(False)
    task = asyncio.create_task(watch_telegram_session(login, status, poll_s=0.01, probe=probe))
    await asyncio.sleep(0.05)
    assert probe.seen == []
    task.cancel()


async def test_a_client_rebuilt_mid_probe_is_not_acted_on():
    """log_out() and reconfigure() replace login.client. A verdict about the object that was thrown
    away says nothing about the one that replaced it."""
    from flackey.app import watch_telegram_session

    status = {"telegram_authorized": True}
    login = FakeLogin(connected=False)
    probed = []

    async def probe(client):
        probed.append(client)
        login.client = FakeTelethon(connected=True)    # a sign-out landing while we waited
        return False

    task = asyncio.create_task(watch_telegram_session(login, status, poll_s=0.01, probe=probe))
    await _until(lambda: probed != [])
    await asyncio.sleep(0.05)
    assert status["telegram_authorized"] is True
    task.cancel()


class _Sidecar:
    def __init__(self, error: BaseException | None = None):
        self.error, self.started = error, 0

    async def start(self) -> None:
        self.started += 1
        if self.error is not None:
            raise self.error


async def test_start_sidecar_starts_the_boot_slskd():
    sidecar = _Sidecar()
    await start_sidecar(sidecar)
    assert sidecar.started == 1


async def test_start_sidecar_without_soulseek_does_nothing():
    await start_sidecar(None)


@pytest.mark.parametrize("error", [SlskdBinaryError("slskd did not become healthy"), RuntimeError("boom")])
async def test_a_sidecar_that_will_not_start_leaves_the_server_running(error):
    """It runs in the server's TaskGroup, where a raise would cancel the server with it."""
    sidecar = _Sidecar(error)
    await start_sidecar(sidecar)
    assert sidecar.started == 1


# ---- the launch token -------------------------------------------------------------------------------
def test_the_launch_token_is_random_unless_the_environment_fixes_one():
    from flackey.app import api_token_from_env

    first, second = api_token_from_env({}), api_token_from_env({})
    assert first != second and len(first) >= 43
    fixed = "d" * 40
    assert api_token_from_env({"FLACKEY_API_TOKEN": fixed}) == fixed
    assert api_token_from_env({"FLACKEY_API_TOKEN": "  "}) not in ("", "  ")  # blank is unset


@pytest.mark.parametrize("weak", ["short", "x" * 31, "spaces in the middle of it make no token at all!",
                                  # Characters a URL changes in transit: `+` reads back as a space from a
                                  # form-encoded fragment, `%` starts an escape, `&` ends the field.
                                  "ab+cd/ef=" + "x" * 32, "ab%2Bcd" + "x" * 32, "ab&t=cd" + "x" * 32])
def test_a_weak_fixed_token_stops_the_start(weak):
    """A guessable token is worse than none being asked for, because it reads as protection."""
    from flackey.app import api_token_from_env

    with pytest.raises(SystemExit, match="FLACKEY_API_TOKEN"):
        api_token_from_env({"FLACKEY_API_TOKEN": weak})


def test_the_address_with_the_token_puts_it_in_the_fragment():
    """A fragment never leaves the browser: not in a request line, not in a Referer, not in a log."""
    from flackey.app import ServerHandle

    handle = ServerHandle(url="http://127.0.0.1:8765", token="abc")
    assert handle.app_url() == "http://127.0.0.1:8765/#t=abc"
    assert handle.app_url("?titlebar=inset") == "http://127.0.0.1:8765/?titlebar=inset#t=abc"
    # Percent-encoded, so whatever a token holds the page decodes back to the same string.
    assert ServerHandle(url="http://h", token="ab+cd/ef=").app_url() == "http://h/#t=ab%2Bcd%2Fef%3D"


def test_browser_mode_prints_the_address_and_opens_it_without_the_token_on_the_command_line(capsys, monkeypatch):
    """SEC-6 (audit 2026-11-20): `webbrowser.open(url)` runs `open <url>`, which every account on the Mac
    can read in `ps`. The browser is sent to a private file that forwards to the address instead, so only
    the file's path is on a command line; the terminal still gets the full address."""
    import stat

    from flackey import app as app_module

    opened = []
    monkeypatch.setattr(app_module.webbrowser, "open", opened.append)
    handle = app_module.ServerHandle(url="http://localhost:8765", token="tok-secret")
    app_module.announce(handle, open_browser=True)
    assert "http://localhost:8765/#t=tok-secret" in capsys.readouterr().out
    assert len(opened) == 1 and "tok-secret" not in opened[0] and opened[0].startswith("file:")
    launch = Path(url2pathname(urlsplit(opened[0]).path))
    assert "http://localhost:8765/#t=tok-secret" in launch.read_text()
    if sys.platform != "win32":
        assert stat.S_IMODE(launch.stat().st_mode) == 0o600
        assert stat.S_IMODE(launch.parent.stat().st_mode) == 0o700

    app_module.announce(handle, open_browser=False)
    assert len(opened) == 1
    assert "http://localhost:8765/#t=tok-secret" in capsys.readouterr().out


def test_the_browser_launch_file_is_removed_once_the_browser_had_time_to_read_it(monkeypatch):
    from flackey import app as app_module

    opened = []
    monkeypatch.setattr(app_module.webbrowser, "open", opened.append)
    monkeypatch.setattr(app_module, "LAUNCH_FILE_TTL_S", 0.05)
    app_module.announce(app_module.ServerHandle(url="http://localhost:8765", token="tok"), open_browser=True)
    launch = Path(url2pathname(urlsplit(opened[0]).path))
    deadline = time.monotonic() + 5
    while launch.parent.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not launch.parent.exists()


async def test_the_running_server_asks_for_the_token_it_was_started_with(tmp_path, caplog, monkeypatch):
    import httpx

    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    monkeypatch.setenv("FLACKEY_API_TOKEN", "k" * 40)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        web_host="127.0.0.1", web_port=0, source_enabled=False)
    handle = ServerHandle()
    caplog.set_level("DEBUG")
    task = asyncio.create_task(run(settings, open_browser=False, handle=handle))
    await asyncio.wait_for(asyncio.to_thread(handle.started.wait, 10.0), 15.0)
    try:
        assert handle.error is None and handle.token == "k" * 40
        port = handle.server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
            assert (await http.get("/api/health")).status_code == 401
            assert (await http.get("/api/health", headers={"x-flackey-token": "k" * 40})).status_code == 200
        # The log ends up in bug reports.
        assert "k" * 40 not in caplog.text
    finally:
        handle.stop()
        await asyncio.wait_for(task, 5.0)


# ---- a Telegram that never answers at startup ------------------------------
class SilentTelegram:
    """Stands in for TelegramClient in `_run`. `hang` names the call that never returns: "connect" for
    a network that takes the connection and never answers the handshake, "authorized" for one that
    goes quiet right after it. `answer()` is that network coming back."""

    hang = "connect"
    made: ClassVar[list] = []

    def __init__(self, session, api_id, api_hash):
        self.connected, self.disconnects, self.reachable = False, 0, False
        SilentTelegram.made.append(self)

    async def _wait_for_the_network(self):
        if not self.reachable:
            await asyncio.sleep(3600)

    async def connect(self):
        if self.hang == "connect":
            await self._wait_for_the_network()
        self.connected = True

    async def is_user_authorized(self):
        await self._wait_for_the_network()
        return True

    async def get_me(self):
        await self._wait_for_the_network()

        class Me:
            phone = "31612345642"
        return Me()

    async def disconnect(self):
        self.disconnects += 1
        self.connected = False

    def is_connected(self):
        return self.connected

    def answer(self):
        self.reachable = True


@pytest.mark.parametrize("hang", ["connect", "authorized"])
async def test_the_app_opens_and_downloads_when_telegram_never_answers(tmp_path, caplog, monkeypatch, hang):
    """The startup connect() had no deadline, and it ran before the server and the worker: on a network
    that silently drops Telegram the window never opened and no Soulseek download ever ran. Telegram
    not answering now reads as signed out -- the Deezer bot paused, everything else running -- and
    Reconnect, which asks Telegram again first, brings it back without a restart."""
    import httpx

    from flackey import app as app_module
    from flackey import telegram as telegram_module
    from flackey.app import ServerHandle, run
    from flackey.config import Settings

    monkeypatch.setattr(app_module, "TelegramClient", SilentTelegram)
    monkeypatch.setattr(SilentTelegram, "hang", hang)
    monkeypatch.setattr(SilentTelegram, "made", [])
    monkeypatch.setattr(telegram_module, "CONNECT_TIMEOUT_S", 0.2)
    monkeypatch.setattr(telegram_module, "PROBE_TIMEOUT_S", 0.2)
    monkeypatch.setenv("FLACKEY_API_TOKEN", "k" * 40)
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", library_root=tmp_path / "lib",
                        web_host="127.0.0.1", web_port=0, telegram_api_id=12345, telegram_api_hash="h" * 32)
    handle = ServerHandle()
    caplog.set_level("INFO")
    task = asyncio.create_task(run(settings, open_browser=False, handle=handle))
    await asyncio.wait_for(asyncio.to_thread(handle.started.wait, 10.0), 15.0)
    try:
        assert handle.error is None and handle.url is not None
        assert "Telegram did not answer within 0.2s; starting with the Deezer bot paused" in caplog.text
        assert "Telegram login required" not in caplog.text     # nobody said the session was gone
        client = SilentTelegram.made[-1]
        # Closed either way, whatever `is_connected()` says: the next attempt starts from nothing.
        assert client.disconnects == 1 and not client.is_connected()
        port = handle.server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",
                                     headers={"x-flackey-token": "k" * 40}) as http:
            async def health():
                return (await http.get("/api/health")).json()

            first = await health()
            assert first["telegram_authorized"] is False and first["telegram_configured"] is True
            assert first["telegram_unreachable"] is True       # "can't reach", not "signed out"
            for _ in range(100):
                if (await health())["worker_running"]:
                    break
                await asyncio.sleep(0.02)
            assert (await health())["worker_running"] is True

            # Still no answer: Reconnect's first question gets "not signed in" rather than a hang.
            assert (await http.get("/api/telegram/status")).json()["authorized"] is False
            assert (await health())["telegram_authorized"] is False

            client.answer()
            assert (await http.get("/api/telegram/status")).json()["authorized"] is True
            back = await health()
            assert back["telegram_authorized"] is True and back["telegram_unreachable"] is False
    finally:
        handle.stop()
        await asyncio.wait_for(task, 5.0)


@pytest.mark.parametrize("signed_in", [False, True])
async def test_a_telethon_connect_cut_short_leaves_nothing_running(tmp_path, monkeypatch, signed_in):
    """The real Telethon, offline: a server that takes the connection and never says a word, which is
    what a firewall dropping Telegram looks like from here. `connect_telegram` gives up, and what
    Telethon had started for the connection -- the socket, the tasks that read and write it -- is
    gone, so a later attempt starts clean instead of beside a leftover.

    `signed_in` is a saved session: with an auth key Telethon reports connected as soon as the socket
    opens and stalls further in, before the loop that delivers replies exists -- the case where
    `is_connected()` said yes over a client nothing would ever mend."""
    from telethon import TelegramClient

    from flackey import telegram as telegram_module
    from flackey.app import connect_telegram

    connections, closed = [], []

    async def silent(reader, writer):
        connections.append(writer)
        await reader.read()            # until Telethon closes its end; never answers anything
        closed.append(writer)
        writer.close()

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(telegram_module, "CONNECT_TIMEOUT_S", 0.5)
    loop = asyncio.get_running_loop()
    errors = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    def telethon_tasks():
        return [t for t in asyncio.all_tasks()
                if "telethon" in getattr(t.get_coro(), "cr_code", None).co_filename]

    client = TelegramClient(str(tmp_path / "session"), 12345, "h" * 32)
    client.session.set_dc(2, "127.0.0.1", port)
    if signed_in:
        import os

        from telethon.crypto import AuthKey

        client.session.auth_key = AuthKey(os.urandom(256))
        client._sender.auth_key.key = client.session.auth_key.key
    try:
        for attempt in (1, 2):
            assert await connect_telegram(client) is None
            assert len(connections) == attempt, "never reached the silent server"
            for _ in range(200):
                if len(closed) == attempt:
                    break
                await asyncio.sleep(0.01)
            assert len(closed) == attempt, "the socket was left open"
            assert not client.is_connected() and telethon_tasks() == []
        import gc
        gc.collect()
        await asyncio.sleep(0.05)
        assert errors == []
    finally:
        loop.set_exception_handler(previous_handler)
        for writer in connections:     # so a failure above ends the test instead of wait_closed() hanging
            writer.close()
        await client.disconnect()
        server.close()
        await server.wait_closed()


async def test_a_sidecar_that_will_not_start_is_reported_as_a_class_only(tmp_path):
    """With usage stats on, a failed slskd start becomes error_caught: where and class, never the message."""
    from flackey import telemetry

    t = telemetry.Telemetry(tmp_path, version="0.6.1", url=None, channel="checkout",
                            platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)
    try:
        await start_sidecar(_Sidecar(SlskdBinaryError("slskd at /Users/me/x did not become healthy")))
    finally:
        telemetry.uninstall()
    (ev,) = [e for e in t.snapshot()["pending"] if e["event"] == "error_caught"]
    assert ev["where"] == "slskd_start" and ev["exc_class"] == "SlskdBinaryError" and "/Users" not in str(ev)


def test_usage_stats_that_cannot_start_never_stop_the_launch(tmp_path, monkeypatch):
    """A broken settings file, a full disk or a read-only data folder costs the stats, never the app."""
    from types import SimpleNamespace

    from flackey import app, telemetry

    def boom(*_a, **_k):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(telemetry, "from_settings", boom)
    tel, session = app.start_usage(SimpleNamespace(data_dir=tmp_path))
    assert not tel.enabled and session == {}
    telemetry.uninstall()

    good = telemetry.Telemetry(tmp_path, version="0.6.1", url=None, channel="checkout",
                               platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    good.opt_in()
    monkeypatch.setattr(telemetry, "from_settings", lambda *_a, **_k: good)
    monkeypatch.setattr(good, "start_session", boom)
    tel, session = app.start_usage(SimpleNamespace(data_dir=tmp_path))
    assert tel is good and session == {}
    telemetry.uninstall()


def test_usage_stats_that_fail_at_quit_never_stop_the_shutdown(tmp_path, monkeypatch):
    """end_session runs before slskd is stopped and the port released: it must not raise past them."""
    from flackey import app, telemetry

    t = telemetry.Telemetry(tmp_path, version="0.6.1", url=None, channel="checkout",
                            platform_fields={"os": "macos", "os_major": "26", "arch": "arm64"})
    t.opt_in()
    telemetry.install(t)

    def boom():
        raise RuntimeError("dictionary changed size during iteration")

    monkeypatch.setattr(t, "end_session", boom)
    app.end_usage(t)                              # no exception
    assert telemetry.current() is None


async def test_host_names_resolve_while_the_default_threads_are_all_busy():
    """0.8 QA bug 8: asyncio looks host names up on the default executor, which `asyncio.to_thread` work
    can fill for minutes. Every Deezer and Discogs call then timed out before connecting."""
    import concurrent.futures
    import threading
    import time

    from flackey.app import resolve_names_on_own_threads

    loop = asyncio.get_running_loop()
    release = threading.Event()
    busy_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(busy_pool)
    blockers = [loop.run_in_executor(None, release.wait) for _ in range(2)]
    dns = resolve_names_on_own_threads(loop)
    try:
        t0 = time.monotonic()
        addrs = await asyncio.wait_for(loop.getaddrinfo("localhost", 80), timeout=5)
        assert addrs and time.monotonic() - t0 < 5
    finally:
        release.set()
        await asyncio.gather(*blockers)
        dns.shutdown(wait=False)
        del loop.getaddrinfo
