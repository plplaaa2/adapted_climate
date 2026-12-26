"""Bounded switch commands and confirmation; related: runtime.py, controller.py."""

import asyncio
from collections.abc import Awaitable, Callable
import logging

from .const import COMMAND_TIMEOUT, OFF_RETRY_DELAYS

_LOGGER = logging.getLogger(__name__)


class SwitchActuator:
    """Confirm observed states, cancel superseded ON, and limit OFF retries."""

    def __init__(
        self, send: Callable[[bool], Awaitable[None]], changed: Callable[[], None],
        fault: Callable[[str], None], clock: Callable[[], float], *,
        timeout: float = COMMAND_TIMEOUT, retry_delays: tuple[float, ...] = OFF_RETRY_DELAYS,
        confirmed: Callable[[bool], bool] | None = None,
        confirmation_delay: float = 0,
        command_confirmed: Callable[[bool], None] | None = None,
        stability_state: Callable[[], tuple[bool | None, bool | None]] | None = None,
        stability_seconds: float = 0,
    ) -> None:
        self._send, self._changed, self._fault, self._clock = send, changed, fault, clock
        self._timeout, self._retry_delays = timeout, retry_delays
        # Delay Climate confirmation without extending service execution. Related: runtime.py.
        self._confirmation_delay = confirmation_delay
        self._command_confirmed = command_confirmed
        self._stability_state = stability_state
        self._stability_seconds = stability_seconds
        self._raw_state = None
        self._raw_since = self._stable_since = None
        self.observed: bool | None = None
        # Climate commands confirm their target separately from actual heat. See runtime.py.
        self._confirmed = confirmed or (lambda heating: self.observed is heating)
        self.changed_at = clock()
        self.desired = False
        self.pending: bool | None = None
        self.predictive_start_requested = False
        self.off_exhausted = False
        self._generation = 0
        self._task: asyncio.Task | None = None
        self._retired: set[asyncio.Task] = set()
        self._event = asyncio.Event()

    def observe(self, state: bool | None, *, initial: bool = False) -> bool:
        """Return whether a known-state transition was unexpected."""
        previous = self.observed
        unexpected = (not initial and previous is not None and state is not None
                      and state != previous and state != self.pending)
        if state != previous or initial:
            self.observed = state
            self.changed_at = self._clock()
        if state is False and self._confirmed(False):
            self.off_exhausted = False
        self._event.set()
        return unexpected

    # Re-arm bounded OFF retries once a transient actuation fault clears; related: runtime.py.
    def clear_off_exhausted(self) -> None:
        self.off_exhausted = False

    # Wake Climate confirmation without changing the confirmed actuator state; related: runtime.py.
    def observe_raw(self, state: tuple[bool | None, bool | None]) -> None:
        if state != self._raw_state:
            self._raw_state = state
            self._raw_since = self._clock()
        self._event.set()

    async def _wait_stable(self, heating: bool, sent_at: float) -> None:
        """Wait within one fixed timeout for an unchanged expected Climate response."""
        deadline = sent_at + max(self._timeout, self._confirmation_delay + self._stability_seconds)
        async with asyncio.timeout(max(0, deadline - self._clock())):
            while True:
                self._event.clear()
                state = self._stability_state()
                if state != self._raw_state:
                    self._raw_state, self._raw_since = state, self._clock()
                if state[0] is heating and state[1] is not None:
                    since = max(sent_at, self._raw_since)
                    remaining = max(since + self._stability_seconds,
                                    sent_at + self._confirmation_delay) - self._clock()
                    if remaining <= 0:
                        self._stable_since = since
                        return
                    try:
                        await asyncio.wait_for(self._event.wait(), remaining)
                    except TimeoutError:
                        pass
                else:
                    await self._event.wait()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    # Retain the ON origin through Climate target confirmation; related: runtime.py.
    def request(self, heating: bool, *, retry: bool = False, force: bool = False,
                predictive_start: bool = False) -> None:
        """Coalesce identical requests; OFF preempts a pending ON immediately."""
        if retry and not self.busy:
            self.off_exhausted = False
        if self.busy and self.desired == heating:
            return
        if self.busy and not self.desired and heating:
            # A new heat demand cannot interrupt an unfinished OFF confirmation.
            return
        superseded_on = self.busy and self.desired
        if self.busy:
            self._task.cancel()
            self._retired.add(self._task)
            self._task.add_done_callback(self._retired.discard)
        self.desired = heating
        self._generation += 1
        self.pending = None
        if ((self._confirmed(heating) and not superseded_on and not force)
                or (not heating and self.off_exhausted)):
            if not heating:
                self.predictive_start_requested = False
            self._task = None
            return
        self.predictive_start_requested = heating and predictive_start
        generation = self._generation
        self._stable_since = None
        self.pending = heating
        self._task = asyncio.create_task(
            self._run(heating, generation), name="adaptive_floor_heating_switch"
        )

    async def _run(self, heating: bool, generation: int) -> None:
        """Bound service execution and state confirmation with the same timeout."""
        delays = (0.0,) if heating else (0.0, *self._retry_delays)
        try:
            for delay in delays:
                if delay:
                    await asyncio.sleep(delay)
                if generation != self._generation:
                    return
                try:
                    async with asyncio.timeout(self._timeout):
                        self._event.clear()
                        sent_at = self._clock()
                        await self._send(heating)
                        while self._stability_state is None and not self._confirmation_delay and not self._confirmed(heating):
                            await self._event.wait()
                            self._event.clear()
                    if self._stability_state is not None:
                        await self._wait_stable(heating, sent_at)
                    elif self._confirmation_delay:
                        await asyncio.sleep(self._confirmation_delay)
                        if not self._confirmed(heating):
                            raise TimeoutError
                except Exception as err:
                    # Service exceptions are treated as failures, never success.
                    if generation != self._generation:
                        return
                    _LOGGER.debug("Switch command failed: %s", type(err).__name__)
                else:
                    self.pending = None
                    if self._command_confirmed is not None:
                        self._command_confirmed(heating)
                    return
            self._fault("actuation_fault")
            if heating:
                self._task = None
                self.pending = None
                self.request(False, force=True)
            else:
                self.off_exhausted = True
                _LOGGER.error("Heater OFF could not be confirmed after bounded retries")
        finally:
            if generation == self._generation:
                self.pending = None
                self._task = None
            self._changed()

    async def wait(self) -> bool:
        """Wait for the current command including any ON-failure OFF recovery."""
        while self._task is not None:
            task = self._task
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
        if self._confirmed(False) and self.observed is not False:
            # A Climate target can be confirmed before the heat source stops. See runtime.py.
            try:
                async with asyncio.timeout(self._timeout):
                    while self._confirmed(False) and self.observed is not False:
                        self._event.clear()
                        await self._event.wait()
            except TimeoutError:
                return False
        return self.observed is False and self._confirmed(False)

    async def close(self) -> None:
        """Cancel internal tasks after a confirmed stop or HA shutdown deadline."""
        self._generation += 1
        tasks = list(self._retired)
        if self._task is not None:
            tasks.append(self._task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self.pending = None
        self.predictive_start_requested = False
