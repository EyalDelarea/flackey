from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..models import BotOutcome, Candidate, Query


class SourceError(Exception):
    """`code` says how the ask ended, as a fixed code. `reply` is what the bot wrote instead of sending a
    file: a third party's words, for the local log only. It is kept out of `str(e)`, which reaches the row,
    the page and the notifier."""

    default_code = BotOutcome.OTHER

    def __init__(self, *args, code: BotOutcome | None = None, reply: str = ""):
        super().__init__(*args)
        self.code, self.reply = code or self.default_code, reply


class SourceNotFound(SourceError):
    pass


class SourceTimeout(SourceError):
    pass


class SourceUnauthorized(SourceError):
    """The owner's Telegram session was revoked or expired; nothing will work until `flackey login`."""

    default_code = BotOutcome.SIGNED_OUT


class Source(Protocol):
    name: str

    async def search(self, query: Query) -> list[Candidate]: ...

    async def fetch(self, cand: Candidate, dest_dir: Path) -> Path: ...
