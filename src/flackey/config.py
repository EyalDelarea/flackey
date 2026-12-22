from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .slskd_config import read_api_key

log = logging.getLogger(__name__)
_save_lock = threading.Lock()  # see save_settings
XDG_DATA_DIR = Path("~/.config/flackey")
FILE_PREFIX = "flackey"
FILE_KEYS = ("library_root", "telegram_api_id", "telegram_api_hash",
             "slskd_url", "slskd_api_key", "slskd_downloads_dir", "lossless_filing_format", "library_layout",
             "source_enabled", "telegram_skipped", "auto_update_check", "window_size", "extended_mixes",
             "telemetry_enabled", "telemetry_install_id", "telemetry_install_secret", "telemetry_opted_in",
             "telemetry_asked")
PATH_KEYS = ("library_root", "slskd_downloads_dir")
FILING_FORMATS = ("aiff", "wav", "flac")
# How new tracks are foldered inside the library (see `library.final_path`): one folder per artist, per
# month or per day they were filed, or none at all. Changing it never moves a track already filed:
# Rekordbox finds a track by its full path, and a moved file shows up there as missing.
LIBRARY_LAYOUTS = ("artist", "month", "day", "flat")
# Extended mixes (issue #187): never looked for, offered on the Done row once found, or downloaded instead.
EXTENDED_MIXES = ("off", "ask", "always")
# How a download's audio is judged (issue #97): "tiers" fuses every evidence family into reject /
# unverified / clear; "legacy" is measurement-only mode, today's one-number cutoff deciding with the new
# measurements recorded beside it.
VERIFICATION_RULES = ("tiers", "legacy")


def default_filing_format() -> str:
    """AIFF on the Mac, FLAC on Windows. Both carry Rekordbox's tags and artwork; the difference is the
    app's own player. The Mac window is WebKit, which plays AIFF, but the Windows window is WebView2
    (Chromium), which cannot decode AIFF at all -- every track filed there would be silent in Library.
    FLAC plays in both, and is smaller. Only a default: a format the owner picked is kept on any system."""
    return "flac" if sys.platform == "win32" else "aiff"


def platform_name() -> str:
    """One of "mac", "windows" or "linux": the one word the page needs to lay itself out for the machine it runs
    on (`/api/health` carries it), and the one spelling every platform branch outside this module can
    agree on. Anything that is neither macOS nor Windows is treated as Linux, which is what the Docker
    image is."""
    if sys.platform == "darwin":
        return "mac"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def default_data_dir() -> Path:
    """Where the settings, database and logs live: each system's own place for an app's data.

    On Windows that is the roaming `%APPDATA%/Flackey`, which the installer never touches, so an
    uninstall or an upgrade keeps the library index and the Soulseek credentials. APPDATA is set on
    every real Windows session; the fallback spells out the same folder for the odd service context
    that runs without it."""
    if sys.platform == "darwin":
        return Path("~/Library/Application Support/Flackey").expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path("~/AppData/Roaming").expanduser()
        return base / "Flackey"
    return XDG_DATA_DIR.expanduser()


