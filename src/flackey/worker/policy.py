"""The worker's retry ladder and which lossless outcomes lead where. Numbers and sets only."""
from __future__ import annotations

from ..models import RequestState

MAX_ATTEMPTS = 3
RETRY_BACKOFF_S = (30, 120)  # wait before attempt 2, before attempt 3
# Telegram losing the connection, or the Deezer bot not answering in time, says nothing about the track:
# the client reconnects (`deezer_bot._lost_connection` asks Telegram, which connects it again) and the bot
# usually answers a few minutes later. The 30 s/120 s ladder above gave up inside three minutes, which
# turned every short Telegram outage into red failed rows (Nov 16 and 18: 7 in two days). So these waits
# come first and cost no attempt: about an hour in all, spaced out so the bot is asked only a handful of
# times. Counted until the bot actually sends a file: a bot that answers every search and then never sends
# the file (Nov 18, four tracks) would otherwise reset the count each pass and be retried for ever. Once
# they are spent, a track Soulseek may still turn up goes to the long wait (LONG_RETRY_OUTCOMES), and any
# other to the ordinary ladder above.
TELEGRAM_RETRY_WAITS_S = (60, 300, 900, 1800)
REVIEW_BUTTONS = 5
# IDENTIFYING and FETCHING are here because a download in progress is exactly the thing an owner watching a
# slow transfer wants to stop. VERIFYING and FILING deliberately are not: those stages move a file into the
# library, and cancelling mid-move is the one outcome that does not clean itself up. They are seconds long,
# so the answer to "stop it" there is that it has already stopped.
CANCELLABLE = {RequestState.QUEUED, RequestState.IDENTIFYING, RequestState.FETCHING,
               RequestState.AWAITING_REVIEW, RequestState.ERROR}
LOGIN_REQUIRED = "Telegram login required"
# Why a pass went without the Deezer bot although the owner has it switched on. The worker no longer
# stops when Telegram signs out -- Soulseek has nothing to do with Telegram -- so the bot is skipped
# instead, and a request that ends up with no file for that reason says so. It is also the marker
# `Worker._requeue_for_the_bot` looks for once Telegram is back, so it must survive into the row as is.
BOT_PAUSED = "the Deezer bot is paused because Telegram is signed out"
# The same pause on a copy with no Telegram keys at all: there is no account to be signed out of, and the
# banner and Settings say "isn't set up" for it. Both spellings carry BOT_PAUSED_MARK, which is what the
# re-queue matches, so a row written either way is given back once Telegram is there.
BOT_PAUSED_NOT_SET_UP = "the Deezer bot is paused because Telegram isn't set up"
BOT_PAUSED_MARK = "the Deezer bot is paused because Telegram "


def bot_paused(configured: bool) -> str:
    return BOT_PAUSED if configured else BOT_PAUSED_NOT_SET_UP
