"""Search Soulseek for what a person typed, and rank the files that come back for them to pick from.

Nothing is chosen here: no catalogue record or fingerprint vouches for these files, so names only order the
list and the person decides. The typed text goes to Soulseek and nowhere else -- not to the log, the attempt
records or the usage stats. Log counts and exception types here, never the text or an exception's message."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from .identify import parse_text, parse_version
from .lossless import HARD_RULES, LosslessFile, PickPolicy, Reference
from .models import norm
from .source.lossless import LosslessProvider, LosslessUnavailable, SearchRejected
from .store import Store
from .version import same_owned_version, split_version

log = logging.getLogger(__name__)

MIN_CHARS = 2                  # letters and digits: "U2" is a search, "a" is not
MAX_CHARS = 200
SEARCH_WAIT_S = 15.0           # somebody is watching; what has arrived by then is shown
GONE_POLL_S = 0.3              # how often a running search checks that its page still waits
QUIT_CLEANUP_S = 2.0           # the most a search still being removed from slskd may hold up quitting
LEFTOVERS_POLL_S = 5.0
MAX_RESULTS = 100
KEEP_SEARCHES = 10             # searches whose results can still be opened by their `ref`
TRACK_LENGTH_S = (60, 15 * 60)  # outside it a file is likelier a clip or a whole set than the track
OWNED_LENGTH_SLACK_S = 10
# Other audio, counted so the page can say why a list is short. Covers, cue sheets and logs are not.
OTHER_AUDIO = frozenset({"mp3", "m4a", "aac", "ogg", "oga", "opus", "wma", "ape", "wv", "alac", "mp2", "mpc",
                         "dsf", "dff", "shn", "tta"})


# -- the text ---------------------------------------------------------------------------------------------

def _wordy(c: str) -> bool:
    return unicodedata.category(c)[0] in "LNM"       # marks too: Thai and Hindi vowels are marks


def query_text(typed: str) -> str:
    """What is sent to Soulseek: the typed words without the punctuation around them. slskd reads a leading
    dash as "without this word", and a peer must match every word, so a lone "-" or "&" can match nothing."""
    words = []
    for word in re.split(r"[\s\x00-\x1f\x7f-\x9f()\[\]{}\"“”]+", unicodedata.normalize("NFC", typed)):
        at = [i for i, c in enumerate(word) if _wordy(c)]
        if at:
            words.append(word[at[0]:at[-1] + 1])
    return " ".join(words)


def _words(text: str) -> list[str]:
    """Distinct words as they are compared: "Don't" and "Dont" are one. `norm` joins what a dot separates,
    for "L.S.D."; the dots of "02.Artist" and "Title.flac" separate words."""
    text = re.sub(r"(?<=\w\w)\.|\.(?=\w\w)", " ", re.sub(r"['’`´]", "", text))
    return list(dict.fromkeys(norm(text).split()))


# -- the guess at artist, title and version ---------------------------------------------------------------

@dataclass(frozen=True)
class NameGuess:
    artist: str | None
    title: str
    version: str | None


_HASH = re.compile(r"-(?=[0-9a-f]*\d)[0-9a-f]{6,}$")             # "-6920ae5a" on scene releases
_NUMBER = re.compile(r"^\s*[\[(]?(?:\d{1,2}-)?(\d{1,3})[\])]?(?:\s*[.\-_)]+\s*|\s+)(?=\S)")
_INNER_NUMBER = re.compile(r"\s[-–—]\s+\d{1,3}\s+[-–—]\s+")      # "Artist - Album - 02 - Title"
_DISC = re.compile(r"(?:cd|dis[ck])\s*\d*", re.IGNORECASE)
_VARIOUS = frozenset({"va", "various", "various artists"})


def _drop_number(s: str, typed: set[str]) -> str:
    """`s` without its track number. A bare number in front of a word may be the name ("50 Cent",
    "2 Unlimited"), so without a separator only "01" to "30" go, and never one that was typed."""
    m = _NUMBER.match(s)
    if m is None:
        return s
    number = m.group(1)
    bare = not re.search(r"[.\-_)\]]", m.group(0))
    if bare and (number in typed or len(number) != 2 or int(number) > 30):
        return s
    return s[m.end():]


def _folder_artist(file: LosslessFile, typed: set[str]) -> str | None:
    """The artist when the file name does not say: "Artist - Album", else a folder made of typed words."""
    folders = [p for p in file.folder.replace("\\", "/").split("/") if p and not _DISC.fullmatch(p.strip())]
    if not folders:
        return None
    album = parse_text(folders[-1].replace("_", " ")).artist
    if album:
        return None if norm(album) in _VARIOUS else album
    for name in reversed(folders[-3:]):
        words = set(_words(name))
        if words and words <= typed:
            return name.strip()
    return None


def read_name(file: LosslessFile, typed: str) -> NameGuess:
    """Artist, title and version as the file's name has them, to fill in fields the person can correct."""
    words = set(_words(typed))
    stem = file.name.rsplit(".", 1)[0] if "." in file.name else file.name
    whole = " ".join(re.sub(r"_+", " ", stem).split())
    s = _HASH.sub("", re.sub(r"_+", " ", stem).strip())
    s = " ".join(_drop_number(re.sub(r"--+", " - ", s), words).split())
    q = parse_text(s)
    if not q.artist:
        title, version = parse_version(s)
        artist = _folder_artist(file, words)
    else:
        rest = s.partition(q.artist)[2].strip(" -–—")
        inner = _INNER_NUMBER.search(f" {rest}")
        if inner:
            rest = f" {rest}"[inner.end():]
        title, version = parse_version(_drop_number(rest, words))
        artist = None if norm(q.artist) in _VARIOUS else q.artist
    return NameGuess(artist, " ".join(title.split()) or whole, version)


