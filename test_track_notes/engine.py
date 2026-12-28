"""Asks the AI engine, and leaves it alone when it asks for that or keeps failing."""

from __future__ import annotations

import asyncio
import math
import time
from typing import TYPE_CHECKING, Final

from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    MusicAssistantError,
    ResourceBusyError,
    ResourceTemporarilyUnavailable,
)

from music_assistant.helpers.plugin_engines import resolve_ai_engine

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

    from music_assistant.mass import MusicAssistant

# seconds the engine gets for one reply
REPLY_TIMEOUT: Final = 180
# seconds before a second attempt, after a hiccup or a reply that can not be used
RETRY_WAIT: Final = 5
# seconds without requests to an engine that asks to wait without saying how long, or keeps failing
MIN_HOLD: Final = 60
# the longest wait to sit out; after a longer one, the user decides when to try again
MAX_WAIT: Final = 180


class EngineOnHoldError(MusicAssistantError):
    """The engine may not be asked anything for now."""


class _AskedToWaitError(MusicAssistantError):
    """The engine refused a request and asked for a wait."""

    def __init__(self, seconds: int) -> None:
        super().__init__("The AI engine asked to wait")
        self.seconds = seconds


class EngineCaller:
    """Sends prompts to AI engines, one at a time, and keeps to the waits they ask for."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Initialize without any engine on hold.

        :param mass: The Music Assistant instance.
        :param logger: The logger to report failures on.
        """
        self.mass = mass
        self.logger = logger
        # when each engine may be asked again, by its uid
        self._on_hold_until: dict[str, float] = {}

    def check_hold(self, uid: str) -> None:
        """
        Refuse an engine that may not be asked anything for now.

        :param uid: The engine.
        :raises EngineOnHoldError: The engine is on hold.
        """
        if wait := self._get_wait(uid):
            minutes = math.ceil(wait / 60)
            raise EngineOnHoldError(
                "The AI engine asked to wait or keeps failing. Try again in "
                f"{minutes} minute{'s' if minutes > 1 else ''}."
            )

    async def ask[ResultT](self, uid: str, prompt: str, read: Callable[[str], ResultT]) -> ResultT:
        """
        Return what is read from the reply to a prompt, with a second attempt when that fails.

        :param uid: The engine.
        :param prompt: The prompt.
        :param read: Reads the reply, and raises InvalidDataError when it can not be used.
        :raises EngineOnHoldError: The engine asked for a wait or failed twice. Ask it nothing
            more: every further request is refused until the wait is over.
        :raises InvalidDataError: Both replies could not be used. The engine itself works.
        """
        self.check_hold(uid)
        for last_attempt in (False, True):
            try:
                reply = await self._query(uid, prompt)
            except _AskedToWaitError as err:
                self._hold(uid, err.seconds)
                if last_attempt or self._get_wait(uid) > MAX_WAIT:
                    self.check_hold(uid)
                    raise
                await asyncio.sleep(self._get_wait(uid))
            except ResourceTemporarilyUnavailable:
                if last_attempt:
                    self._hold(uid, 0)
                    self.check_hold(uid)
                    raise
                await asyncio.sleep(RETRY_WAIT)
            else:
                try:
                    return read(reply)
                except InvalidDataError:
                    if last_attempt:
                        raise
                await asyncio.sleep(RETRY_WAIT)
        raise AssertionError  # the last attempt returns or raises

    async def _query(self, uid: str, prompt: str) -> str:
        """
        Return the reply of an engine to a prompt.

        :raises _AskedToWaitError: The engine, or the server for it, asks for a wait.
        :raises ResourceTemporarilyUnavailable: The engine failed in another way.
        """
        engine = await resolve_ai_engine(self.mass, uid)
        if engine is None:
            raise ActionUnavailable("The AI engine is no longer available.")
        # Music Assistant 2.12 and later share out the calls to an engine: a background call
        # waits for its turn where an article has more parts than fit in a minute
        if query := getattr(self.mass.ai, "query_text_engine", None):
            try:
                return str(
                    await query(prompt, timeout=REPLY_TIMEOUT, engine=engine, background=True)
                )
            except ResourceBusyError as err:
                raise _AskedToWaitError(0) from err
            except ResourceTemporarilyUnavailable as err:
                # the server tells how long it does not call the engine, 0 after a hiccup
                if err.backoff_time:
                    raise _AskedToWaitError(err.backoff_time) from err
                raise
        try:
            async with asyncio.timeout(REPLY_TIMEOUT):
                return await engine.provider.ai_query(prompt, engine_id=engine.id)
        except ResourceTemporarilyUnavailable as err:
            # how the plugin of an engine passes on that its service wants to be left alone
            raise _AskedToWaitError(err.backoff_time) from err
        except TimeoutError as err:
            raise ResourceTemporarilyUnavailable("The AI engine did not reply in time.") from err
        # the engine is another plugin, which can fail in any way
        except Exception as err:
            self.logger.warning("The AI engine failed: %s", type(err).__name__)
            raise ResourceTemporarilyUnavailable("The AI engine could not answer.") from err

    def _hold(self, uid: str, seconds: int) -> None:
        """Ask an engine nothing for this long, and at least for a minute."""
        until = time.monotonic() + max(seconds, MIN_HOLD)
        self._on_hold_until[uid] = max(until, self._on_hold_until.get(uid, 0))

    def _get_wait(self, uid: str) -> float:
        """Return the seconds until an engine may be asked again, 0 when it may be now."""
        return max(0.0, self._on_hold_until.get(uid, 0) - time.monotonic())
