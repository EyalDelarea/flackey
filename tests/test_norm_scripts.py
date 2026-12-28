"""`norm` keeps the letters of every script, and reads a Latin name exactly as it did before it did."""
import itertools
import re
import sqlite3
import unicodedata
from pathlib import Path

import pytest
from rapidfuzz import fuzz

from flackey.lossless import (
    LosslessFile,
    Reference,
    file_version,
    own_extended,
    rank_artist,
    rank_same_song,
    rank_version,
)
from flackey.match import decide
from flackey.models import Candidate, Query, latin_part, name_ratio, norm, norm_pair
from flackey.store import Store
from flackey.tag_lookup import Wanted, artist_matches, check_track
from flackey.version import agrees, split_version


def _norm_v088(s: str | None) -> str:
    """`norm` as v0.8.8 shipped it, frozen here to compare with."""
    s = re.sub(r"(?<=\w)\.(?=\w)", "", (s or "").lower())
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", s).split())


LATIN_ARTISTS = [
    "Beyoncé", "Björk", "Sigur Rós", "Mötley Crüe", "Røyksopp", "Ænima", "Zoë Wees", "Rosalía", "Jay-Z", "AC/DC",
    "P!nk", "Ke$ha", "deadmau5", "will.i.am", "S.U.N. Project", "L.S.D.", "t.A.T.u.", "Guns N’ Roses", "Guns N' Roses",
    "Antonín Dvořák", "Łona", "Şebnem Ferah", "İbrahim Tatlıses", "Straße", "Sơn Tùng M-TP", "Mỹ Tâm", "Đen Vâu",
    "Tiësto", "HÖR", "Kitsuné", "Fred again..", "Above & Beyond", "Simon & Garfunkel", "¥$", "!!!", "+/-", "µ-Ziq",
    "M83", "2Pac", "*NSYNC", "Hawaiʻi", "Mr. Oizo", "Infected Mushroom", "ﬁeld", "Nº 1", "Ǆ", "ŉ", "K-391",
]
LATIN_TITLES = [
    "Déjà Vu", "Señorita", "Voilà", "L’Été", "Don't Stop", "Donʼt Stop", "Café del Mar", "99 Luftballons", "Pt. 2",
    "Part Ⅱ", "X²", "½ Life", "Love™", "Up/Down", "What?", "(I Can’t Get No) Satisfaction", "1.5", "12'' Mix", "4:44",
    "Hello… Goodbye", "Rock–Paper—Scissors", "“Heroes”", "❤️ Machine", "1️⃣ Night", "Tití Me Preguntó", "N.Y.C.", "___",
    "", "tab\tand\u00a0nbsp", "zero\u200bwidth", "Âme", "Ça Va", "naïve", "coöperate", "ℓove", "∆", "S．U．N",
]
LATIN_VERSIONS = ["", " (Original Mix)", " (Extended Mix)", " [Remastered 2024]", " - Radio Edit", " (feat. Zoë)",
                  " ft. Beyoncé", " (Tiësto Remix)", " (Kölsch's 12\" Dub)", " vs. Röyksopp"]


def test_latin_names_read_exactly_as_before():
    checked = 0
    for artist, title, version in itertools.product(LATIN_ARTISTS, LATIN_TITLES, LATIN_VERSIONS):
        name = f"{artist} - {title}{version}"
        upper = name.upper().replace("\u039c", "µ")      # Python's capital of the micro sign is a Greek letter
        for form in (name, upper, unicodedata.normalize("NFD", name)):
            assert norm(form) == _norm_v088(form), form
            checked += 1
    assert checked > 40_000


def test_every_latin_letter_symbol_and_punctuation_mark_reads_as_before():
    """Every character that is no letter, digit or vowel sign of another script, inside a Latin word."""
    latin = [c for c in map(chr, range(0x110000))
             if ord(c) < 0x370 or "LATIN" in unicodedata.name(c, "")
             or unicodedata.category(c)[0] in "PSZC" or unicodedata.category(c) in ("No", "Mn", "Mc", "Me")]
    latin = [c for c in latin if not "\ud800" <= c <= "\udfff" and not 0xFF00 <= ord(c) <= 0xFFEF]
    assert len(latin) > 10_000
    for c in latin:
        for text in (f"ab{c}cd", f"a.{c}.é{c}1"):
            assert norm(text) == _norm_v088(text), (hex(ord(c)), text)


