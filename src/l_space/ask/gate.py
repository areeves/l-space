"""The gate in front of the model: who may ask now, who waits, and who is refused.

The model server is the one resource every user shares, so without a limit in the application
questions would queue invisibly inside it. A question that needs the model takes one slot before
its first call and keeps it to the end (see ``AskService``), so it is never queued twice, and one
answered entirely from the cache never comes here. When all slots are taken it waits in
a first-come, first-served queue of limited depth, for a limited time, and a user has at most
one question in the gate or the queue. Everything else is refused with an estimate of when to
try again.

State is per process: with several workers each would have its own slots, so the app refuses to
start with more than one.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from statistics import median

from l_space.core.settings import Settings

_SAMPLES = 20  # recent run times behind the Retry-After estimate


class GateRefused(RuntimeError):
    """The question may not run. ``detail`` says why (safe to show); ``retry_after`` is a
    whole number of seconds, at least 1, after which trying again is likely to work;
    ``queue_depth`` is how many were waiting when the question arrived."""

    detail = "The model is busy. Try again later."

    def __init__(self, retry_after: int, queue_depth: int = 0):
        super().__init__(self.detail)
        self.retry_after = retry_after
        self.queue_depth = queue_depth


class QueueFull(GateRefused):
    detail = "Too many questions are already waiting for the model. Try again later."


class WaitedTooLong(GateRefused):
    detail = "Your question waited too long for the model. Try again later."


class AlreadyAsking(GateRefused):
    detail = "You already have a question running. Wait for its answer before asking another."


class LlmGate:
    """``parallelism`` slots and a FIFO queue of at most ``queue_depth`` behind them."""

    def __init__(
        self,
        parallelism: int = 1,
        queue_depth: int = 3,
        max_wait: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.parallelism, self.queue_depth, self.max_wait = parallelism, queue_depth, max_wait
        self._clock = clock
        self._lock = threading.Lock()
        self._running = 0
        # Waiting questions, oldest first. An event is set when its question is given a slot.
        self._queue: deque[threading.Event] = deque()
        # Everyone inside, with the event they queued on (None if they never had to wait).
        self._users: dict[int, threading.Event | None] = {}
        self._run_times: deque[float] = deque(maxlen=_SAMPLES)

    @classmethod
    def from_settings(cls, settings: Settings) -> "LlmGate":
        return cls(
            parallelism=settings.llm_parallelism,
            queue_depth=settings.llm_queue_depth,
            max_wait=settings.llm_max_wait_seconds,
        )

    @property
    def running(self) -> int:
        """Questions holding a slot."""
        with self._lock:
            return self._running

    @property
    def waiting(self) -> int:
        """Questions in the queue."""
        with self._lock:
            return len(self._queue)

    @contextmanager
    def slot(self, user_id: int) -> Iterator[int]:
        """Hold a slot for ``user_id`` for the length of the block, waiting for one if need be.
        Yields how many questions were already waiting when this one arrived.

        Raises ``AlreadyAsking``, ``QueueFull`` or ``WaitedTooLong`` (all ``GateRefused``)
        instead of entering the block. The slot is given up however the block ends; only runs
        that end normally count towards the Retry-After estimate, so a backend that fails at
        once does not make the estimate look quick.
        """
        depth = self._enter(user_id)
        run_time = None
        try:
            started = self._clock()
            yield depth
            run_time = self._clock() - started
        finally:
            with self._lock:
                if run_time is not None:
                    self._run_times.append(run_time)
                del self._users[user_id]
                self._pass_on_slot()

    def _enter(self, user_id: int) -> int:
        """Take a slot, waiting if need be. Returns the queue depth found on arrival."""
        with self._lock:
            depth = len(self._queue)
            if user_id in self._users:
                raise AlreadyAsking(self._estimate(self._runs_until_done(user_id)), depth)
            # A slot is only ever free when nobody is queued (a freed one is handed straight to
            # the head of the queue), so taking it here cannot jump the queue.
            if self._running < self.parallelism:
                self._running += 1
                self._users[user_id] = None
                return depth
            if len(self._queue) >= self.queue_depth:
                raise QueueFull(self._estimate(1), depth)  # one run ending frees a place
            turn = threading.Event()
            self._queue.append(turn)
            self._users[user_id] = turn
        try:
            turn.wait(self.max_wait)
        except BaseException:
            with self._lock:
                del self._users[user_id]
                if turn.is_set():
                    self._pass_on_slot()
                else:
                    self._queue.remove(turn)
            raise
        with self._lock:
            # Checked under the lock: the slot may have arrived just as the wait ran out.
            if turn.is_set():
                return depth
            self._queue.remove(turn)
            del self._users[user_id]
            # Trying again means joining behind everyone who is still waiting.
            raise WaitedTooLong(self._estimate(len(self._queue) + 1), depth)

    def _pass_on_slot(self) -> None:
        """Give a finished slot to the longest-waiting question, or free it. Lock held."""
        if self._queue:
            self._queue.popleft().set()
        else:
            self._running -= 1

    def _runs_until_done(self, user_id: int) -> int:
        """How far off the end of this user's question is, in the units ``_estimate`` takes.
        Their own run counts as ``parallelism`` units, which comes to one whole run time there.
        Lock held."""
        turn = self._users[user_id]
        if turn not in self._queue:
            return self.parallelism  # running: one run time from now at most
        # Queued at position i: i + 1 runs must end to give it a slot, then comes its own run.
        return self._queue.index(turn) + 1 + self.parallelism

    def _estimate(self, runs: int) -> int:
        """Seconds until ``runs`` more runs have ended: the median recent run time, shared
        among the slots. Before any run has finished there is nothing to go on, so it is the
        longest a question is allowed to wait. Lock held."""
        if not self._run_times:
            seconds = self.max_wait
        else:
            seconds = median(self._run_times) * runs / self.parallelism
        return max(1, math.ceil(seconds))
