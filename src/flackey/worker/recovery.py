"""What a pass that did not file anything does next: the quick ladder, the long wait for
Soulseek, or a terminal state, and the sentence that tells the owner which."""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from ..models import BOT_REPLY_MARK, BotOutcome, LosslessAttempt, Request, RequestState, miss_reason
from ..source import SourceError, SourceTimeout
from . import usage
from .policy import (
    BOT_ASK_AGAIN_S,
    LONG_RETRY_EVERY_S,
    LONG_RETRY_OUTCOMES,
    LONG_RETRY_TIMES,
    MAX_ATTEMPTS,
    RETRY_BACKOFF_S,
    RETRY_LOSSLESS_OUTCOMES,
    SEARCH_AGAIN_AFTER,
    SIDECAR_PATIENCE_S,
    SLOW_BACKOFF_S,
    SLOW_RETRY_OUTCOMES,
    TELEGRAM_RETRY_WAITS_S,
    bot_paused,
)

log = logging.getLogger(__name__)


class RecoveryMixin:
    """Part of `Worker`, which supplies the state these methods read."""

    async def _retry_or_fail(self, req: Request, reason: str, *, flag: str | None = None,
                             wait_s: int | None = None, long_after: str | None = None) -> None:
        """The quick ladder (RETRY_BACKOFF_S) while attempts < MAX_ATTEMPTS, then `error` -- or, when
        `long_after` names why the answer may change, the long wait for Soulseek first."""
        attempts = req.attempts + 1
        if attempts < MAX_ATTEMPTS:
            wait = RETRY_BACKOFF_S[min(attempts, len(RETRY_BACKOFF_S)) - 1] if wait_s is None else wait_s
            retry_after = (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds")
            self._set_state(req, RequestState.QUEUED, attempts=attempts, flag_reason=flag or reason,
                            retry_after=retry_after)
            await self.notifier.send(f"Attempt {attempts} failed for {req.raw_text}: {reason}\nRetrying in {wait} s.")
        elif long_after:
            await self._wait_for_soulseek(req, long_after, attempts)
        else:
            self._set_state(req, RequestState.ERROR, attempts=attempts, error_message=reason)
            await self.notifier.send(f"Gave up after {attempts} attempts: {req.raw_text}\n{reason}")


    def _bot_gave_no_file(self, req: Request, e: SourceError, *, answered: bool = False) -> None:
        """Every ask of the bot that ends without a file comes through here: the code goes on the row
        (`Request.bot_outcome`), and the bot's own words go to the log on this machine and nowhere else.
        The time goes with it, for `_bot_resting`, unless the bot `answered` that it has no such track (every
        look of the long wait may ask that again) or was never reached."""
        reply = " ".join(e.reply.split())
        log.info("req#%d: the Deezer bot gave no file (%s): %s%s", req.id, e.code.value, e,
                 f"; {BOT_REPLY_MARK}{reply}" if reply else "")
        fields = {"bot_outcome": e.code.value}
        if not answered and e.code not in (BotOutcome.CONNECTION_LOST, BotOutcome.SIGNED_OUT):
            fields["bot_asked_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        self.store.update_request(req.id, **fields)

    async def _after_failed_fetch(self, req: Request, e: SourceError) -> None:
        """The bot was asked for the file and sent none. A track Soulseek may still turn up keeps its long
        wait, as it would had the bot said it does not have it; any other gives up as before."""
        reason, why = f"source error: {e}", self._soulseek_may_change(req)
        if why and e.code != BotOutcome.CONNECTION_LOST and req.attempts >= MAX_ATTEMPTS:
            await self._wait_for_soulseek(req, why, req.attempts + 1)      # one ask per look, no quick repeats
        elif isinstance(e, SourceTimeout):
            await self._retry_after_telegram(req, reason, long_after=why)
        else:
            await self._retry_or_fail(req, reason, long_after=why)

    def _soulseek_may_change(self, req: Request) -> str | None:
        """Why Soulseek had no copy, when that is worth the long wait (LONG_RETRY_OUTCOMES); else None."""
        if not (self.providers and self.settings.lossless_enabled):
            return None
        _, outcome = self._lossless_outcome(req.id)
        return self._miss_reason(req.id, outcome) if self._worth_waiting(req, outcome) else None

    @staticmethod
    def _worth_waiting(req: Request, outcome: str | None) -> bool:
        """LONG_RETRY_OUTCOMES, and once the long wait has begun a failed lossless check too: it is about the
        copies of that one look, and must not end a wait the looks before it had earned."""
        return outcome in LONG_RETRY_OUTCOMES or (outcome == "verify_failed" and req.attempts >= MAX_ATTEMPTS)

    def _telegram_hour_spent(self, req: Request) -> bool:
        return self._telegram_misses.get(req.id, 0) >= len(TELEGRAM_RETRY_WAITS_S)

    def _bot_resting(self, req: Request) -> bool:
        """The bot was asked less than BOT_ASK_AGAIN_S ago and gave nothing, and this is a look of the long
        Soulseek wait, or a quick retry on the way to it after the whole hour of TELEGRAM_RETRY_WAITS_S.
        Only while Soulseek may still change its answer: once it cannot, this pass is the track's last, and
        the bot's copy is all that is left to ask for."""
        if req.attempts < MAX_ATTEMPTS and not (req.attempts and self._telegram_hour_spent(req)):
            return False
        if not req.bot_asked_at or not self._soulseek_may_change(req):
            return False
        return datetime.now(UTC) - datetime.fromisoformat(req.bot_asked_at) < timedelta(seconds=BOT_ASK_AGAIN_S)


    async def _retry_after_telegram(self, req: Request, reason: str, *, long_after: str | None = None) -> None:
        """A Telegram connection drop or a bot that did not answer in time (`SourceTimeout`): wait and ask
        again on TELEGRAM_RETRY_WAITS_S without spending one of the request's attempts -- the request did
        nothing wrong. Once those waits are spent, with no file from the bot in between, the long wait for
        Soulseek when `long_after` names why its answer may change, else `_retry_or_fail`.

        No notifier message per wait: the notifier is what tells the owner a track gave up, and four
        messages an hour about a hiccup the app is already handling would be noise. The row shows the wait
        and the reason meanwhile."""
        misses = self._telegram_misses.get(req.id, 0)
        if misses >= len(TELEGRAM_RETRY_WAITS_S) and long_after:
            # Without the quick ladder: the bot has just been asked five times in an hour
            await self._wait_for_soulseek(req, long_after, max(req.attempts + 1, MAX_ATTEMPTS))
            return
        if misses >= len(TELEGRAM_RETRY_WAITS_S):
            await self._retry_or_fail(req, reason)
            if self.store.get_request(req.id).state == RequestState.ERROR:
                self._telegram_misses.pop(req.id, None)   # finished with; Try again starts a fresh count
            return
        self._telegram_misses[req.id] = misses + 1
        wait = TELEGRAM_RETRY_WAITS_S[misses]
        left = len(TELEGRAM_RETRY_WAITS_S) - misses - 1
        more = ("last automatic try" if left == 0
                else f"{left} more automatic tr{'y' if left == 1 else 'ies'}")
        retry_after = (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds")
        self._set_state(req, RequestState.QUEUED, retry_after=retry_after,
                        flag_reason=f"{reason}; Telegram trouble, trying again on its own ({more})")
        log.info("req#%d: %s; Telegram retry %d of %d in %d s", req.id, reason, misses + 1,
                 len(TELEGRAM_RETRY_WAITS_S), wait)

    def _telegram_answered(self, req: Request) -> None:
        """The bot sent a file, so the next miss starts the Telegram waits from the top. Not on a search
        that answered: the bot can answer every search and still never send the file."""
        self._telegram_misses.pop(req.id, None)


    async def _wait_for_soulseek(self, req: Request, why: str, attempts: int) -> None:
        """Park the request in `queued` for LONG_RETRY_EVERY_S with `lossless_retry` granted, so the next
        pass really searches whatever the last outcome was (`_lossless_allowed`); or in `error` once the
        LONG_RETRY_TIMES looks are spent. Told to the owner once, when the quick ladder hands over; the row
        shows the countdown and the reason meanwhile. `attempts` keeps counting past MAX_ATTEMPTS so the
        budget survives a restart: it lives on the row, not in memory."""
        hours = LONG_RETRY_EVERY_S // 3600
        # Each look is hours after the last, so a Telegram drop on it is a new drop: it gets the whole hour
        # of waits. (A bot that is there and silent gets one ask per look instead: `_after_failed_fetch`.)
        self._telegram_misses.pop(req.id, None)
        if attempts >= MAX_ATTEMPTS + LONG_RETRY_TIMES:
            reason = (f"{why}; looked {LONG_RETRY_TIMES} times over {LONG_RETRY_TIMES * hours} h. "
                      f"Press Try again to search once more")
            self._set_state(req, RequestState.ERROR, attempts=attempts, error_message=reason)
            await self.notifier.send(f"Gave up: {req.raw_text}\n{reason}")
            return
        retry_after = (datetime.now(UTC) + timedelta(seconds=LONG_RETRY_EVERY_S)).isoformat(timespec="seconds")
        left = MAX_ATTEMPTS + LONG_RETRY_TIMES - attempts
        self._set_state(req, RequestState.QUEUED, attempts=attempts, retry_after=retry_after, lossless_retry=1,
                        flag_reason=f"waiting for Soulseek: {why}; {left} more "
                                    f"look{'' if left == 1 else 's'}, one every {hours} h")
        if attempts <= MAX_ATTEMPTS:
            await self.notifier.send(f"Waiting for Soulseek: {req.raw_text}\n{why}. Looking again every {hours} h "
                                     f"for {LONG_RETRY_TIMES * hours // 24} days.")


    async def _no_route(self, req: Request) -> None:
        """Soulseek was the only way to a file and this pass did not produce one. Two things have to be
        right here, and both used to be wrong.

        What to say. The old line asserted that Soulseek "has already looked and found nothing" whatever had
        actually happened, which for the live failure this was written from was untrue three ways over: the
        peers had five perfect copies and were merely busy. The attempt row knows which outcome it really was
        and `MISS_REASON` already words each one, so read it rather than guess. Soulseek with no account
        saved "isn't set up" -- it has no off switch to be "switched off" by. Likewise the bot is
        "switched off" when the owner switched it off, "paused" when this pass skipped it because Telegram
        was signed out, and only otherwise said to have offered nothing.

        Whether to come back. Exactly `_lossless_allowed`: after a retryable outcome the next pass really does
        search again, and after a definitive one it would repeat this pass's work to reach this pass's answer
        -- three passes, two "retrying" messages, no searches. Say it once and stop, the same way a track
        neither side can identify lands terminally rather than burning the backoff schedule."""
        _, outcome = self._lossless_outcome(req.id)
        if outcome == "unavailable" and self._sidecar_starting():
            # slskd is started beside the worker and takes ten-odd seconds to sign in, so a request re-queued
            # at launch reaches it first. That is not one of the request's tries: wait for the sign-in
            # without spending one (0.8 QA bug 4). Bounded by the startup patience, after which it counts.
            self._wait_for_sign_in(req)
            return
        why = self._miss_reason(req.id, outcome)
        usage.failure_reason(req.id, usage.outcome_reason(
            outcome, no_results=bool(outcome and self.store.lossless_no_results(req.id, outcome))))
        if why is None:
            # There is no off switch for Soulseek: no provider means no account was ever saved.
            why = ("Soulseek isn't set up" if not (self.providers and self.settings.lossless_enabled)
                   else "Soulseek found no copy of it")
        paused = self.settings.source_enabled and req.id in self._bot_skipped
        if paused and self._bot_ready():
            # Telegram came back while this pass was on Soulseek -- after the tick that re-queues what the
            # paused bot left behind, so nothing else would bring this one back. Go round again with it.
            self._set_state(req, RequestState.QUEUED, flag_reason="Telegram is back; asking the Deezer bot",
                            retry_after=None)
            return
        # "isn't set up" on a copy with no Telegram keys, where "signed out" names an account that never was
        paused_why = bot_paused(self.settings.telegram_configured)
        if not self.settings.source_enabled:
            fallback = "the Deezer bot is switched off, so there is no lossy copy to fall back on"
        elif paused:
            fallback = f"{paused_why}, so there is no lossy copy to fall back on"
        else:
            fallback = "Deezer offered nothing to fall back on"
        # Two clauses, each with its own subject: a semicolon, not a comma, between them ("... closely enough;
        # the Deezer bot is switched off, so ...")
        reason = f"no way to fetch this track: {why}; {fallback}"
        # The long wait's words are what the row shows for six hours at a time, and what
        # `_requeue_for_the_bot` reads: a paused bot has to be in them, not only in the quick ladder's.
        waiting_on = f"{why}; {paused_why}" if paused else why
        transient = self._worth_waiting(req, outcome)
        if self._lossless_allowed(self.store.get_request(req.id)):
            await self._retry_or_fail(req, reason, wait_s=SLOW_BACKOFF_S if outcome in SLOW_RETRY_OUTCOMES else None,
                                      long_after=waiting_on if transient else None)
            return
        if transient:
            # A verdict the next minute would only repeat (every copy was a different recording, every peer
            # refused): no quick ladder, straight to the wait for the people online to change.
            await self._wait_for_soulseek(req, waiting_on, max(req.attempts + 1, MAX_ATTEMPTS))
            return
        # "Try again" is the right advice for a miss a later search could answer differently -- but not for
        # one that cannot be checked at all: with no reference, or no ffmpeg, the next search reaches the same
        # dead end.
        reason += (". Try again once it can be checked"
                   if outcome in ("fingerprint_unavailable", "verify_unavailable")
                   else ". Press Try again to search once more")
        self._set_state(req, RequestState.ERROR, attempts=req.attempts + 1, error_message=reason)
        await self.notifier.send(f"Could not fetch: {req.raw_text}\n{reason}{self._held_line(req.id)}")


    def _wait_for_sign_in(self, req: Request) -> None:
        retry_after = (datetime.now(UTC) + timedelta(seconds=RETRY_BACKOFF_S[0])).isoformat(timespec="seconds")
        self._set_state(req, RequestState.QUEUED, retry_after=retry_after,
                        flag_reason="Soulseek is still signing in; trying again shortly")

    def _sidecar_starting(self) -> bool:
        """Within SIDECAR_PATIENCE_S of startup, when slskd not answering yet is expected."""
        return self._started_at is not None and self.clock() - self._started_at < SIDECAR_PATIENCE_S


    def _lossless_allowed(self, req: Request) -> bool:
        if not self.providers or not self.settings.lossless_enabled:
            return False
        last, outcome = self._lossless_outcome(req.id)
        # Spec §5 stops the *worker* going back to a provider on its own after a definitive miss. It does
        # not bind the owner: `retry()` grants `lossless_retry` on a failed request, which is the button
        # `_lossless_miss_line` points them at. `upgrade()` skips this check outright for the same reason.
        return last is None or outcome in SEARCH_AGAIN_AFTER or bool(req.lossless_retry)


    def _lossless_outcome(self, request_id: int) -> tuple[LosslessAttempt | None, str | None]:
        """`Store.lossless_outcome`: what the last pass concluded, not just its last row."""
        return self.store.lossless_outcome(request_id)


    def _miss_reason(self, request_id: int, outcome: str | None) -> str | None:
        """`models.miss_reason`: "found no copies" for a search that came back empty rather than "nothing
        matched", which is only true when there was something to match. Stored with the pass's verdict."""
        return miss_reason(outcome, no_results=self.store.lossless_no_results(request_id, outcome))


    def _lossless_miss_line(self, req: Request, *, from_find_lossless: bool = False) -> str | None:
        """The owner asked to be told, not just shown, when a track lands on the lossy copy. Only when a
        lossless attempt actually ran and missed: with the provider off or absent there is nothing to
        report, and saying "no lossless copy" then would blame Soulseek for a setting.

        The outcome is the whole test. A successful hit always finishes its attempt as "filed" before
        `_try_lossless` returns it, so an extra `hit is None` guard at the call site would be a branch no
        input can reach - and this way the line stays right however the file was obtained."""
        attempt, outcome = self._lossless_outcome(req.id)
        if attempt is None or outcome in (None, "filed"):
            return None
        why = self._miss_reason(req.id, outcome) or f"the lossless attempt ended in {outcome}"
        # The track is filed, so its row has no Try again: Find lossless is the button that searches again.
        # Said from that button's own result (`from_find_lossless`), it only needs to say it can be pressed again.
        manual = ("Press it again later to search once more." if from_find_lossless
                  else "Press Find lossless in your library to search Soulseek once more.")
        tail = "It will try again on its own." if outcome in RETRY_LOSSLESS_OUTCOMES else manual
        return f"No lossless copy this time — {why}. {tail}{self._held_line(req.id)}"

    def _held_line(self, request_id: int) -> str:
        """Said wherever a pass ends without its lossless copy, when the quality check held one back
        (issue #97): the owner can hear it and keep it from the row."""
        if self.store.held_lossless(request_id) is None:
            return ""
        return "\nThe lossless copy the quality check refused is kept: listen to it in the app and keep it anyway."
