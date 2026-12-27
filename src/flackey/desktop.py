"""The desktop window. `flackey start` runs the server on a background thread and shows the UI in a
pywebview (WKWebView) window on the main thread, which is where macOS insists the GUI loop lives.
Closing the window stops the server; Ctrl-C in the terminal still stops everything (pywebview installs
a Mach interrupt handler so the GUI loop returns).

On Windows the same window is Edge WebView2 under pywebview's WinForms backend. Everything AppKit-shaped
below returns early off macOS, so what Windows gets is a plain framed window with the system title bar;
the pieces it needs of its own are the dark-mode check (`system_is_dark`) and the folder dialog
(`folder_picker`), which only the window can open there."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

from .app import UI_DIR, ServerHandle, run
from .config import Settings, save_settings
from .logsetup import LOG_FILE
from .selfupdate import install as update_install
from .single_instance import claim_data_dir, claim_single_instance, focus_running_window, hand_over
from .slskd_process import install_exit_guards, stop_owned
from .startup_alert import port_in_use, show_alert, startup_failure_text

log = logging.getLogger(__name__)
MAIN_SIZE = (1100, 720)  # a first launch only: after that the window opens where `window_size` left it
MIN_SIZE = (560, 420)    # the floor the narrow layout at the end of web/src/app.css is written for
LIGHT_WINDOW = "#ECECEC"  # keep in sync with --window in web/src/theme.css
DARK_WINDOW = "#1E1E1E"
FIRST_LAUNCH_WINDOW = "#000000"  # keep in sync with .setup.welcome in web/src/app.css
INSET_FLAG = "titlebar=inset"
FIRST_LAUNCH_FLAG = "launch=first"
COVER_MAX_S = 10.0  # the longest `PageCover` hides a page that never says it was drawn
TITLEBAR_H = 28.0  # keep in sync with .titlebar-spacer in web/src/app.css
_TRAFFIC_LIGHT_GAP = 12.0  # air between the zoom button and where the drag strip starts
_NS_FULL_SIZE_CONTENT_VIEW = 1 << 15  # NSWindowStyleMaskFullSizeContentView
_NS_WINDOW_TITLE_HIDDEN = 1           # NSWindowTitleHidden

APP_NAME = "Flackey"
APP_ICON = Path(__file__).with_name("assets") / "app-icon.png"
BUNDLE_ID = "app.flackey"
BUNDLED_ENV = "FLACKEY_BUNDLED"  # set on the re-exec'd process so it does not bundle itself again
_INFO_PLIST = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>{APP_NAME}</string>
  <key>CFBundleDisplayName</key><string>{APP_NAME}</string>
  <key>CFBundleExecutable</key><string>{APP_NAME}</string>
  <key>CFBundleIdentifier</key><string>{BUNDLE_ID}</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
"""


def build_bundle(settings: Settings) -> Path | None:
    """The Dock names an unbundled process after its executable ("python3.12"), whatever the info
    dictionary says, because LaunchServices reads the name from the bundle on disk. So build a minimal
    `Flackey.app` in the data dir around a copy of the interpreter: `Contents/pyvenv.cfg` (copied
    from this venv) makes Python treat `Contents/` as the venv, and `Contents/lib` links to the venv's
    lib so the same site-packages load. Rebuilt on every launch so it follows the venv it was started
    from. Returns the bundle's executable, or None when this interpreter is not a venv or the copy
    fails (the window then opens unbundled)."""
    base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    venv_cfg = Path(sys.prefix) / "pyvenv.cfg"
    if not venv_cfg.is_file() or not base.is_file():
        return None
    contents = settings.data_dir / f"{APP_NAME}.app" / "Contents"
    exe = contents / "MacOS" / APP_NAME
    try:
        (contents / "MacOS").mkdir(parents=True, exist_ok=True)
        (contents / "Info.plist").write_text(_INFO_PLIST)
        shutil.copyfile(venv_cfg, contents / "pyvenv.cfg")
        lib = contents / "lib"
        if lib.is_symlink():
            lib.unlink()
        elif lib.exists():
            shutil.rmtree(lib)
        lib.symlink_to(Path(sys.prefix) / "lib")
        src, dst = base.stat(), exe.stat() if exe.exists() else None
        if dst is None or (dst.st_size, int(dst.st_mtime)) != (src.st_size, int(src.st_mtime)):
            shutil.copy2(base, exe)  # keeps mtime, which is what the comparison above relies on
        exe.chmod(0o755)
    except OSError:
        log.warning("could not build %s.app in %s; the Dock will show the interpreter's name", APP_NAME,
                    settings.data_dir, exc_info=True)
        return None
    return exe