def _shown(path: str) -> str:
    """A peer's path as it may reach the screen, the JSON and the database: without control, bidirectional
    and invisible characters, which can make a name read as another one, and without half character pairs.
    The two joiners stay: Persian and emoji are spelled with them."""
    kept = (c for c in path if c in "\u200c\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))
    return "".join(kept).encode("utf-8", "replace").decode("utf-8")


# -- ranking ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class RankedFile:
    file: LosslessFile
    sharers: int                 # how many people offer this same file


@dataclass
class Ranked:
    results: list[RankedFile] = field(default_factory=list)
    total: int = 0               # before the cut to MAX_RESULTS
    hidden_formats: int = 0      # MP3 and other formats Flackey does not take
    hidden_unsuitable: int = 0   # lossless by name, refused by another hard rule (size, length, sample rate) or broken path


def _missing(words: list[str], text: str) -> int:
    """How many of `words` are not in `text`. A longer word also counts inside a run ("SunRise", "sunrise")."""
    have = _words(text)
    joined = "".join(have)
    return sum(w not in have and not (len(w) >= 4 and w in joined) for w in words)


def _rank(f: LosslessFile, words: list[str]) -> tuple:
    """Best first: the most typed words in its path; the length of a track; a typed word in the file name
    itself; a free slot; FLAC, which carries tags, then CD quality before 24-bit before unknown; the shorter
    queue, the faster sharer. The path and name last, so equal files keep one order."""
    lo, hi = TRACK_LENGTH_S
    return (_missing(words, f.path), not lo <= (f.length_s or 0) <= hi,
            bool(words) and _missing(words, f.name) == len(words), not f.has_free_slot, f.extension != "flac",
            {16: 0, 24: 1}.get(f.bit_depth or 0, 2), f.queue_length, -f.upload_speed_bps, f.path, f.username)


def _same_file(f: LosslessFile) -> tuple:
    return f.name.casefold(), f.size


def _can_be_asked_for(f: LosslessFile) -> bool:
    """A sharer finds a file by its exact path, and half a character pair cannot be sent."""
    try:
        (f.path + f.username).encode()
    except UnicodeEncodeError:
        return False
    return True


def rank_files(files: list[LosslessFile], typed: str) -> Ranked:
    """The files worth showing, best first. The hard rules of the automatic pick decide what is left out;
    the name never does. Copies with one name and size are one file: the best sharer's stands for them."""
    out, kept = Ranked(), []
    formats, unsuitable = set(), set()
    nothing, policy = Reference("", "", None, None), PickPolicy()
    for f in files:
        rule = next((name for name, check in HARD_RULES if check(f, nothing, policy)), None)
        if rule is None and not _can_be_asked_for(f):
            rule = "unreadable_path"
        if rule is None:
            kept.append(f)
        elif rule != "extension":
            unsuitable.add(_same_file(f))
        elif f.extension in OTHER_AUDIO:
            formats.add(_same_file(f))
    out.hidden_formats, out.hidden_unsuitable = len(formats), len(unsuitable)
    words = _words(typed)
    kept.sort(key=lambda f: _rank(f, words))
    copies: dict[tuple, list[LosslessFile]] = {}
    for f in kept:
        copies.setdefault(_same_file(f), []).append(f)
    out.total = len(copies)
    out.results = [RankedFile(c[0], len({f.username for f in c})) for c in list(copies.values())[:MAX_RESULTS]]
    return out


# -- the search -------------------------------------------------------------------------------------------

@dataclass
class Answer:
    """`status` is "ok", "no_results", "cancelled", "too_short", "too_long", "not_set_up", "not_connected",
    "rate_limited" or "failed"."""
    status: str
    results: list[dict] = field(default_factory=list)
    total: int = 0
    hidden_formats: int = 0
    hidden_unsuitable: int = 0


def _survives_norm(s: str | None) -> bool:
    """Whether matching still sees most of `s`. A name in an alphabet `norm` drops shrinks to its digits, or
    to nothing, and would be "found" in the library under any other such name."""
    letters = sum(c.isalnum() for c in s or "")
    return letters > 0 and 2 * len(norm(s).replace(" ", "")) >= letters


class NameSearch:
    """The typed searches of the one person at this app: one at a time, a new one replacing the last."""

    def __init__(self, store: Store, providers: Callable[[], list[LosslessProvider]], *,
                 poll_s: float = GONE_POLL_S):
        self._store, self._providers, self._poll_s = store, providers, poll_s
        self._current: tuple[str | None, asyncio.Task] | None = None
        self._refs: deque[dict[str, LosslessFile]] = deque(maxlen=KEEP_SEARCHES)

    def file_for(self, ref: str) -> LosslessFile | None:
        """The very file, from the very sharer, that a result's `ref` stands for; None once the app has
        restarted or KEEP_SEARCHES newer searches have found something."""
        return next((files[ref] for files in self._refs if ref in files), None)

    def cancel(self, search_id: str | None = None) -> bool:
        """Stop the running search -- with `search_id`, only if it is that one, so a late cancel cannot take
        the search that replaced it."""
        if self._current is None or self._current[1].done():
            return False
        if search_id is not None and self._current[0] != search_id:
            return False
        return self._current[1].cancel()

    async def close(self) -> None:
        """The app is quitting: stop the running search, and give slskd a moment to forget it."""
        if self.cancel() and self._current is not None:
            await asyncio.wait({self._current[1]})
        for provider in self._providers():
            await provider.finish_searches(QUIT_CLEANUP_S)

    async def remove_leftovers(self, *, sleep=asyncio.sleep) -> None:
        """At start: remove what an earlier run did not get to, once slskd answers. Never raises."""
        while True:
            try:
                provider = next(iter(self._providers()), None)
                if provider is not None:
                    n = await provider.remove_old_typed_searches()
                    log.debug("removed %d typed searches of an earlier run from slskd", n)
                    return
            except LosslessUnavailable:
                pass                            # still starting
            except Exception as e:      # noqa: BLE001 -- the type alone: slskd's answer holds search texts
                log.debug("could not look for old typed searches: %s", type(e).__name__)
                return
            await sleep(LEFTOVERS_POLL_S)

    async def search(self, typed: str, *, search_id: str | None = None,
                     gone: Callable[[], Awaitable[bool]] | None = None) -> Answer:
        """`gone` says that nobody waits for the answer any more, which cancels the search."""
        text = query_text(typed[:MAX_CHARS + 1])
        if sum(c.isalnum() for c in text) < MIN_CHARS:
            return Answer("too_short")
        if len(typed) > MAX_CHARS:
            return Answer("too_long")
        self.cancel()
        task = asyncio.create_task(self._run(text))
        self._current = (search_id, task)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=self._poll_s if gone else None)
                if gone is not None and not task.done() and await gone():
                    task.cancel()
                    await asyncio.wait({task})
        finally:
            task.cancel()                       # the caller itself was cancelled; nothing on a finished task
            if self._current is not None and self._current[1] is task:
                self._current = None
        return Answer("cancelled") if task.cancelled() else task.result()

    async def _run(self, text: str) -> Answer:
        try:
            provider = next(iter(self._providers()), None)
            if provider is None:
                return Answer("not_set_up")
            if (await provider.health()).get("status") != "ok":
                return Answer("not_connected")
            files = await provider.search_typed(text, wait_s=SEARCH_WAIT_S)
            # Peers chose these names, thousands of them: off the event loop, like the automatic pick.
            ranked = await asyncio.to_thread(rank_files, files, text)
            log.info("name search: %d files, %d to show", len(files), ranked.total)
            return self._answer(ranked, text)
        except SearchRejected as e:
            log.warning("name search: slskd answered http %d", e.status)
            return Answer({409: "not_connected", 429: "rate_limited"}.get(e.status, "failed"))
        except LosslessUnavailable as e:
            log.warning("name search: slskd unavailable (%s)", e.reason)
            return Answer("failed" if e.reason == "http_5xx" else "not_connected")
        except Exception as e:      # noqa: BLE001 -- its message may quote the text, so only its type is logged
            log.error("name search failed: %s", type(e).__name__)
            return Answer("failed")

    def _answer(self, ranked: Ranked, text: str) -> Answer:
        refs: dict[str, LosslessFile] = {}
        owned: dict[tuple, bool] = {}
        rows = []
        for r in ranked.results:
            f = replace(r.file, path=_shown(r.file.path))
            guess = read_name(f, text)
            key = (guess, f.length_s)
            if key not in owned:
                owned[key] = self._in_library(guess, f.length_s)
            ref = secrets.token_urlsafe(12)
            refs[ref] = r.file
            rows.append({
                "ref": ref, "filename": f.name, "folder": f.folder.replace("\\", "/").rsplit("/", 1)[-1],
                "length_s": f.length_s, "extension": f.extension, "bit_depth": f.bit_depth,
                "sample_rate": f.sample_rate, "size": f.size, "free_slot": f.has_free_slot,
                "queue_length": f.queue_length, "sharers": r.sharers, "in_library": owned[key],
                "guess": {"artist": guess.artist, "title": guess.title, "version": guess.version}})
        if refs:
            self._refs.append(refs)
        return Answer("ok" if rows else "no_results", rows, ranked.total, ranked.hidden_formats,
                      ranked.hidden_unsuitable)

    def _in_library(self, guess: NameGuess, length_s: int | None) -> bool:
        """Best guess, from a guessed name: the same artist, title and version at about the same length."""
        if not (_survives_norm(guess.artist) and _survives_norm(guess.title)):
            return False
        asked = split_version(guess.version)
        return any(same_owned_version(asked, split_version(t.mix_name))
                   and (length_s is None or t.duration_s is None
                        or abs(length_s - t.duration_s) <= OWNED_LENGTH_SLACK_S)
                   for t in self._store.find_tracks_by_title(guess.artist or "", guess.title))