# Which rung of the ladder a request is on, for the one failure state that does not say so by its own name
# (issue #60). Written on the row when it turns to `error`, and read by the Failed tab to split one
# undifferentiated lump into Search / Download / Verify. Filing sits under "verify" because it is the back
# half of the same rung on screen: the file has been checked and is being put away. The terminal states
# are deliberately absent -- a request never fails *out of* one -- and so is `error` itself.
STAGE_OF_STATE = {
    RequestState.QUEUED: "search", RequestState.IDENTIFYING: "search",
    RequestState.AWAITING_REVIEW: "choose",
    RequestState.FETCHING: "download",
    RequestState.VERIFYING: "verify", RequestState.FILING: "verify",
    RequestState.WAITING_FOR_DRIVE: "verify",
}
# spec §5: only these let a request try again on its own. "queued" belongs with them because it is a wait,
# not an answer -- the peers had the file and simply had not reached us in their queue, so the next pass is
# asking a question that has genuinely changed. Everything else is a verdict the next pass would only repeat.
RETRY_LOSSLESS_OUTCOMES = {"unavailable", "interrupted", "queued"}
# Whether a *later pass* may search a provider again, which is a different question: a request that fell
# back to the lossy copy is DONE and nothing reprocesses it, so "may search again" never means "will come
# back on its own". `no_pick` sits here and not above for exactly that reason. It belongs here at all
# because Soulseek is a population, not a library -- the same query for "Space Dwarfs" found no survivor
# at 11:40 on 2026-09-10 and two, one on a free slot, at 14:51.
SEARCH_AGAIN_AFTER = RETRY_LOSSLESS_OUTCOMES | {"no_pick"}
# Outcomes that say nothing about the *next* peer, so the attempt moves on to the next ranked
# survivor. Four kinds sit here: the copy was wrong (verify, fingerprint) or broke on the way (damaged),
# the peer would not send it (rejected the transfer, or never started after leaving the queue), the peer
# stopped part-way (transfer_timeout), and the peer is simply busy (queued). Each is a fact about one peer
# or one copy, never about the track, so giving up on the whole attempt at any of them threw away
# survivors that were still good. transfer_timeout used to be excluded on the theory that a slow
# transfer measures the link rather than the peer; the Filteria measurement on 2026-09-10 says
# otherwise -- 102 kB/s from one peer while four survivors sat on free slots with nobody queued.
# Not here: unavailable/interrupted, which the request-level retry (RETRY_LOSSLESS_OUTCOMES)
# already handles, no_pick, which is about the search rather than any peer, and verify_unavailable,
# which is about this computer: without ffmpeg every survivor fails the same way.
# too_slow is the same fact as transfer_timeout caught earlier: the transfer was moving, but the next
# survivor is the better bet (2026-10-22: 14 minutes for 106 MB at 125 kB/s, other copies untried). It is
# only ever raised while there is a next pick, see `SlowRule`.
SECOND_PICK_AFTER = {"verify_failed", "damaged", "fingerprint_failed", "transfer_failed", "first_byte_timeout",
                     "queued", "transfer_timeout", "too_slow"}