def relaunch_bundled(settings: Settings) -> bool:
    """Exec this process again through the app bundle so the Dock and menu bar say Flackey. Never
    returns on success (the process is replaced). False off macOS, when already running bundled, or when
    the bundle cannot be built."""
    # `sys.frozen` is the packaged .app, which already is a bundle: there is no venv to wrap and the
    # Dock name is its own. Left to reach `build_bundle` it would decline only because a frozen app has
    # no pyvenv.cfg -- true today, and an accident to rely on when the cost of it changing is `execve`
    # onto the wrong path, which in a windowed build is a hang with nothing on screen to explain it.
    if sys.platform != "darwin" or os.environ.get(BUNDLED_ENV) or getattr(sys, "frozen", False):
        return False
    exe = build_bundle(settings)
    if exe is None:
        return False
    env = {**os.environ, BUNDLED_ENV: "1"}
    # `-P`: without it `-c` puts the current folder first on the import path, so a folder the app was
    # started from could stand in for any module. flackey itself comes from the venv's site-packages.
    os.execve(str(exe), [str(exe), "-P", "-c", "from flackey.cli import app; app()", *sys.argv[1:]], env)
    return True  # pragma: no cover - execve does not return


def app_icon() -> str | None:
    """Path of the Dock icon, or None when the asset is missing (pywebview then keeps the default).

    Always None on Windows: pywebview's WinForms backend hands this path to `System.Drawing.Icon`,
    which reads only .ico files, and a PNG throws on the GUI thread and takes the process down before
    any window appears. Given None it extracts the icon from `sys.executable` instead, which for the
    packaged app is Flackey.exe with Flackey.ico built in."""
    if sys.platform == "win32":
        return None
    return str(APP_ICON) if APP_ICON.is_file() else None


def set_app_name(name: str = APP_NAME) -> bool:
    """An unbundled Python process is called "Python" in the menu bar. Best effort: write CFBundleName
    into the main bundle's info dictionary before AppKit finishes launching (pywebview reads the same
    dictionary for its Hide/Quit menu items). False off macOS, without AppKit, or when the write fails."""
    if sys.platform != "darwin":
        return False
    try:
        from AppKit import NSBundle
    except ImportError:
        return False
    try:
        bundle = NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        info["CFBundleName"] = name
    except Exception:
        log.debug("could not set the app name", exc_info=True)
        return False
    return True


_WINDOWS_THEME_KEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def _windows_is_dark() -> bool:
    """Windows keeps the app theme in `AppsUseLightTheme` under the current user's Personalize key: 0
    for dark, 1 for light. Absent on older builds and in some locked-down profiles, which read as light,
    the default. Never raises -- this only picks the colour the window shows before the page paints."""
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WINDOWS_THEME_KEY) as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        return False
    return value == 0


# Microsoft's registry test for the Evergreen WebView2 Runtime ("Detect if a WebView2 Runtime is already
# installed", learn.microsoft.com/microsoft-edge/webview2/concepts/distribution): `pv` under this client
# key, per machine (WOW6432Node on 64-bit Windows) or per user, and a version above 0.0.0.0. Installer
# and app ask the same question: Flackey.iss's NeedsWebView2 is this function in Pascal.
_WEBVIEW2_CLIENT = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_WEBVIEW2_KEYS = (("HKEY_LOCAL_MACHINE", rf"SOFTWARE\WOW6432Node\{_WEBVIEW2_CLIENT}"),
                  ("HKEY_LOCAL_MACHINE", rf"SOFTWARE\{_WEBVIEW2_CLIENT}"),
                  ("HKEY_CURRENT_USER", rf"Software\{_WEBVIEW2_CLIENT}"))
WEBVIEW2_DOWNLOAD = "https://developer.microsoft.com/microsoft-edge/webview2/consumer/"
_MB_OKCANCEL, _MB_ICONWARNING, _IDOK = 0x1, 0x30, 1


def webview2_version() -> str | None:
    """The installed WebView2 Runtime's version, or None when there is none. Never raises."""
    try:
        import winreg
    except ImportError:
        return None
    for hive, path in _WEBVIEW2_KEYS:
        try:
            with winreg.OpenKey(getattr(winreg, hive), path) as key:
                value, _kind = winreg.QueryValueEx(key, "pv")
        except OSError:
            continue
        if isinstance(value, str) and value.strip() not in ("", "0.0.0.0"):
            return value.strip()
    return None


def explain_missing_webview2() -> None:
    """Say why no window opens, instead of opening a blank one. Without the runtime pywebview does not
    fail: it quietly falls back to MSHTML, Internet Explorer's engine, which cannot run the page. The
    installer runs Microsoft's bootstrapper when the runtime is missing, so this is the machine that was
    offline then, or had it removed since."""
    import ctypes

    text = ("Flackey needs Microsoft Edge WebView2 to draw its window, and it is not installed on this PC.\n\n"
            "Click OK to open Microsoft's download page. Install the \"Evergreen Bootstrapper\", "
            "then open Flackey again.")
    if ctypes.windll.user32.MessageBoxW(None, text, "Flackey", _MB_OKCANCEL | _MB_ICONWARNING) == _IDOK:
        os.startfile(WEBVIEW2_DOWNLOAD)  # the default browser


