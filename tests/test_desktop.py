import asyncio
import inspect
import os
import signal
import sys
import threading
import types
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from flackey.app import ServerHandle


def test_wait_for_server_returns_the_url():
    from flackey.desktop import wait_for_server

    h = ServerHandle(url="http://localhost:8765")
    h.started.set()
    assert wait_for_server(h, timeout_s=0.1) == "http://localhost:8765"


def test_wait_for_server_raises_the_startup_error():
    from flackey.desktop import wait_for_server

    h = ServerHandle(error=OSError("port taken"))
    h.started.set()
    with pytest.raises(OSError):
        wait_for_server(h, timeout_s=0.1)


def test_wait_for_server_times_out_as_a_runtime_error():
    from flackey.desktop import wait_for_server

    with pytest.raises(RuntimeError):
        wait_for_server(ServerHandle(), timeout_s=0.05)


def test_server_thread_fills_the_handle_and_reports_a_crash(monkeypatch):
    from flackey import desktop

    async def fake_run(settings, open_browser=True, handle=None):
        handle.url = "http://localhost:1"
        handle.started.set()
        await asyncio.sleep(0.01)
        raise RuntimeError("boom")

    monkeypatch.setattr(desktop, "run", fake_run)
    thread, handle = desktop.start_server_thread(settings=object())
    assert desktop.wait_for_server(handle, timeout_s=1.0) == "http://localhost:1"
    thread.join(1.0)
    assert not thread.is_alive() and isinstance(handle.error, RuntimeError)


def test_the_page_is_given_no_bridge_to_resize_the_window_through():
    """`WindowApi.resize` was the whole of `js_api`, and the Welcome and setup screens calling it is what
    made the window snap about mid-session and discard the size the owner had dragged out. The capability
    is gone rather than merely uncalled -- web/src/platform.test.ts bans the call from the other side, and
    this is the half that makes it impossible."""
    from flackey import desktop

    assert not hasattr(desktop, "WindowApi")
    assert "js_api" not in inspect.getsource(desktop.run_in_window)


def test_inset_titlebar_needs_a_native_handle():
    from flackey.desktop import inset_titlebar

    class NoNative:
        native = None

    assert inset_titlebar(NoNative()) is False


def test_system_is_dark_is_false_off_macos(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "linux")
    assert desktop.system_is_dark() is False


def _fake_winreg(value=None, error: type[Exception] | None = None):
    """Just enough `winreg` for `system_is_dark`: the key it opens and the value it asks for."""
    opened: list = []

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(root, path):
        opened.append((root, path))
        if error is not None:
            raise error("no such key")
        return Key()

    def query_value_ex(key, name):
        assert name == "AppsUseLightTheme"
        return value, 4  # REG_DWORD

    return types.SimpleNamespace(HKEY_CURRENT_USER="HKCU", OpenKey=open_key,
                                 QueryValueEx=query_value_ex), opened


@pytest.mark.parametrize("value,dark", [(0, True), (1, False)])
def test_system_is_dark_reads_the_windows_app_theme(monkeypatch, value, dark):
    """`AppsUseLightTheme` is 0 in dark mode; it decides the colour the window shows before the page
    paints, which is the flash the Mac path avoids with `AppleInterfaceStyle`."""
    from flackey import desktop

    winreg, opened = _fake_winreg(value)
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    assert desktop.system_is_dark() is dark
    assert opened == [("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")]


def test_system_is_dark_on_windows_without_the_key_is_light(monkeypatch):
    """Older builds and locked-down profiles have no such value; light is Windows' own default."""
    from flackey import desktop

    winreg, _ = _fake_winreg(error=FileNotFoundError)
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    assert desktop.system_is_dark() is False


def test_app_icon_asset_is_a_1024_square_png():
    from flackey.desktop import APP_ICON

    data = APP_ICON.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    assert (width, height) == (1024, 1024)


def test_app_icon_is_none_when_the_asset_is_missing(monkeypatch, tmp_path):
    from flackey import desktop

    monkeypatch.setattr(desktop, "APP_ICON", tmp_path / "missing.png")
    assert desktop.app_icon() is None


def test_app_icon_is_none_on_windows_so_the_exe_s_own_icon_is_used(monkeypatch):
    """pywebview's WinForms backend loads `icon` with `System.Drawing.Icon`, which reads only .ico
    files: a PNG throws on its GUI thread and the process dies with no window. With None it takes the
    icon embedded in `sys.executable` -- Flackey.exe, built with Flackey.ico."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "win32")
    assert desktop.APP_ICON.is_file()
    assert desktop.app_icon() is None


def test_screen_size_is_none_off_macos(monkeypatch):
    """`startup_size` then applies no ceiling at all, which is right: there is no NSScreen to ask, and a
    size the owner chose is a better guess than one this could not measure."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "linux")
    assert desktop.screen_size() is None


def test_window_origin_centres_the_window_in_the_work_area():
    from flackey import desktop

    # The VM: a 1024 x 768 screen with a 48 px taskbar, and a window already cut down to fit it.
    assert desktop.window_origin((1024, 720), work=(0, 0, 1024, 720)) == (0, 0)
    assert desktop.window_origin((800, 600), work=(0, 0, 1920, 1032)) == (560, 216)
    # A taskbar docked at the top or left moves the work area's corner, and the window with it.
    assert desktop.window_origin((800, 600), work=(62, 40, 1858, 1040)) == (62 + 529, 40 + 220)
    # Never off the top-left even if the window is bigger than the work area (the MIN_SIZE floor).
    assert desktop.window_origin((600, 500), work=(0, 0, 500, 400)) == (0, 0)


def test_window_origin_is_left_to_the_system_off_windows(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    assert desktop.window_origin((1100, 720)) is None


def test_run_in_window_places_the_window_where_window_origin_says(monkeypatch, tmp_path):
    from flackey import desktop

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "window_origin", lambda size: (12, 34))
    desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
    assert (windows["window"].kwargs["x"], windows["window"].kwargs["y"]) == (12, 34)


@pytest.mark.skipif(sys.platform != "win32", reason="reads the real Windows work area")
def test_screen_size_on_windows_is_the_work_area():
    """The window must not open wider or taller than the screen: 1100 x 720 overhung a 1024 x 768 one."""
    from flackey import desktop

    size = desktop.screen_size()
    assert size is not None and size[0] > 0 and size[1] > 0


def test_set_app_name_is_false_off_macos(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "linux")
    assert desktop.set_app_name() is False


# A display no saved size will reach, so the tests that pass it exercise the saved value rather than
# whatever monitor the suite happens to be running on.
HUGE = (6000, 4000)


class Hook(list):
    def __iadd__(self, fn):
        self.append(fn)
        return self


