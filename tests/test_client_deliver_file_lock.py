"""A delivery pass waits for another process's lock on the outbox file no longer than its deadline before it
sends; once the server has answered, the answer is recorded whatever the wait."""

import json
import sqlite3
import threading
import time

from test_action_state import world_factory as world_factory  # noqa: F401
from test_shared_context import shared as shared  # noqa: F401

ARGS = {'content': 'A note held behind a lock.', 'filename': 'held.md', 'role': 'implementer', 'promote': False,
        'supersedes': None}

# Short pass deadlines are tested well before a holder lets go; these gaps absorb slow startup and coalesced
# timers without letting a wait for the holder look correct.
GRANT = 10.0
HOLD = 30.0
SEPARATE = 20.0
# A pass that waits for a writer and then for a reader: its deadline, and when the writer lets go. Ending at the
# deadline takes about 6 s; starting the wait over when the writer lets go would take about 9 s.
TWO_HOLDERS_DEADLINE = 6.0
WRITER_LETS_GO = 3.0
TWO_HOLDERS_BOUND = 7.5


def _holder(client, mode):
    other = sqlite3.connect(client.profile.state / 'outbox.sqlite3', timeout=0, check_same_thread=False)
    other.execute(f'BEGIN {mode}')
    return other


def _flush_within(client, seconds):
    started = time.monotonic()
    try:
        with client.deadline(seconds):
            result = client.flush()
    except sqlite3.OperationalError as error:  # the pass outwaited its deadline and then gave up on the file
        result = {'stopped': repr(error), 'delivered': 0}
    return result, time.monotonic() - started


def _guard_release(connection):
    lock = threading.Lock()
    released = False

    def release():
        nonlocal released
        with lock:
            if not released:
                released = True
                if connection.in_transaction:
                    connection.rollback()

    timer = threading.Timer(HOLD, release)
    timer.daemon = True
    timer.start()
    return timer, release


def _close_holder(connection, guard):
    timer, release = guard
    timer.cancel()
    release()
    timer.join(GRANT)
    connection.close()


def _close_holders(holders):
    for connection, guard in holders:
        _close_holder(connection, guard)


def test_a_pass_ends_within_its_deadline_while_another_process_holds_the_outbox_file(shared):
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'held-exclusive')
    other = _holder(client, 'EXCLUSIVE')
    guard = _guard_release(other)
    try:
        result, took = _flush_within(client, 1.0)
        assert took < SEPARATE, f'the pass waited {took:.2f} s for the outbox file past its 1 s deadline'
        assert result['stopped'] == 'E_BUSY' and result['delivered'] == 0, result
    finally:
        _close_holder(other, guard)
    entry = client.outbox.get('held-exclusive')
    assert (entry['state'], entry['attempts']) == ('pending', 0), entry


def test_a_pass_whose_attempt_cannot_be_recorded_in_time_sends_nothing(shared):
    """Another process holds the file's write lock: the pass reads its entry but cannot record the attempt; it
    ends within its deadline without sending, and the entry counts no attempt."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'held-immediate')
    sent = []
    real = client._send

    def send(channel, op, args, key, *rest, **kwargs):
        sent.append(op)
        return real(channel, op, args, key, *rest, **kwargs)

    client._send = send
    other = _holder(client, 'IMMEDIATE')
    guard = _guard_release(other)
    try:
        result, took = _flush_within(client, 1.0)
        assert took < SEPARATE, f'the pass waited {took:.2f} s to record its attempt past its 1 s deadline'
        assert result['stopped'] == 'E_BUSY', result
        assert 'capture' not in sent, sent
    finally:
        _close_holder(other, guard)
    entry = client.outbox.get('held-immediate')
    assert (entry['state'], entry['attempts']) == ('pending', 0), entry


def test_an_answer_the_file_cannot_take_in_time_is_answered_again_under_its_key_with_no_second_effect(
        shared, monkeypatch):
    """The server answered; another process then holds the file past the pass's deadline: the pass ends within its
    deadline with the entry pending, and the next pass gets the server's stored answer under the same key, so the
    entry is delivered with the first answer and the server's effect happened once."""
    from kelmo.server import ClientSession
    effects, write_capture = [], ClientSession.write_capture

    def counted(self, **kwargs):
        effects.append(kwargs.get('key'))
        return write_capture(self, **kwargs)

    monkeypatch.setattr(ClientSession, 'write_capture', counted)
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'answered-late')
    holders, answers = [], []
    real = client._send

    def send(channel, op, args, key, *rest, **kwargs):
        answer = real(channel, op, args, key, *rest, **kwargs)
        if op == 'capture':
            answers.append(answer)
            if len(answers) == 1:
                other = _holder(client, 'IMMEDIATE')
                guard = _guard_release(other)
                holders.append((other, guard))
        return answer

    client._send = send
    try:
        result, took = _flush_within(client, 1.0)
        assert 0.5 <= took < SEPARATE, f'the pass took {took:.2f} s for a 1 s deadline'
        assert result['stopped'] == 'E_BUSY' and result['reached'] is not True, result
        assert client.outbox.get('answered-late')['state'] == 'pending'
        _close_holders(holders)
        holders.clear()
        with client.deadline(5.0):
            client.flush()
    finally:
        _close_holders(holders)
    entry = client.outbox.get('answered-late')
    assert entry['state'] == 'delivered', (entry, result)
    assert len(answers) == 2 and answers[0] == answers[1], answers  # the stored answer, not a second effect
    assert effects == ['answered-late'], effects  # the server ran the capture once
    assert json.loads(entry['outcome']) == answers[0][1], entry


