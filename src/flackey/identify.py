from __future__ import annotations

import re
from enum import StrEnum
from typing import NamedTuple
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from .models import Query, RequestKind, norm

_URL_RE = re.compile(r"https?://[^\s]+")
# Right after &, x, ft or vs, "Premiere" is a credited artist ("A & Premiere - T"), not a premiere
_NOT_A_CREDIT = r"(?<!&\s)(?<!\bx\s)(?<!\bvs\s)(?<!\bvs\.\s)(?<!\bft\s)(?<!\bft\.\s)(?<!\bfeat\s)(?<!\bfeat\.\s)"
_NOISE_RE = re.compile(
    r"\s*[\(\[\|]?\s*\b(official\s*(music\s*)?(video|audio|visualizer|lyric\s*video)?|hd|hq|4k|"
    r"lyrics?|visualizer|full\s*track|free\s*(download|dl|d/l)|out\s*now|" + _NOT_A_CREDIT + r"premiere)\b\s*[\)\]]?\s*",
    re.IGNORECASE,
)  # the \b anchors matter: without them "Lyrical Assassin" loses its "Lyric"
# A bracket of nothing but such words, whole: word by word, "(Official 4K Video)" left "Video)" behind. One of
# them must be noise on its own, so "(Music Video)" stays as it was.
_NOISE_WORDS = r"official|music|video|audio|visuali[sz]er|lyrics?|hd|hq|[48]k|1080p|720p"
_NOISE_BRACKET_RE = re.compile(
    r"\s*[\(\[【]\s*(?=[^\)\]】]*\b(?:official|visuali[sz]er|lyrics?|hd|hq|[48]k|1080p|720p)\b)"
    rf"(?:(?:{_NOISE_WORDS})\b\s*)+[\)\]】]\s*", re.IGNORECASE)
# A bracket that mixes them with other words, "(Official Video Remastered)", "(Live in 4K)": the version in
# it stays, as "(Remastered)" and "(Live)", and the rest goes; word by word, "(Live in 4K)" left "(Live in".
_MIXED_BRACKET_RE = re.compile(r"[\(\[【]([^()\[\]【】]*)[\)\]】]")
_STRONG_NOISE_RE = re.compile(r"\b(?:official|visuali[sz]er|lyrics?|hd|hq|[48]k|1080p|720p)\b", re.IGNORECASE)
_NOISE_PHRASE_RE = re.compile(
    r"\b(?:official(?:\s+(?:music|lyric))?(?:\s+(?:video|audio|visuali[sz]er))?|(?:music|lyric)\s+video|video|"
    r"audio|lyrics?|visuali[sz]er|hd|hq|[48]k|1080p|720p)\b", re.IGNORECASE)
_DANGLING_RE = re.compile(r"^(?:[\s,&+/:-]|\b(?:in|at|on|and|with)\b)+|(?:[\s,&+/:-]|\b(?:in|at|on|and|with)\b)+$",
                          re.IGNORECASE)
# "TB Premiere: A - T", "[XYZ Premiere] A - T": the whole tag, or _NOISE_RE leaves its "TB :" behind.
# No dash before "premiere", so "A - T (World Premiere)" is left to _NOISE_RE.
_PREMIERE_PREFIX_RE = re.compile(
    r"^\s*(?:[^-–—:|\[\]()]{0,40}?" + _NOT_A_CREDIT + r"\bpremiere\s*[:|–—-]|[\[(][^\])]{0,40}?\bpremiere\s*[\])])\s*",
    re.IGNORECASE)
# Upper case on purpose: "[NM022]", "(SGR053)" are catalogue numbers, "(2019 Remaster)" and "(1998)" are
# not. Glued, 3+ letters and 3+ digits ("(UB40)", "(AK47)" stay), 4+ letters and 2 ("[HOMM12]"), or two
# letters and a zero-padded number ("[NM022]", where "(TB303)" is a synth); spaced or dashed, only a
# zero-padded number ("[CAT-001]"), so "(TR-808)", "(AREA 51)", "(BWV 1007)" stay.
_CATNO = r"(?:[A-Z]{3,6}\d{3,5}|[A-Z]{4,6}\d{2}|[A-Z]{2}0\d{2,4}|[A-Z]{2,6}[\s-]0\d{2,4})[A-Z]?"
_NOT_A_CATNO = r"(?!(?:VOLUME|VOL|NUMBER|NO|CD|DISC|PARTE|PART|PT|EP|LP)[\s\d-])"
_CATNO_TAG_RE = re.compile(r"\s*[\[(]\s*" + _NOT_A_CATNO + "(" + _CATNO + r")\s*[\])]")
_CATNO_LEAD_RE = re.compile(r"[A-Z]{2,6}\s?-?\d{3,5}[A-Z]?")
# "Music" is a real word in plenty of subtitles ("(Feel The Music)"), so it marks a label only in square
# brackets; parentheses need it to be the channel. "(Field Recordings)" is not a label either.
_LABEL_TAG_RE = re.compile(
    r"\s*([\[(])([^()\[\]]*\b(?:records|(?<!field\s)recordings|(music)))\s*[\])]", re.IGNORECASE)
_FILE_EXT_RE = re.compile(r"\.(?:wav|mp3|flac|aiff?|m4a)(?=\s*(?:[\[(]|$)|\s+[-–—]\s)", re.IGNORECASE)
# A spaced "/ unreleased" tag at the end, not "Up/Unreleased Love"
_UNRELEASED_RE = re.compile(
    r"\s*(?:\s/\s*unreleased(?=\s*(?:[\[(]|$))|[\[(]\s*unreleased\s*[\])])", re.IGNORECASE)
