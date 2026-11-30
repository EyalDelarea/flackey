import os
import shutil
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def parse_shard(value: str | None) -> tuple[int, int] | None:
    """`FLACKEY_TEST_SHARD=k/n` (0 <= k < n) as (k, n); unset or empty means no sharding. Anything else
    is an error rather than a silent full run, so a typo in the workflow can't quietly test nothing twice."""
    if not value:
        return None
    try:
        k, n = (int(part) for part in value.split("/"))
    except ValueError:
        raise pytest.UsageError(f"FLACKEY_TEST_SHARD must look like 0/4, got {value!r}") from None
    if not 0 <= k < n:
        raise pytest.UsageError(f"FLACKEY_TEST_SHARD shard {k} is outside 0..{n - 1}")
    return k, n


def in_shard(index: int, shard: tuple[int, int]) -> bool:
    """Round-robin rather than contiguous blocks: the slow audio tests sit next to each other (the
    parametrized cases of test_verify_tiers.py), and dealing them out one by one spreads them evenly."""
    k, n = shard
    return index % n == k


def pytest_collection_modifyitems(config, items):
    """The CI audio job runs as several parallel runners, each keeping every n-th collected test. Every
    runner collects the same files in the same order, so the shards cover the suite exactly once."""
    shard = parse_shard(os.environ.get("FLACKEY_TEST_SHARD"))
    if shard is None:
        return
    keep = [item for i, item in enumerate(items) if in_shard(i, shard)]
    dropped = [item for i, item in enumerate(items) if not in_shard(i, shard)]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = keep


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture(autouse=True)
def _no_build_defaults(monkeypatch, tmp_path):
    """Keep every test hermetic against a real packaged build. `load_settings` falls back to
    `flackey.config.BUILD_DEFAULTS_PATH` (src/flackey/assets/build.json) when no `build_defaults=`
    override is given; on a machine where someone ran packaging/build_app.sh locally with the
    FLACKEY_TELEGRAM_* vars set, that file exists and would leak real Telegram keys into any test that
    doesn't pass its own `build_defaults=`. Point every test at a path that never exists instead."""
    monkeypatch.setattr("flackey.config.BUILD_DEFAULTS_PATH", tmp_path / "no-build.json")


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


requires_ffmpeg = pytest.mark.skipif(not has_ffmpeg(), reason="ffmpeg not installed")


def has_fpcalc() -> bool:
    return shutil.which("fpcalc") is not None


requires_fpcalc = pytest.mark.skipif(not has_fpcalc(), reason="fpcalc (chromaprint) not installed")


@pytest.fixture(autouse=True)
def _fresh_verified_updates(monkeypatch):
    """`signature.verify_archive` remembers what it accepted for the rest of the process; each test
    starts with nothing remembered, so none passes on a payload an earlier test happened to verify."""
    monkeypatch.setattr("flackey.selfupdate.signature._verified", set())


@pytest.fixture(autouse=True)
def _no_public_deezer_lookup(monkeypatch):
    """The worker asks Deezer's public API for a record when the bot gave none, and the worker tests use a
    real `httpx.AsyncClient`. Without this every such test would reach api.deezer.com. Tests of the lookup
    itself call `reference.find_deezer_record` directly, and worker tests that want a record patch this."""
    async def none(cand, http):
        return None, "no deezer lookup in tests"

    monkeypatch.setattr("flackey.worker.acoustic.find_deezer_record", none)

    # The same for the shadow comparison of a noisy title's readings (`worker.interpret`): a request
    # submitted through the inbox can carry readings, and each would be a public Deezer search.
    from flackey.reference import DeezerSearchError

    async def no_search(text, http, *, limit=10):
        raise DeezerSearchError("no deezer search in tests")

    monkeypatch.setattr("flackey.worker.interpret.search_deezer", no_search)

    # And filing's ISRC lookup, which dates a Beatport record by the recording's first release: every worker
    # test that files a record with an ISRC would ask. Failing is the lookup's own fallback -- the release's
    # year -- so nothing else changes. Tests of the lookup patch the real one back with a MockTransport.
    from flackey.deezer import DeezerError

    async def no_isrc(http, isrc, *, timeout=5.0):
        raise DeezerError("no deezer isrc lookup in tests")

    monkeypatch.setattr("flackey.worker.filing.track_by_isrc", no_isrc)


@pytest.fixture(autouse=True)
def _never_open_the_real_installer(monkeypatch):
    """`open_installer` shells out to `open`, so a test that reaches it throws a modal Installer.app
    dialog at whoever is running the suite. Tests that mean to reach this path stub it themselves."""
    monkeypatch.setattr("flackey.web.update.open_installer",
                        lambda path: pytest.fail(f"a test opened the real installer: {path} -- stub "
                                                 "flackey.web.update.open_installer in the test"))