def test_an_answer_is_recorded_though_the_file_stays_held_past_the_outbox_wait(shared):
    """The file stays held for a second, longer than the outbox's own wait (made short here) and within the pass's
    deadline: the answer is recorded once the file is free, never left pending to be sent again."""
    client = shared.client()
    # The outbox's own wait made short: an answer recorded outside the pass's bounded wait would fail at 0.2 s.
    client.outbox.conn.execute('PRAGMA busy_timeout = 200')
    client.outbox.enqueue('capture', ARGS, 'answered-long-held')
    real = client._send

    def send(channel, op, args, key, *rest, **kwargs):
        answer = real(channel, op, args, key, *rest, **kwargs)
        if op == 'capture':
            other = _holder(client, 'IMMEDIATE')
            threading.Timer(1.0, lambda: (other.rollback(), other.close())).start()
        return answer

    client._send = send
    try:
        with client.deadline(5.0):
            client.flush()
    except sqlite3.OperationalError as error:
        raise AssertionError(f'the answer was dropped when the outbox wait ran out: {error}') from error
    entry = client.outbox.get('answered-long-held')
    assert entry['state'] == 'delivered', entry


def test_a_retryable_answer_while_the_file_is_held_ends_the_pass_within_its_deadline(shared):
    """The server answers retryable; noting the code needs the file, which another process holds: the note is
    skipped rather than waited for, and the pass ends within its deadline."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'retryable-held')
    holders = []
    real = client._send

    def send(channel, op, args, key, *rest, **kwargs):
        if op != 'capture':
            return real(channel, op, args, key, *rest, **kwargs)
        other = _holder(client, 'IMMEDIATE')
        holders.append((other, _guard_release(other)))
        return False, {'code': 'E_BUSY', 'message': 'busy', 'retryable': True, 'cut': False}

    client._send = send
    try:
        result, took = _flush_within(client, 1.0)
        assert took < SEPARATE, f'the pass waited {took:.2f} s to note a retryable answer past its 1 s deadline'
        assert result['stopped'] == 'E_BUSY', result
    finally:
        _close_holders(holders)


def test_a_pass_waits_for_another_thread_in_the_outbox_no_longer_than_its_deadline(shared):
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'thread-held')
    held, release = threading.Event(), threading.Event()

    def hold():
        with client.outbox._serial:
            held.set()
            release.wait(HOLD)

    holder = threading.Thread(target=hold, daemon=True)
    release_timer = threading.Timer(HOLD, release.set)
    release_timer.daemon = True
    try:
        holder.start()
        release_timer.start()
        assert held.wait(GRANT)
        result, took = _flush_within(client, 1.0)
        assert took < SEPARATE, f'the pass waited {took:.2f} s for another thread in the outbox'
        assert result['stopped'] == 'E_BUSY', result
    finally:
        release_timer.cancel()
        release.set()
        holder.join(GRANT)


def _reader(client):
    """Another process reading the outbox: its read transaction lets a write begin but keeps it from committing."""
    other = sqlite3.connect(client.profile.state / 'outbox.sqlite3', timeout=0, check_same_thread=False)
    other.execute('BEGIN')
    other.execute('SELECT COUNT(*) FROM entries').fetchone()
    return other


def test_an_attempt_whose_commit_a_reader_kept_back_is_never_counted_later(shared):
    """The attempt's update ran but its commit timed out behind a reader: the pass ends without sending, and the
    attempt does not reach the file later with the next write."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'reader-held')
    other = _reader(client)
    guard = _guard_release(other)
    try:
        result, took = _flush_within(client, 0.5)
        assert result['stopped'] == 'E_BUSY', result
    finally:
        _close_holder(other, guard)
    assert took < SEPARATE, took
    try:
        client.outbox.enqueue('capture', dict(ARGS, filename='later.md'), 'a-later-write')
        later = None
    except sqlite3.OperationalError as error:  # a transaction left open by the refused commit
        later = error
    assert later is None, f'the next write failed: {later!r}'
    entry = client.outbox.get('reader-held')
    assert (entry['state'], entry['attempts']) == ('pending', 0), entry