def system_is_dark() -> bool:
    """macOS stores the appearance in `AppleInterfaceStyle`; the key is absent in light mode. Windows
    keeps it in the registry (`_windows_is_dark`)."""
    if sys.platform == "win32":
        return _windows_is_dark()
    if sys.platform != "darwin":
        return False
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                             capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0 and out.stdout.strip() == "Dark"


# There is deliberately no `js_api`. The one method the page ever had through the bridge was `resize`,
# and the Welcome and setup screens calling it is what made the window snap to a size of its own choosing
# mid-session, throwing away whatever the owner had dragged out. How big the window is, is the owner's
# answer -- `startup_size` remembers it and AppKit's own resize handles the rest -- so the bridge is gone
# rather than left in place unused, since the page cannot misuse what it is not given.


def screen_size() -> tuple[int, int] | None:
    """The usable size of the display the window will open on, or None where it can't be measured.
    On macOS `visibleFrame` rather than `frame`, so the menu bar and the Dock are already taken off it;
    on Windows the work area, which leaves out the taskbar."""
    if sys.platform == "win32":
        return _windows_work_area()
    if sys.platform != "darwin":
        return None
    try:
        from AppKit import NSScreen
    except ImportError:
        return None
    try:
        frame = NSScreen.mainScreen().visibleFrame()
    except Exception:
        log.debug("could not read the screen size", exc_info=True)
        return None
    return int(frame.size.width), int(frame.size.height)


_SPI_GETWORKAREA = 0x0030


def _windows_work_area_rect() -> tuple[int, int, int, int] | None:
    """The primary display's work area -- left, top, width, height -- in the logical pixels pywebview
    sizes and places windows in. A DPI-aware process is told physical pixels, so they are scaled back by
    the system DPI; an unaware one is told logical pixels and a DPI of 96 alike, so the division changes
    nothing there."""
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        if not ctypes.windll.user32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return None
        dpi = ctypes.windll.user32.GetDpiForSystem() or 96
    except Exception:
        log.debug("could not read the work area", exc_info=True)
        return None
    scale = dpi / 96
    return (int(rect.left / scale), int(rect.top / scale),
            int((rect.right - rect.left) / scale), int((rect.bottom - rect.top) / scale))


def _windows_work_area() -> tuple[int, int] | None:
    """Seen in the Windows VM: without this the 1100 x 720 first window overhung a 1024 x 768 screen."""
    rect = _windows_work_area_rect()
    return rect[2:] if rect else None


