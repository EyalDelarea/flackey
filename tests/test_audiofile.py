"""A file is checked for what its first bytes say it is before ffmpeg, ffprobe or fpcalc reads it, and
those tools are then told which demuxer to use and which protocols they may open."""
import json
import struct
import subprocess
from pathlib import Path

import pytest

from flackey import audiofile, convert, fingerprint, verify
from flackey.audiofile import WrongFormat, demuxer, input_args, sniff

FLAC = b"fLaC\x00\x00\x00\x22" + b"\x00" * 64
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64
RF64 = b"RF64\xff\xff\xff\xffWAVEds64" + b"\x00" * 64
AIFF = b"FORM\x00\x00\x00\x40AIFFCOMM" + b"\x00" * 64
AIFC = b"FORM\x00\x00\x00\x40AIFCFVER" + b"\x00" * 64
MP3_SYNC = b"\xff\xfb\x90\x64" + b"\x00" * 64


def id3(body: bytes, size: int = 20, footer: bool = False) -> bytes:
    syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    tag = b"ID3\x04\x00" + bytes([0x10 if footer else 0]) + syncsafe + b"\x00" * size
    return tag + (b"3DI" + b"\x00" * 7 if footer else b"") + body


def put(tmp_path: Path, name: str, payload: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(payload)
    return p


@pytest.mark.parametrize(("payload", "fmt"), [
    (FLAC, "flac"), (WAV, "wav"), (RF64, "wav"), (AIFF, "aiff"), (AIFC, "aiff"), (MP3_SYNC, "mp3"),
    (id3(MP3_SYNC), "mp3"), (id3(FLAC), "flac"), (id3(FLAC, size=300, footer=True), "flac"),
    (b"\x1aE\xdf\xa3" + b"\x00" * 32, None), (b"", None), (b"not audio", None),
])
def test_sniff_names_the_container_from_its_first_bytes(tmp_path: Path, payload: bytes, fmt: str | None):
    assert sniff(put(tmp_path, "x.bin", payload)) == fmt


@pytest.mark.parametrize(("name", "payload", "fmt"), [
    ("a.flac", FLAC, "flac"), ("a.FLAC", FLAC, "flac"), ("a.wav", WAV, "wav"), ("a.aif", AIFF, "aiff"),
    ("a.aiff", AIFC, "aiff"), ("a.mp3", id3(MP3_SYNC), "mp3"),
])
def test_a_claimed_extension_whose_bytes_agree_gets_its_demuxer(tmp_path: Path, name: str, payload: bytes, fmt: str):
    assert demuxer(put(tmp_path, name, payload)) == fmt


@pytest.mark.parametrize(("name", "payload"), [
    ("a.flac", WAV), ("a.wav", FLAC), ("a.aiff", MP3_SYNC), ("a.mp3", AIFF), ("a.flac", b"not audio"),
    ("a.wav", b"#EXTM3U\n"), ("a.flac", b""),
])
def test_bytes_that_disagree_with_the_extension_are_refused(tmp_path: Path, name: str, payload: bytes):
    with pytest.raises(WrongFormat):
        demuxer(put(tmp_path, name, payload))


def test_an_extension_with_no_claim_is_left_to_the_tool(tmp_path: Path):
    """A YouTube reference arrives as webm, m4a or opus; nothing here forces a demuxer on those."""
    assert demuxer(put(tmp_path, "a.webm", b"\x1aE\xdf\xa3")) is None
    assert input_args(put(tmp_path, "a.m4a", b"....ftyp")) == ["-protocol_whitelist", "file,pipe"]


def test_input_args_force_the_demuxer_and_the_protocols(tmp_path: Path):
    assert input_args(put(tmp_path, "a.flac", FLAC)) == ["-protocol_whitelist", "file,pipe", "-f", "flac"]


class Ran:
    def __init__(self, stdout: bytes = b"") -> None:
        self.cmds: list[list[str]] = []
        self.stdout = stdout

    def __call__(self, cmd, **kw):
        self.cmds.append(list(cmd))
        # Only ffprobe's answer is canned; the fake ffmpeg prints nothing.
        out = self.stdout if not cmd[0].endswith("ffmpeg") else b""
        return subprocess.CompletedProcess(cmd, 0, out, b"")


def before_input(cmd: list[str], src: Path) -> list[str]:
    return cmd[:cmd.index(str(src))]


PROBE_JSON = json.dumps({"streams": [{"codec_type": "audio", "codec_name": "flac", "sample_rate": "44100",
                                      "bits_per_raw_sample": "16"}],
                         "format": {"duration": "60", "bit_rate": "900000"}}).encode()


def test_ffprobe_and_ffmpeg_in_verify_are_pinned_to_the_demuxer(tmp_path: Path, monkeypatch):
    src = put(tmp_path, "x.flac", FLAC)
    ran = Ran(PROBE_JSON)
    monkeypatch.setattr(verify, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(verify.subprocess, "run", ran)
    verify.probe(src)
    with pytest.raises(verify.VerifyError):      # the fake ffmpeg returns no samples
        verify.band_levels_db(src, duration_s=60)
    verify.spectrogram_png(src, tmp_path / "s.png", duration_s=60)
    assert len(ran.cmds) == 3
    for cmd in ran.cmds:
        head = before_input(cmd, src)
        assert head[-1] == "-i" or cmd[0].endswith("ffprobe")
        assert ["-protocol_whitelist", "file,pipe"] == head[head.index("-protocol_whitelist"):][:2]
        assert head[head.index("-f") + 1] == "flac"


def test_verify_refuses_a_mismatched_file_before_running_anything(tmp_path: Path, monkeypatch):
    ran = Ran(PROBE_JSON)
    monkeypatch.setattr(verify, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(verify.subprocess, "run", ran)
    with pytest.raises(verify.VerifyError, match="not a flac"):
        verify.verify(put(tmp_path, "x.flac", WAV), tmp_path)
    assert ran.cmds == []


M4A = b"\x00\x00\x00\x20ftypM4A \x00\x00\x02\x00" + b"\x00" * 64
OGG = b"OggS\x00\x02" + b"\x00" * 22 + b"\x7fFLAC" + b"\x00" * 64


@pytest.mark.parametrize(("payload", "said"), [(MP3_SYNC, "it is mp3"), (M4A, "not a flac"), (OGG, "not a flac")])
def test_any_other_bytes_under_the_flac_name_are_a_disguise(tmp_path: Path, monkeypatch, payload: bytes, said: str):
    """Not only an MP3: an AAC or an Ogg-wrapped FLAC called .flac is just as much not what the peer said.
    The worker files a disguise under `verify_failed` and moves on; filed under `damaged` it would be
    fetched again every six hours for three days (issue #97)."""
    monkeypatch.setattr(verify, "tool_path", lambda name: f"/bin/{name}")
    with pytest.raises(verify.Disguised, match=said):
        verify.probe(put(tmp_path, "x.flac", payload))


# Named ids: pytest puts the test id in an environment variable, and Windows refuses one longer than 32,767
# characters -- which the 70 KB of zero bytes, spelled out, is.
@pytest.mark.parametrize("payload", [b"", b"fLaC\x00", b"not audio", b"\x00" * 70_000],
                         ids=["empty", "shorter-than-a-header", "short-text", "all-zero-bytes"])
def test_a_file_with_nothing_in_it_is_damage_not_a_disguise(tmp_path: Path, monkeypatch, payload: bytes):
    """Empty, shorter than any header, or all zero bytes: nothing arrived to be disguised. A truncated real
    FLAC is not here -- it keeps its header and probes as FLAC."""
    monkeypatch.setattr(verify, "tool_path", lambda name: f"/bin/{name}")
    with pytest.raises(verify.VerifyError) as e:
        verify.probe(put(tmp_path, "y.flac", payload))
    assert not isinstance(e.value, verify.Disguised | verify.ToolMissing)


@pytest.mark.parametrize("name", ["x.bin", "x.m4a", "x"])
def test_verify_refuses_an_extension_that_claims_no_format_without_running_anything(tmp_path: Path, monkeypatch,
                                                                                    name: str):
    """Only reference audio (probed by `reference.py`, never verified) keeps the tools' own probing; a
    file offered for filing must name a format its bytes can be checked against."""
    ran = Ran(PROBE_JSON)
    monkeypatch.setattr(verify, "tool_path", lambda tool: f"/bin/{tool}")
    monkeypatch.setattr(verify.subprocess, "run", ran)
    v = verify.verify(put(tmp_path, name, FLAC), tmp_path)
    assert not v.passed and "unsupported" in v.reason and v.spectrogram_path is None
    assert ran.cmds == []


def test_convert_pins_the_demuxer_and_refuses_a_mismatch(tmp_path: Path, monkeypatch):
    ran = Ran()
    monkeypatch.setattr(convert, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(convert.subprocess, "run", ran)
    with pytest.raises(convert.ConvertError, match="not a wav"):
        convert.to_format(put(tmp_path, "x.wav", FLAC), "aiff", 16)
    assert ran.cmds == []
    src = put(tmp_path, "y.wav", WAV)
    with pytest.raises(convert.ConvertError):    # the fake ffmpeg writes no file
        convert.to_format(src, "aiff", 16)
    head = before_input(ran.cmds[0], src)
    assert head[-1] == "-i" and head[head.index("-f") + 1] == "wav"
    assert head[head.index("-protocol_whitelist") + 1] == "file,pipe"


def test_fpcalc_is_told_the_format_and_refuses_a_mismatch(tmp_path: Path, monkeypatch):
    ran = Ran(json.dumps({"fingerprint": [1, 2, 3]}).encode())
    monkeypatch.setattr(fingerprint, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(fingerprint.subprocess, "run", ran)
    with pytest.raises(fingerprint.FingerprintError, match="not a flac"):
        fingerprint.fingerprint(put(tmp_path, "x.flac", AIFF))
    assert ran.cmds == []
    src = put(tmp_path, "y.aiff", AIFF)
    assert fingerprint.fingerprint(src) == [1, 2, 3]
    assert before_input(ran.cmds[0], src)[-2:] == ["-format", "aiff"]


def test_the_fingerprint_trim_pins_the_demuxer(tmp_path: Path, monkeypatch):
    def run(cmd, **kw):
        ran.cmds.append(list(cmd))
        if cmd[0].endswith("ffmpeg"):
            Path(cmd[-1]).write_bytes(WAV)       # what ffmpeg would write: a wav
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"fingerprint": [7]}).encode(), b"")

    ran = Ran()
    monkeypatch.setattr(fingerprint, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(fingerprint.subprocess, "run", run)
    src = put(tmp_path, "y.mp3", id3(MP3_SYNC))
    assert fingerprint.fingerprint(src, 10, 30) == [7]
    trim, calc = ran.cmds
    head = before_input(trim, src)
    assert head[-1] == "-i" and head[head.index("-f") + 1] == "mp3"
    assert head[head.index("-protocol_whitelist") + 1] == "file,pipe"
    assert calc[-3:-1] == ["-format", "wav"]


def test_the_module_reads_only_the_head(tmp_path: Path):
    """A multi-gigabyte file is sniffed from its first bytes, not read whole."""
    big = put(tmp_path, "x.flac", FLAC + b"\x00" * (audiofile.HEAD_BYTES * 4))
    assert demuxer(big) == "flac"


def test_convert_bounds_the_output_and_refuses_one_that_hit_the_bound(tmp_path: Path, monkeypatch):
    """ffmpeg exits 0 when `-fs` cuts it short, so reaching the ceiling counts as a failure, not a file."""
    written = {"bytes": 10}

    def run(cmd, **kw):
        ran.cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"\x00" * written["bytes"])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    ran = Ran()
    monkeypatch.setattr(convert, "tool_path", lambda name: f"/bin/{name}")
    monkeypatch.setattr(convert.subprocess, "run", run)
    monkeypatch.setattr(convert, "MAX_OUTPUT_BYTES", 100)
    src = put(tmp_path, "y.wav", WAV)
    out = convert.to_format(src, "aiff", 16)
    tail = ran.cmds[0][ran.cmds[0].index(str(src)) + 1:]
    assert tail[tail.index("-t") + 1] == str(convert.MAX_OUTPUT_S)
    assert tail[tail.index("-fs") + 1] == "100"
    out.unlink()
    written["bytes"] = 100
    with pytest.raises(convert.ConvertError, match="limit"):
        convert.to_format(src, "aiff", 16)
    assert not out.exists()


def _riff(chunks: bytes, little: bool = True) -> bytes:
    if little:
        fmt = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 2, 44100, 44100 * 4, 4, 16)
        return b"RIFF" + struct.pack("<I", 4 + len(fmt) + len(chunks)) + b"WAVE" + fmt + chunks
    comm = b"COMM" + struct.pack(">IhIh", 18, 2, 441, 16) + b"\x40\x0e\xac\x44" + b"\x00" * 6
    return b"FORM" + struct.pack(">I", 4 + len(comm) + len(chunks)) + b"AIFF" + comm + chunks


def _flood(n: int, little: bool = True) -> bytes:
    empty = b"JUNK\x00\x00\x00\x00"           # a zero size reads the same either way round
    data = b"data" + struct.pack("<I", 400) + b"\x01" * 400 if little else (
        b"SSND" + struct.pack(">I", 408) + b"\x00" * 8 + b"\x01" * 400)
    return _riff(empty * n + data, little)


@pytest.mark.parametrize(("name", "little"), [("x.wav", True), ("x.aiff", False)])
def test_a_flood_of_empty_chunks_is_not_a_valid_file_and_costs_nothing_to_refuse(tmp_path: Path, name, little):
    """A peer's WAV or AIFF stuffed with ~200k empty chunks ahead of a small real one. A real file has a
    handful; the parser behind the tags and the container facts holds every chunk in memory. Each way in
    refuses it as a malformed file before that parser runs, in bounded time and memory."""
    import time
    import tracemalloc

    from flackey import evidence, tag
    src = put(tmp_path, name, _flood(200_000, little))
    fmt = "wav" if little else "aiff"
    tracemalloc.start()
    start = time.perf_counter()
    try:
        with pytest.raises(WrongFormat, match=f"not a valid {fmt} file"):
            demuxer(src)
        facts = evidence.container_facts(src, fmt)
        with pytest.raises(tag.TagError):
            tag.read_tags(src)
        assert tag.tags_as_arrived(src) == {}
        with pytest.raises(tag.TagError):
            tag._read_wav_info(src) if little else tag._id3_tags(src)
        elapsed = time.perf_counter() - start
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "unreadable" in facts and "expected_samples" not in facts
    assert elapsed < 5 and peak < 8 * 1024 * 1024


@pytest.mark.parametrize(("name", "little"), [("x.wav", True), ("x.aiff", False)])
def test_a_few_extra_chunks_are_still_a_file(tmp_path: Path, name, little):
    assert demuxer(put(tmp_path, name, _flood(50, little))) == ("wav" if little else "aiff")


def _flac(*blocks: tuple[int, bytes]) -> bytes:
    """"fLaC", then each (type, payload) as a metadata block, the last one flagged as last."""
    out = b"fLaC"
    for i, (kind, payload) in enumerate(blocks):
        last = 0x80 if i == len(blocks) - 1 else 0
        out += bytes([last | kind]) + len(payload).to_bytes(3, "big") + payload
    return out


STREAMINFO = (0, struct.pack(">HH", 4096, 4096) + b"\x00" * 6 + bytes.fromhex("0ac442f0") + b"\x00\x01\x00\x00"
              + b"\x00" * 16)


def test_flac_metadata_past_the_bound_is_not_a_valid_file(tmp_path: Path, monkeypatch):
    """Tags and pictures sit ahead of the audio and are read whole by the tag parser; pictures are not what
    any check here needs. Past MAX_FLAC_METADATA_BYTES in all, the file is refused before that parser runs,
    as it is past MAX_CHUNKS blocks."""
    from flackey import evidence
    monkeypatch.setattr(audiofile, "MAX_FLAC_METADATA_BYTES", 3000)
    fine = put(tmp_path, "a.flac", _flac(STREAMINFO, (6, b"\x00" * 1000), (6, b"\x00" * 1000)) + b"\xff\xf8")
    assert demuxer(fine) == "flac"
    heavy = put(tmp_path, "b.flac", _flac(STREAMINFO, *[(6, b"\x00" * 1000)] * 4) + b"\xff\xf8")
    with pytest.raises(WrongFormat, match="not a valid flac file"):
        demuxer(heavy)
    assert "unreadable" in evidence.container_facts(heavy, "flac")
    behind_id3 = put(tmp_path, "c.flac", id3(_flac(STREAMINFO, *[(6, b"\x00" * 1000)] * 4)))
    with pytest.raises(WrongFormat, match="not a valid flac file"):
        demuxer(behind_id3)
    many = put(tmp_path, "d.flac", _flac(STREAMINFO, *[(1, b"")] * (audiofile.MAX_CHUNKS + 1)))
    with pytest.raises(WrongFormat, match="not a valid flac file"):
        demuxer(many)


@pytest.mark.parametrize("lowest,highest,tiny", [
    (47, 47, True), (47, 4096, True), (4096, 47, True), (0, 0, True), (575, 575, True),
    (576, 576, False), (1152, 1152, False), (4096, 4096, False), (4608, 4608, False), (17764, 17764, False)])
def test_tiny_flac_blocks_are_read_from_the_header(tmp_path: Path, lowest: int, highest: int, tiny: bool):
    body = b"fLaC\x80\x00\x00\x22" + struct.pack(">HH", lowest, highest) + b"\x00" * 64
    for name, payload in (("a.flac", body), ("b.flac", id3(body)), ("c.wav", body)):
        (tmp_path / name).write_bytes(payload)
        assert audiofile.tiny_flac_blocks(tmp_path / name) is tiny


@pytest.mark.parametrize("payload", [WAV, AIFF, MP3_SYNC, id3(MP3_SYNC)])
def test_other_formats_have_no_flac_blocks(tmp_path: Path, payload: bytes):
    (tmp_path / "a.flac").write_bytes(payload)
    assert audiofile.tiny_flac_blocks(tmp_path / "a.flac") is False