# Not "rmx": lossless.file_title leaves "(Space Tribe Rmx)" in the title tokens for its own version rule
_VERSION_WORDS = re.compile(
    r"\b(remix(ed)?|mix|edit|version|dub|rework|bootleg|remaster(ed)?|live|instrumental|"
    r"acapella|extended|radio|club|vip|original)\b", re.IGNORECASE)
# Flip, refix and mash-up are versions only as the last word, after whoever made them ("Louis Futon Flip",
# "Someone Refix 2023"): "(Flip Side)", "(Mash Up The Dance)", "(The Flip)", "(Lil Flip)" are titles.
_TAIL_VERSION_RE = re.compile(
    r"(?:^\s*(?:refix|mash[- ]?up)|\S\s+(?<!\bthe\s)(?<!\ba\s)(?<!\blil\s)(?<!\bdj\s)(?:flip|refix|mash[- ]?up))"
    r"(?:\s+(?:\d{2,4}|vip))?\s*$", re.IGNORECASE)
_FEAT_RE = re.compile(r"\b(feat|ft|featuring)\b\.?", re.IGNORECASE)
_TRAIL_RE = re.compile(r"\s*[\(\[]([^\)\]]+)[\)\]]\s*$")
_DASH_VERSION_RE = re.compile(r"\s+[-–—]\s+([^-–—]+)$")
_SPLIT_TOKENS = re.compile(r"[(\[]|[)\]]|\s+[-–—]\s+")
# A genre tag a channel puts in front of the track: "[TECHNO] A - T", "(Psytrance) A - T", "HARD TECHNO | A - T",
# "Melodic Techno: A - T". Every word must be a genre word and at least one a genre on its own, so "[NM022]",
# "(Remix)", "(Hed) P.E.", "(Deep)" and "(House Music)" are not genre tags.
_GENRES = frozenset({
    "techno", "house", "trance", "psytrance", "psy", "goa", "progressive", "dnb", "dubstep", "hardstyle",
    "hardcore", "rawstyle", "frenchcore", "minimal", "ambient", "downtempo", "breaks", "breakbeat", "garage", "ukg",
    "electro", "electronica", "electronic", "edm", "idm", "jungle", "trap", "disco", "nudisco", "chillout",
    "chillstep", "lofi", "synthwave", "bass", "neurofunk", "dance", "psybient", "psychill", "darkpsy", "riddim",
    "glitch", "eurodance", "italo", "hinrg", "oldschool", "eurobeat"})
# Words of a genre's name that are no genre alone: "Deep House", "Drum & Bass", "D&B", "Nu-Disco", "Lo-Fi"
_GENRE_MODIFIERS = frozenset({
    "deep", "tech", "hard", "melodic", "afro", "organic", "uk", "future", "acid", "dark", "dub", "peak", "time",
    "driving", "raw", "industrial", "hypnotic", "big", "room", "liquid", "drum", "and", "n", "d", "b", "nu", "lo",
    "fi", "chill", "tribal", "funky", "soulful", "vocal", "jackin", "uplifting", "indie", "latin", "tropical", "slap",
    "bounce", "full", "on", "forest", "trip", "hop"})
_GENRE_LEAD_RE = re.compile(r"[\s:–—-]*(?:[\[(]([^\[\]()]{1,60})[\])]|([^\[\]():]{1,60}?)\s*:(?!\S))")
# What a lyric, translation, cover or re-upload channel puts after "Song | Artist - ": none of it is a title
_SUFFIX_TAG = (
    r"letra|lyrics?|paroles|tradu[cç](?:[aã]o|ci[oó]n)|traduzione|(?:deutsche\s+)?[üu]bersetzung|"
    r"sub(?:titulado|titulada|s)?|en\s+espa[ñn]ol|espa[ñn]ol|english|legendado|legendada|vietsub|terjemahan|lirik|"
    r"가사|歌詞(?:付き)?|和訳|текст\s+песни|הקליפ\s+הרשמי|karaoke|(?:piano|guitar|drum|acoustic|vocal)\s+"
    r"(?:cover|tutorial)|cover|tutorial|vevo(?:\s+(?:lift|dscvr|ctrl|presents|live))?|reaction|sped\s+up|slowed|reverb|nightcore|8d(?:\s+audio)?|m/?v|topic|"
    r"ncs(?:\s+release)?|(?:official\s+)?(?:music\s+)?video(?:\s+(?:oficial|official))?|videoclip|clip\s+officiel|"
    r"(?:official\s+)?audio(?:\s+oficial)?|(?:mtv\s+)?unplugged|the\s+first\s+take|\d+\s+hours?|bass\s+boosted|"
    r"full\s+album|acoustic|(?:19|20)\d\d")
_SUFFIX_SEP = r"[\s+/&,()\[\]:.-]*"
_SUFFIX_TAGS_RE = re.compile(rf"(?:{_SUFFIX_SEP}(?:{_SUFFIX_TAG})(?!\w))+{_SUFFIX_SEP}", re.IGNORECASE)
# What names a label, a series or a channel's own video rather than a song, before "| Artist - Title":
# "Some Records | A - T", "Techno Mix 2024 | A - T", "Episode 12 | A - T", "Piano Tutorial | A - T". Words a
# song is often called ("Live Forever", "Chain Reaction", "Set Fire To The Rain") count only alone or last.
_LABEL_PART_RE = re.compile(
    r"\b(?:label|records|recordings|music|premieres?|presents|exclusive|classics|tutorial|how\s+to\s+play|"
    r"first\s+time\s+hearing|best\s+of|song\s+of\s+the\s+day|(?:episode|ep|week|track|top|vol\.?)\s*\d+|"
    r"(?:guitar|piano|drum|bass)\s+(?:lesson|cover))\b|"
    r"\b(?:mix|set)(?:\s+(?:19|20)\d\d)?$|^\s*(?:live|remix|reaction|reacting\s+to|cover|#\d+|0\d)\s*$",
    re.IGNORECASE)