@pytest.mark.parametrize("name,expected", [
    ("שלום", "שלום"), ("Кино", "кино"), ("Βαγγέλης", "βαγγέλης"), ("音楽", "音楽"), ("서울", "서울"),
    ("أغنية ١٢", "أغنية ١٢"), ("เพลง", "เพลง"), ("हिन्दी", "हिन्दी"), ("ラブ・ストーリー", "ラブ ストーリー"),
    ("二〇二四", "二〇二四"), ('צה"ל', "צה ל"), ("צה״ל", "צה ל"), ("עומר אדם - Tel Aviv (Remix)", "עומר אדם tel aviv remix"),
    ("Beyoncé & Кино", "beyonc кино"), ("ＡＢＣ　１", "abc 1"),
])
def test_other_scripts_keep_their_letters(name, expected):
    assert norm(name) == expected
    assert norm(norm(name)) == norm(name)


@pytest.mark.parametrize("a,b", [
    ("שלום", "אהבה"), ("Группа крови", "Звезда по имени Солнце"), ("夜", "朝"), ("かき", "がき"), ("की", "का"),
    ("二〇", "二一"), ("שיר אהבה (Remix)", "שיר פרידה (Remix)"), ("سلام", "حب"), ("١", "٢"),
    # The same letters under different vowel points can be two words, so they are two titles
    ("סֵפֶר", "סַפָּר"), ("סֵפֶר", "ספר"),
])
def test_different_names_stay_different(a, b):
    assert norm(a) != norm(b)


@pytest.mark.parametrize("name", ["Чайковский", "Ёлка", "ガール", "서울", "Βαγγέλης", "שָׁלוֹם", "й.к", "Beyoncé й"])
def test_a_name_reads_the_same_however_its_accents_are_stored(name):
    """macOS hands out file names with the marks apart from their letters."""
    if "Beyonc" in name:       # the Latin half keeps its old reading, which does tell the two apart
        name = name.removeprefix("Beyoncé ")
    assert norm(unicodedata.normalize("NFD", name)) == norm(unicodedata.normalize("NFC", name))


def _add(store: Store, artist: str, title: str, mix: str = "Original Mix") -> int:
    return store.add_track(path=Path(f"/lib/{artist}-{title}-{mix}.wav"), fmt="wav", bitrate_kbps=1411, cutoff_hz=22050,
                           file_size=1, artist=artist, title=title, mix_name=mix, duration_s=200, isrc=None,
                           catalog_track_id=None, request_id=None)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "t.db")


def test_another_hebrew_track_is_not_already_in_the_library(store: Store):
    tid = _add(store, "עומר אדם", "תל אביב")
    assert store.find_track_by_meta("עומר אדם", "מהפכה של שמחה", "Original Mix", 200) is None
    assert store.find_track_by_meta("אייל גולן", "תל אביב", "Original Mix", 200) is None
    assert store.find_tracks_by_title("עומר אדם", "מהפכה של שמחה") == []
    assert store.find_track_by_meta("עומר אדם", "תל אביב", "Original Mix", 200).id == tid


def test_library_search_in_another_script_finds_only_what_it_names(store: Store):
    hebrew = _add(store, "עומר אדם", "תל אביב")
    russian = _add(store, "Кино", "Группа крови")
    _add(store, "Goasia", "Love & Peace")
    assert [t.id for t in store.list_tracks(search="אביב")] == [hebrew]
    assert [t.id for t in store.list_tracks(search="ГРУППА")] == [russian]
    assert store.list_tracks(search="שלום") == []


def test_searching_for_only_signs_does_not_list_the_whole_library(store: Store):
    asks = _add(store, "Goasia", "Who?")
    _add(store, "Goasia", "Love & Peace")
    assert [t.id for t in store.list_tracks(search="?")] == [asks]
    assert store.list_tracks(search="%") == []
    assert len(store.list_tracks(search="  ")) == 2


def test_stored_keys_are_rebuilt_at_every_start_and_nothing_else_changes(tmp_path: Path):
    db = tmp_path / "t.db"
    s = Store(db)
    _add(s, "עומר אדם", "תל אביב")
    _add(s, "Björk", "Jóga")
    s.conn.close()

    def dump() -> tuple[list, list]:
        c = sqlite3.connect(db)
        rows = c.execute("SELECT * FROM tracks ORDER BY id").fetchall()
        schema = c.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        c.close()
        return rows, schema

    new = dump()
    # as v0.8.8 leaves the table, after a downgrade as before an upgrade
    c = sqlite3.connect(db)
    for i, a, t, m in c.execute("SELECT id, artist, title, mix_name FROM tracks").fetchall():
        c.execute("UPDATE tracks SET artist_norm=?, title_norm=?, mix_norm=? WHERE id=?",
                  (_norm_v088(a), _norm_v088(t), _norm_v088(m), i))
    c.commit()
    c.close()
    old = dump()
    assert old != new
    for _ in range(2):
        Store(db).conn.close()
        assert dump() == new


