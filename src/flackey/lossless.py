"""The gate that turns a provider's search results into one pick, with a report that explains every
rejection (spec §6). Pure: no I/O, no clock. Rules are the cheap filters that keep files that can never
satisfy the goal (lossy, implausible) from being downloaded; identity is ordered by the rankers and proven
by the fingerprint after the download."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace

from rapidfuzz import fuzz

from .config import Settings
from .identify import parse_version
from .match import candidate_release, candidate_version
from .models import (
    Candidate,
    CatalogTrack,
    is_original,
    latin_part,
    norm,
    norm_pair,
    other_scripts_agree,
)
from .version import (
    EXTENDED,
    Version,
    extended_target,
    record_version,
    same_arrangement,
    says_extended,
    says_remaster,
    split_version,
    version_words,
    with_remaster,
)

LOSSLESS_EXTENSIONS = frozenset({"flac", "wav", "aiff", "aif"})
MAX_SAMPLE_RATE = 48_000                       # CDJs play 44.1 and 48 kHz; nothing higher gets downloaded
# Absolute caps, whatever the bitrate: no track worth filing is this large or this long, and a peer that
# advertises one would fill the disk or hold the worker for the whole transfer ceiling.
MAX_FILE_BYTES = 1_000_000_000
MAX_LENGTH_S = 30 * 60
SIZE_KBPS = {"flac": (400, 2500), "wav": (1400, 4700), "aiff": (1400, 4700), "aif": (1400, 4700)}
VERSION_WORDS = frozenset({"remix", "rmx", "mix", "edit", "version", "dub", "rework", "bootleg", "mashup",
                           "live", "instrumental", "acoustic", "vip", "remixed"})
_TRACK_NO = re.compile(r"^\s*[\[(]?\d{1,3}[\])]?\s*[.\-_)]?\s*")
_TRAILING_HASH = re.compile(r"-[0-9a-f]{6,}$")
_PARENS = re.compile(r"\(.*?\)")
# A remaster's year ("Remastered 2024") is the label's, not the peers': they file the same remaster under the
# box set's 2023 (2026-10-20), so it neither goes into the search nor has to be in a file's name. Any other
# year is part of the version's name ("2020 Remix", "Club Mix 2000") and stays.
_YEAR = re.compile(r"\b(19|20)\d{2}\b")


def _without_remaster_year(mix: str) -> str:
    return _YEAR.sub("", mix) if says_remaster(mix) else mix


@dataclass(frozen=True)
class LosslessFile:
    provider: str
    username: str
    path: str                      # as the peer reported it, backslash separated
    extension: str
    size: int
    length_s: int | None
    bitrate_kbps: int | None
    sample_rate: int | None
    bit_depth: int | None
    has_free_slot: bool
    upload_speed_bps: int
    queue_length: int

    @property
    def name(self) -> str:
        return self.path.replace("\\", "/").rsplit("/", 1)[-1]

    @property
    def folder(self) -> str:
        parts = self.path.replace("\\", "/").rsplit("/", 1)
        return self.path[: len(self.path) - len(parts[-1]) - 1] if len(parts) == 2 else ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Reference:
    artist: str
    title: str
    mix_name: str | None
    duration_s: int | None
    deezer_id: int | None = None
    # The length of the thing the owner actually pointed at (the video), when it is known and the catalogue
    # disagrees with it. `match.score_candidate` already refuses to let a wrongly matched Beatport release
    # redefine that length for source candidates; without this the lossless gate was the one place that did.
    requested_duration_s: int | None = None
    # built from the request's own words rather than a catalogue record or a source candidate; a hit on it
    # tags from the request
    from_query: bool = False
    # Issue #187, both only while the owner prefers extended mixes. `cut` "extended" is the spelling that
    # looks for the extended mix alone: searched with "extended", and every file that does not name an
    # extended cut of this track is rejected (`rule_cut`). `prefer_extended` ranks an extended cut first
    # in any spelling, and lets the fingerprint match an edit cut inside the reference's excerpt.
    cut: str = ""
    prefer_extended: bool = False
    # the word the extended spelling searches with: "extended", or "club mix" for uploads that only say that
    cut_word: str = "extended"

    @property
    def is_original(self) -> bool:
        return self.mix_name is None or is_original(self.mix_name)

    @property
    def durations(self) -> tuple[int, ...]:
        """Every length this recording is known by, newest evidence first. `rank_duration` measures against
        the nearest; nothing rejects on it (issue #69)."""
        return tuple(dict.fromkeys(d for d in (self.duration_s, self.requested_duration_s) if d is not None))


def first_artist(artist: str) -> str:
    return _PARENS.sub("", artist).split(",")[0].strip()


def reference_for(catalog: CatalogTrack | None, cand: Candidate, requested_duration_s: int | None = None,
                  asked: str | None = None) -> Reference:
    """For a remaster request (`asked`, the request's version text), the reference's mix name says remaster
    whenever the record's release or album does, so a record Beatport files as "Original Mix" on a
    remastered release is searched and ranked as the remaster (issue #172). For any other request the
    release's wording says nothing: classic catalogue sits on remastered releases."""
    a = split_version(asked)
    if catalog is not None:
        mix = with_remaster(catalog.mix_name, record_version(catalog, a).remaster)
        return Reference(catalog.artist, catalog.title, mix, catalog.duration_s or cand.duration_s,
                         cand.deezer_id, requested_duration_s)
    title, _ = parse_version(cand.title)
    mix = with_remaster(candidate_version(cand), candidate_release(cand, a).remaster)
    return Reference(cand.artist, title, mix, cand.duration_s, cand.deezer_id, requested_duration_s)


def search_text(ref: Reference) -> str:
    """What is typed into the network: first artist, title without parentheses, mix name only when it is a
    real version (the spike: this form found every track once the search was allowed to complete). The
    extended spelling adds "extended" alone: a peer must match every word, and "(Extended).flac" has no
    "mix" to match (issue #187)."""
    text = f"{first_artist(ref.artist)} {_PARENS.sub('', ref.title)}"
    if ref.cut == EXTENDED:
        if extended_target(ref.mix_name):
            text += f" {_without_remaster_year(ref.mix_name)}"
        return " ".join(f"{text} {ref.cut_word}".split())
    if not ref.is_original:
        text += f" {_without_remaster_year(ref.mix_name)}"
    return " ".join(text.split())


def extended_reference(ref: Reference, word: str = "extended") -> Reference:
    """`ref` as the spelling that looks for its extended mix only, searched with `word`."""
    return replace(ref, cut=EXTENDED, prefer_extended=True, cut_word=word)


def file_title(name: str, artist: str) -> tuple[str, str | None]:
    """Normalised title tokens of a peer's file name with the artist's tokens removed, plus the version text
    `identify.parse_version` finds. Handles "02. A - T.flac", "09-a--t_x-6920ae5a.flac", "A_-_01_T.flac"."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    stem = re.sub(r"_+|--", " ", stem)
    stem = _TRAILING_HASH.sub("", _TRACK_NO.sub("", stem))
    seg = stem.split(" - ")[-1] if " - " in stem else stem
    seg = _TRACK_NO.sub("", seg)
    title, version = parse_version(seg.strip())
    artist_tokens = set(norm(artist).split())
    tokens = [t for t in norm(title).split() if t not in artist_tokens]
    return " ".join(tokens), version


def file_version(f: LosslessFile, ref: Reference) -> Version:
    """The version a peer's file name says it is, as far as this track goes: the version text
    `file_title` finds, else whatever the name holds besides the asked title ("Never Gonna Give You Up
    (Extended Version) (Rick Astley)" has no version text of its own, the words are left over). Its cut is
    read off the whole file name; never off the folder, which is about more than this file."""
    title, version = file_title(f.name, ref.artist)
    if version is None:
        version = " ".join(_extra_words(title, ref)) or None
    v = split_version(version)
    return replace(v, cut=EXTENDED if says_extended(f.name) else "")


def _extra_words(title: str, ref: Reference) -> list[str]:
    """The title words of a file name that are not the asked title's, up to a credit: "(feat. Sia)" is no
    version, and nor is the title's name in another script, "Good Day (좋은 날)", unless the asked title has a
    different one in that script."""
    wanted = norm(ref.title)
    if latin_part(wanted) and other_scripts_agree(wanted, title):
        title = latin_part(title)
    asked = set(wanted.split())
    extra = [t for t in title.split() if t not in asked]
    for i, t in enumerate(extra):
        if t in ("feat", "ft", "featuring"):
            return extra[:i]
    return extra


def own_extended(f: LosslessFile, ref: Reference) -> bool:
    """`f` names an extended cut of the asked arrangement: "Feel So Close (Extended Mix)" for Feel So Close,
    never "(Liquid Soul Extended Remix)", which is Liquid Soul's remix, nor "No Broke Boys x Better Off
    Alone (Mashup) (Extended Mix)", a mashup with the track in it that the fingerprint passes (issue #187)."""
    have = file_version(f, ref)
    if have.cut != EXTENDED or not same_arrangement(extended_target(ref.mix_name), have.arrangement):
        return False
    title, version = file_title(f.name, ref.artist)
    return version is None or not _extra_words(title, ref)


def downloaded_mix(f: LosslessFile, ref: Reference, tags: dict[str, str] | None = None) -> str | None:
    """The name a downloaded extended cut gives itself, to file it under: its file name's version text,
    else its mix or title tag's. "Club Mix" stays a club mix and "Made by Pete Extended Remix" that remix's
    extended cut. None when nothing names it in words of its own (issue #187)."""
    tags = tags or {}
    for text in (file_title(f.name, ref.artist)[1], tags.get("mix"), parse_version(tags.get("title") or "")[1]):
        if text and says_extended(text):
            text = " ".join(text.split())
            if norm(text) == "extended":
                return None           # a bare "(Extended)" is filed as the "Extended Mix" it is
            return text.title() if text == text.lower() else text
    return None


def downloaded_cut(f: LosslessFile, ref: Reference, tags: dict[str, str] | None = None) -> str:
    """The cut a downloaded file is, as far as the asked arrangement goes: "extended" when its own name, or
    failing that its mix or title tag, names an extended cut of it (`own_extended`), else "". The
    fingerprint has proved the recording; this is what says which length of it came (issue #187)."""
    if own_extended(f, ref):
        return EXTENDED
    tags = tags or {}
    target = extended_target(ref.mix_name)
    for text in (tags.get("mix"), parse_version(tags.get("title") or "")[1]):
        v = split_version(text)
        if v.cut == EXTENDED and same_arrangement(target, v.arrangement):
            return EXTENDED
    return ""


@dataclass(frozen=True)
class PickPolicy:
    lossless_extensions: frozenset[str] = LOSSLESS_EXTENSIONS
    max_queue_length: int | None = None
    banned_users: frozenset[str] = frozenset()
    # Peers cooling off after taking a pick and sending nothing (`Store.peer_never_sent`). Ranked below
    # every other copy as good as theirs, never rejected: as the only copy, theirs is still tried.
    cooling_users: frozenset[str] = frozenset()

    def to_dict(self) -> dict:
        d = asdict(self)
        d["lossless_extensions"] = sorted(self.lossless_extensions)
        d["banned_users"] = sorted(self.banned_users)
        d["cooling_users"] = sorted(self.cooling_users)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> PickPolicy:
        """Tolerant of fields an older report carries and this policy no longer has (the replay re-reads
        every stored report, and the oldest of them predate half of these fields)."""
        known = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in known}
        kw["lossless_extensions"] = frozenset(kw.get("lossless_extensions", LOSSLESS_EXTENSIONS))
        kw["banned_users"] = frozenset(kw.get("banned_users", ()))
        kw["cooling_users"] = frozenset(kw.get("cooling_users", ()))
        return cls(**kw)


def transfer_ceiling_s(size: int, settings: Settings) -> float:
    """The longest one transfer may run, whatever it is doing. One flat cap cannot serve both a 5 MB single
    and a 67 MB ten-minute FLAC: 600 s at a peer's honest 100 kB/s files the first and cancels the second
    with 7 MB left. What has to hold is a floor on the rate, so the ceiling grows with the file; the stall
    bound in `slskd.download` is what catches a transfer that has actually died."""
    return max(settings.lossless_transfer_s, size * 8 / (settings.lossless_min_rate_kbps * 1000))


def policy_from_settings(settings: Settings) -> PickPolicy:
    return PickPolicy(max_queue_length=settings.lossless_max_queue)


Rule = Callable[[LosslessFile, Reference, PickPolicy], str | None]


def rule_extension(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    return None if f.extension in p.lossless_extensions else f"extension {f.extension!r}"


def rule_has_length(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    return "no length reported" if f.length_s is None else None


def rule_limits(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    if f.size >= MAX_FILE_BYTES:
        return f"{f.size} bytes is past the {MAX_FILE_BYTES} a track may be"
    if f.length_s is not None and f.length_s > MAX_LENGTH_S:
        return f"{f.length_s} s is past the {MAX_LENGTH_S} s a track may be"
    return None


def rule_plausible_size(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    if f.sample_rate and f.sample_rate > MAX_SAMPLE_RATE:
        return f"sample rate {f.sample_rate} above {MAX_SAMPLE_RATE}"
    lo, hi = SIZE_KBPS.get(f.extension, (400, 4700))
    kbps = f.size * 8 / 1000 / max(f.length_s or 1, 1)
    if not lo <= kbps <= hi:
        return f"{kbps:.0f} kbps does not fit a {f.extension} of {f.length_s} s"
    return None


def rule_queue(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    if p.max_queue_length is not None and f.queue_length > p.max_queue_length:
        return f"queue {f.queue_length} > {p.max_queue_length}"
    return None


def rule_banned_user(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    return "banned user" if f.username in p.banned_users else None


def rule_cut(f: LosslessFile, ref: Reference, p: PickPolicy) -> str | None:
    """Only on the extended spelling: what does not name an extended cut of this track is left for the
    spellings after it, which take any cut (issue #187)."""
    if ref.cut != EXTENDED or own_extended(f, ref):
        return None
    return "does not say it is an extended mix of this track"


def _asks_remaster(ref: Reference) -> bool:
    return split_version(ref.mix_name).remaster


Ranker = Callable[[LosslessFile, Reference], object]
DURATION_BUCKET_S = 5          # encoding slack between releases of one recording; inside it, peer quality decides


def _version_agrees(f: LosslessFile, ref: Reference) -> bool:
    """Does the file's name claim the arrangement the reference is? Until #69 this was a rejection; a file
    that names the wrong mix is now merely the last thing to try, because only the fingerprint can settle it.
    Whether it is the remaster is `rank_version`'s question, asked of the whole path."""
    title, version = file_title(f.name, ref.artist)
    extra = [t for t in title.split() if t not in set(norm(ref.title).split())]
    words = set(norm(version or "").split()) | set(extra)
    if ref.is_original or split_version(ref.mix_name).is_original:
        return not (words & VERSION_WORDS) or "original" in words
    want = [w for w in version_words(_without_remaster_year(ref.mix_name)).split()
            if w not in VERSION_WORDS and not w.startswith("remaster")]
    # "Skazi סקאזי Remix" is as often "Skazi Remix"
    want = [w for w in want if w.isascii()] or want
    have = set(norm(f"{version or ''} {title}").split())
    return all(w in have for w in want)


def rank_version(f: LosslessFile, ref: Reference) -> int:
    """0 the asked version, 1 the asked arrangement without the word for the asked release, 2 the rest.

    A remaster is the original recording mastered again, so the fingerprint matches both (0.96 each
    against the 2024 "LSD" video, 2026-10-20) and cannot prove which one came: the peer's folder or file
    name saying remaster is the first evidence there is, and the file's own tags after the download the
    second (`version.check_version`). Until issue #172 a remaster request rejected every path without the
    word; a file that lacks it is now tried after every one that has it, and filed flagged "version
    unconfirmed" unless its tags settle it. Asked for the original, a path that says remaster comes last of
    all: the fingerprint would pass it as the original."""
    if ref.prefer_extended and own_extended(f, ref):
        return -1                     # the owner prefers the extended mix: ahead of the asked cut itself
    agrees = _version_agrees(f, ref)
    named = says_remaster(f.path)
    if _asks_remaster(ref):
        return (0 if named else 1) if agrees else 2
    if named:
        return 2
    return 0 if agrees else 1


def rank_duration(f: LosslessFile, ref: Reference) -> int:
    """Distance to the nearest length the recording is known by, in buckets. Length is not identity (a
    626 s file was the 392 s video's recording, and two wrong files sat within 2 s of theirs), so it orders
    what to try first and the fingerprint decides (issue #69)."""
    known = ref.durations
    if ref.prefer_extended and own_extended(f, ref):
        return 0                      # the known lengths are the shorter cut's: no measure of this one
    if not known or f.length_s is None:
        return 10_000
    return min(abs(f.length_s - d) for d in known) // DURATION_BUCKET_S


def same_recording(a: LosslessFile, b: LosslessFile, artist: str) -> bool:
    """The same file name at the same length from another peer: one release's copy of one recording. After
    the fingerprint refused one, the others would score the same (four Live Mixes at 0.655, 2026-10-20)."""
    if a.length_s is None or b.length_s is None or abs(a.length_s - b.length_s) > 1:
        return False
    title_a, version_a = file_title(a.name, artist)
    title_b, version_b = file_title(b.name, artist)
    return (title_a, norm(version_a)) == (title_b, norm(version_b))


SAME_SONG_MIN = 80             # token_set ratio from which a file's title is taken to name the asked song


def rank_same_song(f: LosslessFile, ref: Reference) -> int:
    """Does the file name the asked song at all? Everything else -- version, length, title closeness -- only
    orders files of that song. Without this a busy peer sharing a whole album outranked the right song from an
    idle peer: every track of the album said "remastered 2024" like the request, the right file said
    "(Remastered)", and version ranked first (2026-10-14). Still a ranker, not a rule: the fingerprint decides."""
    title, _ = file_title(f.name, ref.artist)
    return 0 if fuzz.token_set_ratio(*norm_pair(ref.title, title)) >= SAME_SONG_MIN else 1


def rank_title(f: LosslessFile, ref: Reference) -> int:
    title, _ = file_title(f.name, ref.artist)
    return -(int(fuzz.token_set_ratio(*norm_pair(ref.title, title))) // 10)


def rank_artist(f: LosslessFile, ref: Reference) -> int:
    artist, path = norm(first_artist(ref.artist)), norm(f.path)
    return 0 if artist in path or (latin_part(artist) and latin_part(artist) in latin_part(path)) else 1


# Spec §5: the hard rules reject only what can never satisfy the goal, and everything about identity ranks
# survivors instead. `flackey replay-picks` measured this order against the 216 stored no-pick reports
# (docs/research/2026-09-21-no-pick-replay.md) before it became the live default.
HARD_RULES: list[tuple[str, Rule]] = [
    ("extension", rule_extension), ("has_length", rule_has_length), ("limits", rule_limits),
    ("plausible_size", rule_plausible_size),
    ("queue", rule_queue), ("banned_user", rule_banned_user), ("cut", rule_cut),
]
IDENTITY_RANKERS: list[tuple[str, Ranker]] = [
    ("same_song", rank_same_song), ("version", rank_version), ("duration", rank_duration), ("title", rank_title),
    ("artist", rank_artist),
]
PEER_RANKERS: list[tuple[str, Ranker]] = [
    ("free_slot", lambda f, ref: not f.has_free_slot),
    ("bit_depth", lambda f, ref: {16: 0, 24: 1}.get(f.bit_depth or 0, 2)),   # CD master first; unknown last
    ("queue_length", lambda f, ref: f.queue_length),
    ("upload_speed", lambda f, ref: -f.upload_speed_bps),
    ("size", lambda f, ref: f.size),
]

# What `pick` uses unless a caller says otherwise. Both are bound as `pick`'s defaults below, so they must
# stay above it: identity orders the survivors, then the peer's ability to actually send the file.
RULES: list[tuple[str, Rule]] = HARD_RULES
RANKERS: list[tuple[str, Ranker]] = IDENTITY_RANKERS + PEER_RANKERS


@dataclass
class Rejection:
    file: LosslessFile
    rule: str
    reason: str


@dataclass
class PickReport:
    reference: Reference
    policy: PickPolicy
    seen: int
    rejections: list[Rejection] = field(default_factory=list)
    survivors: list[LosslessFile] = field(default_factory=list)
    chosen: LosslessFile | None = None
    summary: str = ""

    def to_dict(self) -> dict:
        return {"reference": asdict(self.reference), "policy": self.policy.to_dict(), "seen": self.seen,
                "rejections": [{"file": r.file.to_dict(), "rule": r.rule, "reason": r.reason} for r in self.rejections],
                "survivors": [f.to_dict() for f in self.survivors],
                "chosen": self.chosen.to_dict() if self.chosen else None, "summary": self.summary}

    @classmethod
    def from_dict(cls, d: dict) -> PickReport:
        return cls(reference=Reference(**d["reference"]), policy=PickPolicy.from_dict(d["policy"]), seen=d["seen"],
                   rejections=[Rejection(LosslessFile(**r["file"]), r["rule"], r["reason"]) for r in d["rejections"]],
                   survivors=[LosslessFile(**f) for f in d["survivors"]],
                   chosen=LosslessFile(**d["chosen"]) if d["chosen"] else None, summary=d["summary"])


def with_cooling(rankers: list[tuple[str, Ranker]], policy: PickPolicy) -> list[tuple[str, Ranker]]:
    """`rankers` with the policy's cooling peers ranked last among equals: after identity, ahead of every
    peer ranker. A cooling peer advertises a free slot and an empty queue as well as anyone (that is how it
    kept being picked first), so below identity is where its record has to count."""
    if not policy.cooling_users:
        return rankers
    cooling = policy.cooling_users
    peer = {name for name, _ in PEER_RANKERS}
    at = next((i for i, (name, _) in enumerate(rankers) if name in peer), len(rankers))
    return [*rankers[:at], ("cooling", lambda f, ref: f.username in cooling), *rankers[at:]]


def pick(files: list[LosslessFile], ref: Reference, policy: PickPolicy,
         rules: list[tuple[str, Rule]] = RULES, rankers: list[tuple[str, Ranker]] = RANKERS) -> PickReport:
    report = PickReport(reference=ref, policy=policy, seen=len(files))
    rankers = with_cooling(rankers, policy)
    for f in files:
        for name, rule in rules:
            reason = rule(f, ref, policy)
            if reason:
                report.rejections.append(Rejection(f, name, reason))
                break
        else:
            report.survivors.append(f)
    report.survivors.sort(key=lambda f: tuple(fn(f, ref) for _, fn in rankers))
    report.chosen = report.survivors[0] if report.survivors else None
    counts = Counter(r.rule for r in report.rejections)
    parts = [f"{n} {rule}" for rule, n in counts.most_common()]
    head = f"{len(files)} files: " + (", ".join(parts) if parts else "")
    if report.chosen:
        c = report.chosen
        tail = f"chose {c.username} ({'slot' if c.has_free_slot else 'no slot'}, q{c.queue_length}, {c.extension})"
        held = sorted({f.username for f in report.survivors if f.username in policy.cooling_users})
        if c.username in policy.cooling_users:
            tail += " though it sent nothing lately: no other copy as good"
        elif held:
            tail += f"; held back {', '.join(held)} (sent nothing lately)"
    else:
        tail = "nothing left"
    report.summary = f"{head}; {tail}" if parts else f"{head}{tail}"
    return report