def test_a_cut_recorded_behind_a_reader_counts_once(shared):
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'cut-behind-reader')
    # The outbox's own wait made short: a cut recorded outside `_record`'s bounded wait would fail at 0.2 s.
    client.outbox.conn.execute('PRAGMA busy_timeout = 200')
    other = _reader(client)
    threading.Timer(1.0, lambda: (other.rollback(), other.close())).start()
    assert client._record(client.outbox.cut, 'cut-behind-reader') == 1
    assert client.outbox.conn.execute("SELECT cuts FROM entries WHERE idempotency_key='cut-behind-reader'"
                                      ).fetchone()[0] == 1


def test_a_pass_that_finds_the_file_busy_keeps_the_entrys_earlier_refusal(shared):
    """The outbox file is busy when the pass records its attempt, and free again at once: nothing about the entry
    failed, so it keeps the refusal the server gave it before, not a local E_BUSY."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'busy-once')
    client.outbox.note('busy-once', 'E_EARLIER')
    real, calls = client.outbox.attempt, []

    def attempt(key, *rest):
        calls.append(key)
        if len(calls) == 1:
            raise sqlite3.OperationalError('database is locked')  # busy once, free right after
        return real(key, *rest)

    client.outbox.attempt = attempt
    with client.deadline(5.0):
        result = client.flush()
    entry = client.outbox.get('busy-once')
    assert result['stopped'] == 'E_BUSY', result
    assert (entry['state'], entry['last_error']) == ('pending', 'E_EARLIER'), entry


def test_an_attempt_that_waits_for_a_writer_and_then_a_reader_ends_by_its_deadline(shared):
    """Another process holds the write lock for most of the deadline, and a third reads the file meanwhile: the
    attempt's update waits for the writer and its commit for the reader, and both waits together stay within one
    deadline."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'writer-then-reader')
    writer = _holder(client, 'IMMEDIATE')
    reader = _reader(client)
    writer_guard = _guard_release(writer)
    reader_guard = _guard_release(reader)
    writer_timer = threading.Timer(WRITER_LETS_GO, writer_guard[1])
    writer_timer.daemon = True
    writer_timer.start()
    try:
        result, took = _flush_within(client, TWO_HOLDERS_DEADLINE)
    finally:
        writer_timer.cancel()
        _close_holder(writer, writer_guard)
        _close_holder(reader, reader_guard)
    assert WRITER_LETS_GO <= took < TWO_HOLDERS_BOUND, f'the pass took {took:.2f} s against its 6 s deadline'
    assert result['stopped'] == 'E_BUSY', result
    entry = client.outbox.get('writer-then-reader')
    assert (entry['state'], entry['attempts']) == ('pending', 0), entry


