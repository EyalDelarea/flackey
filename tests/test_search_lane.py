"""Whose turn it is to search Soulseek: one at a time, a person's typed search before waiting background ones."""
import asyncio
import json
from uuid import UUID

import httpx
import pytest
import respx

from flackey.source.lossless import LosslessUnavailable, SearchRejected
from flackey.source.slskd import (
    MAX_TYPED_IN_A_ROW,
    TYPED_RUN,
    TYPED_TAG,
    SearchLane,
    typed_search_id,
)
from tests.test_slskd import BASE, provider, response  # noqa: F401 -- `provider` is a fixture


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


class Turns:
    """Tasks that take a turn, note their name, and hold the lane until told to let go."""

    def __init__(self):
        self.lane, self.order, self.inside, self.peak = SearchLane(), [], 0, 0
        self.go: dict[str, asyncio.Event] = {}

    def start(self, name: str, *, typed: bool = False) -> asyncio.Task:
        self.go[name] = asyncio.Event()

        async def run():
            async with self.lane.turn(typed=typed):
                self.order.append(name)
                self.inside += 1
                self.peak = max(self.peak, self.inside)
                try:
                    await self.go[name].wait()
                finally:
                    self.inside -= 1
        return asyncio.create_task(run())

    async def finish(self, name: str) -> None:
        self.go[name].set()
        await settle()


async def test_a_typed_search_goes_ahead_of_waiting_background_ones():
    t = Turns()
    t.start("bg1")
    await settle()
    t.start("bg2")
    t.start("bg3")
    await settle()
    t.start("typed", typed=True)
    await settle()
    assert t.order == ["bg1"], "the running search is not interrupted"
    for name in ("bg1", "typed", "bg2", "bg3"):
        await t.finish(name)
    assert t.order == ["bg1", "typed", "bg2", "bg3"] and t.peak == 1


async def test_background_searches_are_not_starved_by_typed_ones():
    t = Turns()
    t.start("running")
    await settle()
    t.start("bg")
    await settle()
    for i in range(MAX_TYPED_IN_A_ROW + 2):
        t.start(f"typed{i}", typed=True)
    await settle()
    await t.finish("running")
    while "bg" not in t.order:
        await t.finish(t.order[-1])
    assert t.order.index("bg") == MAX_TYPED_IN_A_ROW + 1
    while t.inside:
        await t.finish(t.order[-1])
    assert len(t.order) == MAX_TYPED_IN_A_ROW + 4 and t.peak == 1


async def test_cancelling_frees_the_lane_whether_it_was_held_waited_for_or_just_handed_over():
    t = Turns()
    held = t.start("held", typed=True)
    await settle()
    waiting = t.start("waiting")
    t.start("next")
    await settle()
    waiting.cancel()
    await settle()
    held.cancel()
    await settle()
    assert t.order == ["held", "next"]
    handed = t.start("handed", typed=True)
    t.start("last")
    await settle()
    t.lane._release()               # "next" is done: the turn is "handed"'s, whose task has not run yet
    handed.cancel()
    await settle()
    assert t.order == ["held", "next", "last"]


# -- the typed search itself, against slskd's HTTP answers ------------------------------------------------

DONE = {"state": "Completed, TimedOut", "endedAt": "2026-09-07T17:49:56Z"}


def mock_search(states, responses=None, post=None):
    """slskd's routes for any search id; the id is the one the POST carried."""
    routes = {"post": respx.post(f"{BASE}/searches").mock(
        **(post or {"side_effect": lambda r: httpx.Response(200, json={"id": json.loads(r.content)["id"]})}))}
    routes["get"] = respx.get(url__regex=rf"{BASE}/searches/[0-9a-f-]+$").mock(
        side_effect=[httpx.Response(200, json=s) for s in states[:-1]] + [
            httpx.Response(200, json=states[-1])] * 50)
    routes["responses"] = respx.get(url__regex=rf"{BASE}/searches/[0-9a-f-]+/responses$").mock(
        return_value=httpx.Response(200, json=responses or []))
    routes["stop"] = respx.put(url__regex=rf"{BASE}/searches/[0-9a-f-]+$").mock(return_value=httpx.Response(200))
    routes["delete"] = respx.delete(url__regex=rf"{BASE}/searches/[0-9a-f-]+$").mock(
        return_value=httpx.Response(204))
    return routes


async def drained(p):
    while p._discards:
        await asyncio.gather(*p._discards)


@respx.mock
async def test_a_typed_search_returns_the_files_and_removes_its_search(provider):  # noqa: F811
    p, _, _ = provider
    # "Completed" is written a moment before the answers are; `endedAt` comes with them
    r = mock_search([{"state": "InProgress"}, {"state": "Completed, TimedOut"}, DONE], [response(2)])
    files = await p.search_typed("a b", wait_s=15)
    await drained(p)
    assert len(files) == 2 and r["get"].call_count == 3
    assert r["delete"].called and not r["stop"].called


