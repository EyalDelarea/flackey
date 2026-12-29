"""A Soulseek file a person picked by hand from a name search: how it is kept in the database, the name they
typed for it, and whether the library already has it.

A picked file is an ordinary request with one extra column, `requests.picked_file`. That column is what keeps
it off the automatic path: the worker fetches this file from this sharer, and never searches or chooses."""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .identify import parse_version
from .library import present
from .lossless import LOSSLESS_EXTENSIONS, LosslessFile
from .models import Query, Rejection, RequestKind, RequestState, Track, is_original, norm
from .store import Store
from .version import same_owned_version, split_version

MAX_CHARS = 200
LENGTH_SLACK_S = 10            # as the search's "In your library" mark allows

# What the file is, and nothing about how busy its sharer was: a second search reports the queue and the speed
# anew, and the same file must still read as the same file.
_TEXT = ("provider", "username", "path", "extension")
_NUMBERS = ("length_s", "bitrate_kbps", "sample_rate", "bit_depth")


def to_json(file: LosslessFile) -> str:
    """ASCII, so half a character pair in a sharer's file name can be stored and read back exactly."""
    return json.dumps({k: getattr(file, k) for k in (*_TEXT, "size", *_NUMBERS)}, sort_keys=True)


def from_json(raw: str) -> LosslessFile:
    """Raises ValueError for anything that is not a file `to_json` wrote."""
    d = json.loads(raw)
    d = d if isinstance(d, dict) else {}
    text = {k: d.get(k) for k in _TEXT}
    numbers = {k: d.get(k) for k in ("size", *_NUMBERS)}
    if (not all(isinstance(v, str) and v for v in text.values())
            or not all(v is None or type(v) is int for v in numbers.values())
            or not numbers["size"] or numbers["size"] < 0 or text["extension"] not in LOSSLESS_EXTENSIONS):
        raise ValueError("not a picked file")
    return LosslessFile(**text, **numbers, has_free_slot=False, upload_speed_bps=0, queue_length=0)


# -- the typed name ---------------------------------------------------------------------------------------

_JOINERS = "\u200c\u200d"      # part of the spelling in Persian and Hindi
_GENERIC = frozenset({"mix", "version", "edit", "cut", "original"})


def _clean(text: str) -> str:
    """One line of visible text: control characters, text-direction marks and broken halves of a character
    would end up in a file name, where nobody can see them."""
    text = " ".join(unicodedata.normalize("NFC", text).split())
    return " ".join("".join(c for c in text if c in _JOINERS
                            or unicodedata.category(c) not in ("Cc", "Cf", "Cs")).split())


_CUTS = _GENERIC | {"extended", "club", "radio", "dub", "instrumental", "vocal", "live", "vip", "remaster", "remastered"}


def _version(text: str) -> str | None:
    if len(text) > 1 and text[0] + text[-1] in ("()", "[]") and not re.search(r"[()\[\]]", text[1:-1]):
        text = text[1:-1].strip()
    if not any(c.isalnum() for c in text):
        return None
    # The file name leaves out a version that says "original". "Original Extended Mix" is an extended mix, so
    # the word goes and the version stays in the name.
    shorter = " ".join(re.sub(r"\boriginal\b", " ", text, flags=re.IGNORECASE).split())
    words = set(re.findall(r"\w+", shorter.casefold()))
    if shorter != text and words - _GENERIC and words <= _CUTS:
        return shorter
    return text


def read_typed(artist: str, title: str, version: str) -> Query:
    """The three fields as they are filed. A version left empty is read from the title. Raises ValueError
    with "missing_name" or "too_long"."""
    artist, title, version = _clean(artist), _clean(title), _clean(version)
    if max(len(artist), len(title), len(version)) > MAX_CHARS:
        raise ValueError("too_long")
    if not version:
        title, found = parse_version(title)
        version = found or ""
    if not (any(c.isalnum() for c in artist) and any(c.isalnum() for c in title)):
        raise ValueError("missing_name")
    asked = _version(version)
    if asked and is_original(asked) and set(re.findall(r"\w+", asked.casefold())) - _GENERIC:
        # "Original Sin Remix" is a name, but every version that says "original" is left out of the file's name and
        # read as the original track. As part of the title it stays whole.
        title, asked = f"{title} ({asked})", None
    return Query(raw=f"{artist} - {title}" + (f" ({asked})" if asked else ""), artist=artist, title=title,
                 version=asked)


# -- the request ------------------------------------------------------------------------------------------