class FakeWindow:
    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.events = types.SimpleNamespace(before_show=Hook(), shown=Hook(), before_load=Hook(), loaded=Hook(),
                                            closing=Hook(), closed=Hook(), resized=Hook())
        self.destroyed = False

    def create_file_dialog(self, dialog_type, directory="", **kwargs):
        """Records the ask and answers with `self.dialog_answer`, as pywebview does: a tuple of paths,
        or None for a cancel."""
        self.dialog_calls = [*getattr(self, "dialog_calls", []), (dialog_type, directory)]
        return getattr(self, "dialog_answer", None)

    def destroy(self) -> None:
        """What `handle.quit_app()` reaches for when the app closes itself to install an update. The
        real one fires `closed`, so this does too -- a test that stubbed it silently would show the
        server never stopping."""
        self.destroyed = True
        self.events.closed()


def _install_fake_webview(monkeypatch, tmp_path):
    """Wires a fake `webview` module into sys.modules and fakes every collaborator of
    `run_in_window` except the function under test. Returns (windows, started, handle):
    `windows["window"]` is the FakeWindow created by `create_window` (once run_in_window has
    run), `started` records the kwargs passed to `webview.start`, and `handle` is the
    ServerHandle the fake `start_server_thread` hands back."""
    from flackey import desktop

    windows: dict[str, FakeWindow] = {}
    started: dict[str, object] = {}

    def create_window(*args, **kwargs):
        window = FakeWindow(*args, **kwargs)
        windows["window"] = window
        return window

    fake_webview = types.SimpleNamespace(
        create_window=create_window, start=lambda **kw: started.update(kw),
        FileDialog=types.SimpleNamespace(OPEN=10, FOLDER=20, SAVE=30))
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(desktop, "UI_DIR", tmp_path)

    handle = ServerHandle(url="http://localhost:1", token="launch-token")
    handle.started.set()
    thread = threading.Thread(target=lambda: None)
    thread.start()
    monkeypatch.setattr(desktop, "start_server_thread", lambda settings: (thread, handle))
    monkeypatch.setattr(desktop, "app_icon", lambda: "/icons/app-icon.png")
    monkeypatch.setattr(desktop, "set_app_name", lambda: True)
    monkeypatch.setattr(desktop, "relaunch_bundled", lambda settings: False)
    monkeypatch.setattr(desktop, "screen_size", lambda: HUGE)  # never the machine the suite runs on
    monkeypatch.setattr(desktop, "window_origin", lambda size: None)
    # The real one would take the app's own mutex on a Windows test runner.
    monkeypatch.setattr(desktop, "claim_single_instance", lambda: True)
    monkeypatch.setattr(desktop, "claim_data_folder", lambda settings: True)
    # Tests that pretend to be Windows would otherwise read a registry the suite does not have.
    monkeypatch.setattr(desktop, "webview2_version", lambda: "154.0.4258.37")
    # The real ones would read `settings.data_dir` and install process-wide signal handlers.
    monkeypatch.setattr(desktop, "stop_slskd", lambda settings: None)
    monkeypatch.setattr(desktop, "guard_slskd", lambda settings: None)
    return windows, started, handle


def _fake_webview2_registry(values: dict[tuple[str, str], object]):
    """`winreg` holding just the `pv` values given, keyed by (hive, path)."""
    class Key:
        def __init__(self, where):
            self.where = where

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_key(hive, path):
        if (hive, path) not in values:
            raise FileNotFoundError(path)
        return Key((hive, path))

    def query_value_ex(key, name):
        assert name == "pv"
        return values[key.where], 1  # REG_SZ

    return types.SimpleNamespace(HKEY_LOCAL_MACHINE="HKLM", HKEY_CURRENT_USER="HKCU",
                                 OpenKey=open_key, QueryValueEx=query_value_ex)


_WV2 = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


@pytest.mark.parametrize("values,expected", [
    ({("HKLM", rf"SOFTWARE\WOW6432Node\{_WV2}"): "154.0.4258.37"}, "154.0.4258.37"),   # per machine
    ({("HKCU", rf"Software\{_WV2}"): "154.0.4258.37"}, "154.0.4258.37"),               # per user
    ({("HKLM", rf"SOFTWARE\WOW6432Node\{_WV2}"): "0.0.0.0"}, None),                   # uninstalled leftover
    ({("HKLM", rf"SOFTWARE\WOW6432Node\{_WV2}"): ""}, None),
    ({}, None),
])
def test_webview2_is_found_the_way_microsoft_says_to_look(monkeypatch, values, expected):
    from flackey import desktop

    monkeypatch.setitem(sys.modules, "winreg", _fake_webview2_registry(values))
    assert desktop.webview2_version() == expected


def test_without_webview2_the_owner_is_told_instead_of_shown_a_blank_window(monkeypatch, tmp_path):
    """pywebview would fall back to Internet Explorer's engine, which cannot run the page."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "win32")
    windows, started, _ = _install_fake_webview(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "webview2_version", lambda: None)
    told = []
    monkeypatch.setattr(desktop, "explain_missing_webview2", lambda: told.append(True))

    def no_server(settings):
        raise AssertionError("no server without a window to show it")

    monkeypatch.setattr(desktop, "start_server_thread", no_server)
    desktop.run_in_window(settings=object())
    assert told == [True] and windows == {} and started == {}


def test_run_in_window_hands_over_to_the_copy_already_running(monkeypatch, tmp_path):
    """A second launch on Windows must not reach the database or the port: it brings the first copy's
    window forward and ends, instead of dying in an error box."""
    from flackey import desktop

    windows, started, _ = _install_fake_webview(monkeypatch, tmp_path)
    focused = []
    monkeypatch.setattr(desktop, "claim_single_instance", lambda: False)
    monkeypatch.setattr(desktop, "focus_running_window", lambda: focused.append(True) or True)

    def no_server(settings):
        raise AssertionError("a second copy must not start a server")

    monkeypatch.setattr(desktop, "start_server_thread", no_server)
    desktop.run_in_window(settings=object())
    assert focused == [True]
    assert windows == {} and started == {}


def test_single_instance_is_left_to_macos(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    assert desktop.claim_single_instance() is True
    assert desktop.claim_single_instance() is True
    assert desktop.focus_running_window() is False


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows named mutex")
def test_single_instance_claim_is_refused_while_another_copy_holds_it():
    import ctypes

    from flackey import single_instance

    name = f"FlackeyTest-{uuid.uuid4()}"
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    other = kernel32.CreateMutexW(None, False, name)   # the copy already running
    try:
        assert single_instance.claim_single_instance(name) is False
    finally:
        kernel32.CloseHandle(other)


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows named mutex")
def test_single_instance_claim_again_from_the_holder_is_not_a_refusal():
    """launch.py claims first thing and run_in_window checks again: the holder must not refuse itself."""
    from flackey import single_instance

    name = f"FlackeyTest-{uuid.uuid4()}"
    assert single_instance.claim_single_instance(name) is True
    assert single_instance.claim_single_instance(name) is True


def test_window_title_matched_by_single_instance_is_the_app_name():
    from flackey import desktop, single_instance

    assert single_instance.WINDOW_TITLE == desktop.APP_NAME


@pytest.mark.skipif(sys.platform != "win32", reason="Windows window enumeration")
def test_focus_running_window_without_a_window_is_false():
    from flackey import desktop

    assert desktop.focus_running_window(f"no such window {uuid.uuid4()}") is False


def test_run_in_window_hands_the_dock_icon_to_pywebview(monkeypatch, tmp_path):
    from flackey import desktop

    _, started, _ = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(settings=object())
    assert started == {"icon": "/icons/app-icon.png"}


def test_run_in_window_opens_the_native_layout(monkeypatch, tmp_path):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(settings=object())
    window = windows["window"]
    assert window.args[1] == "http://localhost:1/?titlebar=inset#t=launch-token"
    # Small enough to park beside something else. web/src/windowSize.test.ts holds this to the narrow
    # layout's breakpoint from the other side, so neither number can move without the other.
    assert window.kwargs["min_size"] == (560, 420)
    # transparent= is deliberately never passed: pywebview's implementation of it calls a deprecated
    # WKWebView selector. inset_titlebar does the same job on `loaded`. See its comment.
    assert "transparent" not in window.kwargs
    assert window.kwargs["vibrancy"] is True
    assert len(window.events.loaded) == 1


def test_run_in_window_plain_window_off_macos(monkeypatch, tmp_path):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "linux")
    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(settings=object())
    window = windows["window"]
    assert window.args[1] == "http://localhost:1/#t=launch-token"
    assert "transparent" not in window.kwargs
    assert window.kwargs["vibrancy"] is False
    assert len(window.events.loaded) == 0


def test_off_macos_the_window_lends_the_server_its_folder_dialog(monkeypatch, tmp_path):
    """There is no AppleScript on Windows; the only folder dialog is the pywebview window's, and the
    server that answers `/api/pick-folder` was built before the window existed -- so the window registers
    its dialog on the handle, which the router asks on every request."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(desktop, "system_is_dark", lambda: False)
    windows, _, handle = _install_fake_webview(monkeypatch, tmp_path)
    assert handle.find_picker() is None  # before the window: nothing to open
    desktop.run_in_window(settings=object())
    window = windows["window"]

    window.dialog_answer = ("C:\\Users\\dj\\Music",)
    assert handle.find_picker()(tmp_path) == Path("C:\\Users\\dj\\Music")
    assert window.dialog_calls == [(20, str(tmp_path))]  # FileDialog.FOLDER, starting where the field is


