"""The owner lock of the edge core: reentrant, with urgent callers (hooks) served before ordinary ones, and taken
only by a call that touches the outbox.

A waiter is known to be queued through a hook on the condition's `wait`, not by sleeping, so each thread starts
only once the one before it is blocked.
"""

import threading

from kelmo.core.edge_core import OwnerLock
from kelmo.errors import KelmoError
from module_clock import own_clock


class Context:
    """The CoreLink context of one call: how much of its deadline is left."""

    def __init__(self, remaining):
        self._remaining = remaining

    def remaining(self):
        return self._remaining

    def check(self):
        """Never cancelled, never past its deadline."""


def call_in_thread(function, *args, **kwargs):
    """Runs the call in a daemon thread. The returned `wait` joins the thread and gives the call's result, or the
    exception it raised; a call still blocked after the timeout fails the test."""
    outcome = []

    def run():
        try:
            outcome.append(function(*args, **kwargs))
        except Exception as error:  # noqa: BLE001 - the test asserts on what the call did
            outcome.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()

    def wait(timeout=10):
        thread.join(timeout)
        assert not thread.is_alive(), 'the call is still blocked'
        return outcome[0]

    return wait


def take(lock, urgent=False, timeout=5):
    """Acquires the lock, gives it back at once, and reports whether it was got."""
    got = lock.acquire(timeout=timeout, urgent=urgent)
    if got:
        lock.release()
    return got


def count_waits(lock, monkeypatch):
    """Returns a semaphore released each time a thread starts to wait on the lock. The waiter is queued before it
    gives up the condition, and it holds the condition while it calls wait, so a release of the lock made after the
    semaphore was taken wakes that waiter."""
    arrived = threading.Semaphore(0)
    wait = lock._condition.wait

    def recording_wait(timeout=None):
        arrived.release()
        return wait(timeout)

    monkeypatch.setattr(lock._condition, 'wait', recording_wait)
    return arrived


def test_reentrant_hold_is_released_only_by_the_outermost_release():
    lock = OwnerLock()
    assert lock.acquire()
    assert lock.acquire(timeout=0)
    lock.release()
    assert call_in_thread(take, lock, timeout=0)() is False
    lock.release()
    assert call_in_thread(take, lock, timeout=0)() is True


def test_urgent_waiter_gets_the_lock_before_an_earlier_ordinary_waiter(monkeypatch):
    lock = OwnerLock()
    arrived = count_waits(lock, monkeypatch)
    order = []

    def take_and_record(name, urgent):
        got = lock.acquire(timeout=5, urgent=urgent)
        if got:
            order.append(name)
            lock.release()
        return got

    lock.acquire()
    ordinary = call_in_thread(take_and_record, 'ordinary', False)
    assert arrived.acquire(timeout=5)
    urgent = call_in_thread(take_and_record, 'urgent', True)
    assert arrived.acquire(timeout=5)
    lock.release()
    assert urgent() is True
    assert ordinary() is True
    assert order == ['urgent', 'ordinary']


def test_a_new_ordinary_caller_never_goes_ahead_of_a_woken_ordinary_waiter(monkeypatch):
    """The holder releases; the ordinary waiter it woke has not yet taken the condition back when another ordinary
    caller arrives. The newcomer must not take the lock ahead of the waiter."""
    lock = OwnerLock()
    arrived = threading.Semaphore(0)
    woken, gate = threading.Event(), threading.Event()
    wait = lock._condition.wait

    def wait_then_pause_once(timeout=None):
        arrived.release()
        result = wait(timeout)
        if not woken.is_set():
            # Woken: give the condition up for a moment, as a scheduler may, before re-checking the turn.
            woken.set()
            lock._condition._lock.release()
            gate.wait(5)
            lock._condition._lock.acquire()
        return result

    monkeypatch.setattr(lock._condition, 'wait', wait_then_pause_once)
    order = []

    def take_and_record(name, timeout):
        got = lock.acquire(timeout=timeout)
        if got:
            order.append(name)
            lock.release()
        return got

    lock.acquire()
    waiter = call_in_thread(take_and_record, 'waiter', 5)
    assert arrived.acquire(timeout=5)
    lock.release()
    assert woken.wait(5)
    newcomer = call_in_thread(take_and_record, 'newcomer', 0)
    try:
        assert newcomer() is False, order
    finally:
        gate.set()
    assert waiter() is True
    assert order == ['waiter']


def test_timed_out_urgent_waiter_does_not_hold_back_ordinary_waiters(monkeypatch):
    lock = OwnerLock()
    arrived = count_waits(lock, monkeypatch)
    lock.acquire()
    urgent = call_in_thread(take, lock, urgent=True, timeout=0.1)
    assert arrived.acquire(timeout=5)
    assert urgent() is False
    ordinary = call_in_thread(take, lock)
    assert arrived.acquire(timeout=5)
    lock.release()
    assert ordinary() is True


def test_zero_timeout_returns_at_once_on_a_held_or_a_free_lock():
    lock = OwnerLock()
    lock.acquire()
    held = call_in_thread(take, lock, timeout=0)
    assert held(timeout=1) is False
    lock.release()
    assert lock.acquire(timeout=0) is True
    lock.release()