@respx.mock
async def test_at_the_wait_cap_the_search_is_stopped_and_what_arrived_is_kept(provider):  # noqa: F811
    p, clock, _ = provider
    r = mock_search([{"state": "InProgress"}], [response(1)])
    r["get"].mock(side_effect=lambda _: httpx.Response(200, json=DONE if r["stop"].called else {"state": "InProgress"}))
    assert len(await p.search_typed("a b", wait_s=5)) == 1
    await drained(p)
    assert r["stop"].called and r["delete"].called and clock.t < 10


@respx.mock
async def test_a_cancelled_typed_search_frees_the_lane_before_slskd_has_cleaned_up(provider):  # noqa: F811
    p, _, _ = provider
    polling, slow = asyncio.Event(), asyncio.Event()
    r = mock_search([{"state": "InProgress"}])

    async def state(_):
        polling.set()
        if not r["stop"].called:
            await asyncio.sleep(60)
        return httpx.Response(200, json=DONE)

    async def stop(_):
        await slow.wait()
        return httpx.Response(200)

    r["get"].mock(side_effect=state)
    r["stop"].mock(side_effect=stop)
    task = asyncio.create_task(p.search_typed("a b", wait_s=15))
    await polling.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with asyncio.timeout(1):
        async with p._lane.turn():
            pass
    assert not r["delete"].called
    slow.set()
    await drained(p)
    sid = json.loads(r["post"].calls[0].request.content)["id"]
    assert str(r["stop"].calls[0].request.url).endswith(sid) and str(r["delete"].calls[0].request.url).endswith(sid)


@respx.mock
async def test_cancelled_while_slskd_is_still_creating_the_search_it_is_removed_once_it_exists(provider):  # noqa: F811
    p, _, _ = provider
    posting = asyncio.Event()

    async def hang(_):
        posting.set()
        await asyncio.sleep(60)

    r = mock_search([DONE], post={"side_effect": hang})
    r["stop"].mock(side_effect=[httpx.Response(404), httpx.Response(200)])
    task = asyncio.create_task(p.search_typed("a b", wait_s=15))
    await posting.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await drained(p)
    assert r["stop"].call_count == 2 and r["delete"].call_count == 1


@respx.mock
async def test_a_refused_typed_search_says_how(provider):  # noqa: F811
    p, clock, _ = provider
    r = mock_search([DONE], post={"return_value": httpx.Response(429)})
    with pytest.raises(SearchRejected) as e:
        await p.search_typed("a b", wait_s=15)
    await drained(p)
    assert e.value.status == 429 and clock.t < 10 and not r["delete"].called
    r["post"].mock(return_value=httpx.Response(409))
    with pytest.raises(SearchRejected) as e:
        await p.search_typed("a b", wait_s=15)
    assert e.value.status == 409
    r["post"].mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(LosslessUnavailable):
        await p.search_typed("a b", wait_s=15)
    await drained(p)


async def cancelled_search(p, r) -> None:
    """A typed search cancelled while slskd runs it."""
    polling, get = asyncio.Event(), r["get"].side_effect

    async def hang(_):
        polling.set()
        await asyncio.sleep(60)

    r["get"].mock(side_effect=hang)
    task = asyncio.create_task(p.search_typed("a b", wait_s=15))
    await polling.wait()
    r["get"].mock(side_effect=get)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@respx.mock
async def test_an_error_while_stopping_never_skips_the_delete_and_the_delete_is_tried_twice(provider):  # noqa: F811
    p, _, _ = provider
    r = mock_search([DONE])
    r["stop"].mock(return_value=httpx.Response(500))
    r["delete"].mock(side_effect=[httpx.Response(500), httpx.Response(204)])
    await cancelled_search(p, r)
    await drained(p)
    assert r["stop"].call_count == 2 and r["delete"].call_count == 2


@respx.mock
async def test_quitting_waits_for_the_cleanup_but_not_for_long(provider):  # noqa: F811
    p, _, _ = provider
    r = mock_search([DONE])
    await cancelled_search(p, r)
    await p.finish_searches(5)
    assert r["delete"].called and not p._discards

    async def never(_):
        await asyncio.sleep(60)

    r["stop"].mock(side_effect=never)
    await cancelled_search(p, r)
    async with asyncio.timeout(2):
        await p.finish_searches(0.05)
    assert not p._discards
    async with asyncio.timeout(0.5):
        await p.finish_searches(5)                    # nothing to wait for


@respx.mock
async def test_only_an_earlier_runs_typed_searches_are_removed_at_start(provider):  # noqa: F811
    p, _, _ = provider
    old = str(UUID(TYPED_TAG + "0" * len(TYPED_RUN) + "a" * 12))
    others = ["eca1dc3d-5356-4fcf-9714-a17530d25655", typed_search_id()]
    respx.get(f"{BASE}/searches").mock(return_value=httpx.Response(200, json=[{"id": i} for i in [old, *others]]))
    r = mock_search([DONE])
    assert await p.remove_old_typed_searches() == 1
    await drained(p)
    assert [c.request.url.path.rsplit("/", 1)[-1] for c in r["delete"].calls] == [old]
    respx.get(f"{BASE}/searches").mock(side_effect=httpx.ConnectError("x"))
    with pytest.raises(LosslessUnavailable):
        await p.remove_old_typed_searches()