def test_a_hebrew_request_takes_its_own_track_and_not_another():
    def cand(title: str, rank: int) -> Candidate:
        return Candidate(source="deezer_bot", source_ref=str(rank), rank=rank, title=title, artist="עומר אדם",
                         duration_s=200, deezer_id=rank)
    q = Query(raw="עומר אדם - תל אביב", artist="עומר אדם", title="תל אביב", duration_s=200)
    d = decide(q, [cand("מהפכה של שמחה", 1), cand("תל אביב", 2)], None)
    assert d.auto and d.chosen.rank == 2


def test_a_peers_hebrew_file_is_ranked_by_its_title():
    ref = Reference("עומר אדם", "תל אביב", None, 200)

    def file(name: str) -> LosslessFile:
        return LosslessFile(provider="soulseek", username="p", path=f"Music\\{name}", size=30_000_000, extension="flac", length_s=200,
                            bitrate_kbps=None, sample_rate=None, bit_depth=None, has_free_slot=True,
                            upload_speed_bps=0, queue_length=0)
    assert rank_same_song(file("עומר אדם - תל אביב.flac"), ref) == 0
    assert rank_same_song(file("עומר אדם - מהפכה של שמחה.flac"), ref) == 1


def test_a_version_named_in_another_script_is_not_the_original():
    assert not split_version("גרסה אקוסטית").is_original
    assert split_version("Original Mix").is_original


# ---- names that mix Latin with another script: what v0.8.8 read off their Latin half still holds --------

@pytest.mark.parametrize("name", ["Good Day (좋은 날)", "Loveשיר", "KoЯn", "第2章 Part 2", "Omer Adam עומר אדם", "ДДТ2000"])
def test_the_latin_half_of_a_mixed_name_reads_as_before(name):
    assert latin_part(norm(name)) == _norm_v088(name)


def _file(name: str, folder: str = "Music") -> LosslessFile:
    return LosslessFile(provider="soulseek", username="p", path=f"{folder}\\{name}", size=30_000_000, extension="flac",
                        length_s=200, bitrate_kbps=None, sample_rate=None, bit_depth=None, has_free_slot=True,
                        upload_speed_bps=0, queue_length=0)


@pytest.mark.parametrize("title,name", [
    ("Good Day", "IU - Good Day (좋은 날) (Extended Mix).flac"),
    ("Good Day (좋은 날)", "IU - Good Day (Extended Mix).flac"),
    ("Good Day (좋은 날)", "IU - Good Day (좋은날) (Extended Mix).flac"),
    ("Good Day (좋은 날)", "IU - Good Day (良い日) (Extended Mix).flac"),
])
def test_a_translated_title_does_not_hide_the_extended_mix(title, name):
    assert own_extended(_file(name), Reference("IU", title, None, 200))


@pytest.mark.parametrize("title,name", [
    ("좋은 날", "IU - 너랑 나 (Extended Mix).flac"),
    ("Love (좋은 날)", "IU - Love (너랑 나) (Extended Mix).flac"),
    ("Good Day", "IU - Good Day (Дани Extended Remix).flac"),
])
def test_an_extended_mix_of_something_else_is_still_refused(title, name):
    assert not own_extended(_file(name), Reference("IU", title, None, 200))


def test_a_translated_title_makes_no_version_of_a_file():
    ref = Reference("IU", "Good Day", None, 200)
    assert file_version(_file("IU - Good Day (좋은 날).flac"), ref).is_original
    assert file_version(_file("IU - Good Day (좋은 날) (Skazi Remix).flac"), ref).arrangement == "skazi remix"


def test_a_peers_file_with_one_of_the_two_names_ranks_as_before():
    ref = Reference("Omer Adam עומר אדם", "Tel Aviv תל אביב", "Skazi סקאזי Remix", 200)
    f = _file("Omer Adam - Tel Aviv (Skazi Remix).flac", "Omer Adam")
    assert (rank_same_song(f, ref), rank_version(f, ref), rank_artist(f, ref)) == (0, 0, 0)
    assert rank_version(f, Reference("Omer Adam", "Tel Aviv", "סקאזי Remix", 200)) == 1


def test_the_tag_lookup_knows_an_artist_by_the_latin_half():
    wanted = Wanted("Omer Adam עומר אדם", "Tel Aviv", "", 200)
    assert artist_matches(wanted, [{"name": "Omer Adam"}])
    assert artist_matches(wanted, [{"name": "Someone"}, {"name": "Omer Adam"}])
    assert not artist_matches(Wanted("עומר אדם", "x", "", 200), [{"name": "אייל גולן"}])


def test_the_library_does_not_take_a_name_with_more_in_it_for_the_same(store: Store):
    """"Omer Adam עומר אדם" is likely "Omer Adam", but "DJ עומר" is not "DJ": better downloaded twice than never."""
    _add(store, "DJ עומר", "Love")
    assert store.find_track_by_meta("DJ", "Love", "Original Mix", 200) is None


