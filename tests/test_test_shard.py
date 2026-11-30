"""The CI audio job splits its tests across parallel runners with FLACKEY_TEST_SHARD (tests/conftest.py).
The split must cover every test exactly once, or a shard could pass while a test never ran."""
import pytest

from tests.conftest import in_shard, parse_shard


def test_unset_or_empty_means_no_sharding():
    assert parse_shard(None) is None
    assert parse_shard("") is None


def test_k_of_n_is_parsed():
    assert parse_shard("0/4") == (0, 4)
    assert parse_shard("3/4") == (3, 4)


@pytest.mark.parametrize("value", ["4/4", "-1/4", "1/0", "1", "a/b", "1/2/3"])
def test_a_bad_shard_is_an_error_not_a_full_run(value):
    with pytest.raises(pytest.UsageError):
        parse_shard(value)


@pytest.mark.parametrize("n", [1, 2, 3, 4, 7])
def test_the_shards_cover_every_test_exactly_once(n):
    count = 577
    owners = [[k for k in range(n) if in_shard(i, (k, n))] for i in range(count)]
    assert all(len(o) == 1 for o in owners)
    sizes = [sum(o == [k] for o in owners) for k in range(n)]
    assert max(sizes) - min(sizes) <= 1
