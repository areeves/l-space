"""The gate in front of the model: slots, the queue, refusals and the Retry-After estimate."""

import threading
import time
from contextlib import suppress

import pytest

from l_space.ask import gate as gate_module
from l_space.ask.gate import AlreadyAsking, LlmGate, QueueFull, WaitedTooLong
from l_space.core.settings import Settings


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting for the gate"
        time.sleep(0.001)


class Question:
    """One user's question on its own thread: it enters the gate and stays until released."""

    def __init__(self, gate, user_id, log=None):
        self.gate, self.user_id, self.log = gate, user_id, log
        self.inside, self.leave = threading.Event(), threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            with self.gate.slot(self.user_id):
                if self.log is not None:
                    self.log.append(self.user_id)
                self.inside.set()
                assert self.leave.wait(5)
        except Exception as exc:  # noqa: BLE001 - handed to the test thread
            self.error = exc

    def finish(self):
        self.leave.set()
        self.thread.join(5)
        assert not self.thread.is_alive()


def queued(gate, user_id, log=None):
    """A question that has to wait: returns once it is in the queue."""
    before = gate.waiting
    question = Question(gate, user_id, log)
    wait_until(lambda: gate.waiting == before + 1)
    assert not question.inside.is_set()
    return question


def running(gate, user_id, log=None):
    question = Question(gate, user_id, log)
    assert question.inside.wait(5)
    return question


def refusal(gate, user_id):
    """The error a question gets when it is refused on the spot."""
    with pytest.raises((AlreadyAsking, QueueFull, WaitedTooLong)) as caught, gate.slot(user_id):
        pytest.fail("the question was let in")
    return caught.value


def assert_idle(gate):
    assert (gate.running, gate.waiting) == (0, 0)
    assert gate._users == {}


@pytest.mark.parametrize("slots, depth", [(1, 3), (2, 2), (3, 0)])
def test_slots_run_the_queue_waits_and_the_rest_are_refused(slots, depth):
    gate = LlmGate(slots, depth)
    inside = [running(gate, n) for n in range(slots)]
    behind = [queued(gate, slots + n) for n in range(depth)]
    for extra in (100, 101):
        assert isinstance(refusal(gate, extra), QueueFull)
    assert (gate.running, gate.waiting) == (slots, depth)
    for question in [*inside, *behind]:
        assert question.inside.wait(5)
        question.finish()
        assert question.error is None
    assert_idle(gate)


def test_the_queue_is_first_come_first_served():
    gate, order = LlmGate(1, 5), []
    questions = [running(gate, 0, order)]
    questions += [queued(gate, n, order) for n in range(1, 6)]
    for n, question in enumerate(questions):
        question.finish()
        if n + 1 < len(questions):
            assert questions[n + 1].inside.wait(5)
        assert order == list(range(min(n + 2, len(questions))))  # one at a time, in turn
    assert_idle(gate)


def test_a_newcomer_cannot_take_a_freed_slot_from_the_queue():
    gate, order = LlmGate(1, 3), []
    first = running(gate, 1, order)
    second = queued(gate, 2, order)
    first.finish()
    third = Question(gate, 3, order)  # arrives just after the slot has changed hands
    assert second.inside.wait(5)
    wait_until(lambda: gate.waiting == 1)
    assert order == [1, 2] and not third.inside.is_set()
    second.finish()
    assert third.inside.wait(5)
    third.finish()
    assert_idle(gate)


def test_a_question_that_waits_too_long_is_refused_and_leaves_the_queue():
    gate = LlmGate(1, 1, max_wait=0.2)
    holder = running(gate, 1)
    started = time.monotonic()
    assert isinstance(refusal(gate, 2), WaitedTooLong)
    assert 0.2 <= time.monotonic() - started < 3
    assert (gate.running, gate.waiting) == (1, 0)
    assert isinstance(refusal(gate, 2), WaitedTooLong)  # not "already asking": it really left
    holder.finish()
    with gate.slot(2):
        pass
    assert_idle(gate)


def test_with_no_waiting_allowed_a_queued_question_is_refused_at_once():
    gate = LlmGate(1, 1, max_wait=0)
    holder = running(gate, 1)
    assert refusal(gate, 2).retry_after == 1  # never 0
    holder.finish()
    assert_idle(gate)