def window_origin(size: tuple[int, int],
                  work: tuple[int, int, int, int] | None = None) -> tuple[int, int] | None:
    """Where the window's top-left corner goes: centred in the Windows work area, or None to leave it to
    the system. Windows only, because there the window otherwise opened at (52, 52) in the VM -- the
    default cascade, not pywebview's centring -- so a window as wide as the screen hid its close button
    past the right-hand edge. AppKit already places the Mac window sensibly."""
    if work is None:
        if sys.platform != "win32":
            return None
        work = _windows_work_area_rect()
        if work is None:
            return None
    left, top, width, height = work
    return left + max(0, (width - size[0]) // 2), top + max(0, (height - size[1]) // 2)


def startup_size(settings: Settings, limit: tuple[int, int] | None = None) -> tuple[int, int]:
    """How big to open the window: the size the owner last closed it at, or `MAIN_SIZE` if they never
    resized it.

    Bounded at both ends. Up to `MIN_SIZE`, because the minimum has come down once and may again, and a
    size saved under an older, larger one would open a window smaller than the layout has rules for. Down
    to the display, because a size saved on an external monitor otherwise reopens on the laptop as a
    window wider than the screen -- AppKit will pull it back far enough to keep the traffic lights
    reachable, but not far enough to make the right-hand edge grabbable. The floor is applied last: a
    window too small to use is worse than one that overhangs a very small display.

    A value that is not a pair of numbers is treated as never having been set. `load_settings` already
    drops an unparseable `window_size` when it reads the file, so this guards the in-process path --
    `remember_window_size` assigns a list mid-session -- rather than the file."""
    saved = getattr(settings, "window_size", None) or ()
    try:
        width, height = (int(saved[0]), int(saved[1])) if len(saved) == 2 else MAIN_SIZE
    except (TypeError, ValueError):
        log.warning("ignoring an unreadable saved window size %r", saved)
        width, height = MAIN_SIZE
    limit = limit if limit is not None else screen_size()
    if limit:
        width, height = min(width, limit[0]), min(height, limit[1])
    return max(width, MIN_SIZE[0]), max(height, MIN_SIZE[1])


def remember_window_size(settings: Settings, size: tuple[int, int]) -> bool:
    """Write the size back so the next launch opens there. Best effort and never raised: this runs from
    the window's `closed` handler, where the only thing left to do is stop the server, and a data dir that
    has gone read-only must not turn quitting the app into a traceback."""
    try:
        save_settings(settings, window_size=[int(size[0]), int(size[1])])
    except Exception:
        log.warning("could not save the window size", exc_info=True)
        return False
    return True


def start_server_thread(settings: Settings) -> tuple[threading.Thread, ServerHandle]:
    handle = ServerHandle()

    def target() -> None:
        try:
            asyncio.run(run(settings, open_browser=False, handle=handle))
        except BaseException as e:
            handle.error = handle.error or e
            log.exception("server thread stopped with an error")
        finally:
            handle.started.set()

    thread = threading.Thread(target=target, name="flackey-server", daemon=True)
    thread.start()
    return thread, handle


# How long the window waits for the server thread before giving up on it. The thread sets `started` the
# moment it either listens or fails, so this bounds only a start that hangs -- and it covers the whole of
# `_run`'s prelude (database, migrations, a Telegram connect of up to 15 s) as well as `serve`'s own
# 30 s, which on a slow PC emulating x64 can run well past the old 35 s.
SERVER_WAIT_S = 120.0


def wait_for_server(handle: ServerHandle, timeout_s: float = SERVER_WAIT_S) -> str:
    handle.started.wait(timeout_s)
    if handle.error is not None:
        raise handle.error
    if handle.url is None:
        raise RuntimeError("web server did not start")
    return handle.url


_drag_view_class = None
_DRAG_VIEW_NAME = "FlackeyTitlebarDragView"


def titlebar_drag_view_class(AppKit):  # the module, passed in so this file still imports off macOS
    """The view that moves the window. Registered with the Objective-C runtime the first time it is
    asked for and reused after that, because a second class of the same name is an error, and defined in
    here rather than at module scope because AppKit does not import off macOS."""
    global _drag_view_class
    if _drag_view_class is None:
        class FlackeyTitlebarDragView(AppKit.NSView):
            def mouseDown_(self, event):  # an Objective-C selector, hence the name
                self.window().performWindowDragWithEvent_(event)

            def acceptsFirstMouse_(self, event):
                # Otherwise the first click on a background window only raises it, and the owner has to
                # click twice to start moving a window they can see but have not focused.
                return True

        _drag_view_class = FlackeyTitlebarDragView
    return _drag_view_class


def add_titlebar_drag_view(native, AppKit) -> bool:
    """Give the window back its title bar as a drag handle.

    With `NSWindowStyleMaskFullSizeContentView` the WKWebView is the content view and covers the title
    bar, and it answers `mouseDownCanMoveWindow` with NO, so neither the title bar nor
    `movableByWindowBackground` moves the window any more: a press anywhere lands in the web view. The
    page used to paper over that by marking strips as pywebview drag regions, and that is what threw the
    window across the screen -- pywebview answers such a drag by posting an absolute screen position back
    to Python, where the Cocoa backend re-adds the origin of an `NSScreen.mainScreen()` frame snapshotted
    at window creation. On one display at (0, 0) the addition is a no-op; with a second display attached
    the window teleports by that screen's origin on the first pixel of movement.

    So the drag goes back to AppKit: a transparent view across the title bar whose `mouseDown:` hands the
    event to `performWindowDragWithEvent:`, which is the real thing -- snapping, spaces, double-click to
    zoom, and coordinates AppKit works out for itself. It starts to the right of the zoom button so the
    traffic lights keep their own hit area, and it is the height of the title bar and no more, so every
    control the page draws below it still receives its clicks.

    Returns False when the window has no frame view to hang it off, or when it already has one."""
    frame_view = native.contentView().superview() if native.contentView() is not None else None
    if frame_view is None:
        return False
    if any(v.className() == _DRAG_VIEW_NAME for v in frame_view.subviews()):
        return False  # `loaded` fires again on every navigation; one strip is enough
    zoom = native.standardWindowButton_(AppKit.NSWindowZoomButton)
    left = (zoom.frame().origin.x + zoom.frame().size.width + _TRAFFIC_LIGHT_GAP) if zoom is not None else 78.0
    size = frame_view.frame().size
    strip = titlebar_drag_view_class(AppKit).alloc().initWithFrame_(
        AppKit.NSMakeRect(left, size.height - TITLEBAR_H, max(size.width - left, 0.0), TITLEBAR_H))
    # Unflipped coordinates: pinned to the top of the window and stretched with it as it is resized.
    strip.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewMinYMargin)
    frame_view.addSubview_positioned_relativeTo_(strip, AppKit.NSWindowAbove, None)
    return True


_VIBRANCY_VIEW_NAME = "NSVisualEffectView"