def test_on_macos_the_folder_dialog_stays_applescript(monkeypatch, tmp_path):
    from flackey import desktop
    from flackey.web.pick import choose_folder

    monkeypatch.setattr(sys, "platform", "darwin")
    _, _, handle = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(settings=object())
    assert handle.pick_folder is None
    assert handle.find_picker() is choose_folder


def test_the_window_folder_dialog_reads_a_cancel_as_none():
    from flackey import desktop

    window = FakeWindow()
    pick = desktop.folder_picker(window, 20)
    for cancelled in (None, (), [], ""):
        window.dialog_answer = cancelled
        assert pick(None) is None
    assert window.dialog_calls[-1] == (20, "")  # no starting folder: the dialog's own default
    window.dialog_answer = "/a/bare/string"  # what some backends return instead of a tuple
    assert pick(None) == Path("/a/bare/string")


def test_closing_the_window_stops_the_server(monkeypatch, tmp_path):
    from flackey import desktop
    from flackey.config import Settings

    windows, _, handle = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(Settings(data_dir=tmp_path / "data"))
    # assigned only after run_in_window has returned, so its own `finally: handle.stop()`
    # cannot be what flips should_exit below -- only the closed handlers we call can.
    stub_server = types.SimpleNamespace(should_exit=False)
    handle.server = stub_server
    for fn in windows["window"].events.closed:
        fn()
    assert stub_server.should_exit is True


def test_run_in_window_refuses_without_a_ui_build(monkeypatch, tmp_path):
    from flackey import desktop

    _, started, _ = _install_fake_webview(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "UI_DIR", tmp_path / "missing")
    with pytest.raises(SystemExit) as excinfo:
        desktop.run_in_window(settings=object())
    assert "npm --prefix web run build" in str(excinfo.value)
    assert started == {}


def _rect(x, y, w, h):
    """Stands in for an NSRect, which answers with `.origin` and `.size`."""
    return types.SimpleNamespace(origin=types.SimpleNamespace(x=x, y=y),
                                 size=types.SimpleNamespace(width=w, height=h))


ZOOM_BUTTON = (53.0, 692.0, 14.0, 14.0)  # the third traffic light, as AppKit lays them out from the left


class FakeSubview:
    """A view the window already holds: pywebview's vibrancy layer, or a drag strip from a previous
    `loaded`. Answers `className` because that is how both are recognised again."""

    def __init__(self, name, owner=None, frame=None):
        self.name, self.owner, self.frame, self.mask = name, owner, frame, None
        self.kinds = (name,)  # widen to stand in for a subclass of something else

    def className(self):
        return self.name

    def isKindOfClass_(self, cls):
        return cls in self.kinds

    def setFrame_(self, frame):
        self.frame = frame

    def setAutoresizingMask_(self, mask):
        self.mask = mask


def _fake_window(calls, width=1100.0, height=720.0):
    """A window shaped like the real one: a WKWebView content view inside a frame view, with the traffic
    lights in the top left and pywebview's vibrancy layer hanging off the web view as a child -- which is
    where pywebview puts it, and what `stretch_web_view` moves. `contentView()` answers with the same
    object every time, as the real one does: a fresh instance per call would let a test pass while the
    code under it configured a view nobody kept."""

    class FakeFrameView:
        def __init__(self):
            self.views = []

        def frame(self):
            return _rect(0.0, 0.0, width, height)

        def bounds(self):
            return _rect(0.0, 0.0, width, height)

        def subviews(self):
            return list(self.views)

        def addSubview_positioned_relativeTo_(self, view, place, other):
            # AppKit takes a view out of its old superview when it is added to a new one, and the code
            # under test relies on that rather than unparenting by hand. Emulated, or the fake would
            # leave the vibrancy layer in two places at once and hide a double-add.
            owner = getattr(view, "owner", None)
            if owner is not None:
                owner.views.remove(view)
                view.owner = None
            self.views.append(view)
            calls.append(("addSubview", view.frame, view.mask, place, other))

    frame_view = FakeFrameView()

    class FakeWebView:
        def __init__(self):
            self.frame, self.mask = _rect(0.0, 0.0, width, height - 28.0), None
            self.views = [FakeSubview("NSVisualEffectView", owner=self)]

        def setValue_forKey_(self, value, key):
            calls.append(("setValue_forKey_", value, key))

        def superview(self):
            return frame_view

        def subviews(self):
            return list(self.views)

        def setFrame_(self, frame):
            self.frame = frame
            calls.append(("setFrame_", frame))

        def setAutoresizingMask_(self, mask):
            self.mask = mask
            calls.append(("setAutoresizingMask_", mask))

    class FakeNative:
        def __init__(self):
            self.content = FakeWebView()

        def styleMask(self):
            return 0

        def setStyleMask_(self, v):
            calls.append(("setStyleMask_", v))

        def setTitlebarAppearsTransparent_(self, v):
            calls.append(("setTitlebarAppearsTransparent_", v))

        def setTitleVisibility_(self, v):
            calls.append(("setTitleVisibility_", v))

        def setHasShadow_(self, v):
            calls.append(("setHasShadow_", v))

        def setOpaque_(self, v):
            calls.append(("setOpaque_", v))

        def setBackgroundColor_(self, v):
            calls.append(("setBackgroundColor_", v))

        def contentView(self):
            return self.content

        def standardWindowButton_(self, which):
            return types.SimpleNamespace(frame=lambda: _rect(*ZOOM_BUTTON))

    return FakeNative(), frame_view