# Of those, the ones that say something about the peer's line rather than the file -- it never sent anything,
# or sent too slowly for any of its files to be worth the wait -- so its other files are skipped for the rest
# of the attempt. A failed check or a broken transfer says something about the file, and the peer stays
# eligible. A too-slow copy is still the attempt's fallback when the switch leads nowhere (see `_attempt`).
# Within one attempt only: a slow peer is not carried over to the next request, because a peer's speed is
# whatever else its line is doing at the time: slow is not bad. A peer that sent nothing at all is a
# different fact, and the next requests do hear of it (`NEVER_SENT_OUTCOMES`).
PEER_STUCK_OUTCOMES = {"queued", "first_byte_timeout", "too_slow"}
# The outcomes that, with not one byte received, say the peer took the pick and never sent it: held in its
# queue to our limit, never answering, or a transfer slskd ended itself ("Completed, TimedOut", "Rejected",
# "Errored"), which reaches here as transfer_failed. Such a peer cools off across requests and restarts
# (`Store.peer_never_sent`): one advertising account with a free slot and an empty queue was picked first 46
# times and sent nothing once (2026-11-22). Cooling only ranks the peer below every other copy as good as
# its own; as the only copy it is still tried.
NEVER_SENT_OUTCOMES = {"queued", "first_byte_timeout", "transfer_failed"}
# How long a peer cools off after its first, second, third and later no-sends in a row.
COOLOFF_WINDOWS_S = (3600.0, 6 * 3600.0, 24 * 3600.0, 7 * 24 * 3600.0)
# How many slow transfers one attempt gives up. One: each switch costs a grace period, a restart from the
# first byte and a new peer's queue, and a second slow peer in a row is as likely to say the line at this
# end is the slow one (ten requests share it) -- then another switch only makes the track arrive later.
MAX_SLOW_SWITCHES = 1
# After which outcomes an attempt that gave a slow copy up still comes back for it. Everything that would
# have tried another pick, plus a conversion that failed: that is about the one file the converter was
# given, not about the slow copy, which is a different file. Not the verdicts that hold for every copy alike
# (no ffmpeg, no reference to fingerprint against), nor a full disk.
SLOW_FALLBACK_AFTER = SECOND_PICK_AFTER | {"convert_failed"}
# The rest of the too-slow rule's numbers (see `Settings.lossless_slow_grace_s` for all of them together).
# A switch has to look clearly better on the next peer's own word, because that word is a historical
# average: our measured rate below half what it advertises, and our time to go more than twice its
# projected time, which counts a minute for its queue and first byte on top of its size at that speed.
SLOW_RATE_FRACTION = 0.5
SWITCH_GAIN = 2.0
SWITCH_ALLOWANCE_S = 60
# After these, the next spelling gets a search of its own (issue #69). Both say this spelling found nothing
# that is the recording; neither says anything about the other spellings. Everything else is either a fact
# about the provider (unavailable, interrupted) or a fact that holds for every spelling alike
# (fingerprint_unavailable: there is no reference to check against), so typing different words changes
# nothing and the request stops here.
SECOND_SEARCH_AFTER = {"no_pick", "fingerprint_failed"}
# A Soulseek queue moves in minutes to hours, so the 30 s/120 s ladder would ask again before anything could
# possibly have changed. Long enough to be a real second look, short enough that the row is not abandoned.
SLOW_BACKOFF_S = 900
# Outcomes whose answer can only change on the timescale of a Soulseek queue moving or the people online
# turning over. The 30 s/120 s ladder would ask again long before either could happen.
SLOW_RETRY_OUTCOMES = {"queued", "no_pick"}
# Outcomes whose answer changes only as the people online turn over. Soulseek is a population, not a
# library: the search for "Space Dwarfs" found nothing at 11:40 on 2026-09-10 and two copies at 14:51.
# After the quick ladder (RETRY_BACKOFF_S) a request that ended in one of these waits LONG_RETRY_EVERY_S in
# `queued` and looks again, LONG_RETRY_TIMES times, before it parks in `error`. `fingerprint_failed` is
# here although it is a verdict: every copy offered was a different recording, which says nothing about
# the copies tomorrow's peers will offer. `damaged` sits beside `transfer_failed` because it is the same
# kind of answer: the copies broke on the way, and the next transfer is a fresh roll. Not here: a missing
# reference, a missing ffmpeg or nothing to search for, which no amount of waiting changes.
LONG_RETRY_OUTCOMES = {"no_pick", "fingerprint_failed", "transfer_failed", "damaged", "first_byte_timeout",
                       "transfer_timeout", "too_slow", "queued", "unavailable", "interrupted"}
LONG_RETRY_EVERY_S = 6 * 3600
LONG_RETRY_TIMES = 12            # 3 days at 6 h
# How long the bot is left alone, during that long wait, after an ask that got no file. The bot is a shared
# service with one conversation for the whole queue, and a silent ask holds it for up to 90 s, so asking on all
# 12 looks (let alone with TELEGRAM_RETRY_WAITS_S on each) would block it and invite a ban. Once a day, one ask
# and no quick repeats: long enough for a daily quota to come back, and with looks every 6 h it falls on the
# 4th, 8th and last. The looks in between are Soulseek only.
BOT_ASK_AGAIN_S = 24 * 3600
MAINTENANCE_EVERY_S = 86_400
# How long the worker waits quietly for slskd to answer at startup before it says so once: the sidecar's own
# start timeout (`slskd_process.SLSKD_START_TIMEOUT_S`), past which it has given up starting.
SIDECAR_PATIENCE_S = 180
LOSSLESS_HEALTH_EVERY_S = 60        # once the provider answers "ok"
LOSSLESS_HEALTH_SETTLING_S = 5      # while it is still connecting, or has gone away
