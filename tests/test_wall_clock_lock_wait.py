"""A wait for another connection's lock that must end by a deadline is timed by the clock, not by SQLite.

SQLite's busy timeout adds up the sleeps it asks for. Where the system wakes sleepers late (macOS coalesces timers
for a background process; a loaded VM does the same), a 1 s timeout waited more than 2 s. `retry_busy` reads the
clock after every pause instead, and the outbox commits a write on its own inside a wait, so a commit that meets a
reader is tried again without doing the write twice.
"""

import sqlite3
import time
import types

import pytest

from kelmo.client import Outbox
from kelmo.errors import BUSY_PAUSES, retry_busy, sqlite_busy


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'held.sqlite3'
    setup = sqlite3.connect(path)
    setup.execute('CREATE TABLE t (x)')
    setup.commit()
    setup.close()
    return path


def held(path, *statements):
    """Another connection that ran `statements` and keeps their lock until the test lets go."""
    other = sqlite3.connect(path, timeout=0, isolation_level=None, check_same_thread=False)
    for statement in statements:
        other.execute(statement)
    return other


def test_a_wait_whose_pauses_run_twenty_times_long_still_ends_with_the_first_look_past_its_deadline(
        database, monkeypatch):
    """On a clock the test moves itself, so what the wait reads and what the test reads are the same instant. The
    deadline falls inside the fourth pause, which is cut to the time left."""
    import kelmo.errors as errors

    now = [1000.0]
    monkeypatch.setattr(errors, 'time', types.SimpleNamespace(monotonic=lambda: now[0]))
    other = held(database, 'BEGIN EXCLUSIVE')
    conn = sqlite3.connect(database, timeout=0, isolation_level=None)
    events = []
    until = now[0] + 0.165  # pauses of 1, 2 and 5 ms run 20, 40 and 100 ms, leaving 5 ms before the fourth

    def late_sleep(seconds):  # a sleeper woken twenty times later than it asked
        events.append(('pause', seconds, until - now[0]))
        now[0] += seconds * 20

    def step():
        events.append(('try', None, until - now[0]))
        return conn.execute('BEGIN IMMEDIATE')

    try:
        with pytest.raises(sqlite3.OperationalError) as raised:
            retry_busy(step, until, sleep=late_sleep)
    finally:
        other.rollback()
        conn.close()
        other.close()

    assert sqlite_busy(raised.value)
    pauses = [event for event in events if event[0] == 'pause']
    assert [seconds for _, seconds, _ in pauses[:3]] == list(BUSY_PAUSES[:3]), pauses
    # No pause is asked longer than SQLite's own, nor longer than the time left when it is asked; the last one
    # is the time left itself.
    assert all(seconds <= max(BUSY_PAUSES) and seconds <= left for _, seconds, left in pauses), pauses
    assert len(pauses) == 4 and pauses[-1][1] == pauses[-1][2] < BUSY_PAUSES[3], pauses
    # A try follows every pause, and the wait ends with the try after the last one: no pause is taken once the
    # clock is past the deadline, however long the pauses ran.
    assert [kind for kind, _, _ in events] == ['try', 'pause'] * len(pauses) + ['try'], events


def test_a_lock_given_up_inside_the_wait_lets_the_step_through(database):
    """The holder lets go during the first pause: the next try goes through, long before the deadline."""
    other = held(database, 'BEGIN EXCLUSIVE')
    conn = sqlite3.connect(database, timeout=0, isolation_level=None)
    tries, pauses = [], []

    def step():
        tries.append(True)
        return conn.execute('BEGIN IMMEDIATE')

    def pause(seconds):
        if not pauses:
            other.rollback()
        pauses.append(seconds)
        time.sleep(seconds)

    try:
        retry_busy(step, time.monotonic() + 30.0, sleep=pause)
        conn.execute('ROLLBACK')
    finally:
        conn.close()
        other.close()
    assert (len(tries), len(pauses)) == (2, 1), (tries, pauses)


def test_a_failure_that_is_no_lock_is_raised_at_once(database):
    conn = sqlite3.connect(database, timeout=0, isolation_level=None)
    tries = []

    def step():
        tries.append(True)
        return conn.execute('SELECT * FROM no_such_table')

    try:
        with pytest.raises(sqlite3.OperationalError, match='no such table'):
            retry_busy(step, time.monotonic() + 5.0)
    finally:
        conn.close()
    assert len(tries) == 1


@pytest.mark.parametrize('code, message', [
    (sqlite3.SQLITE_LOCKED, 'database table is locked'),
    (sqlite3.SQLITE_BUSY, 'cannot commit transaction - SQL statements in progress'),
])
def test_a_lock_that_no_other_connection_holds_is_raised_at_once(code, message):
    """A conflict inside this connection does not end when another one lets go: waiting would only spend the
    deadline."""
    tries = []

    def step():
        tries.append(True)
        error = sqlite3.OperationalError(message)
        error.sqlite_errorcode = code
        raise error

    with pytest.raises(sqlite3.OperationalError, match=message):
        retry_busy(step, time.monotonic() + 5.0)
    assert len(tries) == 1


def outbox_with_entry(tmp_path):
    outbox = Outbox(tmp_path / 'outbox')
    outbox.enqueue('capture', {'content': 'A synthetic note.'}, 'k1')
    return outbox, tmp_path / 'outbox' / 'outbox.sqlite3'