@pytest.mark.parametrize("state", ["running", "queued"])
def test_one_user_cannot_have_a_second_question_in_the_gate_or_the_queue(state):
    gate = LlmGate(1, 3)
    if state == "running":
        mine = [running(gate, 1)]
    else:
        mine = [running(gate, 9), queued(gate, 1)]
    for _ in range(5):
        assert isinstance(refusal(gate, 1), AlreadyAsking)
    assert gate.waiting == len(mine) - 1  # the repeats took no places
    other = queued(gate, 2)  # so there is still room for someone else
    for question in [*mine, other]:
        assert question.inside.wait(5)
        question.finish()
    with gate.slot(1):  # and the user may ask again afterwards
        pass
    assert_idle(gate)


def test_a_repeat_from_a_user_is_reported_as_such_even_when_the_queue_is_full():
    gate = LlmGate(1, 0)
    holder = running(gate, 1)
    assert isinstance(refusal(gate, 1), AlreadyAsking)
    assert isinstance(refusal(gate, 2), QueueFull)
    holder.finish()


@pytest.mark.parametrize("error", [RuntimeError("bug"), KeyboardInterrupt()])
def test_the_slot_is_released_when_the_question_fails(error):
    gate = LlmGate(1, 1)
    with pytest.raises(type(error)), gate.slot(1):
        raise error
    assert_idle(gate)
    with gate.slot(1):
        assert gate.running == 1


def test_a_failing_question_hands_its_slot_to_the_next_in_line():
    gate = LlmGate(1, 1)
    waiter = None
    with pytest.raises(RuntimeError), gate.slot(1):
        waiter = queued(gate, 2)
        raise RuntimeError("bug")
    assert waiter.inside.wait(5)
    waiter.finish()
    assert_idle(gate)


def interrupted_wait(monkeypatch, outcome):
    """Make the next queued wait run ``outcome`` instead of blocking, to force a race."""

    class Turn(threading.Event):
        def wait(self, timeout=None):
            return outcome()

    monkeypatch.setattr(gate_module.threading, "Event", Turn)


def test_a_slot_that_arrives_as_the_wait_runs_out_is_used(monkeypatch):
    gate = LlmGate(1, 1)
    holder = gate.slot(1)
    holder.__enter__()

    def freed_just_too_late():
        holder.__exit__(None, None, None)
        return False  # the wait reports a timeout, but the slot has been handed over

    interrupted_wait(monkeypatch, freed_just_too_late)
    with gate.slot(2):
        assert (gate.running, gate.waiting) == (1, 0)
    assert_idle(gate)


@pytest.mark.parametrize("slot_arrived", [False, True])
def test_an_interrupted_wait_leaves_nothing_behind(monkeypatch, slot_arrived):
    gate = LlmGate(1, 1)
    holder = gate.slot(1)
    holder.__enter__()

    def interrupt():
        if slot_arrived:
            holder.__exit__(None, None, None)
        raise KeyboardInterrupt

    interrupted_wait(monkeypatch, interrupt)
    with pytest.raises(KeyboardInterrupt), gate.slot(2):
        pytest.fail("the question was let in")
    if not slot_arrived:
        assert (gate.running, gate.waiting) == (1, 0)
        holder.__exit__(None, None, None)
    assert_idle(gate)


# --- the Retry-After estimate ----------------------------------------------------------------


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def timed_run(gate, clock, seconds, error=None):
    with suppress(RuntimeError), gate.slot(0):
        clock.now += seconds
        if error:
            raise error


def test_before_any_run_has_finished_the_estimate_is_the_longest_wait():
    gate = LlmGate(1, 0, max_wait=42.5)
    holder = running(gate, 1)
    assert refusal(gate, 2).retry_after == 43  # rounded up
    assert refusal(gate, 1).retry_after == 43
    holder.finish()


def test_a_full_queue_estimates_one_run_shared_among_the_slots():
    clock = Clock()
    for slots, expected in ((1, 18), (2, 9), (4, 5)):
        gate = LlmGate(slots, 0, clock=clock)
        timed_run(gate, clock, 18)
        holders = [running(gate, n) for n in range(1, slots + 1)]
        assert refusal(gate, 99).retry_after == expected
        for holder in holders:
            holder.finish()