def _is_vibrancy(view, AppKit) -> bool:
    """Whether this is pywebview's blur. `isKindOfClass:` before the class name, because pywebview already
    subclasses one of the views it creates (`WebKitHost(WKWebView)`) and a subclassed blur would answer
    `className` with a name of its own while still being the view we are looking for. The name is the
    fallback for when AppKit is a stand-in that has no such class to ask about."""
    effect_class = getattr(AppKit, "NSVisualEffectView", None)
    if effect_class is not None:
        try:
            return bool(view.isKindOfClass_(effect_class))
        except (AttributeError, TypeError):
            pass
    return view.className() == _VIBRANCY_VIEW_NAME


def stretch_web_view(native, AppKit) -> bool:
    """Make the web view, and the blur behind it, follow the window frame.

    Two things have to be true for the window to redraw cleanly when it is resized, and pywebview leaves
    neither of them true here. It builds the WKWebView with `initWithFrame:` and never gives it an
    autoresizing mask, and it hangs its `NSVisualEffectView` off the web view as a child rather than
    beside it, so the blur inherits whatever frame the web view happens to be holding.

    In an opaque window that is survivable: AppKit erases the background to the window colour, so a view
    that arrives at its new frame a moment late costs a flicker. This window is not opaque -- the call
    above clears its background so the vibrancy can show through -- and a non-opaque window never erases.
    Every point no view currently covers keeps the pixels that were last drawn there, for as long as
    nothing else draws over them. A web view whose frame lags the window therefore does not merely draw
    in the wrong place; it leaves the previous drawing stranded beside it, which is the dead strip with a
    stale "Connected" pill still painted in it that the bug report shows.

    So pin the web view to all four edges and set its frame from the frame view now -- the style-mask
    change just above moves the content rect up by the height of the title bar, and the web view is not
    told -- then lift the vibrancy view out from under it to sit as its sibling, below it, stretched the
    same way. Sibling rather than child because a blur that is a child of the view it exists to back
    cannot cover for that view turning up late, which is the whole failure being fixed.

    Returns False when there is no frame view to measure against (the content view is not installed yet),
    or when the blur is nowhere to be found -- which is how a future pywebview quietly moving it would
    show up, rather than as the stale paint coming back with a green test suite behind it."""
    content = native.contentView()
    frame_view = content.superview() if content is not None else None
    if frame_view is None:
        return False
    bounds = frame_view.bounds()
    both = AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable
    content.setAutoresizingMask_(both)
    content.setFrame_(bounds)
    moved = [v for v in content.subviews() if _is_vibrancy(v, AppKit)]
    for view in moved:
        view.setFrame_(bounds)
        view.setAutoresizingMask_(both)
        # No `removeFromSuperview` first: adding a view to a new superview takes it out of its old one,
        # and doing it by hand would leave the view with no owner but this loop variable across the two
        # calls in between -- which is a released view in PyObjC, and a window that has stopped blurring.
        frame_view.addSubview_positioned_relativeTo_(view, AppKit.NSWindowBelow, content)
    if moved or any(_is_vibrancy(v, AppKit) for v in frame_view.subviews()):
        return True  # moved now, or moved by an earlier `loaded` and still where it was put
    log.warning("found no vibrancy view under the web view or beside it; the window will still follow its "
                "frame, but nothing is backing the web view if pywebview has moved the blur again")
    return False


def inset_titlebar(window) -> bool:
    """Traffic lights over the sidebar: transparent title bar, hidden title, content under the title bar,
    and the see-through background the vibrancy layer shows through. The AppKit calls are queued on the
    main thread. False when there is no native handle (not macOS).

    This is also what makes the window draggable -- see `add_titlebar_drag_view`.

    Call this on `loaded`, not `shown`. pywebview installs the WKWebView as the window's content view
    from its own didFinishNavigation handler, roughly 70ms after `shown` fires; until then the content
    view is a plain NSView that does not answer 'drawsBackground' at all."""
    native = getattr(window, "native", None)
    if native is None or sys.platform != "darwin":
        return False
    try:
        import AppKit
        from PyObjCTools import AppHelper
    except ImportError:
        return False

    def apply() -> None:
        native.setStyleMask_(native.styleMask() | _NS_FULL_SIZE_CONTENT_VIEW)
        native.setTitlebarAppearsTransparent_(True)
        native.setTitleVisibility_(_NS_WINDOW_TITLE_HIDDEN)
        # What pywebview's own `transparent=True` would do, minus its deprecated selector: it sets the
        # KVC key 'drawsTransparentBackground', which resolves to WKWebView's deprecated
        # -_setDrawsTransparentBackground: and makes AppKit log on every launch. 'drawsBackground' = NO
        # is the same effect through a selector AppKit does not complain about. Doing it here instead of
        # at window creation also means the window opens on the opaque `background_color` and only then
        # goes clear, so there is no white flash before the page paints.
        #
        # The web view first, the window second, and the window only if the web view agreed. Clearing
        # the window's background is what makes it see-through; the web view drawing the page is what
        # fills it back in. Done the other way round -- as this did until the content view turned out
        # not to be the WKWebView yet -- a refused key leaves a transparent window with nothing
        # painting it, which is a window you can see the desktop through.
        content = native.contentView()
        try:
            content.setValue_forKey_(False, "drawsBackground")
        except Exception:
            log.warning("the window's content view would not take 'drawsBackground'; leaving the "
                        "window opaque with its standard title bar", exc_info=True)
            return
        native.setOpaque_(False)
        native.setBackgroundColor_(AppKit.NSColor.clearColor())
        native.setHasShadow_(True)  # a non-opaque window loses its shadow, and a shadowless window is not native
        # After the style mask, not before: the content rect it stretches the web view to is the one
        # `NSWindowStyleMaskFullSizeContentView` has just redefined. Its answer is worth a line in the log
        # because the failure it reports is invisible until somebody drags the window and sees the old
        # paint stay behind. `add_titlebar_drag_view` is not logged the same way: it answers False on
        # every `loaded` after the first, by design, and that is a normal navigation rather than a fault.
        if not stretch_web_view(native, AppKit):
            log.warning("could not pin the web view to the window frame; resizing the window may leave "
                        "stale paint behind it")
        add_titlebar_drag_view(native, AppKit)

    AppHelper.callAfter(apply)
    return True