def test_release_by_a_thread_that_does_not_hold_the_lock_raises():
    lock = OwnerLock()
    lock.acquire()
    refused = call_in_thread(lock.release)
    assert isinstance(refused(), RuntimeError)
    assert call_in_thread(take, lock, timeout=0)() is False
    lock.release()


def record_acquires(core, monkeypatch):
    """Lists the `urgent` flag of each owner-lock acquire the calling thread makes from now on."""
    flags = []
    acquire = core._owner.acquire
    caller = threading.get_ident()

    def recording(timeout=None, urgent=False):
        if threading.get_ident() == caller:
            flags.append(urgent)
        return acquire(timeout=timeout, urgent=urgent)

    monkeypatch.setattr(core._owner, 'acquire', recording)
    return flags


def test_a_hook_that_queues_takes_the_owner_lock_urgently(edge, monkeypatch):
    core, client, _ = edge
    flags = record_acquires(core, monkeypatch)
    body = {'action': 'session-stop', 'payload': {}, 'context': {'provider': 'claude'}}

    assert core.handle_hook(Context(12.5), body) == {}

    assert flags == [True]
    assert [action for _, action, *_ in client.captured] == ['session-stop']


def test_a_tool_that_writes_takes_the_owner_lock_ordinarily(edge, monkeypatch):
    core, client, _ = edge
    flags = record_acquires(core, monkeypatch)
    monkeypatch.setattr(core, 'tools', lambda: {'stub': client.write})

    assert core.handle_tool(Context(12.5), {'tool': 'stub', 'arguments': {}}) == {}

    assert flags == [False]


def test_a_tool_that_only_reads_never_takes_the_owner_lock(edge, monkeypatch):
    core, _, _ = edge
    flags = record_acquires(core, monkeypatch)
    monkeypatch.setattr(core, 'tools', lambda: {'stub': lambda: {'read': True}})

    assert core.handle_tool(Context(12.5), {'tool': 'stub', 'arguments': {}}) == {'read': True}

    assert flags == []


def test_a_read_answers_while_another_caller_holds_the_outbox(edge, monkeypatch):
    core, _, _ = edge
    monkeypatch.setattr(core, 'tools', lambda: {'stub': lambda: {'read': True}})
    core._owner.acquire()
    try:
        read = call_in_thread(core.handle_tool, Context(12.5), {'tool': 'stub', 'arguments': {}})
        assert read(timeout=5) == {'read': True}
    finally:
        core._owner.release()


def test_a_write_that_cannot_get_the_outbox_in_time_is_refused_as_busy(edge, monkeypatch):
    core, client, _ = edge
    monkeypatch.setattr(core, 'tools', lambda: {'stub': client.write})
    client.wait_seconds = 0.05
    core._owner.acquire()
    try:
        refused = call_in_thread(core.handle_tool, Context(12.5), {'tool': 'stub', 'arguments': {}})(timeout=5)
    finally:
        core._owner.release()

    assert isinstance(refused, KelmoError)
    assert (refused.code, refused.retryable) == ('E_BUSY', True)


def test_a_waiter_woken_after_its_deadline_gives_up_though_the_lock_is_free(monkeypatch):
    """The holder lets go just as the waiter's deadline passes: the waiter wakes to a free lock, too late. The
    clock is the test's, so the moment is exact."""
    import kelmo.core.edge_core as edge_core

    lock = OwnerLock()
    arrived = count_waits(lock, monkeypatch)
    clock = [100.0]
    own_clock(monkeypatch, edge_core, monotonic=lambda: clock[0])
    lock.acquire()
    waiter = call_in_thread(take, lock, timeout=1.0)
    assert arrived.acquire(timeout=5)
    clock[0] = 101.5  # its deadline (101.0) passed while it waited
    lock.release()

    assert waiter() is False


def test_a_waiter_whose_time_ran_out_does_not_hold_back_a_newcomer_before_it_leaves():
    """A waiter whose timeout passed stays queued until its thread gets the condition back and leaves; a newcomer
    that comes to the free lock in that moment takes it, since the waiter can no longer."""
    import time
    lock = OwnerLock()
    expired = object()
    with lock._condition:
        lock._waiting[False].append(expired)
        lock._ends[expired] = time.monotonic() - 1
    try:
        assert take(lock, timeout=0) is True
    finally:
        with lock._condition:
            lock._waiting[False].remove(expired)


def test_a_waiter_woken_after_its_time_ran_out_does_not_take_the_lock(monkeypatch):
    """The holder lets go while a waiter's timeout has already passed: the waiter that wakes then returns False
    instead of taking the lock late and holding back a caller still within its time."""
    from kelmo.core import edge_core
    lock = OwnerLock()
    lock._holder, lock._count = 'another thread', 1
    clock = [100.0]
    own_clock(monkeypatch, edge_core, monotonic=lambda: clock[0])

    def released_while_waiting(timeout=None):
        clock[0] += 10  # the waiter's 1 s ran out while it waited
        lock._holder, lock._count = None, 0

    monkeypatch.setattr(lock._condition, 'wait', released_while_waiting)
    assert lock.acquire(timeout=1) is False
    assert lock._holder is None