class Settings(BaseSettings):
    # No `.env` unless one is named: `load_settings` names the checkout's own (REPO_ENV). A bare ".env"
    # here would be read from whatever folder the app was started in.
    model_config = SettingsConfigDict(env_file=None, env_file_encoding="utf-8", extra="ignore")

    # Identify the software, not the person. Live in settings.json (or .env for development); a packaged
    # copy ships with them prefilled. Optional so the app can start and show the setup screen without them.
    telegram_api_id: int | None = None
    telegram_api_hash: str | None = None
    source_bot_username: str = "DeezerMusicBot"
    # The Telegram bot is one of two ways to get audio, and the flakier one: it is a third party that can
    # stop answering without any signal beyond a timeout. Turning it off skips it entirely -- no search, no
    # fetch -- so a request goes straight to Soulseek on its own words instead of burning three
    # 30-second timeouts per track first. See `Worker._process`.
    source_enabled: bool = True
    # Setup's "Skip for now" without a sign-in, until there is one. The switch in Settings can turn the bot on
    # with no account behind it, and usage stats must not call that a sign-in that was lost.
    telegram_skipped: bool = False
    # On by default so an owner ends up on the latest release without hunting for it; /api/update still
    # only ever surfaces a stable release with a built installer, never a prerelease or a broken one.
    auto_update_check: bool = True
    # The size the desktop window was last closed at, written by `desktop.remember_window_size`. None
    # until the owner has moved a corner, which is what lets a first launch open at `desktop.MAIN_SIZE`
    # without that default then overwriting every later choice. Stored rather than derived because the
    # window is gone by the time the next launch needs to know how big it was.
    window_size: tuple[int, int] | None = None
    library_root: Path = Path("~/Music/DJ Library")
    library_layout: str = "artist"
    # A track's extended / club / 12" mix (issue #187). "ask": the normal version downloads as it always
    # has, and an extended mix found afterwards is offered on its Done row. "always": the extended mix is
    # looked for first and downloaded instead, the normal one when there is none. "off": neither.
    extended_mixes: str = "ask"
    # Opt-in usage stats (spec PR #196): off until the owner says yes at the Welcome step or in Settings.
    # The ID is random, made at opt-in, and wiped at opt-out. No collector address is a setting: a release
    # build carries one in build.json (`build_telemetry`), and `FLACKEY_TELEMETRY_URL` may override it with a
    # loopback address only (`telemetry.local_url`), for development and the local demo.
    telemetry_enabled: bool = False
    telemetry_install_id: str | None = None
    # Proves to the collector that this install owns its ID (a copied ID alone can neither delete nor send).
    # Made with the ID, replaced with it, wiped with it. Never shown, never logged, redacted from bug reports.
    telemetry_install_secret: str | None = None
    telemetry_opted_in: str | None = None
    # Whether the owner has been asked once (Welcome, the one-time prompt, or the Settings switch). Only
    # ever stops the one-time prompt from coming back; it never turns stats on.
    telemetry_asked: bool = False
    web_port: int = 8765
    # Loopback by default: the JSON API is unauthenticated and must never bind 0.0.0.0 outside a
    # container. The Dockerfile sets WEB_HOST=0.0.0.0 as an image-level ENV; leave this unset elsewhere.
    web_host: str = "127.0.0.1"
    # Host names, comma-separated, the API answers to besides localhost and any IP address -- for a Docker
    # owner who opens the UI as http://nas.local:8765. Every other name is refused (see `web.guard`), which
    # is what stops a website from rebinding its own name to this machine.
    web_allowed_hosts: str = ""
    data_dir: Path = Field(default_factory=default_data_dir)
    # How many requests the worker runs at once; None means every queued track at the same time. This is a
    # limit for the machine (ffmpeg, sockets, file handles), not for correctness: the slow stage is a
    # Soulseek transfer from one peer, upload slots are per-peer, and the two stages that *are* shared --
    # the one Deezer bot conversation and slskd's single-search endpoint -- hold their own locks. Ten is
    # past the point where more tracks make a playlist finish sooner (a home connection is saturated well
    # before then) and still short of a hundred open transfers on a laptop. See `Worker.run_forever`.
    max_concurrent_requests: int | None = 10

    # Lossless upgrade through the slskd sidecar (spec §10). Off until an API key is set.
    slskd_url: str = "http://127.0.0.1:5030"     # DEFAULT_SLSKD_URL
    slskd_api_key: str | None = None
    slskd_downloads_dir: Path | None = None       # default: <data_dir>/slskd/downloads, see `slskd_downloads`
    # AIFF by default on the Mac (FLAC on Windows, see `default_filing_format`): Rekordbox plays WAV, but
    # documents RIFF INFO -- not WAV ID3/APIC -- as its WAVE metadata source, and that text path has no
    # reliable embedded artwork field. AIFF is the same PCM at the same size in a container Rekordbox
    # imports with richer tags and cover art. WAV remains selectable for owners who prefer plain PCM
    # interchange.
    lossless_filing_format: str = Field(default_factory=default_filing_format)
    lossless_search_wait_s: int = 30
    lossless_first_byte_s: int = 60
    # How long to sit in one peer's queue before moving to the next survivor. The peers holding a rare goa
    # FLAC are queue-deep and have no free slot; that wait is normal Soulseek, not a failed transfer, so it
    # gets its own budget rather than being counted against `lossless_first_byte_s` (see slskd.download).
    lossless_queue_wait_s: int = 300
    # A transfer is alive while bytes keep arriving, so this is how long it may go without a new one --
    # not how long it may run in total. `lossless_transfer_s` is only the floor of the absolute ceiling,
    # which grows with the file so that a 67 MB FLAC from an honest 100 kB/s peer is not cut at 90 %;
    # below `lossless_min_rate_kbps` the peer is trickling and the next survivor is the better bet.
    lossless_stall_s: int = 60
    lossless_transfer_s: int = 600
    lossless_min_rate_kbps: int = 160
    # Slow is not dead, so none of the above ends a transfer that keeps moving: a 106 MB FLAC arriving at
    # 125 kB/s ran its whole 14 minutes on 2026-10-22 with other copies untried. A transfer is now given up
    # for the next pick only when all of these hold (the worker's half is `LosslessMixin._attempt`):
    #   - the next pick is the same song, version and length as this one, on a free slot, and advertises a
    #     speed -- an unknown speed is no reason to leave a known one;
    #   - `lossless_slow_grace_s` of bytes have flowed and less than `lossless_slow_spare_from` is in;
    #   - the measured rate is below `lossless_slow_rate_bps` and below half the next peer's advertised
    #     speed (`policy.SLOW_RATE_FRACTION`);
    #   - the rest would take longer than `lossless_slow_finish_s`, and longer than twice what the next copy
    #     projects to (its size at its advertised speed, plus `policy.SWITCH_ALLOWANCE_S` for its queue and
    #     first byte).
    # In numbers: the 106 MB at 125 kB/s has ~820 s to go after the grace; a free-slot peer advertising
    # 1 MB/s projects to 166 s, doubled 332, so it switches. A 120 MB 24-bit FLAC at 400 kB/s is never
    # touched (above 200 kB/s), and a 40 MB FLAC is safe at anything over ~148 kB/s (40 MB in the 270 s of
    # grace plus finish). Conservative on purpose: up to ten requests share one home line
    # (`max_concurrent_requests`), so a measured rate can be our end's contention rather than the peer;
    # that is why the cap is absolute, the margins are 2x, an attempt switches once
    # (`policy.MAX_SLOW_SWITCHES`), and a switch that leads nowhere -- the next copy fails, or measures
    # slower than the one it replaced (`switch_back_rule_for`) -- goes back to the slow copy.
    lossless_slow_grace_s: int = Field(30, ge=1)
    lossless_slow_finish_s: int = Field(240, ge=0)
    lossless_slow_rate_bps: int = Field(200_000, ge=0)     # bytes per second, as peers advertise it
    lossless_slow_spare_from: float = Field(0.75, gt=0, le=1)
    lossless_poll_s: float = 2.0
    lossless_max_queue: int | None = None
    lossless_fingerprint_min: float = 0.79
    lossless_max_picks: int = 4
    # A pick that has sent nothing at all this long after it was asked for -- still in the peer's queue, or
    # never acknowledged -- gets the next copy started beside it, and whichever lands first is kept; the
    # other is cancelled in slskd. The next copy has to be the same song, version and length on a free slot
    # from another peer, and only one such race runs per attempt, so at most two transfers are ever in
    # flight for a request. Bytes arriving, however slowly, is not a stall: that is the too-slow rule's job.
    # 0 turns racing off. (2026-11-20: 13 % of downloads waited over a minute for their first byte.)
    lossless_race_after_s: float = Field(45, ge=0)
    lossless_keep_raw_days: int = 30
    verification_rule: str = "tiers"

    # Absolute at load, so a relative value cannot follow the folder the app happens to be started from
    # (the slskd sidecar is launched out of the data folder). `absolute`, not `resolve`: a symlink or a
    # mapped drive letter stays as the owner wrote it, which is the path Rekordbox knows the tracks by.
    @field_validator("library_root", "data_dir", mode="after")
    @classmethod
    def _expand(cls, v: Path) -> Path:
        return v.expanduser().absolute()

    @field_validator("slskd_downloads_dir", mode="after")
    @classmethod
    def _expand_optional(cls, v: Path | None) -> Path | None:
        return v.expanduser().absolute() if v else v

    @field_validator("lossless_filing_format", mode="after")
    @classmethod
    def _filing_format(cls, v: str) -> str:
        if v not in FILING_FORMATS:
            raise ValueError(f"lossless_filing_format must be one of {FILING_FORMATS}")
        return v

    @field_validator("verification_rule", mode="after")
    @classmethod
    def _verification_rule(cls, v: str) -> str:
        if v not in VERIFICATION_RULES:
            raise ValueError(f"verification_rule must be one of {VERIFICATION_RULES}")
        return v

    @field_validator("extended_mixes", mode="after")
    @classmethod
    def _extended_mixes(cls, v: str) -> str:
        if v not in EXTENDED_MIXES:
            raise ValueError(f"extended_mixes must be one of {EXTENDED_MIXES}")
        return v

    @property
    def prefer_extended(self) -> bool:
        """Download the extended mix instead of the version asked for, when there is one."""
        return self.extended_mixes == "always"

    @property
    def offer_extended(self) -> bool:
        """Download the version asked for, and offer its extended mix afterwards."""
        return self.extended_mixes == "ask"

    @field_validator("library_layout", mode="after")
    @classmethod
    def _library_layout(cls, v: str) -> str:
        if v not in LIBRARY_LAYOUTS:
            raise ValueError(f"library_layout must be one of {LIBRARY_LAYOUTS}")
        return v

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.web_allowed_hosts.split(",") if h.strip())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_api_id and self.telegram_api_hash)

    @property
    def soulseek_enabled(self) -> bool:
        return bool(self.slskd_api_key)

    @property
    def lossless_enabled(self) -> bool:
        return self.soulseek_enabled

    @property
    def slskd_downloads(self) -> Path:
        return self.slskd_downloads_dir or self.data_dir / "slskd" / "downloads"

    @property
    def lossless_raw_dir(self) -> Path:
        return self.data_dir / "lossless" / "attempts"

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "settings.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / f"{FILE_PREFIX}.sqlite"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "owner"

    @property
    def spectrogram_dir(self) -> Path:
        return self.data_dir / "spectrograms"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def rejected_dir(self) -> Path:
        """Files a check refused but the owner may still want (issues #92, #97). Not under `tmp_dir`: that
        one is emptied on every pass by design, and these have to survive until the owner has listened."""
        return self.data_dir / "rejected"

    @property
    def drive_wait_dir(self) -> Path:
        """Checked, tagged tracks waiting for the library's drive to be plugged back in. Not under
        `tmp_dir`, which is emptied on every pass and at startup."""
        return self.data_dir / "waiting-for-drive"