def _appkit_module():
    """The AppKit surface inset_titlebar and add_titlebar_drag_view touch."""
    return types.SimpleNamespace(
        NSColor=types.SimpleNamespace(clearColor=lambda: "clear"),
        # A sentinel standing in for the class object `isKindOfClass:` is asked about.
        NSVisualEffectView="NSVisualEffectView",
        NSWindowZoomButton=2, NSWindowAbove=1, NSWindowBelow=-1,
        NSViewWidthSizable=2, NSViewHeightSizable=16, NSViewMinYMargin=32,
        NSMakeRect=lambda x, y, w, h: (x, y, w, h))


def _fake_drag_view(monkeypatch):
    """Stands in for the Objective-C view class, so the test never registers one with the runtime."""
    from flackey import desktop

    class FakeView:
        def __init__(self, frame):
            self.frame, self.mask = frame, None

        def setAutoresizingMask_(self, mask):
            self.mask = mask

    class FakeViewClass:
        @staticmethod
        def alloc():
            return types.SimpleNamespace(initWithFrame_=FakeView)

    monkeypatch.setattr(desktop, "titlebar_drag_view_class", lambda _appkit: FakeViewClass)


def test_titlebar_drag_view_spans_the_title_bar_clear_of_the_traffic_lights(monkeypatch):
    """The strip is what moves the window, so it has to cover the title bar and nothing below it: a
    taller one would swallow clicks meant for the toolbar, and one starting further left would take the
    traffic lights' own hit area with it."""
    from flackey import desktop

    _fake_drag_view(monkeypatch)
    calls = []
    native, frame_view = _fake_window(calls)

    assert desktop.add_titlebar_drag_view(native, _appkit_module()) is True
    added = [c for c in calls if c[0] == "addSubview"]
    assert len(added) == 1
    _, frame, mask, place, _relative = added[0]
    # Unflipped: y is measured from the bottom, so the strip's 28 points sit at the very top.
    assert frame == (53.0 + 14.0 + 12.0, 720.0 - 28.0, 1100.0 - 79.0, 28.0)
    assert mask == 2 | 32  # width follows the window, bottom margin absorbs a height change
    assert place == 1  # above the web view, or the web view keeps every press for itself
    assert len(frame_view.subviews()) == 1


def test_titlebar_drag_view_is_added_only_once(monkeypatch):
    """`loaded` fires again on every navigation, and a stack of strips would each drag the window."""
    from flackey import desktop

    _fake_drag_view(monkeypatch)
    calls = []
    native, frame_view = _fake_window(calls)
    frame_view.views.append(types.SimpleNamespace(className=lambda: "FlackeyTitlebarDragView"))

    assert desktop.add_titlebar_drag_view(native, _appkit_module()) is False
    assert len(frame_view.subviews()) == 1