# Labels and promo channels whose names say nothing of it. Whole names only: "Anjunadeep" is a label, not every
# title ending in "deep" ("Rolling in the Deep"); "Selected." and "Lowly." need their dot, "Selected" is a track.
_LABEL_NAME_RE = re.compile(
    r"ninja\s+tune|warp|kitsun[ée]|ed\s+banger|proximity|ncs|mixmag|selected\.|lowly\.|insomniac|monstercat"
    r"(?:\s+(?:uncaged|instinct|silk|release))?|anjuna(?:deep|beats)|defected|drumcode|ukf|cercle|boiler\s+room|"
    r"spinnin'?|mrsuicidesheep|mr\.?\s+suicide\s+sheep|majestic\s+casual|cloudkid|dim\s+mak|mau5trap|owsla|"
    r"diynamic|kompakt|hospital|this\s+never\s+happened|stmpd(?:\s+rcrds)?|future\s+house\s+cloud",
    re.IGNORECASE)
_CHANNEL_WORDS = frozenset({"nation", "city", "uncaged", "network", "tv", "radio", "sounds", "vibes", "channel",
                            "world", "kingdom", "universe", "society", "empire"})
_FREE_DL_RE = re.compile(r"\bfree\s*(?:download|dl|d/l)\b", re.IGNORECASE)


def _clean_url(url: str) -> str:
    p = urlparse(url)
    q = parse_qs(p.query)
    keep = {k: v for k, v in q.items() if k in ("v", "list")}
    return urlunparse((p.scheme, (p.hostname or "").lower(), p.path, "", urlencode(keep, doseq=True), ""))


def _spotify_entity_id(path: str, entity_type: str) -> str | None:
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2 and parts[0] == entity_type:
        return parts[1]
    if len(parts) >= 3 and re.fullmatch(r"intl-[a-z]{2}", parts[0], re.IGNORECASE) and parts[1] == entity_type:
        return parts[2]
    return None


def classify(text: str) -> tuple[RequestKind, str | None]:
    m = _URL_RE.search(text)
    if not m:
        return RequestKind.TEXT, None
    url = m.group(0).rstrip(".,;)")
    try:
        p = urlparse(url)
    except ValueError:                # "https://[...": no address at all
        return RequestKind.TEXT, None
    host = p.netloc.lower()
    if host == "open.spotify.com":
        track_id = _spotify_entity_id(p.path, "track")
        if track_id:
            return RequestKind.SPOTIFY_TRACK, f"https://open.spotify.com/track/{track_id}"
        playlist_id = _spotify_entity_id(p.path, "playlist")
        if playlist_id:
            return RequestKind.SPOTIFY_PLAYLIST, f"https://open.spotify.com/playlist/{playlist_id}"
        return RequestKind.TEXT, None
    # The exact host or a subdomain of it: a substring test let `youtube.com.evil.example` through to
    # yt-dlp, which would fetch it with its generic extractor.
    name = (p.hostname or "").lower()
    if not any(name == d or name.endswith("." + d) for d in ("youtube.com", "youtu.be")):
        return RequestKind.TEXT, None
    q = parse_qs(p.query)
    lid = q.get("list", [""])[0]
    if lid and not lid.startswith("RD"):  # RD… lists are YouTube's autoplay "mixes", not playlists
        # one canonical URL per playlist, whatever track it was shared from
        return RequestKind.YT_PLAYLIST, f"https://www.youtube.com/playlist?list={lid}"
    if name == "youtu.be" or name.endswith(".youtu.be"):
        vid = p.path.strip("/")
        return RequestKind.YT_TRACK, f"https://www.youtube.com/watch?v={vid}"
    # For regular tracks, keep only the video ID and the original scheme and host name (never a port or
    # a `user@`, which would have ridden along to yt-dlp from the netloc)
    vid = q.get("v", [""])[0]
    if vid:
        return RequestKind.YT_TRACK, f"{p.scheme}://{name}/watch?v={vid}"
    return RequestKind.YT_TRACK, _clean_url(url)


class UnsupportedLink(StrEnum):
    """What kind of link was pasted when it is none Flackey reads (`unsupported_link`)."""
    SOUNDCLOUD_TRACK = "soundcloud_track"
    SOUNDCLOUD_PLAYLIST = "soundcloud_playlist"
    SOUNDCLOUD = "soundcloud"          # a profile, or a short link that does not say what it leads to
    NO_SCHEME = "no_scheme"            # YouTube or Spotify without its https://, which `classify` needs
    OTHER = "other"


_SCHEME_RE = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9+.-]{1,30}://(?=[^\s/])", re.IGNORECASE)
_SPOTIFY_URI_RE = re.compile(r"spotify:(?:track|album|playlist|artist|user|episode|show):\w", re.IGNORECASE)
# What a link is copied with: quotes and brackets around it, the end of a sentence, and the invisible
# direction marks a right-to-left page puts on it
_AROUND_LINK = " \t\"'“”‘’«»<>()[]{},;!?\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"
_HOST_RE = re.compile(r"(?:[^\W_](?:[\w-]*[^\W_])?\.)+[a-z]{2,24}", re.IGNORECASE)
_SOUNDCLOUD_HOSTS = ("soundcloud.com", "snd.sc", "soundcloud.app.goo.gl")
_SUPPORTED_HOSTS = ("youtube.com", "youtu.be", "spotify.com", "spotify.link")
_MUSIC_HOSTS = (*_SOUNDCLOUD_HOSTS, *_SUPPORTED_HOSTS, "bandcamp.com", "apple.com", "mixcloud.com", "deezer.com",
                "deezer.page.link", "tidal.com", "beatport.com", "qobuz.com", "audiomack.com", "hearthis.at",
                "music.amazon.com", "junodownload.com", "traxsource.com", "discogs.com")