# The checkout's own `.env`, the only one read: never one in the current folder, which may be anybody's.
REPO_ENV = Path(__file__).resolve().parents[2] / ".env"
DEFAULT_SLSKD_URL = "http://127.0.0.1:5030"
LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
SLSKD_URL_MALFORMED = "Enter the slskd address in full, for example http://127.0.0.1:5030."


def slskd_url_malformed(url: str) -> str | None:
    """Why the slskd address cannot be used at all (unparseable, not http/https, no host), or None."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:  # an unclosed `[` in the host
        return SLSKD_URL_MALFORMED
    if parts.scheme not in ("http", "https") or not host:
        return SLSKD_URL_MALFORMED
    return None


def slskd_url_problem(url: str) -> str | None:
    """Why the settings screen refuses the slskd address, or None. Every request to it carries the slskd
    API key, so on top of a malformed address, plain http is refused unless it is to this machine."""
    malformed = slskd_url_malformed(url)
    if malformed:
        return malformed
    parts = urlsplit(url)
    if parts.scheme == "http" and parts.hostname not in LOOPBACK:
        return "slskd on another computer must be reached over https, so its key is not sent in the clear."
    return None


# Telegram keys baked into a packaged build. packaging/build_app.sh writes this file from
# FLACKEY_TELEGRAM_API_ID and FLACKEY_TELEGRAM_API_HASH before PyInstaller runs; the release workflow
# exports those from repository secrets. A checkout has no such file and reads .env instead.
# Lowest precedence of all: anything the owner sets, in the environment or in
# settings.json, wins over what the build carries. Same location trick as desktop.APP_ICON -- inside the
# bundle `__file__` is <MEIPASS>/flackey/config.pyc and the assets folder is unpacked beside it.
BUILD_DEFAULTS_PATH = Path(__file__).with_name("assets") / "build.json"


def _read_build_defaults(path: Path = BUILD_DEFAULTS_PATH) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("ignoring unreadable build defaults %s: %s", path, e)
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    if isinstance(data.get("telegram_api_id"), int) and data["telegram_api_id"] > 0:
        out["telegram_api_id"] = data["telegram_api_id"]
    if isinstance(data.get("telegram_api_hash"), str) and data["telegram_api_hash"]:
        out["telegram_api_hash"] = data["telegram_api_hash"]
    return out


def build_telemetry(path: Path | None = None) -> tuple[str | None, str | None]:
    """(collector URL, release key) a release build carries, or (None, None) in a checkout, a dev build and
    the demo. packaging/build_app.sh writes them into build.json from FLACKEY_BUILD_TELEMETRY_URL and
    FLACKEY_BUILD_TELEMETRY_KEY, which only the release workflow sets, from repository secrets. The key is
    not secret (it ships in every copy); it lets the collector tell release builds apart and revoke one."""
    path = path or BUILD_DEFAULTS_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    url, key = data.get("telemetry_url"), data.get("telemetry_key")
    return (url if isinstance(url, str) and url else None, key if isinstance(key, str) and key else None)


def _read_settings_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("ignoring unreadable %s: %s", path, e)
        return {}
    return {k: v for k, v in data.items() if k in FILE_KEYS and v not in (None, "")}


def _error_summary(e: ValidationError) -> str:
    """Where each problem is and what kind it is -- never what the value was.

    pydantic renders a `ValidationError` with the offending input embedded in it, and for an error that
    belongs to the model rather than to one field the input it quotes is the whole dict it was handed.
    That dict is the settings file, so logging the exception itself would put `slskd_api_key` and
    `telegram_api_hash` in plaintext into flackey.log -- which is the file a bug report bundles up."""
    return ", ".join(
        f"{'.'.join(str(part) for part in err.get('loc') or ()) or '<whole file>'} ({err.get('type')})"
        for err in e.errors()) or "no detail"


def _settings_dropping_invalid(env_file: Path | None, overrides: dict, base: Settings) -> Settings:
    """Build `Settings` from the file-derived values, dropping only the keys that will not validate.

    One unreadable value used to cost the whole file. `Settings(**overrides)` reports every problem in a
    single `ValidationError`, and the caller answered it by falling back to a `Settings` with no file
    values in it at all -- so one malformed key silently took `library_root`, the Telegram keys and the
    slskd key down with it for that run, leaving only a log line that nobody reads in a windowed app.

    That was survivable while every file key was written by an owner submitting the settings screen. It is
    not now that `window_size` is rewritten on every quit: a half-finished write or a hand-edited file
    would reset everything else the owner had configured. pydantic names the offending key in each error's
    `loc`, so drop those and try again. Every pass removes at least one key, so this terminates; running
    out of keys means nothing in the file was usable, which is exactly `base`."""
    remaining = dict(overrides)
    while remaining:
        try:
            return Settings(_env_file=env_file, **remaining)
        except ValidationError as e:
            bad = {str(err["loc"][0]) for err in e.errors() if err.get("loc")} & remaining.keys()
            if not bad:
                # Not `e`: see `_error_summary`. Nothing reaches here while every validator on `Settings`
                # belongs to a field, because a field error names its field and is dropped above -- it is
                # the first model-level validator that makes this live, and by then the value being
                # rejected is the whole file.
                log.warning("ignoring %s entirely: %s", base.settings_path, _error_summary(e))
                return base
            log.warning("ignoring invalid %s in %s", ", ".join(sorted(bad)), base.settings_path)
            for key in bad:
                del remaining[key]
    return base


def load_settings(env_file: Path | None = None, build_defaults: Path | None = None) -> Settings:
    """Precedence: environment > .env > settings.json in the data folder > build.json inside a packaged
    build > defaults. When nothing in that chain set an API key, fall back to the one flackey already
    generated for itself in the managed slskd.yml (see slskd_config.write_credentials) -- that file is
    the key's only copy."""
    if env_file is None:
        # The checkout's own .env, whatever the current folder is (see REPO_ENV). A packaged app has no
        # checkout, and REPO_ENV would name a spot inside or beside its bundle: it reads none.
        env_file = None if getattr(sys, "frozen", False) else REPO_ENV
    base = Settings(_env_file=env_file)
    from_file = _read_settings_file(base.settings_path)
    from_build = _read_build_defaults(build_defaults or BUILD_DEFAULTS_PATH)
    overrides = {k: v for k, v in from_build.items() if k not in base.model_fields_set}
    overrides.update({k: v for k, v in from_file.items() if k not in base.model_fields_set})
    result = base if not overrides else _settings_dropping_invalid(env_file, overrides, base)
    # The environment, the checkout's own .env and settings.json are the owner's, so an address set there
    # was meant. Only one that cannot be used at all is replaced, by the built-in sidecar's address, so
    # Soulseek still works and startup is never stopped by it. Plain http to another machine (Flackey in
    # Docker beside an slskd container, say) is kept with a warning, though the settings screen would refuse
    # to save it (`slskd_url_problem`). The value itself is never logged: it may carry a user name or password.
    malformed = slskd_url_malformed(result.slskd_url)
    if malformed:
        log.warning("ignoring the configured slskd address and using %s: %s", DEFAULT_SLSKD_URL, malformed)
        result.slskd_url = DEFAULT_SLSKD_URL
    elif slskd_url_problem(result.slskd_url):
        log.warning("the configured slskd address is plain http to another machine, so the slskd key is sent "
                    "to it unencrypted; https is recommended")
    if not result.slskd_api_key:
        result.slskd_api_key = read_api_key(result.data_dir)
    return result