@pytest.mark.parametrize("a,b,same", [
    ("Skazi סקאזי Remix", "Skazi Extended Remix", True), ("סקאזי Remix", "Remix", False), ("Live 라이브", "Live", True),
    ("Extended Mix 확장", "Extended Mix", True), ("סקאזי Remix", "אבי Remix", False),
    ("DJ דני Remix", "DJ אבי Remix", False), ("Remix דני", "Remix אבי", False), ("דני Extended Mix", "Original Mix", False),
])
def test_a_version_named_in_two_scripts_is_told_by_its_latin_name(a, b, same):
    assert agrees(split_version(a), split_version(b)) is same


def test_a_translated_extended_mix_is_the_originals():
    assert own_extended(_file("IU - Good Day (Extended Mix 확장).flac"), Reference("IU", "Good Day", None, 200))


# ---- the Latin half alone names a track only when it holds a real word and the other side is all Latin ----

OTHER = ["סיפור", "עומר אדם", "תל אביב", "История", "Кирилл", "Группа крови", "좋은 날", "아이유", "너랑 나", "夜", "ラブ・ストーリー",
         "東京"]


def _held(artist: str, title: str, cand_artist: str, cand_title: str) -> bool:
    q = Query(raw=f"{artist} - {title}", artist=artist, title=title, duration_s=200)
    c = Candidate(source="deezer_bot", source_ref="1", artist=cand_artist, title=cand_title, duration_s=200)
    return not decide(q, [c], None).auto


@pytest.mark.parametrize("asked,found", [
    ("סיפור 2", "История 2"), ("סיפור 2", "2"), ("2", "סיפור 2"), ("סיפור 2", "סיפור 3"), ("סיפור 2", "סיפור"),
    ("שיר Remix", "Remix"), ("שיר Vol. 2", "История Vol. 2"), ("שיר pt2", "Pt2"), ("Love (שיר)", "Love (песня)"),
    ("Love ١", "Love"), ("第2章", "第3章"),
])
def test_another_track_by_the_same_artist_is_held(asked, found):
    assert _held("עומר אדם", asked, "עומר אדם", found)
    assert _held("Omer Adam", asked, "Omer Adam", found)


@pytest.mark.parametrize("form", ["{}", "{} 2", "DJ {}", "{} (Remix)", "{} feat. {}", "Vol. 1 {}"])
def test_no_two_names_in_other_scripts_are_taken_for_one(form):
    for a, b in itertools.product(OTHER, OTHER):
        x, y = form.replace("{}", a), form.replace("{}", b)
        if a == b:
            assert name_ratio(x, y) == 100
            if "Remix" not in form:            # a remix is asked for by its version
                assert not _held(x, x, y, y)
            continue
        assert name_ratio(x, y) == 0, (x, y)
        assert _held("Omer Adam", x, "Omer Adam", y) and _held(x, "Tel Aviv", y, "Tel Aviv")
        assert not artist_matches(Wanted(x, "t", "", 200), [{"name": y}])


def test_the_tag_lookup_refuses_a_name_that_shares_only_a_number_or_dj():
    def passes(artist: str, title: str, found_artist: str, found_title: str) -> bool:
        track = {"title": found_title, "duration": "3:20"}
        return check_track(Wanted(artist, title, "", 200), track, [{"name": found_artist}]).passed
    assert not passes("IU", "좋은 날 2", "IU", "夜 2")
    assert not passes("DJ עומר", "Love", "DJ Кирилл", "Love")
    assert not passes("DJ עומר", "Love", "DJ", "Love")
    assert passes("DJ עומר", "좋은 날 2", "DJ עומר", "좋은 날 2")
    assert passes("Omer Adam עומר אדם", "Good Day (좋은 날)", "Omer Adam", "Good Day")


def test_a_name_with_a_real_latin_half_is_still_picked():
    assert not _held("Omer Adam עומר אדם", "Good Day (좋은 날)", "Omer Adam", "Good Day")
    assert not _held("IU", "Good Day", "IU (아이유)", "Good Day (좋은 날)")
    assert not _held("IU 아이유", "Good Day (좋은 날)", "IU (아이유)", "Good Day (좋은날)")


def test_latin_names_score_as_before():
    names = LATIN_ARTISTS + LATIN_TITLES
    for a, b in itertools.product(names, names):
        x, y = _norm_v088(a), _norm_v088(b)
        assert norm_pair(a, b) == (x, y)
        for ratio in (fuzz.token_set_ratio, fuzz.token_sort_ratio, fuzz.ratio):
            assert name_ratio(a, b, ratio) == ratio(x, y)


def test_an_extended_mix_that_shares_only_a_number_is_refused():
    assert not own_extended(_file("IU - История 2 (Extended Mix).flac"), Reference("IU", "סיפור 2", None, 200))