def add_pick(store: Store, file: LosslessFile, typed: Query) -> tuple[int, bool]:
    """The request that fetches `file`, and whether it is a new one. A double click, or picking a file that is
    still under way or kept aside, answers with the request there already is. Never awaits between the look
    and the insert, so two clicks cannot both add one."""
    raw = to_json(file)
    # A held file that has vanished from the disk is nothing to answer with: the pick starts fresh
    there = next((rid for rid in store.open_requests_for_pick(raw)
                  if store.get_request(rid).state != RequestState.REJECTED or held_pick(store, rid)), None)
    if there is not None:
        return there, False
    typed.duration_s = file.length_s
    return store.add_request(typed.raw, RequestKind.TEXT, query=typed, picked_file=raw), True


# -- a file held for the person to decide on ---------------------------------------------------------------

def listening_copy(held: Path) -> Path:
    """Where the copy to listen to is, for a held file the app's window can't play. Most have none. Named after
    the file, so it is never another one's, and deleted with it."""
    return held.with_name(f"{held.stem}.listen.flac")


@dataclass(frozen=True)
class HeldPick:
    """A picked file a check doubted: out of the library until the person keeps or discards it. What is known
    about it is in its rejection's `analysis`, so it needs no column of its own."""
    rejection: Rejection
    analysis: dict

    @property
    def path(self) -> Path:
        return Path(self.rejection.audio_path or "")

    @property
    def about(self) -> dict:
        return self.analysis["picked"]

    @property
    def warnings(self) -> list[str]:
        """What the page warns about: "quality", and "different_recording" or "recording_not_checked"."""
        found = ["quality"] if "quality" in self.about.get("warnings", []) else []
        if self.about.get("recording") != "matched":
            found.append("different_recording" if self.about.get("recording") == "mismatch"
                         else "recording_not_checked")
        return found

    @property
    def listened(self) -> bool:
        return self.about.get("listened") is True


def held_pick(store: Store, request_id: int) -> HeldPick | None:
    """The file held for this request while it is still on disk; None for every other request."""
    if store.picked_file(request_id) is None:
        return None
    rejection = store.get_rejection_for_request(request_id)
    if rejection is None or not rejection.audio_path or not Path(rejection.audio_path).is_file():
        return None
    try:
        analysis = json.loads(rejection.analysis or "")
    except ValueError:
        analysis = {}
    if not isinstance(analysis, dict) or not isinstance(analysis.get("picked"), dict):
        analysis = {"picked": {}}
    return HeldPick(rejection, analysis)


def was_discarded(store: Store, request_id: int) -> bool:
    """Whether the person discarded the file held for this request."""
    rejection = store.get_rejection_for_request(request_id)
    try:
        about = json.loads(rejection.analysis or "")["picked"] if rejection else {}
        return about.get("discarded") is True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def undecided(store: Store) -> list[int]:
    """The requests with a file waiting for the person: always listed, and never swept away."""
    return [rid for rid in store.requests_with_held_pick() if held_pick(store, rid) is not None]


# -- the duplicate check ----------------------------------------------------------------------------------

def _same_name(a: str, b: str) -> bool:
    """For two names `norm` already calls equal. It drops the letters of some alphabets, and there every such
    name is equal to every other, so the names themselves are compared."""
    if all(len(norm(s).replace(" ", "")) >= sum(c.isalnum() for c in s) for s in (a, b)):
        return True
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()


def _version_words(version: str | None) -> set[str]:
    """The words that name a version. A remaster and its year are left to `same_owned_version`."""
    text = re.sub(r"['’]|\b(?:digital(?:ly)?\s+)?remaster(?:ed)?\b|\b(?:19|20)\d{2}\b", "", (version or "").casefold())
    return set(re.findall(r"\w+", text)) - _GENERIC


def owned_copy(store: Store, typed: Query, length_s: float | None, library_root: Path | None) -> Track | None:
    """The library's copy of what was typed: the same artist, title and version, at about the same length.
    `same_owned_version` calls any two remixes the same version, so the version's words are compared too."""
    names = [(typed.title or "", typed.version)]
    base, version = parse_version(names[0][0])
    if version and is_original(version):
        names.append((base, version))         # `read_typed` put it in the title; a link download has it as the version
    for title, version in names:
        for t in store.find_tracks_by_title(typed.artist or "", title):
            if (_same_name(typed.artist or "", t.artist) and _same_name(title, t.title)
                    and same_owned_version(split_version(version), split_version(t.mix_name))
                    and _version_words(version) == _version_words(t.mix_name)
                    and (length_s is None or t.duration_s is None or abs(length_s - t.duration_s) <= LENGTH_SLACK_S)
                    and (found := present(store, t, library_root)) is not None):
                return found
    return None