def a_later_reader(path):
    """What a reader that comes now meets: 'let in', or the error that refused it."""
    conn = sqlite3.connect(path, timeout=0)
    try:
        conn.execute('SELECT count(*) FROM entries').fetchone()
        return 'let in'
    except sqlite3.OperationalError as error:
        return str(error)
    finally:
        conn.close()


def test_a_commit_that_meets_a_reader_inside_a_wait_is_tried_again_with_one_effect(tmp_path, monkeypatch):
    """The commit of a cut meets a reader. At the first pause another reader tries the file, then the first one
    leaves: the later reader is refused, since the writer kept its claim on the file while it waited, and the cut's
    statement ran once."""
    import kelmo.client as client_module
    outbox, path = outbox_with_entry(tmp_path)
    reader = held(path, 'BEGIN', 'SELECT count(*) FROM entries')
    late, writes = [], []
    real = client_module.retry_busy

    def first_pause_lets_another_reader_try(step, until, *, sleep=time.sleep):
        def pause(seconds):
            if not late:
                late.append(a_later_reader(path))
                reader.rollback()
            sleep(seconds)
        return real(step, until, sleep=pause)

    monkeypatch.setattr(client_module, 'retry_busy', first_pause_lets_another_reader_try)
    outbox.conn.set_trace_callback(lambda sql: writes.append(sql) if sql.startswith('UPDATE entries SET cuts') else None)
    try:
        with outbox._serial, outbox.waiting(5.0):
            cuts = outbox.cut('k1')
    finally:
        outbox.conn.set_trace_callback(None)
        reader.close()
    assert late == ['database is locked'], late
    assert len(writes) == 1, writes
    assert cuts == 1
    assert outbox.conn.execute("SELECT cuts FROM entries WHERE idempotency_key='k1'").fetchone()[0] == 1
    outbox.close()


def test_a_commit_that_never_meets_a_free_file_ends_by_the_wait_and_leaves_nothing(tmp_path):
    outbox, path = outbox_with_entry(tmp_path)
    reader = held(path, 'BEGIN', 'SELECT count(*) FROM entries')
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as raised, outbox._serial, outbox.waiting(0.5):
            outbox.cut('k1')
        took = time.monotonic() - started
    finally:
        reader.rollback()
        reader.close()
    assert sqlite_busy(raised.value)
    # The 0.5 s wait, not SQLite's own 60 s busy timeout: the reader never lets go. The gap between the two is
    # what a loaded runner may spend, not tenths of a second.
    assert took < 10, took
    assert not outbox.conn.in_transaction
    assert outbox.conn.execute("SELECT cuts FROM entries WHERE idempotency_key='k1'").fetchone()[0] == 0
    outbox.close()


def test_outside_a_wait_sqlite_waits_as_before(tmp_path):
    outbox, _path = outbox_with_entry(tmp_path)
    timeout = outbox.conn.execute('PRAGMA busy_timeout').fetchone()[0]
    with outbox._serial, outbox.waiting(1.0):
        inside = outbox.conn.execute('PRAGMA busy_timeout').fetchone()[0]
    after = outbox.conn.execute('PRAGMA busy_timeout').fetchone()[0]
    assert (timeout, inside, after) == (60000, 0, 60000)
    outbox.close()


def test_an_inner_wait_never_outlasts_the_one_around_it(tmp_path):
    outbox, _path = outbox_with_entry(tmp_path)
    with outbox._serial, outbox.waiting(0.5):
        outer = outbox._wait_until
        with outbox.waiting(5.0):
            assert outbox._wait_until == outer
        with outbox.waiting(0.1):
            assert outbox._wait_until < outer
        assert outbox._wait_until == outer
    assert outbox._wait_until is None
    outbox.close()


def test_a_bounded_summary_reads_while_sqlite_does_not_wait(tmp_path, monkeypatch):
    outbox, _path = outbox_with_entry(tmp_path)
    seen = []
    real = Outbox.summary

    def summary(self):
        seen.append(self.conn.execute('PRAGMA busy_timeout').fetchone()[0])
        return real(self)

    monkeypatch.setattr(Outbox, 'summary', summary)
    assert outbox.summary_within(1.0)['pending'] == 1
    assert seen == [0]
    assert outbox.conn.execute('PRAGMA busy_timeout').fetchone()[0] == 60000
    outbox.close()


def test_a_capture_transaction_under_a_deadline_waits_by_the_clock_and_one_without_as_before(tmp_path):
    from kelmo.config import Config
    from kelmo.sessions import Sessions
    from test_session_end_busy import prepared

    root, _source = prepared(tmp_path)
    sessions = Sessions(Config.load(root))
    try:
        db = sessions.journal.conn
        before = db.execute('PRAGMA busy_timeout').fetchone()[0]
        with sessions._capture_transaction(time.monotonic() + 5.0):
            under_a_deadline = db.execute('PRAGMA busy_timeout').fetchone()[0]
        with sessions._capture_transaction(None):
            without = db.execute('PRAGMA busy_timeout').fetchone()[0]
        after = db.execute('PRAGMA busy_timeout').fetchone()[0]
    finally:
        sessions.close()
    assert before > 0
    assert under_a_deadline == 0
    assert without == before == after