# Resolves once the page is on screen. WebKit runs no animation frame before the web view is in the window,
# and the second one starts only after the first has been drawn.
_DRAWN_JS = "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))"


class PageCover:
    """A plain view in `colour` over the web view, until the page is drawn (macOS).

    pywebview puts the web view in the window only once the page has loaded, and WebKit draws nothing
    before that. For a moment, seconds on a cold first launch, the window showed the grey blur behind the
    web view, or white, instead of its `background_color`. Every way this can fail ends with the page
    uncovered."""

    def __init__(self, window, colour: str) -> None:
        self._window = window
        self._colour = colour
        self._view = None

    def show(self) -> None:
        """Call on `before_show`, which pywebview runs on the main thread before the window is on screen."""
        native = getattr(self._window, "native", None)
        if native is None or sys.platform != "darwin":
            return
        try:
            import AppKit
            from PyObjCTools import AppHelper
        except ImportError:
            return
        red, green, blue = (int(self._colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
        view = AppKit.NSBox.alloc().init()
        view.setBoxType_(AppKit.NSBoxCustom)
        view.setTitlePosition_(AppKit.NSNoTitle)
        view.setBorderWidth_(0)
        view.setFillColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(red, green, blue, 1.0))
        view.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        AppHelper.callLater(COVER_MAX_S, self._remove)  # first, so nothing can leave the cover up for good
        self._view = view
        self.lay_over_content()

    def lay_over_content(self) -> None:
        """Also call on `before_load`: pywebview has just made the web view the content view, and runs this on
        the main thread before the window is drawn again. Inside the content view and not beside it, because
        in light mode a view of ours in the window's frame view cost the title bar its grey strip."""
        content = self._window.native.contentView() if self._view is not None else None
        if content is not None:
            self._view.setFrame_(content.bounds())
            content.addSubview_(self._view)

    def lift_when_drawn(self) -> None:
        """Call on `loaded`. It fires again on every navigation, and does nothing once the cover is gone."""
        if self._view is None:
            return

        def ask() -> None:
            try:
                self._window.evaluate_js(_DRAWN_JS, lambda _: self._lift())
            except Exception:
                log.debug("could not ask the page whether it is drawn", exc_info=True)
                self._lift()

        # `evaluate_js` waits for the page's answer without a limit, and a window closed meanwhile never gives
        # one. On pywebview's own `loaded` thread, which is not a daemon, that kept the closed app running.
        threading.Thread(target=ask, name="page-cover", daemon=True).start()

    def _lift(self) -> None:
        from PyObjCTools import AppHelper

        AppHelper.callAfter(self._remove)

    def _remove(self) -> None:
        view, self._view = self._view, None
        if view is not None:
            view.removeFromSuperview()


def folder_picker(window, dialog_type):
    """The window's own "choose a folder" dialog, as `/api/pick-folder` calls it: given a folder to start
    in, return the one chosen or None when the owner cancels.

    What Windows uses instead of the Mac's AppleScript dialog, which has no Windows counterpart to shell
    out to. It lives here because it needs the pywebview window, and `web` may not import pywebview; the
    server finds it through `ServerHandle.pick_folder`. `dialog_type` is `webview.FileDialog.FOLDER`,
    passed in so this module still imports without pywebview.

    Called on a worker thread (`asyncio.to_thread`), the way pywebview's own examples call dialogs from
    outside the GUI loop. pywebview answers a cancel with None or an empty tuple and a choice with a
    tuple of paths (a bare string on some backends), and its WinForms backend also answers None when the
    dialog itself fails, having logged why -- so a failure reads as a cancel, and the field keeps its
    value either way."""
    def pick(initial: Path | None) -> Path | None:
        chosen = window.create_file_dialog(dialog_type, directory=str(initial) if initial else "")
        if not chosen:
            return None
        first = chosen if isinstance(chosen, str) else chosen[0]
        return Path(first) if first else None
    return pick


def stop_slskd(settings: Settings) -> None:
    """Stop the Soulseek sidecar now, synchronously. Returns None on purpose: it runs as a `closing`
    handler, and a handler returning False would cancel the quit."""
    stop_owned(settings.data_dir)


def end_usage_session() -> None:
    """Close the usage-stats session now, so the next launch reads this quit as clean. Never raises and
    returns None, for the same reason as `stop_slskd`: it runs as a `closing` handler. The server's own
    `finally` closes it again on the paths that reach it; closing twice is harmless."""
    from . import telemetry as usage

    tel = usage.current()
    if tel is None:
        return
    try:
        tel.end_session()
    except Exception:
        log.debug("usage stats: could not close the session at quit", exc_info=True)


def on_closing(settings: Settings) -> None:
    """Everything that has to happen before Cmd+Q's C `exit()`: see `run_in_window`."""
    try:
        stop_slskd(settings)
    finally:
        end_usage_session()


def sweep_leftover_updates() -> None:
    """Remove what an earlier update left in /Applications (the swapped-out bundle, when the helper could
    not delete it). Only from a packaged app, and only names `stage` makes. Off the main thread: it can be
    a few hundred MB of files."""
    bundle = update_install.running_bundle()
    if bundle is None:
        return

    def sweep() -> None:
        try:
            update_install.sweep(bundle.parent)
        except Exception:
            log.debug("could not sweep leftover updates", exc_info=True)

    threading.Thread(target=sweep, name="sweep-updates", daemon=True).start()


def guard_slskd(settings: Settings) -> None:
    """Stop slskd on exit and on SIGTERM/SIGINT too, not only when the window closes cleanly."""
    install_exit_guards(settings.data_dir)


def quit_on_signals(on_signal, signals=(signal.SIGINT, signal.SIGTERM)):
    """Call `on_signal` (from a helper thread) when the process gets Ctrl-C or a TERM, and return a function
    that undoes this.

    In window mode the main thread sits in the GUI's native run loop, so a Python signal handler never gets
    to run and a `demo.sh stop` or a `kill` ended Flackey without closing its session: the next launch
    reported a crash. The C-level handler still writes the signal number to the wakeup socket, and a thread
    that reads it can close the window the same way the owner's red button does. Main thread only."""
    reader, writer = socket.socketpair()
    writer.setblocking(False)
    previous = {sig: signal.signal(sig, lambda *_: None) for sig in signals}
    old_fd = signal.set_wakeup_fd(writer.fileno(), warn_on_full_buffer=False)

    def watch() -> None:
        try:
            if reader.recv(1):
                log.info("quit signal: closing the window")
                on_signal()
        except OSError:
            pass  # closed by restore()

    threading.Thread(target=watch, name="quit-on-signal", daemon=True).start()

    def restore() -> None:
        signal.set_wakeup_fd(old_fd)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        writer.close()
        reader.close()

    return restore


def keep_sigint_from_pywebview() -> None:
    """pywebview's Cocoa backend hands SIGINT to PyObjC's mach handler inside `webview.start`, which ends
    the app without the window's `closed` path (no clean session end). Leave Ctrl-C to quit_on_signals."""
    if sys.platform != "darwin":
        return
    try:
        from PyObjCTools import AppHelper
    except ImportError:
        return
    AppHelper.installMachInterrupt = lambda: None


def claim_data_folder(settings: Settings) -> bool:
    """Take this data folder for this process; False, having brought the running copy forward, when
    another Flackey already has it. See `single_instance.claim_data_dir`."""
    if claim_data_dir(settings.data_dir):
        return True
    shown = hand_over(settings.data_dir)
    log.info("Flackey is already running on %s: %s", settings.data_dir,
             "brought its window forward" if shown else "left it as it was")
    return False


def explain_startup_failure(settings: Settings, handle: ServerHandle) -> None:
    """Say why the app is closing when the server never came up, instead of vanishing. `handle.error` is
    no help in telling the causes apart -- uvicorn answers a taken port with `sys.exit`, which arrives
    here as a CancelledError -- so the port is asked directly, now that our own server is not on it."""
    timed_out = handle.error is None and handle.url is None
    port_busy = port_in_use(settings.web_host, settings.web_port)
    if port_busy:
        log.error("could not start: port %s on %s is in use by another program", settings.web_port,
                  settings.web_host)
    show_alert(*startup_failure_text(port_busy=port_busy, timed_out=timed_out, port=settings.web_port,
                                     log_path=settings.data_dir / LOG_FILE))


def run_in_window(settings: Settings) -> None:
    if not UI_DIR.exists():
        raise SystemExit(f"UI not built: run `npm --prefix web run build` (expected {UI_DIR})")
    if not claim_single_instance():
        shown = focus_running_window()
        log.info("Flackey is already running: %s", "brought its window forward" if shown else "it is still starting")
        return
    if sys.platform == "win32" and webview2_version() is None:
        log.error("no WebView2 Runtime on this PC; told the owner where to get it")
        explain_missing_webview2()
        return
    relaunch_bundled(settings)  # before AppKit loads: the Dock name is fixed at process start
    # After the re-exec, which closes the lock file, and before anything that could touch the data
    # folder or its slskd: a second copy's exit guard would otherwise stop the first copy's sidecar.
    if not claim_data_folder(settings):
        return
    sweep_leftover_updates()
    import webview  # lazy: `flackey start --no-browser` must work without pywebview installed
    set_app_name()

    guard_slskd(settings)
    thread, handle = start_server_thread(settings)
    try:
        wait_for_server(handle)
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        log.error("the app could not start: %r", exc)
        explain_startup_failure(settings, handle)
        return
    inset = sys.platform == "darwin"
    size = startup_size(settings)
    x, y = window_origin(size) or (None, None)
    if not handle.setup_done:
        empty = FIRST_LAUNCH_WINDOW
    else:
        empty = DARK_WINDOW if system_is_dark() else LIGHT_WINDOW
    flags = [flag for flag, on in ((INSET_FLAG, inset), (FIRST_LAUNCH_FLAG, not handle.setup_done)) if on]
    window = webview.create_window(
        # The API token rides in the fragment: the page keeps it and strips it from the address.
        "Flackey", handle.app_url("?" + "&".join(flags) if flags else ""),
        width=size[0], height=size[1], x=x, y=y, min_size=MIN_SIZE,
        # Opaque on purpose: this is what the window shows until the page is drawn (on the Mac `PageCover`
        # keeps it on show), and it is what stops a white/black flash before the page paints. Passing
        # pywebview's own transparent=True instead would zero this colour's alpha at creation *and*
        # trip the deprecated WKWebView selector -- see inset_titlebar.
        background_color=empty,
        vibrancy=inset)
    # Tracked as it changes rather than read back on `closed`, because by then pywebview has already let
    # go of the native window and there is no frame left to measure. pywebview reports the frame size,
    # which is the same number `create_window` was given, so what is saved is what reopens.
    last = list(size)

    def remember(width, height) -> None:
        last[:] = [int(width), int(height)]

    window.events.resized += remember
    if inset:
        # `loaded`, not `shown`: see inset_titlebar. `shown` fires while the content view is still
        # pywebview's placeholder NSView, and the call that makes the web view transparent is refused.
        cover = PageCover(window, empty)

        def on_loaded() -> None:
            inset_titlebar(window)
            cover.lift_when_drawn()

        window.events.before_show += cover.show
        window.events.before_load += cover.lay_over_content
        window.events.loaded += on_loaded
    # The menu's Quit (Cmd+Q) is AppKit's `terminate:`, which asks `closing` and then calls C `exit()`:
    # `closed`, the `finally` below and Python's `atexit` never run. `closing` is the one hook every way
    # out passes through, so slskd is stopped and the usage-stats session closed there, synchronously,
    # before the process can go -- otherwise the next launch counts this quit as a crash.
    window.events.closing += lambda: on_closing(settings)
    window.events.closed += lambda: remember_window_size(settings, (last[0], last[1]))
    window.events.closed += handle.stop
    # How `POST /api/update/restart` ends the program: closing the window runs the `closed` handlers
    # above, the same path as the owner clicking the red button.
    handle.on_quit = window.destroy
    if not inset:
        # Off macOS the only folder dialog there is belongs to this window; the Mac keeps AppleScript's,
        # which `web.pick` opens without one.
        handle.pick_folder = folder_picker(window, webview.FileDialog.FOLDER)
    keep_sigint_from_pywebview()
    restore_signals = quit_on_signals(window.destroy)
    try:
        webview.start(icon=app_icon())
    finally:
        restore_signals()
        handle.stop()
        thread.join(timeout=15)
        # The server stops slskd in its own `finally`; this covers a shutdown slower than the join.
        stop_slskd(settings)
        # Only after the server and the slskd sidecar are down: the helper is about to replace the
        # bundle they were reading from. `run` never raises -- this is the exit path.
        if update_install.pending.staged is not None:
            log.info("quitting to install a staged update")
            update_install.pending.run(log_path=settings.data_dir / "flackey-update-helper.log")