def test_inset_titlebar_applies_the_native_style(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []
    native, _ = _fake_window(calls)

    class Window:
        pass

    Window.native = native

    _install_fake_appkit(monkeypatch)

    assert desktop.inset_titlebar(Window()) is True
    assert [c[0] for c in calls] == [
        "setStyleMask_",
        "setTitlebarAppearsTransparent_",
        "setTitleVisibility_",
        "setValue_forKey_",
        "setOpaque_",
        "setBackgroundColor_",
        "setHasShadow_",
        "setAutoresizingMask_",  # the web view, which pywebview leaves pinned to nothing
        "setFrame_",
        "addSubview",  # the vibrancy layer, moved out from under the web view
        "addSubview",  # the drag strip, or the window cannot be moved at all
    ]
    assert calls[:3] == [("setStyleMask_", 1 << 15), ("setTitlebarAppearsTransparent_", True),
                         ("setTitleVisibility_", 1)]
    assert calls[3:7] == [("setValue_forKey_", False, "drawsBackground"), ("setOpaque_", False),
                          ("setBackgroundColor_", "clear"), ("setHasShadow_", True)]
    # The whole point of doing this ourselves: pywebview reaches transparency through
    # 'drawsTransparentBackground', which is WKWebView's deprecated -_setDrawsTransparentBackground:
    # and logs on every launch. If this key ever comes back, the warning comes back with it.
    assert not [c for c in calls if "drawsTransparentBackground" in repr(c)]


def test_stretch_web_view_pins_the_web_view_and_its_blur_to_the_window(monkeypatch):
    """pywebview builds the WKWebView with a fixed frame and no autoresizing mask, and hangs its vibrancy
    layer off the web view as a child. Both matter only because `inset_titlebar` makes the window
    non-opaque, and a non-opaque window never erases: whatever the web view stops covering keeps the
    pixels last drawn there. So the web view has to be stretched to the frame view and pinned to all four
    edges, and the blur has to become its sibling underneath -- a child of the late view cannot cover for
    it being late."""
    from flackey import desktop

    calls = []
    native, frame_view = _fake_window(calls)
    content = native.contentView()
    vibrancy, = content.subviews()

    assert desktop.stretch_web_view(native, _appkit_module()) is True
    assert content.mask == 2 | 16          # width and height both follow the window
    assert (content.frame.size.width, content.frame.size.height) == (1100.0, 720.0)
    # It was 28 points short before: the full-size content view style mask had just moved the content
    # rect up over the title bar without telling the view that fills it.
    assert content.subviews() == []
    assert frame_view.subviews() == [vibrancy]
    assert (vibrancy.frame.size.width, vibrancy.frame.size.height) == (1100.0, 720.0)
    assert vibrancy.mask == 2 | 16
    place = next(c for c in calls if c[0] == "addSubview")[3]
    assert place == -1  # NSWindowBelow: behind the page, or the blur paints over it

    # `loaded` fires again on every navigation, so this runs again on every tab change. The second run
    # finds nothing left under the web view to move and must leave the one blur where it put it -- a
    # stack of them, or one taken out and not put back, would be a window that stops blurring mid-session.
    assert desktop.stretch_web_view(native, _appkit_module()) is True
    assert frame_view.subviews() == [vibrancy]
    assert content.subviews() == []


def test_stretch_web_view_says_so_when_it_cannot_find_the_blur(caplog):
    """`pyproject.toml` floors pywebview at 6.2.1 with no upper bound, and pywebview already subclasses
    one of the views it makes (`WebKitHost(WKWebView)`). If a later 6.x moves or wraps the blur so that
    nothing here matches it, the web view still gets pinned -- but the blur stays where pywebview put it
    and the stale paint comes back. Silently, on a green suite, unless this branch reports itself."""
    from flackey import desktop

    calls = []
    native, frame_view = _fake_window(calls)
    content = native.contentView()
    content.views = [FakeSubview("PywebviewBlurHost", owner=content)]  # renamed out from under us

    with caplog.at_level("WARNING"):
        assert desktop.stretch_web_view(native, _appkit_module()) is False
    assert "vibrancy" in caplog.text
    assert content.mask == 2 | 16  # the web view is still pinned; only the blur was lost
    assert frame_view.subviews() == []


def test_stretch_web_view_finds_a_blur_pywebview_has_subclassed():
    """`isKindOfClass:` before the class name, so a subclassed blur is still recognised as one."""
    from flackey import desktop

    calls = []
    native, frame_view = _fake_window(calls)
    content = native.contentView()
    subclassed = FakeSubview("FlackeyBlurHost", owner=content)
    subclassed.kinds = ("NSVisualEffectView",)
    content.views = [subclassed]

    assert desktop.stretch_web_view(native, _appkit_module()) is True
    assert frame_view.subviews() == [subclassed]


def test_stretch_web_view_declines_before_the_web_view_is_installed():
    """`loaded` fires again on every navigation, and on a page that never reached the window there is no
    frame view to measure -- better to leave the window alone than to size the web view to nothing."""
    from flackey import desktop

    class Orphan:
        def superview(self):
            return None

    native = types.SimpleNamespace(contentView=lambda: Orphan())
    assert desktop.stretch_web_view(native, _appkit_module()) is False


def test_startup_size_opens_where_the_owner_left_it(tmp_path):
    from flackey import desktop
    from flackey.config import Settings

    fresh = Settings(data_dir=tmp_path)
    assert desktop.startup_size(fresh, limit=HUGE) == desktop.MAIN_SIZE
    assert desktop.startup_size(Settings(data_dir=tmp_path, window_size=(840, 610)), limit=HUGE) == (840, 610)


def test_startup_size_never_opens_below_the_minimum(tmp_path):
    """The minimum has come down once and may again. A size saved under a larger one must not open a
    window narrower than the layout has rules for."""
    from flackey import desktop
    from flackey.config import Settings

    settings = Settings(data_dir=tmp_path, window_size=(200, 100))
    assert desktop.startup_size(settings, limit=HUGE) == desktop.MIN_SIZE


def test_startup_size_never_opens_wider_than_the_display(tmp_path):
    """A size saved on an external monitor, reopened on the laptop. AppKit pulls an oversized window back
    far enough to keep the traffic lights reachable, but not far enough to make the right edge grabbable."""
    from flackey import desktop
    from flackey.config import Settings

    settings = Settings(data_dir=tmp_path, window_size=(3400, 1400))
    assert desktop.startup_size(settings, limit=(1440, 810)) == (1440, 810)
    # The floor is applied after the ceiling: a display smaller than the minimum is pathological, and a
    # window too small to use is a worse answer than one that overhangs it.
    assert desktop.startup_size(settings, limit=(300, 200)) == desktop.MIN_SIZE


def test_startup_size_falls_back_on_a_size_assigned_in_process(tmp_path):
    """Not the settings-file path: `load_settings` drops an unparseable `window_size` before `Settings`
    exists, which test_config covers. This is the in-process one -- `remember_window_size` assigns a list
    mid-session, so the field is reachable without passing pydantic on the way in."""
    from flackey import desktop
    from flackey.config import Settings

    settings = Settings(data_dir=tmp_path)
    settings.window_size = ("wide", "tall")
    assert desktop.startup_size(settings, limit=HUGE) == desktop.MAIN_SIZE
    settings.window_size = (900,)
    assert desktop.startup_size(settings, limit=HUGE) == desktop.MAIN_SIZE


def test_remember_window_size_survives_a_data_dir_it_cannot_write(tmp_path):
    """This runs from the `closed` handler, where the only thing left is to stop the server. Quitting must
    not become a traceback because the data dir cannot be written -- here because a file is sitting where
    the folder needs to be, which is the same OSError a read-only volume raises."""
    from flackey import desktop
    from flackey.config import Settings

    assert desktop.remember_window_size(Settings(data_dir=tmp_path / "data"), (900, 700)) is True

    blocked = tmp_path / "in-the-way"
    blocked.write_text("a file, so no directory can be created under it")
    assert desktop.remember_window_size(Settings(data_dir=blocked / "data"), (900, 700)) is False


def test_the_window_reopens_at_the_size_it_was_closed_at(monkeypatch, tmp_path):
    """The round trip the owner actually feels: drag the window to a size, quit, launch again."""
    from flackey import desktop
    from flackey.config import Settings, _read_settings_file

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    data = tmp_path / "data"
    desktop.run_in_window(Settings(data_dir=data))
    window = windows["window"]
    assert (window.kwargs["width"], window.kwargs["height"]) == desktop.MAIN_SIZE

    for fn in window.events.resized:
        fn(880.0, 615.0)  # pywebview reports the frame size, and as floats
    for fn in window.events.closed:
        fn()

    # Through the file, not through the object the run kept: the point is that the *next* launch,
    # which has only settings.json to go on, opens at the size this one was left at.
    saved = _read_settings_file(data / "settings.json")
    assert saved["window_size"] == [880, 615]
    assert desktop.startup_size(Settings(data_dir=data, **saved), limit=HUGE) == (880, 615)


def _fake_venv(monkeypatch, tmp_path):
    """A venv-shaped prefix and a stand-in interpreter for build_bundle."""
    venv = tmp_path / "venv"
    (venv / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /nowhere/bin\n")
    base = tmp_path / "python3.12"
    base.write_bytes(b"#!/bin/sh\necho interpreter\n")
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "_base_executable", str(base), raising=False)
    return venv, base


@pytest.mark.skipif(sys.platform == "win32", reason="a macOS .app bundle: exec bits and a venv symlink")
def test_build_bundle_lays_out_an_app_around_a_copy_of_the_interpreter(monkeypatch, tmp_path):
    from flackey import desktop

    venv, base = _fake_venv(monkeypatch, tmp_path)
    settings = types.SimpleNamespace(data_dir=tmp_path / "data")
    exe = desktop.build_bundle(settings)
    contents = tmp_path / "data" / "Flackey.app" / "Contents"
    assert exe == contents / "MacOS" / "Flackey"
    assert exe.read_bytes() == base.read_bytes()
    assert exe.stat().st_mode & 0o111
    assert "<string>Flackey</string>" in (contents / "Info.plist").read_text()
    assert "<string>app.flackey</string>" in (contents / "Info.plist").read_text()
    assert (contents / "pyvenv.cfg").read_text() == "home = /nowhere/bin\n"
    assert (contents / "lib").resolve() == (venv / "lib").resolve()


def test_build_bundle_refreshes_a_stale_interpreter_copy(monkeypatch, tmp_path):
    from flackey import desktop

    _, base = _fake_venv(monkeypatch, tmp_path)
    settings = types.SimpleNamespace(data_dir=tmp_path / "data")
    exe = desktop.build_bundle(settings)
    base.write_bytes(b"#!/bin/sh\necho newer interpreter\n")
    assert desktop.build_bundle(settings) == exe
    assert exe.read_bytes() == base.read_bytes()


def test_build_bundle_is_none_outside_a_venv(monkeypatch, tmp_path):
    from flackey import desktop

    monkeypatch.setattr(sys, "prefix", str(tmp_path))  # no pyvenv.cfg here
    assert desktop.build_bundle(types.SimpleNamespace(data_dir=tmp_path / "data")) is None


@pytest.mark.skipif(sys.platform == "win32", reason="a macOS .app bundle: exec bits and a venv symlink")
def test_relaunch_bundled_execs_through_the_bundle(monkeypatch, tmp_path):
    from flackey import desktop

    _fake_venv(monkeypatch, tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys, "argv", ["flackey", "--env", "x.env", "start"])
    monkeypatch.delenv(desktop.BUNDLED_ENV, raising=False)
    calls = []
    monkeypatch.setattr(desktop.os, "execve", lambda path, argv, env: calls.append((path, argv, env)))
    desktop.relaunch_bundled(types.SimpleNamespace(data_dir=tmp_path / "data"))
    (path, argv, env), = calls
    assert path.endswith("Flackey.app/Contents/MacOS/Flackey")
    # `-P`: the folder it was started from is not put first on the import path (review 2026-11-24, S14).
    assert argv == [path, "-P", "-c", "from flackey.cli import app; app()", "--env", "x.env", "start"]
    assert env[desktop.BUNDLED_ENV] == "1"


def test_relaunch_bundled_is_false_when_already_bundled_or_off_macos(monkeypatch, tmp_path):
    from flackey import desktop

    _fake_venv(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop.os, "execve", lambda *a: pytest.fail("must not exec"))
    settings = types.SimpleNamespace(data_dir=tmp_path / "data")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv(desktop.BUNDLED_ENV, "1")
    assert desktop.relaunch_bundled(settings) is False
    monkeypatch.delenv(desktop.BUNDLED_ENV)
    monkeypatch.setattr(sys, "platform", "linux")
    assert desktop.relaunch_bundled(settings) is False


def test_a_packaged_app_does_not_relaunch_itself_through_the_venv_shim(monkeypatch, tmp_path):
    """`build_bundle` exists to give an unbundled interpreter a Dock name, by wrapping the venv it was
    started from. A packaged .app already is a bundle and has no venv, so there is nothing to wrap and
    nothing to fix. Declining explicitly rather than by way of a missing pyvenv.cfg matters because the
    failure mode here is `os.execve` on a path that is not what the caller thinks it is -- a hang with no
    window and no message, in the one build where there is no console to see it happen."""
    from flackey import desktop
    from flackey.config import Settings

    monkeypatch.setattr("sys.frozen", True, raising=False)
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.delenv(desktop.BUNDLED_ENV, raising=False)
    monkeypatch.setattr(desktop, "build_bundle", lambda settings: (_ for _ in ()).throw(
        AssertionError("a frozen app must not try to build a venv shim")))

    assert desktop.relaunch_bundled(Settings(data_dir=tmp_path)) is False


def _install_fake_appkit(monkeypatch):
    """The AppKit/PyObjC surface inset_titlebar touches, with callAfter running inline."""
    fake_app_helper = types.SimpleNamespace(callAfter=lambda fn: fn())
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", fake_app_helper)
    monkeypatch.setitem(sys.modules, "PyObjCTools", types.SimpleNamespace(AppHelper=fake_app_helper))
    monkeypatch.setitem(sys.modules, "AppKit", _appkit_module())
    _fake_drag_view(monkeypatch)


def test_inset_titlebar_clears_the_background_only_after_the_web_view_accepts_it(monkeypatch):
    """Order matters, not just the set of calls. Clearing the window's background is what makes it
    see-through; the web view drawing its own is what fills it back in. Do them the other way round
    and there is a window of time -- and, when the key is refused, forever -- where the window is
    transparent with nothing painting it."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []

    class FakeWebView:
        def setValue_forKey_(self, value, key):
            calls.append(("setValue_forKey_", value, key))

        def subviews(self):
            return []

        def superview(self):
            return types.SimpleNamespace(
                frame=lambda: _rect(0.0, 0.0, 1100.0, 720.0),
                bounds=lambda: _rect(0.0, 0.0, 1100.0, 720.0), subviews=list,
                addSubview_positioned_relativeTo_=lambda *a: calls.append(("addSubview",)))

        def __getattr__(self, name):
            return lambda *a: calls.append((name, *a))

    class FakeNative:
        content = FakeWebView()

        def styleMask(self):
            return 0

        def __getattr__(self, name):
            return lambda *a: calls.append((name, *a))

        def contentView(self):
            return self.content

    class Window:
        native = FakeNative()

    _install_fake_appkit(monkeypatch)
    assert desktop.inset_titlebar(Window()) is True
    names = [c[0] for c in calls]
    assert names.index("setValue_forKey_") < names.index("setOpaque_")
    assert ("setValue_forKey_", False, "drawsBackground") in calls
    assert ("setOpaque_", False) in calls
    assert ("setHasShadow_", True) in calls


def test_inset_titlebar_leaves_the_window_opaque_when_the_content_view_is_not_the_web_view(monkeypatch):
    """pywebview only makes the WKWebView the content view once the page has finished loading. Run
    against the plain NSView that stands there until then, 'drawsBackground' raises -- and a window
    that has already been told it is not opaque then has nothing at all to paint it. Better to stay
    opaque and keep the standard title bar than to go see-through."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    calls = []

    class PlainNSView:
        def setValue_forKey_(self, value, key):
            raise KeyError("NSUnknownKeyException - not key value coding-compliant for "
                           f"the key {key}")

    class FakeNative:
        def styleMask(self):
            return 0

        def __getattr__(self, name):
            return lambda *a: calls.append((name, *a))

        def contentView(self):
            return PlainNSView()

    class Window:
        native = FakeNative()

    _install_fake_appkit(monkeypatch)
    desktop.inset_titlebar(Window())
    assert ("setOpaque_", False) not in calls
    assert ("setBackgroundColor_", "clear") not in calls


def test_run_in_window_insets_the_titlebar_once_the_page_is_loaded(monkeypatch, tmp_path):
    """`shown` fires while the content view is still a placeholder NSView; `loaded` fires from
    pywebview's didFinishNavigation handler, which is where the WKWebView is installed."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", "darwin")
    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    desktop.run_in_window(settings=object())
    window = windows["window"]
    assert len(window.events.loaded) == 1
    assert [handler.__qualname__ for handler in window.events.before_show] == ["PageCover.show"]
    assert [handler.__qualname__ for handler in window.events.before_load] == ["PageCover.lay_over_content"]
    assert len(window.events.shown) == 0


def test_quitting_stops_slskd_on_closing_before_appkit_can_exit(monkeypatch, tmp_path):
    """Cmd+Q is AppKit's `terminate:`: it asks `closing`, then calls C exit(), so neither `closed`, the
    `finally` nor `atexit` run. slskd has to be stopped in `closing`, and the handler must not return
    False, which would cancel the quit."""
    from flackey import desktop

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    stopped, guarded = [], []
    monkeypatch.setattr(desktop, "stop_owned", lambda data_dir: stopped.append(data_dir) or True)
    monkeypatch.setattr(desktop, "install_exit_guards", lambda data_dir: guarded.append(data_dir))
    monkeypatch.setattr(desktop, "stop_slskd", lambda settings: desktop.stop_owned(settings.data_dir) and None)
    monkeypatch.setattr(desktop, "guard_slskd", lambda settings: desktop.install_exit_guards(settings.data_dir))
    settings = types.SimpleNamespace(window_size=None, data_dir=tmp_path)

    desktop.run_in_window(settings=settings)

    assert guarded == [tmp_path]
    assert stopped == [tmp_path]  # the `finally` after the join: the backstop for a slow server stop
    stopped.clear()
    results = [fn() for fn in windows["window"].events.closing]
    assert stopped == [tmp_path]
    assert False not in results


def test_stop_slskd_returns_none_so_it_never_cancels_the_quit(monkeypatch, tmp_path):
    from flackey import desktop

    monkeypatch.setattr(desktop, "stop_owned", lambda data_dir: False)
    assert desktop.stop_slskd(types.SimpleNamespace(data_dir=tmp_path)) is None


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to send to oneself on Windows")
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_quit_signal_closes_the_window_instead_of_killing_the_app(sig):
    """`demo.sh stop` (Ctrl-C) or a kill used to end window-mode Flackey with its session open, so the next
    launch reported a crash. Now the signal closes the window, the clean path."""
    from flackey.desktop import quit_on_signals

    closed = threading.Event()
    before = signal.getsignal(sig)
    restore = quit_on_signals(closed.set)
    try:
        os.kill(os.getpid(), sig)
        assert closed.wait(5), "the signal did not reach the window"
    finally:
        restore()
    assert signal.getsignal(sig) == before


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to send to oneself on Windows")
def test_a_stop_signal_while_the_window_is_open_closes_it_and_restores_the_handlers(monkeypatch, tmp_path):
    from flackey import desktop

    windows, _started, _ = _install_fake_webview(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "startup_size", lambda settings: (1000, 700))
    before = signal.getsignal(signal.SIGINT)

    def start(**kw):
        os.kill(os.getpid(), signal.SIGINT)   # what `demo.sh stop` sends
        for _ in range(500):
            if windows["window"].destroyed:
                return
            threading.Event().wait(0.01)

    sys.modules["webview"].start = start
    desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
    assert windows["window"].destroyed
    assert signal.getsignal(signal.SIGINT) == before


def test_pywebview_is_kept_from_taking_ctrl_c_on_the_mac(monkeypatch):
    """pywebview calls AppHelper.installMachInterrupt() in webview.start; that handler ends the app without
    closing the session, so the next launch would report a crash."""
    from flackey import desktop

    helper = types.SimpleNamespace(installMachInterrupt=lambda: pytest.fail("pywebview took SIGINT"))
    monkeypatch.setitem(sys.modules, "PyObjCTools", types.SimpleNamespace(AppHelper=helper))
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", helper)
    monkeypatch.setattr(sys, "platform", "darwin")
    desktop.keep_sigint_from_pywebview()
    helper.installMachInterrupt()


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGTERM to send to oneself on Windows")
def test_a_stop_signal_in_window_mode_still_stops_slskd(monkeypatch, tmp_path):
    """quit_on_signals takes SIGTERM over while the window is up, so slskd's own signal guard does not run:
    the window closes and the `finally` stops slskd instead."""
    from flackey import desktop

    windows, _started, _ = _install_fake_webview(monkeypatch, tmp_path)
    monkeypatch.setattr(desktop, "startup_size", lambda settings: (1000, 700))
    stopped = []
    monkeypatch.setattr(desktop, "stop_slskd", lambda settings: stopped.append(settings.data_dir))

    def start(**kw):
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(500):
            if windows["window"].destroyed:
                return
            threading.Event().wait(0.01)

    sys.modules["webview"].start = start
    desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
    assert windows["window"].destroyed
    assert stopped == [tmp_path]


def test_cmd_q_closes_the_usage_session_so_the_next_launch_is_not_counted_as_a_crash(monkeypatch, tmp_path):
    """2026-11-19: a Cmd+Q quit came back as `previous_exit: crash`. `terminate:` asks `closing` and then
    calls C exit(), so the server's `finally` (and `end_session` in it) never ran and the session marker
    stayed. `closing` is the one hook every way out passes through, so the session ends there too."""
    from flackey import desktop, telemetry
    from flackey.telemetry import Telemetry

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    data = tmp_path / "data"
    # Pinned to a Mac checkout: on a Linux runner the real platform is outside the schema and stats are
    # unavailable, which is the kill switch doing its job, not what this test is about.
    pinned = {"channel": "checkout", "platform_fields": {"os": "macos", "os_major": "26", "arch": "arm64"}}
    monkeypatch.delenv("FLACKEY_TELEMETRY", raising=False)
    tel = Telemetry(data, version="0.7.0", url="http://127.0.0.1:9", persist=lambda **u: None, **pinned)
    tel.opt_in()                                       # starts the session: the marker is down
    assert (data / "telemetry-session").exists()
    telemetry.install(tel)
    try:
        desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
        results = [fn() for fn in windows["window"].events.closing]   # Cmd+Q: closing, then exit()
    finally:
        telemetry.uninstall()

    assert False not in results
    assert not (data / "telemetry-session").exists()
    tel.end_session()                                  # the server's own `finally`, on a clean close: harmless
    after = Telemetry(data, version="0.7.0", enabled=True, install_id=tel.install_id,
                      install_secret=tel.install_secret, url="http://127.0.0.1:9", persist=lambda **u: None,
                      **pinned)
    assert after.start_session()["previous_exit"] == "clean"


def test_closing_without_usage_stats_or_with_a_broken_disk_still_lets_the_app_quit(monkeypatch, tmp_path):
    from flackey import desktop, telemetry

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)

    class Broken:
        def end_session(self):
            raise OSError(28, "No space left on device")

    desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
    assert [fn() for fn in windows["window"].events.closing] == [None]        # nothing installed
    telemetry.install(Broken())
    try:
        assert [fn() for fn in windows["window"].events.closing] == [None]
    finally:
        telemetry.uninstall()


def test_a_packaged_launch_sweeps_leftover_updates_beside_its_own_bundle(monkeypatch, tmp_path):
    from flackey import desktop

    _install_fake_webview(monkeypatch, tmp_path)
    swept = threading.Event()
    where = []
    monkeypatch.setattr(desktop.update_install, "running_bundle", lambda: tmp_path / "Apps" / "Flackey.app")
    monkeypatch.setattr(desktop.update_install, "sweep", lambda d: (where.append(d), swept.set()))
    desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
    assert swept.wait(5) and where == [tmp_path / "Apps"]


def test_a_checkout_launch_sweeps_nothing(monkeypatch):
    from flackey import desktop

    monkeypatch.setattr(desktop.update_install, "running_bundle", lambda: None)
    monkeypatch.setattr(desktop.update_install, "sweep", lambda d: pytest.fail("swept from a checkout"))
    desktop.sweep_leftover_updates()


def test_closing_with_usage_stats_switched_off_quits_quietly(monkeypatch, tmp_path):
    """FLACKEY_TELEMETRY=off (or a platform outside the schema): the session was never started, and the
    quit must neither raise nor leave anything behind."""
    from flackey import desktop, telemetry
    from flackey.telemetry import Telemetry

    windows, _, _ = _install_fake_webview(monkeypatch, tmp_path)
    data = tmp_path / "data"
    telemetry.install(Telemetry(data, version="0.7.0", mode="off", persist=lambda **u: None))
    try:
        desktop.run_in_window(settings=types.SimpleNamespace(window_size=None, data_dir=tmp_path))
        assert [fn() for fn in windows["window"].events.closing] == [None]
    finally:
        telemetry.uninstall()
    assert not (data / "telemetry-session").exists()


# --- the window before the page is drawn ----------------------------------------------------------------

@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("setup_done", [False, True])
def test_the_empty_window_has_the_colour_of_the_page_it_is_waiting_for(monkeypatch, tmp_path, platform, dark,
                                                                       setup_done):
    """Black before the black first-launch page, in either appearance. Afterwards the app's own light or
    dark background, so no later launch flashes black."""
    from flackey import desktop

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(desktop, "system_is_dark", lambda: dark)
    windows, _, handle = _install_fake_webview(monkeypatch, tmp_path)
    handle.setup_done = setup_done
    covers = []

    class Cover(desktop.PageCover):
        def __init__(self, window, colour):
            super().__init__(window, colour)
            covers.append(colour)

    monkeypatch.setattr(desktop, "PageCover", Cover)
    desktop.run_in_window(settings=object())
    window = windows["window"]
    expected = "#000000" if not setup_done else "#1E1E1E" if dark else "#ECECEC"
    assert window.kwargs["background_color"] == expected
    assert covers == ([expected] if platform == "darwin" else [])
    query = parse_qs(urlsplit(window.args[1]).query)
    assert query.get("launch") == (None if setup_done else ["first"])  # the page starts black too
    assert query.get("titlebar") == (["inset"] if platform == "darwin" else None)


class FakeCover:
    """The NSBox `PageCover` lays over the page."""
    parent = None

    @classmethod
    def alloc(cls):
        return cls()

    def init(self):
        return self

    def setFrame_(self, frame):
        self.frame = frame

    def setFillColor_(self, colour):
        self.colour = colour

    def removeFromSuperview(self):
        self.parent = None

    def __getattr__(self, name):
        return lambda *args: None


class FakeContentView:
    def __init__(self, name):
        self.name = name

    def bounds(self):
        return f"{self.name} bounds"

    def addSubview_(self, view):
        view.parent = self.name


def _covered_window(monkeypatch):
    """A window with the AppKit `PageCover` touches faked. Returns (window, timers, scripts)."""
    timers, scripts = [], []
    helper = types.SimpleNamespace(callAfter=lambda fn: fn(), callLater=lambda s, fn: timers.append((s, fn)))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "PyObjCTools", types.SimpleNamespace(AppHelper=helper))
    monkeypatch.setitem(sys.modules, "AppKit", types.SimpleNamespace(
        NSColor=types.SimpleNamespace(
            colorWithSRGBRed_green_blue_alpha_=lambda *rgba: tuple(round(c * 255) for c in rgba)),
        NSBox=FakeCover, NSBoxCustom=4, NSNoTitle=0, NSViewWidthSizable=2, NSViewHeightSizable=16))
    window = types.SimpleNamespace(
        content=FakeContentView("placeholder"),
        evaluate_js=lambda script, callback=None: scripts.append((script, callback)))
    window.native = types.SimpleNamespace(contentView=lambda: window.content)
    return window, timers, scripts


def _loaded(cover):
    """What `loaded` does, waiting for the question to have reached the page."""
    cover.lift_when_drawn()
    for thread in threading.enumerate():
        if thread.name == "page-cover":
            thread.join(5)


def test_the_page_stays_covered_until_it_is_drawn(monkeypatch):
    from flackey.desktop import PageCover

    window, _, scripts = _covered_window(monkeypatch)
    cover = PageCover(window, "#1E1E1E")
    cover.show()
    view = cover._view
    assert view.colour == (30, 30, 30, 255)
    assert (view.parent, view.frame) == ("placeholder", "placeholder bounds")
    window.content = FakeContentView("web view")  # what pywebview does just before `before_load`
    cover.lay_over_content()
    assert (view.parent, view.frame) == ("web view", "web view bounds")
    _loaded(cover)
    assert view.parent == "web view"       # loaded, but nothing is on screen yet
    script, drawn = scripts[0]
    assert "requestAnimationFrame" in script
    drawn(True)
    assert view.parent is None
    # A later navigation fires both events again, and must not cover the page.
    cover.lay_over_content()
    _loaded(cover)
    assert view.parent is None and len(scripts) == 1


def test_the_cover_goes_away_even_if_the_page_never_reports_back(monkeypatch):
    from flackey.desktop import COVER_MAX_S, PageCover

    window, timers, _ = _covered_window(monkeypatch)
    cover = PageCover(window, "#1E1E1E")
    cover.show()
    view = cover._view
    seconds, lift = timers[0]
    assert seconds == COVER_MAX_S
    lift()
    assert view.parent is None


def test_a_page_that_cannot_be_asked_is_uncovered_at_once(monkeypatch):
    from flackey.desktop import PageCover

    window, _, _ = _covered_window(monkeypatch)

    def refuse(script, callback=None):
        raise RuntimeError("no page")

    window.evaluate_js = refuse
    cover = PageCover(window, "#1E1E1E")
    cover.show()
    view = cover._view
    _loaded(cover)
    assert view.parent is None


def test_a_window_closed_before_the_page_answers_does_not_keep_the_app_running(monkeypatch):
    """pywebview's `evaluate_js` never returns once the window is gone. Python waits for every thread that is
    not a daemon before it exits, and the `loaded` handlers run on one that is not."""
    from flackey.desktop import PageCover

    window, timers, _ = _covered_window(monkeypatch)
    asked, closed = threading.Event(), threading.Event()
    askers = []

    def never_answers(script, callback=None):
        askers.append(threading.current_thread())
        asked.set()
        closed.wait(10)

    window.evaluate_js = never_answers
    cover = PageCover(window, "#1E1E1E")
    cover.show()
    view = cover._view
    handler = threading.Thread(target=cover.lift_when_drawn, daemon=False)  # as pywebview starts it
    handler.start()
    try:
        assert asked.wait(5)
        handler.join(5)
        assert not handler.is_alive()
        assert askers[0].daemon
        timers[0][1]()  # the time limit still uncovers a page that never answers
        assert view.parent is None
    finally:
        closed.set()