def test_the_estimate_is_the_median_of_the_recent_successful_runs():
    clock = Clock()
    gate = LlmGate(1, 0, clock=clock)
    for seconds in (10, 12, 500):  # one slow outlier does not move the middle much
        timed_run(gate, clock, seconds)
    timed_run(gate, clock, 0, error=RuntimeError("down"))  # failures are not samples
    timed_run(gate, clock, 0, error=RuntimeError("down"))
    holder = running(gate, 1)
    assert refusal(gate, 2).retry_after == 12
    holder.finish()


def test_old_run_times_are_forgotten():
    clock = Clock()
    gate = LlmGate(1, 0, clock=clock)
    for seconds in [100] * 20 + [7] * 20:
        timed_run(gate, clock, seconds)
    holder = running(gate, 1)
    assert refusal(gate, 2).retry_after == 7
    holder.finish()


def test_a_repeat_question_waits_for_the_users_own_one_to_finish():
    clock = Clock()
    gate = LlmGate(1, 3, clock=clock)
    timed_run(gate, clock, 10)
    questions = [running(gate, 1), queued(gate, 2), queued(gate, 3)]
    assert refusal(gate, 1).retry_after == 10  # running
    assert refusal(gate, 2).retry_after == 20  # next in line: this run, then their own
    assert refusal(gate, 3).retry_after == 30
    clock.now += 10
    questions[0].finish()
    assert questions[1].inside.wait(5)
    assert refusal(gate, 2).retry_after == 10  # promoted from the queue: now running
    assert refusal(gate, 3).retry_after == 20
    for question in questions[1:]:
        assert question.inside.wait(5)
        question.finish()


def test_after_waiting_too_long_the_estimate_counts_those_still_waiting():
    clock = Clock()
    gate = LlmGate(1, 3, max_wait=1.0, clock=clock)
    timed_run(gate, clock, 10)
    holder = running(gate, 1)
    first = queued(gate, 2)
    time.sleep(0.4)  # so their waits run out well apart
    second = queued(gate, 3)
    first.thread.join(5)  # times out while the second is still waiting
    assert isinstance(first.error, WaitedTooLong) and first.error.retry_after == 20
    second.thread.join(5)
    assert isinstance(second.error, WaitedTooLong) and second.error.retry_after == 10
    holder.finish()
    assert_idle(gate)


# --- settings --------------------------------------------------------------------------------


def test_the_gate_is_built_from_the_settings():
    default = LlmGate.from_settings(Settings(_env_file=None))
    assert (default.parallelism, default.queue_depth, default.max_wait) == (1, 3, 60.0)


def test_the_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("L_SPACE_LLM_PARALLELISM", "2")
    monkeypatch.setenv("L_SPACE_LLM_QUEUE_DEPTH", "0")
    monkeypatch.setenv("L_SPACE_LLM_MAX_WAIT_SECONDS", "1.5")
    gate = LlmGate.from_settings(Settings(_env_file=None))
    assert (gate.parallelism, gate.queue_depth, gate.max_wait) == (2, 0, 1.5)


@pytest.mark.parametrize(
    "name, value",
    [
        ("llm_parallelism", 0),
        ("llm_queue_depth", -1),
        ("llm_max_wait_seconds", -1),
        ("llm_max_wait_seconds", float("inf")),
        ("llm_max_wait_seconds", float("nan")),
    ],
)
def test_nonsense_limits_are_refused(name, value):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **{name: value})


@pytest.mark.parametrize("slots, depth", [(1, 32), (33, 0), (20, 13)])
def test_the_gate_cannot_be_big_enough_to_take_every_request_thread(slots, depth):
    with pytest.raises(ValueError, match="the most allowed is 32"):
        Settings(_env_file=None, llm_parallelism=slots, llm_queue_depth=depth)


@pytest.mark.parametrize("slots, depth", [(1, 31), (32, 0)])
def test_the_largest_allowed_gate(slots, depth):
    Settings(_env_file=None, llm_parallelism=slots, llm_queue_depth=depth)