def test_a_pass_stopped_by_its_own_held_outbox_does_not_report_the_server_reached(shared):
    """The channel is open but the outbox is held when the attempt is recorded: our queued writes did not go, so
    the pass does not report a reached server (the session hook then serves the cache, not a context that may
    predate them)."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'held-after-connect')

    def attempt(key, *rest):
        raise sqlite3.OperationalError('database is locked')

    client.outbox.attempt = attempt
    with client.deadline(5.0):
        result = client.flush()
    assert result['stopped'] == 'E_BUSY', result
    assert result['reached'] is not True, result


def test_a_pass_whose_next_entry_is_held_back_by_its_own_outbox_does_not_report_the_server_reached(shared):
    """The first of two entries goes out; the outbox is then held when the pass looks for the next one: a write of
    ours is still queued, so the pass does not report a reached server and the session hook serves the cache."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'first-goes')
    client.outbox.enqueue('capture', dict(ARGS, filename='second.md'), 'second-held')
    real, calls = client.outbox.next_pending, []

    def next_pending(*args):
        calls.append(args)
        if len(calls) == 2:
            raise sqlite3.OperationalError('database is locked')
        return real(*args)

    client.outbox.next_pending = next_pending
    with client.deadline(5.0):
        result = client.flush()
    assert result['delivered'] == 1 and result['stopped'] == 'E_BUSY', result
    assert result['reached'] is not True, result


def test_an_answer_that_cannot_be_recorded_within_the_deadline_ends_the_pass_and_stays_pending(shared):
    """Another process keeps the file past the pass's deadline for recording an answer: the pass gives up, ends with
    E_BUSY and leaves the entry pending, so the server answers its key again on a later pass, instead of waiting for
    as long as that process holds the file."""
    client = shared.client()
    # The outbox's own wait made short: only the pass's deadline decides how long the answer waits.
    client.outbox.conn.execute('PRAGMA busy_timeout = 100')
    client.outbox.enqueue('capture', ARGS, 'answered-never-recorded')
    real, holders = client._send, []

    def send(channel, op, args, key, *rest, **kwargs):
        answer = real(channel, op, args, key, *rest, **kwargs)
        if op == 'capture':
            other = _holder(client, 'IMMEDIATE')
            holders.append((other, _guard_release(other)))
        return answer

    client._send = send
    try:
        result, took = _flush_within(client, 0.5)
        assert took < SEPARATE, f'the pass waited {took:.2f} s to record an answer past its 0.5 s deadline'
        assert result['stopped'] == 'E_BUSY' and result['delivered'] == 0, result
        assert client.outbox.get('answered-never-recorded')['state'] == 'pending'
    finally:
        _close_holders(holders)


def test_an_answer_held_by_a_writer_then_a_reader_still_ends_the_pass_within_its_deadline(shared):
    """After the server answered, another process holds the file's write lock for most of the pass's time left,
    and a reader then keeps the commit back: the settle's commit waits only for what is left of the deadline, so the
    pass ends with E_BUSY on time and the entry stays pending for the server's stored answer."""
    client = shared.client()
    client.outbox.enqueue('capture', ARGS, 'writer-then-reader')
    others = []
    timers = []
    real = client._send

    def send(channel, op, args, key, *rest, **kwargs):
        answer = real(channel, op, args, key, *rest, **kwargs)
        if op == 'capture' and not others:
            writer = _holder(client, 'IMMEDIATE')
            reader = _reader(client)
            writer_guard, reader_guard = _guard_release(writer), _guard_release(reader)
            others.extend([(writer, writer_guard), (reader, reader_guard)])
            writer_timer = threading.Timer(WRITER_LETS_GO, writer_guard[1])
            writer_timer.daemon = True
            writer_timer.start()
            timers.append(writer_timer)
        return answer

    client._send = send
    try:
        result, took = _flush_within(client, TWO_HOLDERS_DEADLINE)
        assert WRITER_LETS_GO <= took < TWO_HOLDERS_BOUND, f'the pass took {took:.2f} s against its 6 s deadline'
        assert result['stopped'] == 'E_BUSY' and result['reached'] is not True, result
    finally:
        for timer in timers:
            timer.cancel()
        _close_holders(others)
    assert client.outbox.get('writer-then-reader')['state'] == 'pending'
    with client.deadline(5.0):  # the refused commit left no transaction open: the next pass records the answer
        client.flush()
    assert client.outbox.get('writer-then-reader')['state'] == 'delivered'