# Where a shared link to a track often leads through: short links and social media
_LINK_HOSTS = ("spoti.fi", "bit.ly", "t.co", "t.me", "tinyurl.com", "goo.gl", "linktr.ee", "lnk.to", "ffm.to", "fanlink.to",
               "fanlink.tv", "hypeddit.com", "smarturl.it", "song.link", "album.link", "odesli.co", "we.tl", "vk.com",
               "instagram.com", "facebook.com", "fb.me", "fb.watch", "tiktok.com", "twitter.com", "x.com",
               "vimeo.com", "twitch.tv", "reddit.com", "dropbox.com", "drive.google.com")
# Endings that make "host/path" a web address on any host. Those that are words are left out ("Rock.me/Amadeus",
# "Let.it/Be"): an odd title let through costs a search, a title refused as a link cannot be asked for.
_TLDS = frozenset({"com", "net", "org", "io", "fm", "app", "tv", "info", "co", "ly", "gg", "cc", "gl", "ee", "de", "fr",
                   "nl", "es", "se", "pl", "ru", "uk", "il", "eu", "ca", "au", "jp", "br", "ch", "dev", "xyz"})
# A known host with a path, glued to what is before it: "listen:soundcloud.com/x/y", "title|soundcloud.com/x/y"
_GLUED_LINK_RE = re.compile(
    r"(?<![\w-])((?:[a-z0-9-]{1,63}\.)?(?:" + "|".join(map(re.escape, _MUSIC_HOSTS + _LINK_HOSTS)) + r"))(/\S+)",
    re.IGNORECASE)
# The pages of a SoundCloud profile that are not tracks, though they sit where a track's name does
_SOUNDCLOUD_PAGES = frozenset({"tracks", "albums", "reposts", "likes", "popular-tracks", "followers", "following",
                               "comments", "spotlight", "toptracks"})
_SOUNDCLOUD_SECTIONS = frozenset({"discover", "stream", "you", "search", "charts", "pages", "upload", "player",
                                  "tags", "stations", "settings", "messages", "notifications", "terms-of-use"})


