"""Stops sending requests to a target that keeps failing."""

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum


class State(IntEnum):
    CLOSED = 0
    HALF_OPEN = 1
    OPEN = 2


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    window_s: float = 10.0
    min_samples: int = 10
    failure_rate: float = 0.5
    open_s: float = 15.0
    max_open_s: float = 120.0


class CircuitBreaker:
    """Opens when too many recent attempts failed, then lets one probe through at a time.

    Every `allow()` that returns True must be followed by exactly one of `succeeded()`,
    `failed()` or `abandoned()`.
    """

    def __init__(
        self,
        policy: BreakerPolicy = BreakerPolicy(),
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[State], None] = lambda _: None,
    ) -> None:
        self._policy = policy
        self._clock = clock
        self._on_change = on_change
        self._state = State.CLOSED
        self._recent: deque[tuple[float, bool]] = deque()
        self._failures = 0
        self._open_s = policy.open_s
        self._reopen_at = 0.0
        self._probing = False

    @property
    def state(self) -> State:
        return self._state

    def allow(self) -> bool:
        if self._state is State.OPEN and self._clock() >= self._reopen_at:
            self._move(State.HALF_OPEN)
            self._probing = False
        if self._state is State.HALF_OPEN and not self._probing:
            self._probing = True
            return True
        return self._state is State.CLOSED

    def succeeded(self) -> None:
        if self._state is State.CLOSED:
            self._record(ok=True)
            return
        # Any success is evidence of recovery, including a forced attempt while open.
        self._recent.clear()
        self._failures = 0
        self._open_s = self._policy.open_s
        self._move(State.CLOSED)

    def failed(self) -> None:
        if self._state is State.HALF_OPEN:
            self._open_s = min(self._open_s * 2, self._policy.max_open_s)
            self._open()
        elif self._state is State.CLOSED:
            self._record(ok=False)
            samples = len(self._recent)
            if (
                samples >= self._policy.min_samples
                and self._failures / samples >= self._policy.failure_rate
            ):
                self._open()

    def abandoned(self) -> None:
        """The attempt ended without saying anything about the target's health."""
        self._probing = False

    def _open(self) -> None:
        self._reopen_at = self._clock() + self._open_s
        self._move(State.OPEN)

    def _move(self, state: State) -> None:
        if state is not self._state:
            self._state = state
            self._on_change(state)

    def _record(self, *, ok: bool) -> None:
        now = self._clock()
        self._recent.append((now, ok))
        self._failures += not ok
        while self._recent[0][0] < now - self._policy.window_s:
            _, was_ok = self._recent.popleft()
            self._failures -= not was_ok


class RetryBudget:
    """Limits repeat attempts on the same target to a share of recent traffic.

    Failover needs no budget: each target sees a request at most once. Repeats are what
    multiply load on a provider that is already struggling.
    """

    def __init__(self, share: float = 0.2, reserve: float = 10.0) -> None:
        self._share = share
        self._reserve = reserve
        self._balance = reserve

    def deposit(self) -> None:
        self._balance = min(self._balance + self._share, self._reserve)

    def take(self) -> bool:
        if self._balance < 1:
            return False
        self._balance -= 1
        return True