def secure_private_files(settings: Settings) -> None:
    """Owner-only permissions on the data folder and the Telegram session, every start.

    The session file *is* the Telegram login, and Telethon creates it with the umask's 0644. The folder's
    0700 is what actually keeps other accounts out, so it is set rather than left to whoever created it
    first; the session is made 0600 besides -- created that way if missing, so Telethon never opens a
    readable one, and SQLite gives its -journal the same mode. Best effort: a Docker volume the container
    user cannot chmod must not stop the app."""
    try:
        os.chmod(settings.data_dir, 0o700)
    except OSError as e:
        log.warning("could not make %s private: %s", settings.data_dir, e.strerror or e)
    session = settings.session_path.with_name(settings.session_path.name + ".session")
    try:
        os.close(os.open(session, os.O_WRONLY | os.O_CREAT, 0o600))
        for p in settings.data_dir.glob(session.name + "*"):
            os.chmod(p, 0o600)
    except OSError as e:
        log.warning("could not make the Telegram session private: %s", e.strerror or e)


def save_settings(settings: Settings, **updates) -> Settings:
    """Persist only the keys given, merged into whatever settings.json already holds. Mutates `settings`
    in place so every holder of the object (the worker, the API) sees the change without a restart.
    Never writes a file-managed key that was only ever set via the environment or `.env`."""
    for k in updates:
        if k not in FILE_KEYS:
            raise ValueError(f"{k} is not a settings-file key")
    # One writer at a time for the whole read-modify-write: the window's `closed` handler saves the window
    # size on the GUI thread while the server thread may be saving something else, and with a shared
    # temp name one could delete the other's file between its create and its replace, or the later
    # write could drop the earlier one's key.
    with _save_lock:
        for k, v in updates.items():
            setattr(settings, k, Path(v).expanduser() if k in PATH_KEYS and v is not None else v)
        data = _read_settings_file(settings.settings_path)
        for k in updates:
            val = getattr(settings, k)
            data[k] = str(val) if k in PATH_KEYS and val is not None else val
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        # mkstemp: a name of its own, created 0600 and exclusive, in the same folder so the replace is atomic.
        fd, tmp = tempfile.mkstemp(dir=settings.data_dir, prefix=".settings-", suffix=".json.tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2))
            os.replace(tmp, settings.settings_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return settings