def _on(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _split_host(link: str) -> tuple[str, str]:
    """The host and what follows it, of a link without its scheme. Not `urlparse`, which raises on some of
    what people paste ("https://[...")."""
    m = re.match(r"([^/?#\\]*)(.*)", link, re.DOTALL)
    host = m.group(1).rsplit("@", 1)[-1]
    return re.sub(r":\d*$", "", host).rstrip(".").lower(), m.group(2)


def _bare_link(token: str, alone: bool) -> tuple[str, str] | None:
    """`token` as host and path when it reads as a web address without a scheme. Without a path ("Radio.fm",
    "Girls.com") it is a title, unless it starts with "www." or is a known host and all that was pasted
    (`alone`)."""
    # also "//host", and the "https:/host" or "https//host" of a careless copy
    host, path = _split_host(re.sub(r"^(?:https?:?)?/{1,2}", "", token, flags=re.IGNORECASE))
    if not _HOST_RE.fullmatch(host):
        return None
    known = _on(host, _MUSIC_HOSTS + _LINK_HOSTS)
    if path:
        is_link = known or host.startswith("www.") or host.rsplit(".", 1)[-1] in _TLDS
    else:
        is_link = (known and alone) or (host.startswith("www.") and host.count(".") >= 2)
    return (host, path) if is_link else None


def _soundcloud_kind(host: str, path: str) -> UnsupportedLink:
    parts = [p.lower() for p in re.split(r"[?#]", path, maxsplit=1)[0].split("/") if p]
    if host.startswith("on.") or not _on(host, ("soundcloud.com",)):
        return UnsupportedLink.SOUNDCLOUD
    if "sets" in parts[1:3]:
        return UnsupportedLink.SOUNDCLOUD_PLAYLIST
    if len(parts) < 2 or parts[0] in _SOUNDCLOUD_SECTIONS or parts[1] in _SOUNDCLOUD_PAGES:
        return UnsupportedLink.SOUNDCLOUD
    return UnsupportedLink.SOUNDCLOUD_TRACK


def unsupported_link(text: str) -> UnsupportedLink | None:
    """The kind of link in `text`, for text `classify` found no supported link in; None when it holds no link
    and is what somebody typed. A title with dots or slashes ("AC/DC", "will.i.am", "Pt.1/2") is not a link."""
    if m := _SCHEME_RE.search(text):
        host, path = _split_host(text[m.end():].split(maxsplit=1)[0].rstrip(_AROUND_LINK + "."))
        return _soundcloud_kind(host, path) if _on(host, _SOUNDCLOUD_HOSTS) else UnsupportedLink.OTHER
    if _SPOTIFY_URI_RE.search(text):
        return UnsupportedLink.OTHER
    tokens = [t for w in text.split() if (t := w.strip(_AROUND_LINK).rstrip("." + _AROUND_LINK))]
    link = next((found for t in tokens if (found := _bare_link(t, alone=len(tokens) == 1))), None)
    if link is None and (m := _GLUED_LINK_RE.search(text)):
        link = m.group(1).lower(), m.group(2).rstrip(_AROUND_LINK + ".")
    if link is None:
        return None
    host, path = link
    if _on(host, _SOUNDCLOUD_HOSTS):
        return _soundcloud_kind(host, path)
    return UnsupportedLink.NO_SCHEME if _on(host, _SUPPORTED_HOSTS) else UnsupportedLink.OTHER


def _is_version(text: str) -> bool:
    return bool(_VERSION_WORDS.search(text) or _TAIL_VERSION_RE.search(text))


def _trailing_bracket(s: str) -> re.Match[str] | None:
    """`_TRAIL_RE.search(s)`, in time linear in `s`. Searched as written, the pattern is retried from every
    position and each try runs to the end, which a peer's file name of a few thousand spaces or brackets
    turns into seconds. The match it would find opens at the first bracket after the last closing one
    before the end, with any spaces in front of it; only that one position is tried."""
    end = len(s.rstrip())
    if not end or s[end - 1] not in ")]":
        return None
    close = end - 1
    after = max(s.rfind(")", 0, close), s.rfind("]", 0, close)) + 1
    opens = [i for i in (s.find("(", after, close), s.find("[", after, close)) if i >= 0]
    if not opens:
        return None
    start = min(opens)
    while start and s[start - 1].isspace():
        start -= 1
    return _TRAIL_RE.match(s, start)


def _trailing_dash_version(s: str) -> re.Match[str] | None:
    """`_DASH_VERSION_RE.search(s)`, in time linear in `s` (see `_trailing_bracket`): the only dash it can
    match is the last one, so only the start of the spaces in front of that one is tried."""
    dash = max(s.rfind(c) for c in "-–—")
    start = dash
    while start > 0 and s[start - 1].isspace():
        start -= 1
    return _DASH_VERSION_RE.match(s, start) if start < dash else None


def parse_version(title: str) -> tuple[str, str | None]:
    t = title.strip()
    m = _trailing_bracket(t)
    # "(feat. Lil Flip)", "(feat. Club Dogo)" credit someone; they are not a flip or a club mix
    if m and _is_version(m.group(1)) and not _FEAT_RE.match(m.group(1).strip()):
        return t[: m.start()].strip(), m.group(1).strip()
    m = _trailing_dash_version(t)
    if m and _is_version(m.group(1)):
        return t[: m.start()].strip(), m.group(1).strip()
    return t, None


def _keeps_version(inner: str) -> bool:
    return _is_version(inner) or bool(_FEAT_RE.search(inner))


def _drop_catno(m: re.Match[str]) -> str:
    """A catalogue number, unless it is a version glued to digits: "(VIP2019)", "(RMX 2023)", "(ADE2019)"."""
    inner = re.sub(r"(?<=[A-Za-z])(?=\d)", " ", m.group(1))
    keep = _keeps_version(inner) or re.search(r"(?i)\brmx\b", inner) or re.search(r"\b(19|20)\d\d\b", inner)
    return m.group(0) if keep else " "


def _genre_words(text: str) -> list[str]:
    """The words of a genre's name, the ones written apart joined: "Old School", "Hi-NRG", "90's"."""
    t = re.sub(r"\bold[\s-]*school\b", "oldschool", text.lower())
    t = re.sub(r"\bhi[\s-]*nrg\b", "hinrg", t)
    return re.findall(r"[a-z0-9]+", re.sub(r"\b(\d0)'s\b", r"\1s", t))


def _is_genre_word(w: str) -> bool:
    return w in _GENRES or bool(re.fullmatch(r"(?:19)?\d0s", w))  # "90s", "1980s"


def _is_genre(text: str) -> bool:
    words = _genre_words(text)
    return bool(words) and all(_is_genre_word(w) or w in _GENRE_MODIFIERS for w in words) \
        and any(_is_genre_word(w) for w in words)


def _is_label_name(part: str) -> bool:
    """A label's or a promo channel's name before "| Artist - Title": a known one ("Ninja Tune", "Selected."),
    or a genre's name and a channel word ("Trap City", "Chill Nation", "Deep House Nation"; "Sin City" is a
    song). "NEW" only in capitals, since "New Rules" is a song."""
    if _LABEL_NAME_RE.fullmatch(part.strip()) or re.fullmatch(r"\s*NEW!*\s*", part):
        return True
    words = _genre_words(part)
    return len(words) >= 2 and words[-1] in _CHANNEL_WORDS \
        and all(_is_genre_word(w) or w in _GENRE_MODIFIERS for w in words[:-1])


def _thin_bracket(m: re.Match[str]) -> str:
    """A bracket with a noise word in it, less the noise: its version or feature credit if it has one, else
    nothing. A bracket without one is left whole."""
    inner = m.group(1)
    if not _STRONG_NOISE_RE.search(inner):
        return m.group(0)
    rest = _DANGLING_RE.sub("", _NOISE_PHRASE_RE.sub(" ", inner))
    rest = " ".join(rest.split())
    if rest and _keeps_version(rest):
        return f" {m.group(0)[0]}{rest}{m.group(0)[-1]} "
    return " "


def _reads_artist_title(s: str) -> bool:
    """A dash with more than a version after it: "A - T (Remix) [Label]", "A - T - Extended Mix", not
    "T - Extended Mix" nor "Gangnam Style - Live"."""
    artist, rest = _split_artist_title(s.strip(" :-–—"))
    return artist is not None and (_split_artist_title(rest)[0] is not None or not _is_version(rest)
                                   or bool(re.search(r"[\[(]", rest)))


def _strip_genre_lead(s: str) -> str:
    """Drop leading genre tags, only before an "Artist - Title": "(Disco) Inferno", "House: Track" and
    "Psy: Gangnam Style - Live" are titles. ("Genre |" is `_pipe_parts`'.)"""
    while (m := _GENRE_LEAD_RE.match(s)) and _is_genre(m.group(1) or m.group(2)) and _reads_artist_title(s[m.end():]):
        s = s[m.end():]
    return s


def _name_key(s: str) -> str:
    return re.sub(r"(?:vevo|official)$", "", re.sub(r"\W|_", "", _channel(s).lower()))


def _same_name(a: str, b: str) -> bool:
    """A name and a channel's: "Ed Sheeran" is "EdSheeranVEVO"'s and "Ed Sheeran - Topic"'s."""
    return bool(_name_key(a)) and _name_key(a) == _name_key(b)


def _channels_series(part: str, channel: str) -> bool:
    """A part named after the channel: "Tomorrowland 2024" [Tomorrowland], "HÖR" [HÖR BERLIN]."""
    a, b = _name_key(part), _name_key(channel)
    return min(len(a), len(b)) >= 3 and (a.startswith(b) or b.startswith(a))


class _PipeRead(NamedTuple):
    text: str          # the part of the title that holds the track, cleaned (or "Artist - Song" made of two)
    others: list[str]  # the other readings its "|" makes as likely, in that form
    raw: str           # that part before cleanup, for `_read`'s fallback
    swapped: str | None = None  # the least likely reading, after even a collaboration's first name


def _is_artist_channel(channel: str) -> bool:
    """A channel that is an artist's own whatever its name: "DuaLipaVEVO", "Queen Official"."""
    return bool(re.search(r"(?:vevo|official)$", re.sub(r"\W|_", "", channel.lower())))


def _tagged_name(raw: str) -> bool:
    """A part that is a name and a re-upload or official-video tag: "Dua Lipa - Official Video"."""
    name, rest = _split_artist_title(raw.strip())
    return name is not None and bool(_SUFFIX_TAGS_RE.fullmatch(rest))


def _owners_part(owner: str, raw: str, part: str, channel: str) -> _PipeRead:
    """The part left beside the channel's own name, on what is likely the artist's channel: "Dua Lipa |
    Houdini" [DuaLipaVEVO]. The name is the artist, unless what is left reads "Artist - Title" itself and the
    channel may as well be a promo channel's: "LOST IN RAVE | Artist - Track" [LOST IN RAVE]."""
    if not _reads_artist_title(part):
        return _PipeRead(f"{owner} - {part}", [], raw)
    song, rest = _split_artist_title(part)
    owned = f"{owner} - {song}"
    raw_rest = _split_artist_title(raw.strip())[1]
    if _SUFFIX_TAGS_RE.fullmatch(raw_rest) or _SUFFIX_TAGS_RE.fullmatch(rest) or _is_artist_channel(channel):
        # "Taylor Swift | Anti-Hero - Vevo LIFT", "Ado | うっせぇわ - MV", "Pink Floyd | Comfortably Numb - Pulse"
        return _PipeRead(owned, [part], raw)
    if _LABEL_PART_RE.search(owner) or _is_label_name(owner) or parse_version(part)[1]:
        return _PipeRead(part, [], raw)  # a label's channel, or a release upload: "Proximity | A - T (Remix)"
    return _PipeRead(part, [owned], raw)


def _pipe_parts(s: str, channel: str) -> _PipeRead:
    """The part of a `|`-separated title that holds the track, and the other readings of the title that its
    "|" makes as likely."""
    s = _PREMIERE_PREFIX_RE.sub("", s)  # before the "|" cut, which would take "TB Premiere | A - T" whole
    parts = s.split("|")
    if len(parts) == 1:
        return _PipeRead(_scrub(s, channel), [], s)
    # "Title | Official Audio", but "FREE DOWNLOAD | A - T" keeps its second part, and so does the channel's
    # own name ("Some Channel | A - T") and a bare genre before an "Artist - Title" ("HARD TECHNO | A - T",
    # where "Jungle | Fred again.." is a song)
    scrubbed = [(p, _scrub(p, channel)) for p in parts]
    keep = [(p, c) for p, c in scrubbed if re.search(r"\w", c) and not _same_name(c, channel) and not _is_genre(c)]
    dashed = [(p, c) for p, c in keep[1:] if _reads_artist_title(c)]
    if not keep or (_split_artist_title(keep[0][1])[0] is None and len(dashed) != 1):
        keep = [(p, c) for p, c in scrubbed if re.search(r"\w", c) and not _same_name(c, channel)]
        dashed = [(p, c) for p, c in keep[1:] if _reads_artist_title(c)]
    if not keep:
        raw = next((p for p in parts if re.search(r"\w", _NOISE_RE.sub(" ", p))), parts[0])
        return _PipeRead(_scrub(raw, channel), [], raw)
    first_raw, first = keep[0]
    # the channel's own name beside the track, and nothing else: the artist's, as likely as not
    owner = next((c for _, c in scrubbed if re.search(r"\w", c) and _same_name(c, channel)), None)
    if owner and len(keep) == 1:
        return _owners_part(owner, first_raw, first, channel)
    # "Label | A - T" or "Song | Artist - Album": the one later part that reads "Artist - Title", if any
    if _split_artist_title(first)[0] is not None or len(dashed) > 1:
        return _PipeRead(first, [], first_raw)
    if not dashed:
        # "Houdini | Dua Lipa - Official Video": cleanup took the whole tag after the artist
        tagged = [c for p, c in keep[1:] if _tagged_name(p)]
        if len(tagged) == 1 and _split_artist_title(tagged[0])[0] is None and len(keep) == 2:
            return _PipeRead(f"{tagged[0]} - {first}", [f"{first} - {tagged[0]}"], first_raw)
        return _PipeRead(first, [], first_raw)
    raw, part = dashed[0]
    artist, rest = _split_artist_title(part)
    song = f"{artist} - {first}"
    raw_rest = _split_artist_title(raw.strip())[1]
    if _same_name(artist or "", channel):
        # the artist's own channel: "Perfect | Ed Sheeran - Acoustic" [Ed Sheeran]
        return _PipeRead(song, [], first_raw)
    if _same_name(raw_rest, channel) or _SUFFIX_TAGS_RE.fullmatch(raw_rest) or _SUFFIX_TAGS_RE.fullmatch(rest):
        # a lyric, cover or re-upload tag after the dash: "Perfect | Ed Sheeran - Letra", and the other way
        # round as often, "Bad Bunny | Tití Me Preguntó - Video Oficial"
        return _PipeRead(song, [f"{first} - {artist}"], first_raw)
    if _LABEL_PART_RE.search(first) or _is_label_name(first) or _channels_series(first, channel) \
            or _FREE_DL_RE.search(raw) or parse_version(part)[1]:
        # a label's or a series' name first, or a release upload: "Label | A - T (Extended Mix)"
        return _PipeRead(part, [song], raw)
    # "Blinding Lights | The Weeknd - After Hours", as likely as "Label | A - T" and, the other way round,
    # "Pink Floyd | Comfortably Numb - Pulse"
    return _PipeRead(song, [part], first_raw, f"{first} - {artist}")


def _strip_noise(s: str, channel: str = "") -> str:
    return _pipe_parts(s, channel).text


def _scrub(s: str, channel: str) -> str:
    """One `|`-part of a title with the upload junk taken out."""
    def drop_label(m: re.Match[str]) -> str:
        inner = m.group(2)
        if _keeps_version(inner) or (m.group(3) and m.group(1) == "(" and inner.strip().lower() != channel):
            return m.group(0)
        return " "

    s = _UNRELEASED_RE.sub(" ", s)
    s = _NOISE_BRACKET_RE.sub(" ", s)
    s = _MIXED_BRACKET_RE.sub(_thin_bracket, s)
    prev = None
    while prev != s:
        prev = s
        s = _NOISE_RE.sub(" ", s)
    s = _CATNO_TAG_RE.sub(_drop_catno, s)
    s = _LABEL_TAG_RE.sub(drop_label, s)
    s = _FILE_EXT_RE.sub("", s)
    s = re.sub(r"(?<!\S)\*+(?!\S)", " ", s)  # what "*PREMIERE*" leaves; "*NSYNC" keeps its star
    s = re.sub(r"(?:\s+[-–—])+(?=\s)", " -", s)  # "A - T - * - Extended Mix" left "T - - Extended Mix"
    s = re.sub(r"\(\s*\)|\[\s*\]|【\s*】", "", s)
    s = _strip_genre_lead(" ".join(s.split()))  # last, so "[FREE DL] [TECHNO] A - T" loses both
    return s.strip(" -–—").lstrip(":| -–—")  # and the ":" of "FREE DL: A - T"


def _split_artist_title(s: str) -> tuple[str | None, str]:
    """Artist and title around the first ` - ` that is not inside brackets. `Granada (Remix - 98)` is one
    title with a version in it, not artist `Granada (Remix` and title `98)` (issue #66)."""
    depth = 0
    for m in _SPLIT_TOKENS.finditer(s):
        tok = m.group(0)
        if tok in ("(", "["):
            depth += 1
        elif tok in (")", "]"):
            depth = max(depth - 1, 0)
        elif depth == 0:
            return s[: m.start()].strip(), s[m.end():].strip()
    return None, s.strip()


def parse_text(raw: str) -> Query:
    artist, rest = _split_artist_title(raw.strip())
    if artist is None:
        return Query(raw=raw.strip())
    title, version = parse_version(rest)
    return Query(raw=raw.strip(), artist=artist, title=title, version=version)


def _channel(uploader: str | None) -> str:
    return re.sub(r"\s*-\s*Topic$", "", uploader or "").strip()


def _strip_label_tag(s: str, uploader: str | None) -> str:
    """Drop a trailing [Label Name] / (Channel Name) that is neither a version nor a feature credit."""
    m = _trailing_bracket(s)
    if not m:
        return s
    inner = m.group(1)
    channel = _channel(uploader).lower()
    if _keeps_version(inner):
        return s
    if inner.strip().lower() == channel or m.group(0).lstrip().startswith("[") or "records" in inner.lower():
        return s[: m.start()].strip()
    return s


def _clean(title: str, uploader: str | None) -> tuple[str, _PipeRead]:
    """The title as `parse_youtube_title` reads it -- whitespace collapsed and capped -- and how its "|"
    parts read with the upload junk taken out."""
    # One space per run and a cap far above YouTube's 100 characters: some of the patterns above are
    # quadratic or worse on long runs of spaces
    text = " ".join(title.split())[:300]
    pipe = _pipe_parts(text, _channel(uploader).lower())
    return text, pipe._replace(text=_strip_label_tag(pipe.text, uploader))


def _read(cleaned: str, text: str, title: str, uploader: str | None, duration_s: int | None,
          raw: str | None = None) -> Query:
    """One cleaned title read the way `parse_youtube_title` reads it: the first dash splits, the channel
    stands in for a missing artist, and `text` (the title before cleanup) is what is searched when cleanup
    leaves nothing. `raw` is the "|" part `cleaned` came from, before cleanup (the whole title if omitted)."""
    channel = _channel(uploader)
    artist, rest = _split_artist_title(cleaned)
    # within that part only: "As It Was | Harry Styles - Official Video" is no artist "As It Was | Harry Styles"
    raw_artist, raw_rest = _split_artist_title((raw or text).strip())
    if artist is None and raw_artist and re.search(r"\w", cleaned) \
            and not re.search(r"\w", _strip_noise(raw_rest, channel.lower())):
        # cleanup took the whole title side ("A - Free Dl", "A - .mp3"): keep the artist, search the title as is
        artist, rest = cleaned, raw_rest
    # "SGR053 - A - T", never "A - T" nor "UFO361 - T - Remix": the rest needs an artist of its own
    if artist and _CATNO_LEAD_RE.fullmatch(artist) and artist.lower() != channel.lower() \
            and _split_artist_title(parse_version(rest)[0])[0] is not None:
        artist, rest = _split_artist_title(rest)
    if artist is None and uploader:
        artist = channel or None
    t, version = parse_version(rest)
    if not re.search(r"\w", t):  # cleanup ate it all ("[FREE DL]", "Premiere:"): search for what was there
        t, version = (rest if re.search(r"\w", rest) or rest == raw_rest else text), None
    return Query(raw=title, artist=artist, title=t, version=version, duration_s=duration_s)


def parse_youtube_title(title: str, uploader: str | None = None, duration_s: int | None = None) -> Query:
    text, pipe = _clean(title, uploader)
    return _read(pipe.text, text, title, uploader, duration_s, pipe.raw)


MAX_READINGS = 4
_BRACKET_RE = re.compile(r"\s*[\[(]([^()\[\]]*)[\])]")
# "A x B", "A & B", "A vs B": the first name alone is what a catalogue files a collaboration under more often
# than not. Spaces on both sides, so "Malcolm X" and "AC/DC" stay whole.
_CREDIT_SPLIT_RE = re.compile(r"\s+(?:x|&|vs\.?)\s+", re.IGNORECASE)


def _segments(s: str) -> list[str]:
    """The cleaned title cut at every dash that is not inside brackets (see `_split_artist_title`)."""
    out, depth, start = [], 0, 0
    for m in _SPLIT_TOKENS.finditer(s):
        tok = m.group(0)
        if tok in ("(", "["):
            depth += 1
        elif tok in (")", "]"):
            depth = max(depth - 1, 0)
        elif depth == 0:
            out.append(s[start:m.start()].strip())
            start = m.end()
    out.append(s[start:].strip())
    return out


def _alternative_split(cleaned: str, title: str, uploader: str | None, duration_s: int | None) -> Query | None:
    """The other place the artist could be. With two dashes ("Label - Artist - Title") the first one is as
    likely a label, a blog or a mix series as an artist, so the last dash splits and what sits between is
    the artist. With none, the channel the baseline borrowed is as likely a label's as the artist's (a
    "- Topic" channel is YouTube's own and always the artist), so the title alone is the other reading."""
    segs = _segments(cleaned)
    version = None
    # "A - T - Extended Mix" is two segments and a version; "A - B - T (Extended Mix)" is three
    if len(segs) >= 3 and _VERSION_WORDS.search(segs[-1]) and not re.search(r"[\[(]", segs[-1]):
        version = segs.pop()
    if len(segs) >= 3:
        t, v = parse_version(segs[-1])
        artist = " - ".join(segs[1:-1])
        return Query(raw=title, artist=artist, title=t, version=version or v, duration_s=duration_s)
    if len(segs) == 1 and uploader and not re.search(r"-\s*Topic$", uploader, re.IGNORECASE):
        t, v = parse_version(cleaned)
        return Query(raw=title, artist=None, title=t, version=v, duration_s=duration_s)
    return None


def _reading_key(q: Query) -> tuple[frozenset[str], ...]:
    version = None if q.version and re.search(r"\boriginal\b", q.version, re.IGNORECASE) else q.version
    return tuple(frozenset(norm(part).split()) for part in (q.artist, q.title, version))


def interpretations(title: str, uploader: str | None = None, duration_s: int | None = None) -> list[Query]:
    """The plausible readings of a noisy title, most likely first, and never more than MAX_READINGS. The
    first is always `parse_youtube_title`'s, the query the pipeline searches with; the others are what the
    same words could also mean -- a leftover bracket that is a tag rather than part of the title, the artist
    after a label, the other way round a "Song | Artist - Album" or "Label | Artist - Title" reads, a
    collaboration under its first name. A title with only one sensible reading answers with just that one, which is the case for most."""
    text, pipe = _clean(title, uploader)
    cleaned = pipe.text
    baseline = _read(cleaned, text, title, uploader, duration_s, pipe.raw)
    readings = [baseline]
    debracketed = " ".join(_BRACKET_RE.sub(lambda m: m.group(0) if _keeps_version(m.group(1)) else " ",
                                           cleaned).split())
    if debracketed and debracketed != cleaned:
        readings.append(_read(debracketed, text, title, uploader, duration_s, pipe.raw))
    alt = _alternative_split(cleaned, title, uploader, duration_s)
    if alt is not None:
        readings.append(alt)
    # "X | A - Y" is "Label | A - Title" as often as "Title | A - Album": whichever was not read first
    for other in pipe.others:
        readings.append(_read(_strip_label_tag(other, uploader), text, title, uploader, duration_s, other))
    for r in list(readings):
        if r.artist and _CREDIT_SPLIT_RE.search(r.artist):
            first = _CREDIT_SPLIT_RE.split(r.artist, maxsplit=1)[0].strip()
            if first:
                readings.append(Query(raw=title, artist=first, title=r.title, version=r.version,
                                      duration_s=duration_s))
    if pipe.swapped is not None:
        readings.append(_read(pipe.swapped, text, title, uploader, duration_s, pipe.swapped))
    seen: set[tuple[frozenset[str], ...]] = set()
    out: list[Query] = []
    for r in readings:
        key = _reading_key(r)
        if key in seen or not re.search(r"\w", r.title or ""):
            continue
        seen.add(key)
        out.append(r)
    return out[:MAX_READINGS] if len(out) >= 2 else [baseline]
