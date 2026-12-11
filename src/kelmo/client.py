"""Shared-mode client: durable outbox, one bounded channel and a hash-checked context cache.

Every write is stored in the local outbox before it is sent and is retried under the same
idempotency key until the server settles it. The server assigns identity from the channel
its trusted launcher opened; no request field can choose an origin, a server path, a
provider command or a writer epoch. The cache is a read aid: a stale copy is labelled as
stale, is never complete and never acts as a writer or as proof of current state.
"""
import base64
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import selectors
import sqlite3
import stat
import subprocess
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .config import CLIENT_FILE, ClientProfile
from .core import wire
from .errors import KelmoError, retry_busy, sqlite_busy
from .server import NATIVE_ID, PROTOCOL, PipeReader, encode_frame

# Only an unreachable or foreign server falls back to the labelled cache.
CACHE_FALLBACK = frozenset({'E_TRANSPORT', 'E_AUTHORITY'})
# SessionStart runs under a 20 s hook timeout; everything it does, reconnect included, ends before this.
START_DEADLINE_SECONDS = 15
# The part of that deadline the flush never spends (at most a third of it): the context request, or the
# labelled cache after it.
CONTEXT_RESERVE_SECONDS = 5
BINDING_FILE = 'hot-work-binding.json'
SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*')
REPLY_FIELDS = frozenset({'protocol', 'request_id', 'ok', 'result', 'error', 'replayed'})
EVENTS = {'session-stop': 'Stop', 'session-checkpoint': 'PreCompact', 'session-end': 'SessionEnd'}
# A transcript travels in pieces of this many raw bytes, each one bounded frame; a transcript itself has
# no size ceiling, and a capture sends only the bytes after the ones this client already delivered.
PIECE_BYTES = 8 * 1048576
# A transcript read is repeated this many times while the provider is still appending to the file.
CAPTURE_READ_ATTEMPTS = 4
CAPTURE_READ_PAUSE_SECONDS = 0.15
# A lifecycle event that has nothing to capture is recorded under its reason instead of failing the hook: a
# transcript replaced under the read, and one a provider names before writing it (a session that ends
# before its first message).
CAPTURE_SKIPS = {'E_CAPTURE_RETRY': 'transcript-changing', 'E_TRANSCRIPT_ABSENT': 'transcript-absent'}
TRANSCRIPT_OPS = frozenset({'session_capture', 'session_append'})


def digest(value):
    if isinstance(value, str):
        value = value.encode('utf-8')
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def utc_now():
    return datetime.now(UTC).isoformat(timespec='microseconds')


_RLOCK = type(threading.RLock())
# Cuts after which a keyed write is refused instead of sent again under its key.
CUT_LIMIT = 3


class Unbound(KelmoError):
    """No server verdict on this request: the launcher, the channel, hello, the authority pin, or a reply
    bound to no request. A queued write is never settled by one; it stays pending under its key."""


class Unsent(Unbound):
    """Refused here before a byte was written (a frame over the bound, an operation the connected server
    does not advertise); the channel stays healthy and the entry stays pending."""


class Closed(Unsent):
    """Nothing was written because another caller closed the channel while this request waited for its turn;
    the channel is already dropped, and a read may go again over a new one."""


class Late(Unsent):
    """Nothing was written because the deadline passed while this request waited (for its deadline to be read,
    or for another thread's write on a channel that carries several requests). A channel that carries several
    requests stays healthy; a one-request channel whose deadline passed is closed."""



def _atomic_write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def profile_text(authority_id, command, *, sessions=None, timeout_seconds=20,
                 max_snapshot_bytes=16 * 1048576):
    """The owner-selected shared connection and enrolled local transcript roots."""
    sessions = sessions or {}
    text = ('schema_version = 1\nmode = "shared"\nauthority_id = ' + json.dumps(authority_id)
            + '\ncommand = ' + json.dumps(list(command)) + '\ntimeout_seconds = ' + json.dumps(timeout_seconds)
            + '\n\n[sessions]\nmax_snapshot_bytes = ' + json.dumps(max_snapshot_bytes) + '\n')
    for provider in ('claude', 'codex'):
        if provider in sessions:
            text += provider + ' = ' + json.dumps([str(item) for item in sessions[provider]]) + '\n'
    return text


def prepare_profile(root, authority_id, command, *, sessions=None, timeout_seconds=20,
                    max_snapshot_bytes=16 * 1048576):
    """Write an explicit opt-in client profile. Nothing is registered with any agent or host."""
    root = Path(root).expanduser().resolve()
    if (root / 'kelmo.toml').exists():
        raise KelmoError('E_CONFIG', 'This directory is a local vault; a shared client uses its own directory.')
    text = profile_text(authority_id, command, sessions=sessions, timeout_seconds=timeout_seconds,
                        max_snapshot_bytes=max_snapshot_bytes)
    ClientProfile.parse(root, text.encode('utf-8'))
    path = root / CLIENT_FILE
    if path.exists():
        if path.read_text(encoding='utf-8') != text:
            raise KelmoError('E_CONFIG', 'A different shared-client profile already exists; it is not replaced.')
        return ClientProfile.load(root).as_dict()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write(path, text.encode('utf-8'))
    try:
        return ClientProfile.load(root).as_dict()
    except KelmoError:
        path.unlink()
        raise


COMPACT_MIN_FREE_BYTES = 16 * 1048576
# A cached context no delivery has refreshed for this long is removed by the daily HOT sweep.
CACHE_RETAIN_SECONDS = 30 * 86400
OUTBOX_WAIT_SECONDS = 60
# How long a compaction statement waits for another connection's lock on the outbox file: a short try, then the
# compaction is left to a later pass.
COMPACT_TRY_SECONDS = 0.01
# Pages one incremental step gives back: about 11 ms of work measured on a 246.7 MB file.
COMPACT_CHUNK_PAGES = 256
# SQLite steps between two looks at the clock while a conversion runs.
COMPACT_PROGRESS_STEPS = 1000
# How long a delivery waits for the outbox file before the owner of the outbox: a writer holds it for
# milliseconds, a rewrite longer.
OUTBOX_FILE_TRY_SECONDS = 0.5
REFUSED_SHOWN = 20


OUTBOX_STALL_SECONDS = 3600


def outbox_stall_warning(summary, clock=None):
    """The warning for an outbox whose oldest undelivered write is older than OUTBOX_STALL_SECONDS, or None."""
    head = summary.get('oldest_pending')
    if not head:
        return None
    try:
        age = (clock or time.time)() - datetime.fromisoformat(head['created_at']).timestamp()
    except (KeyError, TypeError, ValueError):
        return None
    if age <= OUTBOX_STALL_SECONDS:
        return None
    return (f"{summary['pending']} write(s) have waited {int(age // 60)} min to reach the server behind "
            f"{head['op']} {head['idempotency_key']} (last reason {head.get('last_error') or 'none'}); "
            'check the server for a stuck lock or a stopped worker, then run kelmo client flush.')


def _compaction_due(pages, free, size, min_free_bytes=COMPACT_MIN_FREE_BYTES):
    """More than half of the file, and at least `min_free_bytes`, is free pages."""
    return free * size >= min_free_bytes and free * 2 > pages


def _serial(method):
    """One thread at a time in the outbox: its threads share one connection, and a statement run while another
    thread's transaction is open would join that transaction."""
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        with self._serial:
            return method(self, *args, **kwargs)
    return guarded


def _unit(method):
    """A `_serial` call that is one read, or one whole transaction committed through `_commit_within`. Inside
    `waiting`, where SQLite does not wait, one that meets another connection's lock is run again, whole, until the
    wait ends: its transaction rolled back first, so running it again repeats nothing."""
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        with self._serial:
            until = self._wait_until
            if until is None:
                return method(self, *args, **kwargs)
            return retry_busy(lambda: method(self, *args, **kwargs), until)
    return guarded


# What `_record` returns when the file stayed held past the pass's time left.
_GAVE_UP = object()

# What a failed read names when it knows no channel of its own: `_drop` then leaves the current one alone.
_NO_CHANNEL = object()


class Outbox:
    """The durable local queue; an entry exists before any byte is sent."""

    def __init__(self, directory):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._serial = threading.RLock()
        # When the current `waiting` ends (monotonic), so a transaction's later lock waits share its time.
        self._wait_until = None
        # A note is queued even while a compaction holds the file: waiting a minute beats refusing it.
        self.conn = sqlite3.connect(directory / 'outbox.sqlite3', timeout=OUTBOX_WAIT_SECONDS,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA synchronous=FULL')
        if self.conn.execute('PRAGMA page_count').fetchone()[0] == 0:
            # A new outbox gives its free pages back in steps (`vacuum_step`), never by rewriting the whole file.
            self.conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
        with self.conn:
            # Another process may be opening the same older outbox: the schema is read and brought up to date
            # under one write lock, so a column is added once.
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('''CREATE TABLE IF NOT EXISTS entries (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT NOT NULL UNIQUE,
                op TEXT NOT NULL, args TEXT NOT NULL, fingerprint TEXT NOT NULL, state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, created_at TEXT NOT NULL,
                settled_at TEXT, outcome TEXT)''')
            # How often kelmod's channel ended under an entry after it was sent (`SharedClient._deliver`).
            if 'cuts' not in {row[1] for row in self.conn.execute('PRAGMA table_info(entries)')}:
                self.conn.execute('ALTER TABLE entries ADD COLUMN cuts INTEGER NOT NULL DEFAULT 0')
            self.conn.execute('''CREATE TABLE IF NOT EXISTS transcripts (
                provider TEXT NOT NULL, native_id TEXT NOT NULL, file_identity TEXT NOT NULL,
                size INTEGER NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY (provider, native_id))''')
            # The bytes of the current generation already queued for the server, so the next capture sends
            # only what follows them. An older row has none and starts its next capture from the beginning.
            columns = {row[1] for row in self.conn.execute('PRAGMA table_info(transcripts)')}
            for column, definition in (('sent_bytes', 'INTEGER NOT NULL DEFAULT 0'),
                                       ('sent_sha256', "TEXT NOT NULL DEFAULT ''"),
                                       ('restarts', 'INTEGER NOT NULL DEFAULT 0')):
                if column not in columns:
                    self.conn.execute(f'ALTER TABLE transcripts ADD COLUMN {column} {definition}')
            # Session events this client deliberately did not capture; a record, never a delivery.
            self.conn.execute('''CREATE TABLE IF NOT EXISTS skips (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, event TEXT NOT NULL,
                native_id TEXT, reason TEXT NOT NULL, at TEXT NOT NULL)''')
            # `state` sits after `args` in a row: without this index, counting or finding the pending head
            # reads every queued body's pages.
            self.conn.execute('CREATE INDEX IF NOT EXISTS entries_state ON entries (state, seq)')
            self._shed_transcript_bytes()

    def _shed_transcript_bytes(self, seq=None):
        """A settled transcript entry keeps its receipt, not its bytes: the outbox once held every delivered
        transcript whole. Called inside the open transaction."""
        where = 'seq=?' if seq is not None else "state != 'pending' AND op IN ('session_capture', 'session_append')"
        rows = self.conn.execute(f'SELECT seq, args FROM entries WHERE {where} AND args LIKE \'%"content":"_%\'',
                                 (seq,) if seq is not None else ()).fetchall()
        for row in rows:
            args = json.loads(row['args'])
            if args.get('content'):
                self.conn.execute('UPDATE entries SET args=? WHERE seq=?',
                                  (canonical(dict(args, content='')), row['seq']))

    @_serial
    def compact(self, min_free_bytes=COMPACT_MIN_FREE_BYTES):
        """Give back the free pages when more than half of the file, and at least `min_free_bytes`, is free; for
        a client that runs on its own (`kelmo client flush` without an edge core), where nobody shares the outbox.

        Settled transcript entries drop their bytes but SQLite keeps the pages. An old file is rewritten once,
        which also makes it give pages back in steps from then on; a converted one is drained. A busy file is left
        for the next flush. Returns the bytes given back, 0 when nothing was due."""
        # Another process's lock on the file, at any statement here, leaves the compaction to the next flush.
        try:
            with self.waiting(COMPACT_TRY_SECONDS):
                pages, free, size, mode = self.compaction_state()
        except sqlite3.OperationalError as error:
            if not sqlite_busy(error):
                raise
            return 0
        if not _compaction_due(pages, free, size, min_free_bytes):
            return 0
        try:
            if mode != 2:
                return self.convert()

            def drain():  # one transaction, as a drain step: its commit keeps its claim on the file while it waits
                with self.conn:
                    self.conn.execute('BEGIN IMMEDIATE')
                    self.conn.execute('PRAGMA incremental_vacuum').fetchall()
                    left = self.conn.execute('PRAGMA page_count').fetchone()[0]
                    self._commit_within()
                return (pages - left) * size

            with self.waiting(COMPACT_TRY_SECONDS):
                return self._within(drain)
        except sqlite3.OperationalError:
            return 0

    @_unit
    def compaction_state(self):
        """(page_count, freelist_count, page_size, auto_vacuum) of the file."""
        return tuple(self.conn.execute(f'PRAGMA {name}').fetchone()[0]
                     for name in ('page_count', 'freelist_count', 'page_size', 'auto_vacuum'))

    def convert(self, copy_seconds=None, stop_when=None):
        """Rewrite the file once in incremental mode, giving back every free page; any other caller's lock ends
        it at once. With `copy_seconds`, a rewrite whose copy phase runs longer is stopped and rolled back
        (SQLITE_INTERRUPT): its copy back into the file and its commit cannot be stopped, so the bound is on the
        part that can. `stop_when`, a callable, stops the copy the same way once it answers true. Returns the
        bytes given back. Held like a `_serial` call, but never run again whole: it is several statements."""
        with self._serial, self.waiting(COMPACT_TRY_SECONDS):
            # Each statement is tried again on its own: a VACUUM that met a lock has not begun, and one that ran is
            # never run again for a later read that meets one.
            pages, _free, size, _mode = self.compaction_state()
            self._within(lambda: self.conn.execute('PRAGMA auto_vacuum=INCREMENTAL'))
            checks = []
            if copy_seconds is not None:
                limit = time.monotonic() + copy_seconds
                checks.append(lambda: time.monotonic() >= limit)
            if stop_when is not None:
                checks.append(stop_when)
            if checks:
                self.conn.set_progress_handler(lambda: any(check() for check in checks), COMPACT_PROGRESS_STEPS)
            try:
                # VACUUM runs in no transaction of ours: a lock refuses it whole, before it copies anything, and it
                # starts again from the beginning without holding the file between tries.
                self._within(lambda: self.conn.execute('VACUUM'))
            finally:
                # Cleared before the busy timeout is set back, which the handler would interrupt too.
                self.conn.set_progress_handler(None, 0)
            left = self._within(lambda: self.conn.execute('PRAGMA page_count').fetchone()[0])
            return max(0, pages - left) * size

    @_serial
    def vacuum_step(self, pages=COMPACT_CHUNK_PAGES):
        """Give back up to `pages` free pages of a converted file; another caller's lock ends it at once. The step
        and both counts of the free list are one transaction, so another process cannot change the list between
        them. Returns (pages given back, free pages left)."""
        def step():
            with self.conn:
                self.conn.execute('BEGIN IMMEDIATE')
                before = self.conn.execute('PRAGMA freelist_count').fetchone()[0]
                self.conn.execute(f'PRAGMA incremental_vacuum({int(pages)})').fetchall()
                after = self.conn.execute('PRAGMA freelist_count').fetchone()[0]
                self._commit_within()
            return before - after, after

        with self.waiting(COMPACT_TRY_SECONDS):
            return self._within(step)

    @contextmanager
    def waiting(self, seconds):
        """Wait at most `seconds`, by the clock, for another connection's lock on the file inside, never past an
        enclosing `waiting`; then as long as before (OUTBOX_WAIT_SECONDS outside any `waiting`). SQLite itself
        does not wait meanwhile (busy timeout 0): an outbox call is run again until the wait ends (`_serial`),
        and a commit that meets a reader is tried again on its own (`_commit_within`). Called with the outbox
        held."""
        previous = self.conn.execute('PRAGMA busy_timeout').fetchone()[0]
        limit = time.monotonic() + max(0, seconds)
        outer = self._wait_until
        self.conn.execute('PRAGMA busy_timeout = 0')
        try:
            self._wait_until = limit if outer is None else min(outer, limit)
            yield
        finally:
            self._wait_until = outer
            self.conn.execute(f'PRAGMA busy_timeout = {int(previous)}')

    def _within(self, step):
        """`step()` run again, inside `waiting`, after each lock it meets until the wait ends; outside, once."""
        if self._wait_until is None:
            return step()
        return retry_busy(step, self._wait_until)

    def _commit_within(self):
        """Inside `waiting`, the open transaction's commit, made here and not as the `with` ends: a commit that
        meets a reader stays open with the writer's claim on the file, so trying it again waits for that reader
        alone and lets no new reader in, until the wait ends. Outside `waiting`, nothing: the transaction commits
        as its `with` ends, SQLite waiting as before."""
        if self._wait_until is not None:
            retry_busy(self.conn.commit, self._wait_until)

    def record_skip(self, provider, event, native_id, reason, seconds=OUTBOX_FILE_TRY_SECONDS):
        """Records a session event this client deliberately did not capture. A skip is a record, never a
        delivery: one the outbox cannot take within `seconds` (a rewrite holds it) is left out. True when
        recorded."""
        limit = time.monotonic() + max(0.0, seconds)
        if not self._serial.acquire(timeout=max(0.0, seconds)):
            return False

        def insert():
            with self.conn:
                self.conn.execute('INSERT INTO skips (provider,event,native_id,reason,at) VALUES (?,?,?,?,?)',
                                  (provider, event, native_id, reason, utc_now()))
                self._commit_within()

        try:
            # What waiting for another thread in the outbox took counts against the same `seconds`.
            with self.waiting(max(0.0, limit - time.monotonic())):
                self._within(insert)
            return True
        finally:
            self._serial.release()

    @_serial
    def close(self):
        self.conn.close()

    @_serial
    def enqueue(self, op, args, key):
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            self._insert(op, args, key)
        return self.get(key)

    def _insert(self, op, args, key):
        """One entry under its key inside the open transaction; the same request again is the same entry."""
        fingerprint = digest(canonical({'op': op, 'args': args}))
        row = self.conn.execute('SELECT fingerprint FROM entries WHERE idempotency_key=?', (key,)).fetchone()
        if row is not None:
            if row['fingerprint'] != fingerprint:
                raise KelmoError('E_IDEMPOTENCY', 'The idempotency key already identifies a different queued request.')
            return
        self.conn.execute('INSERT INTO entries (idempotency_key,op,args,fingerprint,state,created_at) '
                          "VALUES (?,?,?,?, 'pending', ?)", (key, op, canonical(args), fingerprint, utc_now()))

    @_unit
    def get(self, key):
        row = self.conn.execute('SELECT * FROM entries WHERE idempotency_key=?', (key,)).fetchone()
        return dict(row) if row else None

    @_unit
    def pending(self):
        return [dict(row) for row in self.conn.execute("SELECT * FROM entries WHERE state='pending' ORDER BY seq")]

    @_unit
    def pending_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM entries WHERE state='pending'").fetchone()[0]

    @_unit
    def last_seq(self):
        return self.conn.execute('SELECT COALESCE(MAX(seq), 0) FROM entries').fetchone()[0]

    @_unit
    def next_pending(self, after, through):
        """The pending entry with the lowest seq in (after, through]: its seq, key and op, not its body."""
        row = self.conn.execute("SELECT seq, idempotency_key, op FROM entries WHERE state='pending' "
                                'AND seq>? AND seq<=? ORDER BY seq LIMIT 1', (after, through)).fetchone()
        return dict(row) if row else None

    @_unit
    def body(self, seq):
        return self.conn.execute('SELECT args FROM entries WHERE seq=?', (seq,)).fetchone()['args']

    @_unit
    def attempt(self, key, count=1):
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('UPDATE entries SET attempts=attempts+? WHERE idempotency_key=?', (count, key))
            self._commit_within()

    @_unit
    def cut(self, key):
        """Counts one more cut under the entry and returns the count, read in the same transaction: a retry after
        a busy file never counts one cut twice."""
        with self.conn:
            self.conn.execute('UPDATE entries SET cuts=cuts+1 WHERE idempotency_key=?', (key,))
            cuts = self.conn.execute('SELECT cuts FROM entries WHERE idempotency_key=?', (key,)).fetchone()[0]
            self._commit_within()
            return cuts

    @_unit
    def note(self, key, code):
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('UPDATE entries SET last_error=? WHERE idempotency_key=?', (code, key))
            self._commit_within()

    @_unit
    def note_if_unset(self, key, code):
        """The code as the entry's pending reason only when it has none: a server's refusal is never replaced."""
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            self.conn.execute('UPDATE entries SET last_error=? WHERE idempotency_key=? AND last_error IS NULL',
                              (code, key))
            self._commit_within()

    @_unit
    def settle(self, key, state, outcome, reset=None):
        """Settles a pending entry; `reset` (provider, native id) also forgets that transcript's sent position in
        the same transaction, so a refusal of its base and the reset of that position are recorded together or
        not at all; the transcript then goes again from its start with the session's next event."""
        with self.conn:
            self.conn.execute("UPDATE entries SET state=?, outcome=?, settled_at=? "
                              "WHERE idempotency_key=? AND state='pending'",
                              (state, canonical(outcome), utc_now(), key))
            if reset is not None:
                self._reset_transcript(*reset)
            row = self.conn.execute('SELECT seq, op FROM entries WHERE idempotency_key=?', (key,)).fetchone()
            if row is not None and row['op'] in TRANSCRIPT_OPS:
                self._shed_transcript_bytes(row['seq'])
            self._commit_within()

    @_serial
    def resend(self, codes, *, apply=False):
        """Queue refused notes again, unchanged, once a server fix or a registration makes them acceptable.

        Only `create` requests are resent: their text is whole in the entry. The server keeps a refusal
        under its key, so each goes out under the key plus `#resend<n>`; the refused entry becomes
        `resent` and names its successor. Without `apply` nothing changes. The refusals are read under the
        write lock, so two runs at once never resend one note twice.

        A note is sent once: a refusal whose request another queued or delivered note already carries is not
        sent again but names that note (`duplicate`), and of several refusals with one request only the newest
        goes out; the older ones name it too. Two requests are the same when every argument matches, the text
        compared without its surrounding whitespace. The targets, the file name and the budget are not
        compared, since a refusal is often resent once its target is fixed; a different project, rule change,
        new work page or pending flag makes another note."""
        def text(row):
            args = json.loads(row['args'])
            same = {name: value for name, value in args.items()
                    if name not in ('selected', 'filename', 'budget_tokens')}
            same['content'] = args.get('content', '').strip()
            return canonical(same)

        items = []
        with self.conn:
            if apply:
                self.conn.execute('BEGIN IMMEDIATE')
            rows = [row for row in self.conn.execute(
                "SELECT * FROM entries WHERE state='refused' AND op='create' ORDER BY seq")
                    if json.loads(row['outcome'] or '{}').get('code') in codes]
            carried = {text(row): row['idempotency_key'] for row in self.conn.execute(
                "SELECT idempotency_key, args FROM entries WHERE op='create' AND state IN ('pending', 'delivered') "
                'ORDER BY seq')}
            newest = {text(row): row['seq'] for row in rows}
            for row in sorted(rows, key=lambda row: row['seq'] != newest[text(row)]):
                args, outcome = json.loads(row['args']), json.loads(row['outcome'])
                duplicate = text(row) in carried
                if duplicate:
                    key = carried[text(row)]
                else:
                    base, number = row['idempotency_key'].split('#resend', 1)[0], 1
                    while self.get(f'{base}#resend{number}') is not None:
                        number += 1
                    key = carried[text(row)] = f'{base}#resend{number}'
                items.append((row['seq'], {'idempotency_key': row['idempotency_key'], 'resend_as': key,
                                           'code': outcome['code'], 'project': args.get('project'),
                                           'selected': args.get('selected', []),
                                           **({'duplicate': True} if duplicate else {})}))
                if apply:
                    if not duplicate:
                        self._insert('create', args, key)
                    self.conn.execute("UPDATE entries SET state='resent', outcome=? WHERE seq=?",
                                      (canonical(dict(outcome, resent_as=key)), row['seq']))
        return [item for _, item in sorted(items, key=lambda pair: pair[0])]

    def summary_within(self, seconds):
        """The summary, or {'busy': True} when another caller holds the outbox, or another process its file,
        longer than `seconds`."""
        limit = time.monotonic() + max(0.0, seconds)
        if not self._serial.acquire(timeout=max(0.0, seconds)):
            return {'busy': True}

        def read():
            # One read transaction: only its first read waits for another process's lock on the file, so the
            # bound holds for every query of the summary.
            try:
                self.conn.execute('BEGIN')
                return self.summary()
            finally:
                if self.conn.in_transaction:
                    self.conn.execute('ROLLBACK')

        try:
            with self.waiting(max(0.0, limit - time.monotonic())):
                return self._within(read)
        except sqlite3.OperationalError as error:
            if not sqlite_busy(error):
                raise
            return {'busy': True}
        finally:
            self._serial.release()

    @_serial
    def dismiss(self, codes, keys, *, apply=False):
        """Stop listing refusals the owner has read: they become `dismissed` and are never sent again.

        A refusal matches when its code is in `codes` or its key in `keys`; with neither, every refusal
        matches. Without `apply` nothing changes. The entry keeps its request, key and refusal, so the same
        request under its key is still that entry and `resend` no longer selects it."""
        items = []
        with self.conn:
            if apply:
                self.conn.execute('BEGIN IMMEDIATE')
            for row in self.conn.execute("SELECT * FROM entries WHERE state='refused' ORDER BY seq").fetchall():
                outcome = json.loads(row['outcome'] or '{}')
                if (codes or keys) and outcome.get('code') not in codes and row['idempotency_key'] not in keys:
                    continue
                items.append({'idempotency_key': row['idempotency_key'], 'op': row['op'],
                              'code': outcome.get('code'), 'at': row['settled_at']})
                if apply:
                    self.conn.execute("UPDATE entries SET state='dismissed', outcome=? WHERE seq=?",
                                      (canonical(dict(outcome, dismissed_at=utc_now())), row['seq']))
        return items

    @_unit
    def summary(self):
        counts = {row['state']: row['n'] for row in self.conn.execute(
            'SELECT state, COUNT(*) AS n FROM entries GROUP BY state')}
        refused = [{'idempotency_key': row['idempotency_key'], 'op': row['op'], 'at': row['settled_at'],
                    **json.loads(row['outcome'])}
                   for row in self.conn.execute("SELECT idempotency_key, op, settled_at, outcome FROM entries "
                                                "WHERE state='refused' ORDER BY seq DESC LIMIT ?",
                                                (REFUSED_SHOWN,))][::-1]
        skipped = {row['reason']: row['n'] for row in self.conn.execute(
            'SELECT reason, COUNT(*) AS n FROM skips GROUP BY reason')}
        result = {'pending': counts.get('pending', 0), 'delivered': counts.get('delivered', 0),
                  'refused': refused, 'skipped': skipped}
        if counts.get('pending'):
            # The head of the queue: every later write waits behind it, so its age is the delay of all.
            head = self.conn.execute("SELECT idempotency_key, op, attempts, last_error, created_at FROM entries "
                                     "WHERE state='pending' ORDER BY seq LIMIT 1").fetchone()
            result['oldest_pending'] = dict(head)
        if counts.get('resent'):
            result['resent'] = counts['resent']
        if counts.get('dismissed'):
            result['dismissed'] = counts['dismissed']
        if counts.get('refused', 0) > len(refused):
            # Refusals are final and only accumulate; the newest stay readable, the rest are counted.
            result['refused_total'] = counts['refused']
            result['refused_by_code'] = {row['code']: row['n'] for row in self.conn.execute(
                "SELECT json_extract(outcome, '$.code') AS code, COUNT(*) AS n FROM entries "
                "WHERE state='refused' GROUP BY code")}
        return result

    @_serial
    def queue_transcript(self, provider, native_id, identity, raw, pieces):
        """Queue one capture of `raw` as the pieces `pieces(generation, offset, restarts)` returns, and
        record that the whole of `raw` is now sent, in one transaction.

        The generation is the client's own count of replacements: a new file, a shorter file or a file that
        no longer starts with the bytes already sent is a new generation, sent from its beginning. The same
        file grown past the sent bytes continues its generation from them.
        """
        with self.conn:
            self.conn.execute('BEGIN IMMEDIATE')
            row = self.conn.execute('SELECT * FROM transcripts WHERE provider=? AND native_id=?',
                                    (provider, native_id)).fetchone()
            generation, offset, restarts = 1, 0, 0
            if row is not None:
                sent, restarts = row['sent_bytes'], row['restarts']
                continued = (row['file_identity'] == identity and len(raw) >= max(row['size'], sent)
                             and (sent == 0 or digest(raw[:sent]) == row['sent_sha256']))
                generation = row['generation'] + (not continued)
                offset = sent if continued else 0
            queued = pieces(generation, offset, restarts)
            for key, op, args in queued:
                self._insert(op, args, key)
            self.conn.execute('INSERT OR REPLACE INTO transcripts VALUES (?,?,?,?,?,?,?,?)',
                              (provider, native_id, identity, len(raw), generation, len(raw), digest(raw), restarts))
        return generation, [key for key, _, _ in queued]

    @_serial
    def reset_transcript(self, provider, native_id):
        """Forget the sent position: the server no longer holds those bytes, so the next capture of this
        session starts from the beginning of the transcript. The restart count enters the next request keys,
        so the server applies the resent bytes instead of replaying the earlier answers for them."""
        with self.conn:
            self._reset_transcript(provider, native_id)

    def _reset_transcript(self, provider, native_id):
        self.conn.execute("UPDATE transcripts SET sent_bytes=0, sent_sha256='', restarts=restarts+1 "
                          "WHERE provider=? AND native_id=?", (provider, native_id))


class StdioChannel:
    """The configured channel command; its stdin/stdout carry bounded frames, nothing else."""

    concurrent = False

    def __init__(self, command, timeout):
        # The client sets `timeout` before each request, so one deadline bounds every reply.
        self.timeout = timeout
        self.grace = 5
        self.ended = False  # set by close: a channel its own deadline ended is dropped by the client
        try:
            self.process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, close_fds=True)
        except OSError as error:
            raise KelmoError('E_TRANSPORT', 'The configured shared-memory channel could not be started.') from error
        self.reader = PipeReader(self.process.stdout)
        # Writes are paced by select under the request deadline, so a server that stops reading cannot
        # block a caller past it.
        os.set_blocking(self.process.stdin.fileno(), False)

    def request(self, frame):
        # The deadline starts before the frame is encoded, so a slow encode counts against it. A frame too large to
        # encode is refused here (E_LIMIT) before a byte is written, so the healthy channel stays open.
        deadline = time.monotonic() + self.timeout
        data = encode_frame(frame)
        self.wrote = False  # set once the frame is out: a closed pipe after it is not "nothing written"
        try:
            self._write(data, deadline)
            self.wrote = True
            return self.reader.frame(max(0.0, deadline - time.monotonic()))
        except OSError as error:
            self.grace = 0
            self.close()
            if not self.wrote and getattr(error, 'partial', None) is False:
                # The server was gone before a byte of the frame went out: the request is unsent.
                raise Closed('E_TRANSPORT', 'The shared-memory channel closed before the request.') from error
            raise KelmoError('E_TRANSPORT', 'The shared-memory channel closed.') from error
        except KelmoError as error:
            # A channel that missed its deadline or broke framing is ended now, never waited for.
            self.grace = 0
            self.close()
            if not self.wrote and getattr(error, 'partial', None) is False:
                # Not a byte of the frame went out before the deadline: the request is unsent.
                raise Late('E_TRANSPORT', 'The channel did not take the request before its deadline.') from error
            raise KelmoError('E_TRANSPORT', str(error)) from error

    def _write(self, data, deadline):
        """The whole frame within the deadline, or E_TRANSPORT; the caller then closes the channel, so a
        frame cut short is never followed by another on the same stream."""
        descriptor = self.process.stdin.fileno()
        view = memoryview(data)
        written = 0
        with selectors.DefaultSelector() as selector:
            selector.register(descriptor, selectors.EVENT_WRITE)
            while view:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    error = KelmoError('E_TRANSPORT', 'The channel did not accept the request before its deadline.')
                    error.partial = written > 0
                    raise error
                try:
                    count = os.write(descriptor, view)
                    written += count
                    view = view[count:]
                except BlockingIOError:
                    continue
                except OSError as error:
                    error.partial = written > 0
                    raise

    def close(self):
        self.ended = True
        if self.process.poll() is None:
            try:
                self.process.stdin.close()
            except OSError:
                pass
            try:
                self.process.wait(timeout=self.grace)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass


class MuxChannel:
    """A kelmo/2 process channel that matches concurrent replies by call id."""

    concurrent = True
    # Requests in a row that ran out of time with no reply to anyone in between: the channel is then taken
    # for stuck and replaced, although its process still runs.
    STALL_TIMEOUTS = 3
    # How long a write waits for room in the pipe before it looks again whether the channel was closed: the close
    # takes the pipe only from a writer that has stopped, so it waits about this long for one.
    WRITE_POLL_SECONDS = 0.05

    def __init__(self, command, timeout):
        self.timeout = timeout
        self.grace = 5
        self._timeouts = 0
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._flag_lock = threading.Lock()  # around setting `_closed` and each os.write that checked it
        self._waiters = {}
        self._hello = threading.Event()
        self._hello_result = None
        self._failed = False
        self._closed = False
        self._hello_id = uuid.uuid4().hex
        try:
            self.process = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, close_fds=True)
        except OSError as error:
            raise KelmoError('E_TRANSPORT', 'The configured shared-memory channel could not be started.') from error
        os.set_blocking(self.process.stdin.fileno(), False)
        self._reader_thread = threading.Thread(target=self._read, daemon=True)
        self._reader_thread.start()
        hello = {
            'v': wire.VERSION,
            'kind': 'hello',
            'id': self._hello_id,
            'body_type': 'json',
            'protocols': ['kelmo/2'],
            'operations': [],
        }
        deadline = time.monotonic() + timeout
        try:
            # A kelmo-client/1 server reads lines: the newline makes it answer (a refusal, in its own protocol)
            # where it would otherwise wait for the end of a line until this hello timed out.
            self._write(wire.encode(hello, None, line_end=True), deadline)
        except (KelmoError, OSError) as error:
            self.grace = 0
            self.close()
            raise KelmoError('E_TRANSPORT', 'The shared-memory channel closed.') from error
        if not self._hello.wait(max(0.0, deadline - time.monotonic())):
            self.grace = 0
            self.close()
            raise KelmoError('E_TRANSPORT', 'The server did not complete the kelmo/2 hello.')
        if isinstance(self._hello_result, KelmoError):
            error = self._hello_result
            self.grace = 0
            self.close()
            raise error
        if 'state.client_request' not in self._hello_result.get('operations', []):
            error = KelmoError('E_PROTOCOL', 'The server speaks kelmo-client/1 only.')
            error.legacy = True
            self.grace = 0
            self.close()
            raise error

    @property
    def alive(self):
        if self.process.poll() is not None:
            self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
        with self._state_lock:
            return not self._failed and not self._closed

    @property
    def stalled(self):
        with self._state_lock:
            return self._timeouts >= self.STALL_TIMEOUTS

    def request(self, frame, timeout=None):
        duration = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, duration)
        if not self.alive:  # closed before this request: nothing of it is written
            raise Closed('E_TRANSPORT', 'The shared-memory channel closed.')
        call_id = uuid.uuid4().hex
        has_key = 'idempotency_key' in frame
        key = frame.get('idempotency_key')
        if has_key and (not isinstance(key, str) or not 1 <= len(key) <= 240
                        or not key.isascii() or not key.isprintable()):
            return self._refusal(frame, 'E_PROTOCOL', 'key is not 1 to 240 printable ASCII characters.')
        header = {
            'v': wire.VERSION,
            'kind': 'call',
            'id': call_id,
            'op': 'state.client_request',
            'deadline_ms': max(1, int(max(0.001, duration) * 1000)),
            'body_type': 'json',
        }
        if has_key:
            header['key'] = key
        data = wire.encode(header, {'request': frame})
        waiter = {'event': threading.Event(), 'header': None, 'body': None, 'error': None}
        with self._state_lock:
            if self._failed or self._closed:
                raise Closed('E_TRANSPORT', 'The shared-memory channel closed.')
            self._waiters[call_id] = waiter
        try:
            self._write(data, deadline)
        except ValueError:  # the pipe was closed before the frame: nothing written, the caller may go again
            with self._state_lock:
                self._waiters.pop(call_id, None)
            raise
        except OSError as error:
            # The peer was gone before a byte of the frame went out (`_write` wraps an error after part of it):
            # the request is unsent, and the channel is not used again.
            self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
            self.grace = 0
            self.close()
            raise Closed('E_TRANSPORT', 'The shared-memory channel closed before the request.') from error
        except KelmoError as error:
            if getattr(error, 'partial', False):
                self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
                self.grace = 0
                self.close()
                raise KelmoError('E_TRANSPORT', 'The shared-memory channel closed.') from error
            with self._state_lock:
                self._waiters.pop(call_id, None)
            # Not a byte of this frame went out: the request is unsent and may go again.
            raise Late('E_TRANSPORT', 'The channel did not take the request before its deadline.') from error
        if not waiter['event'].wait(max(0.0, deadline - time.monotonic())):
            with self._state_lock:
                expired = self._waiters.pop(call_id, None) is not None
                self._timeouts += expired
            if expired:
                cancel = {'v': wire.VERSION, 'kind': 'cancel', 'id': call_id, 'body_type': 'json'}
                try:
                    self._write(wire.encode(cancel, None), time.monotonic() + 0.05)
                except (OSError, ValueError):  # ValueError: another thread closed the pipe meanwhile
                    self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
                    self.grace = 0
                    self.close()
                except KelmoError as error:
                    if getattr(error, 'partial', False):
                        self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
                        self.grace = 0
                        self.close()
                raise KelmoError('E_TRANSPORT', 'The channel did not reply before its deadline.')
        if waiter['error'] is not None:
            raise KelmoError('E_TRANSPORT', 'The shared-memory channel closed.')
        reply_header = waiter['header']
        if reply_header['ok']:
            return waiter['body']
        return self._refusal(frame, reply_header['error']['code'], reply_header['error']['message'],
                             reply_header['error']['retryable'])

    @staticmethod
    def _refusal(frame, code, message, retryable=False):
        return {
            'protocol': PROTOCOL,
            'request_id': frame['request_id'],
            'ok': False,
            'error': {'code': code, 'message': message, 'retryable': retryable},
        }

    def _write(self, data, deadline):
        """Writes one frame within the deadline, the wait for another thread's write included. A deadline missed
        before any byte went out raises E_TRANSPORT with `partial` False; the channel stays usable. The pipe's
        descriptor is used only under the write lock, which `close` takes before it closes the pipe, so no byte goes
        to a number another open may have taken; a close stops the write between two looks at the pipe."""
        view = memoryview(data)
        written, held = 0, False
        try:
            held = self._write_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
            if not held:
                error = KelmoError('E_TRANSPORT', 'The channel was busy with another write past the deadline.')
                error.partial = False
                raise error
            if self._closed:
                raise ValueError('The channel was closed before the frame.')
            descriptor = self.process.stdin.fileno()
            with selectors.DefaultSelector() as selector:
                selector.register(descriptor, selectors.EVENT_WRITE)
                while view:
                    if self._closed:
                        if not written:
                            raise ValueError('The channel was closed before the frame.')
                        error = KelmoError('E_TRANSPORT', 'The channel was closed during the request.')
                        error.partial = True
                        raise error
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        error = KelmoError('E_TRANSPORT',
                                           'The channel did not accept the request before its deadline.')
                        error.partial = written > 0
                        raise error
                    if not selector.select(min(remaining, self.WRITE_POLL_SECONDS)) or self._closed:
                        continue  # a close that came during the wait is seen at the top, before another byte
                    with self._flag_lock:
                        # `close` sets the flag under this lock: once it is set, no byte goes out.
                        if self._closed:
                            continue
                        try:
                            count = os.write(descriptor, view)
                        except BlockingIOError:
                            continue
                    written += count
                    view = view[count:]
        except (ValueError, OSError) as error:
            if not written:
                raise  # closed before the frame: nothing written
            # Closed under the frame after part of it went out: the server may hold a prefix.
            partial = KelmoError('E_TRANSPORT', 'The channel closed while the request was being written.')
            partial.partial = True
            raise partial from error
        finally:
            if held:
                self._write_lock.release()

    def _read(self):
        reader = wire.FrameReader()
        descriptor = self.process.stdout.fileno()
        first = True
        try:
            while True:
                chunk = os.read(descriptor, 65536)
                if not chunk:
                    break
                if first:
                    first = False
                    if chunk.startswith(b'{'):
                        error = KelmoError('E_PROTOCOL', 'The server speaks kelmo-client/1 only.')
                        error.legacy = True
                        self._hello_result = error
                        self._hello.set()
                        self._mark_dead(error)
                        self.grace = 0
                        self.close()
                        return
                for header, body in reader.feed(chunk):
                    if header['kind'] == 'hello' and header['id'] == self._hello_id:
                        self._hello_result = header
                        self._hello.set()
                    elif header['kind'] == 'reply':
                        with self._state_lock:
                            self._timeouts = 0
                            waiter = self._waiters.pop(header['id'], None)
                            if waiter is not None:
                                waiter['header'] = header
                                waiter['body'] = body
                                waiter['event'].set()
        except (KelmoError, OSError, ValueError):
            pass
        self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
        self.close()

    def _mark_dead(self, error):
        with self._state_lock:
            self._failed = True
            self._hello_result = self._hello_result or error
            self._hello.set()
            waiters = list(self._waiters.values())
            self._waiters.clear()
            for waiter in waiters:
                waiter['error'] = error
                waiter['event'].set()

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            with self._flag_lock:  # waits at most for one non-blocking os.write in progress
                self._closed = True
            self._mark_dead(KelmoError('E_TRANSPORT', 'The shared-memory channel closed.'))
            # A write in progress sees `_closed` within WRITE_POLL_SECONDS and lets the lock go.
            with self._write_lock:
                try:
                    self.process.stdin.close()
                except (OSError, ValueError):
                    pass
            if self.process.poll() is None:
                try:
                    self.process.wait(timeout=self.grace)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            try:
                self.process.stdout.close()
            except (OSError, ValueError):
                pass


def _git(cwd, *args, deadline=None):
    timeout = 5
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise KelmoError('E_BINDING', 'The repository identity could not be read before the deadline.')
    try:
        result = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        if deadline is not None:
            raise KelmoError('E_BINDING', 'The repository identity could not be read before the deadline.') from error
        return None
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def read_work_binding(gitdir, common, branch):
    """The worktree's bound work page: (work, project, status). Only a bound page is sent."""
    path = Path(gitdir) / BINDING_FILE
    if not path.is_file() or path.is_symlink():
        return None, None, 'unbound'
    try:
        raw = path.read_bytes()
        if len(raw) > 65536:
            raise ValueError
        data = json.loads(raw)
    except (OSError, ValueError):
        return None, None, 'invalid-binding'
    if not isinstance(data, dict):
        return None, None, 'invalid-binding'
    if data.get('version') == 1:
        return None, None, 'legacy-binding'
    identity = (data.get('gitdir') == str(Path(gitdir).resolve())
                and data.get('common_dir') == str(Path(common).resolve()))
    if (data.get('version') != 2 or not identity or data.get('state') not in ('bound', 'pending')
            or not isinstance(data.get('work'), str) or not SLUG.fullmatch(data['work'])):
        return None, None, 'invalid-binding'
    if branch is None or data.get('branch') != branch:
        return None, None, 'stale-branch'
    project = data.get('project_id') if isinstance(data.get('project_id'), str) else None
    if data['state'] == 'pending':
        return None, project, 'pending'
    return data['work'], project, 'bound'


def local_binding(cwd, *, deadline=None):
    """Resolve the current repository/worktree locally; only canonical identities leave the machine.
    Under a deadline, a Git read that cannot finish in time refuses (E_BINDING) instead of guessing."""
    from .context_binding import canonical_remote
    unbound = {'repository': None, 'branch': None, 'work': None, 'work_project': None,
               'binding_status': None}
    if cwd is None:
        return dict(unbound, repository_status='global')
    if not isinstance(cwd, (str, Path)) or not Path(cwd).is_absolute():
        raise KelmoError('E_INPUT', 'HOT cwd must be an absolute path.')
    path = Path(cwd)

    def git(*args):
        return _git(path, *args, deadline=deadline)
    # A hook waits on this, and every Git call is a process: one call answers the three paths, one the
    # branch, one the configuration, one the remote URL as Git itself would use it.
    located = git('rev-parse', '--show-toplevel', '--git-common-dir', '--absolute-git-dir')
    if located is None:
        return dict(unbound, repository_status='not-a-repository')
    rows = located.splitlines()
    # The common directory is printed relative to `cwd` when it lies under it.
    common, gitdir = (str(path / rows[1]), rows[2]) if len(rows) == 3 else (None, None)
    branch = git('symbolic-ref', '-q', '--short', 'HEAD')
    settings = [row.split(None, 1) for row in
                (git('config', '--get-regexp', r'^(remote\..*\.url|branch\..*\.remote)$') or '').splitlines()]
    settings = [row for row in settings if len(row) == 2]
    tracked = [value for key, value in settings if branch and key == 'branch.' + branch + '.remote']
    remote = (tracked[-1].strip() if tracked else None) or 'origin'
    url = git('remote', 'get-url', remote)
    result = dict(unbound, branch=branch, repository_status='repository')
    if url is None:
        result['repository_status'] = 'no-remote'
    else:
        try:
            result['repository'] = canonical_remote(url)
        except ValueError:
            result['repository_status'] = 'unsupported-remote'
    identities = set()
    for key, value in settings:
        if key.startswith('remote.'):
            try:
                identities.add(canonical_remote(value))
            except ValueError:
                continue
    if len(identities) > 1 or (identities and result['repository'] is None):
        result['repositories'] = sorted(identities)
    if gitdir and common:
        work, project, status = read_work_binding(gitdir, common, branch)
        result.update(work=work, work_project=project, binding_status=status)
    return result


def verify_context(result):
    """Split a delivered context into hash-checked page blocks, or refuse it."""
    from .contracts import Generation
    try:
        text = result['context']
        if digest(text) != result['context_sha256']:
            raise ValueError('context hash')
        Generation.from_dict(result['generation'])
        header, _, rest = text.partition('\n\n')
        data, position, blocks = rest.encode('utf-8'), 0, []
        for index, page in enumerate(result['pages']):
            if index:
                if data[position:position + 2] != b'\n\n':
                    raise ValueError('separator')
                position += 2
            prefix = ('## ' + page['path'] + '\n\n').encode('utf-8')
            if data[position:position + len(prefix)] != prefix:
                raise ValueError('block')
            position += len(prefix)
            body = data[position:position + page['bytes']]
            position += page['bytes']
            if len(body) != page['bytes'] or digest(body) != page['sha256']:
                raise ValueError('page hash')
            blocks.append({'path': page['path'], 'sha256': page['sha256'], 'text': body.decode('utf-8')})
        if position != len(data):
            raise ValueError('trailing bytes')
    except (KeyError, TypeError, ValueError, UnicodeError) as error:
        raise KelmoError('E_CACHE', 'Delivered context failed its page hash check; nothing was cached.') from error
    return header, blocks


CACHE_SCHEMA = 2


def _sealed(record, key, authority_id):
    """The Generation of a cache record whose binding and integrity hold, else ValueError.

    The whole delivered context is rebuilt from the header and page blocks and must hash to the
    delivered context_sha256, so no page can be dropped, added or reordered; the header must name the
    record's generation and its mandatory pages, as hot.context names them; and those pages must lead, in order, as the
    server renders them. A record of an older schema carries none of this and is refused."""
    from .contracts import Generation
    generation = Generation.from_dict(record['generation'])
    if (record.get('schema') != CACHE_SCHEMA or record.get('key') != key
            or record.get('authority_id') != authority_id or generation.authority_id != authority_id):
        raise ValueError('binding')
    pages, mandatory, header = record['pages'], record['mandatory'], record['header']
    for page in pages:
        if digest(page['text']) != page['sha256']:
            raise ValueError('page hash')
    context = '\n\n'.join([header, *('## ' + page['path'] + '\n\n' + page['text'] for page in pages)])
    if digest(context) != record['context_sha256']:
        raise ValueError('context hash')
    if not header.startswith(f'Kelmo knowledge generation {generation.publication_id} '
                             f'(manifest {generation.manifest_sha256[:12]})'):
        raise ValueError('generation')
    if (not isinstance(mandatory, list) or not all(isinstance(path, str) for path in mandatory)
            or [page['path'] for page in pages[:len(mandatory)]] != mandatory
            or not header.endswith('; mandatory pages: ' + (', '.join(mandatory) or 'none') + '.')):
        raise ValueError('mandatory')
    return generation


def _caller_key(key, client):
    """A key the caller chose. `#resend` belongs to `kelmo client resend`, whose chains the server follows from a
    refused key: a new key with it could answer that refusal with a note the client never linked to it. The key of
    an entry already queued (a resend asked for its answer) is the caller's to repeat; only such a key is looked up
    in `client`'s outbox."""
    if key is not None and '#resend' in str(key) and client.outbox.get(key) is None:
        raise KelmoError('E_INPUT', 'A new idempotency key may not contain `#resend`; `kelmo client resend` uses it.')
    return key


class Busy(KelmoError):
    """The owner of the outbox did not free it within the caller's deadline. Nothing was done, unless the
    message names what was."""

    def __init__(self, message):
        super().__init__('E_BUSY', message)
        self.retryable = True


# How long a client that found a kelmo-client/1 server waits before it offers kelmo/2 again.
LEGACY_RETRY_SECONDS = 300
# How long a page command waits for the answer of the publication it asked for.
PUBLICATION_SECONDS = 600
# A read cut under it reconnects for at most this long, pausing 0.25 s, then doubling up to 2 s between tries.
RECONNECT_SECONDS = 15.0
RECONNECT_FIRST_PAUSE = 0.25
RECONNECT_LAST_PAUSE = 2.0


def _replayable_read(op):
    """Whether a request that went through `call` may be sent again after a cut: only an operation the
    server's table marks as a read (some, such as `reconcile`, go through `call` and still write) and the
    state core does not run as a write (`graph_rebuild` rewrites the graph index)."""
    from .core.operations import REPLAY_READ, by_name
    from .core.state_core import WRITES
    found = by_name().get('state.' + op)
    return found is not None and found.replay == REPLAY_READ and op not in WRITES


class SharedClient:
    """One client root: its outbox, its cache and at most one open channel.

    `multiplex` (the edge core) opens a channel that carries several requests at once, when the server speaks
    kelmo/2: reads then overlap on it. Against a kelmo-client/1 server, and without `multiplex`, requests take
    turns on the channel. What touches the outbox takes `_lock`; a read takes it only to wait for its turn on a
    channel that carries one request at a time (`call`), and the status reads (`read_aside`) never do."""

    def __init__(self, profile, channel_factory=None, *, multiplex=False):
        if not isinstance(profile, ClientProfile):
            raise KelmoError('E_CONFIG', 'A shared client requires an explicit client profile.')
        self.profile = profile
        self.outbox = Outbox(profile.state)
        self._multiplex = multiplex
        self._legacy_until = 0.0
        self._factory = channel_factory or self._open
        self._channel = None
        # The owner of the outbox: a write, a delivery pass and a transcript capture hold it. The edge core
        # replaces it with a gate that serves hooks first and refuses a caller whose deadline passes (Busy).
        self._lock = threading.RLock()
        # Per thread: the edge core runs calls on several threads, each under its own deadline.
        self._local = threading.local()
        self.server = None

    def _open(self):
        """The profile's channel: kelmo/2 for a multiplexing client unless the server answered as
        kelmo-client/1, which is remembered for a while so every reconnect does not start two processes."""
        if self._multiplex and time.monotonic() >= self._legacy_until:
            try:
                return MuxChannel(self.profile.command, self._left_before_send())
            except KelmoError as error:
                if not getattr(error, 'legacy', False):
                    raise
                self._legacy_until = time.monotonic() + LEGACY_RETRY_SECONDS
        return StdioChannel(self.profile.command, self.profile.timeout_seconds)

    def _guard(self, name, factory):
        # Created on first use as well: a subclass that skips __init__ still gets its locks.
        value = self.__dict__.get(name)
        if value is None:
            value = self.__dict__.setdefault(name, factory())
        return value

    @property
    def files(self):
        """Held around the local cache and HOT files of a context delivery; never around a request."""
        return self._guard('_files', threading.RLock)

    @property
    def _connecting(self):
        return self._guard('_connect_lock', threading.RLock)

    def _turn_for(self, channel):
        """Held around one request on `channel` when it carries one at a time. Each channel has its own, so a
        probe's hello on its own channel never holds the client's channel."""
        turns = self._guard('_turns', weakref.WeakKeyDictionary)
        with self._guard('_turns_lock', threading.Lock):
            turn = turns.get(channel)
            if turn is None:
                turn = turns[channel] = threading.RLock()
        return turn

    @contextmanager
    def _waiting_for(self, lock, what):
        """Holds `lock`, waiting no longer than the active deadline. A caller whose deadline passes while
        another holds it is refused before a byte is written, so the channel stays as it is."""
        seconds = self._left_before_send()  # passed before the wait began: nothing written, the channel stays
        if not lock.acquire(timeout=seconds):
            raise Unsent('E_BUSY', f'The deadline passed while another request {what}.')
        try:
            yield
        finally:
            lock.release()

    def pause(self, seconds):
        """How a wait sleeps between polls; the edge core replaces it to lend its owner lock out meanwhile."""
        time.sleep(seconds)

    def _thread_state(self):
        # Created on first use as well: a subclass that skips __init__ still gets per-thread deadlines.
        local = self.__dict__.get('_local')
        if local is None:
            local = self.__dict__.setdefault('_local', threading.local())
        return local

    @property
    def _deadline(self):
        return getattr(self._thread_state(), 'deadline', None)

    @_deadline.setter
    def _deadline(self, value):
        self._thread_state().deadline = value

    @contextmanager
    def deadline(self, seconds):
        """Bound everything inside, connecting included, by one monotonic deadline."""
        previous = self._deadline
        limit = time.monotonic() + seconds
        self._deadline = limit if previous is None else min(previous, limit)
        try:
            yield
        finally:
            self._deadline = previous

    def time_left(self):
        """Seconds left before the active deadline, not capped by the profile timeout; None without one."""
        return None if self._deadline is None else max(0.0, self._deadline - time.monotonic())

    def remaining(self, longest=None):
        """Seconds left before the active deadline, at most `longest` (the profile timeout); refused at zero."""
        longest = longest or self.profile.timeout_seconds
        if self._deadline is None:
            return longest
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise Unbound('E_TRANSPORT', 'The deadline passed before the shared kelmo server answered.')
        return min(longest, left)

    def _deadline_passed(self):
        """True once the active deadline has passed; never without one."""
        deadline = self._deadline
        return deadline is not None and time.monotonic() >= deadline

    def _left_before_send(self, longest=None):
        """Seconds left before the active deadline, read before any byte of a request is written: a deadline that
        already passed is `Late`, so a queued write keeps its attempts and its earlier refusal."""
        try:
            return self.remaining(longest)
        except Unbound as error:
            raise Late(error.code, str(error)) from error

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            self._drop()
            self.outbox.close()

    def _drop(self, failed=None):
        """Closes the open channel. With `failed`, the channel a request just failed on: one that carries
        several requests stays while it is alive and answering (one request's deadline is not the channel's
        end), and a channel another thread has already replaced is left alone. A caller with a failed channel
        waits for another thread's connect no longer than its deadline: the channel is then marked so that no
        caller is handed it again."""
        if failed is None:
            self._connecting.acquire()
        elif not self._connecting.acquire(timeout=self._seconds_left()):
            if getattr(failed, 'concurrent', False) and failed.alive and not failed.stalled:
                return
            failed.dropped = True
            self._close_channel(failed)
            return
        try:
            channel = self._channel
            if channel is None or (failed is not None and channel is not failed):
                return
            if (failed is not None and getattr(channel, 'concurrent', False) and channel.alive
                    and not channel.stalled):
                return
            self._channel = None
        finally:
            self._connecting.release()
        self._close_channel(channel)

    def _close_channel(self, channel):
        """Closes a dropped channel, never under another thread's request on a one-request channel: that request
        closes it when it ends, so the drop does not wait for it (a delivery drops under the owner of the outbox)."""
        if hasattr(channel, 'grace') and self._deadline is not None:
            channel.grace = max(0, min(channel.grace, self._deadline - time.monotonic()))
        if getattr(channel, 'concurrent', False):
            channel.close()
            return
        turn = self._turn_for(channel)
        if not turn.acquire(blocking=False):
            channel.close_when_free = True
            self._close_if_marked(channel)  # the request may have let it go between the wait and the mark
            return
        try:
            channel.close()
            channel.close_when_free = False  # marked earlier: closed now, nobody closes it again
        finally:
            turn.release()

    def _close_if_marked(self, channel):
        """Closes a channel marked to be closed once free, if nobody's request is on it now."""
        if not getattr(channel, 'close_when_free', False):
            return
        turn = self._turn_for(channel)
        if not turn.acquire(blocking=False):
            return  # a request is on it: that request closes it when it ends
        try:
            if not getattr(channel, 'close_when_free', False):
                return  # another caller closed it between the look above and the turn
            if not getattr(channel, 'closed', False):
                channel.close()
            channel.close_when_free = False  # a stdio channel keeps no `closed` flag: the mark says it is done
        finally:
            turn.release()

    def _send(self, channel, op, args, key, *, server=None, longest=None):
        """One request: (True, result) or (False, error) for a reply bound to it; Unbound otherwise. The answer
        is waited for up to `longest` seconds (the profile timeout), never past the active deadline.

        Only a reply naming this request ID carries a server verdict, and its refusal must say whether it
        is retryable: that is the server's decision, never derived here from the request."""
        request_id = uuid.uuid4().hex
        frame = {'protocol': PROTOCOL, 'request_id': request_id, 'op': op, 'args': args}
        if key is not None:
            frame['idempotency_key'] = key
        if op != 'hello':
            # Version skew: an operation the connected server does not advertise is never delivered.
            server = self.server if server is None else server
            offered = server.get('operations') if isinstance(server, dict) else None
            if not isinstance(offered, list) or op not in offered:
                raise Unsent('E_CAPABILITY', f'The connected shared kelmo server does not offer `{op}`; '
                                             'nothing was sent and a queued write stays pending.')
        try:
            encode_frame(frame)
        except KelmoError as error:
            raise Unsent(error.code, str(error)) from error
        if getattr(channel, 'dropped', False):
            # Marked by a caller that could not wait for the connect, after `_connect` handed it out.
            raise Closed('E_TRANSPORT', 'The shared-memory channel was dropped before the request.')
        try:
            if getattr(channel, 'concurrent', False):
                # Several threads share the channel: each request carries its own deadline.
                reply = channel.request(frame, timeout=self._left_before_send(longest))
            else:
                try:
                    with self._waiting_for(self._turn_for(channel), 'held the channel'):
                        if getattr(channel, 'dropped', False):  # marked while this request waited for the turn
                            raise Closed('E_TRANSPORT', 'The shared-memory channel was dropped before the request.')
                        try:
                            if isinstance(channel, StdioChannel):  # nothing written yet: the channel stays
                                channel.timeout = self._left_before_send(longest)
                            reply = channel.request(frame)
                        finally:
                            if getattr(channel, 'close_when_free', False):  # dropped while this request was on it
                                if hasattr(channel, 'grace'):
                                    channel.grace = max(0, min(channel.grace, self._seconds_left()))
                                channel.close()
                                channel.close_when_free = False  # closed: the check after the turn has nothing to do
                finally:
                    self._close_if_marked(channel)  # marked just after the check above
        except Unbound:
            raise
        except KelmoError as error:
            raise Unbound(error.code, str(error)) from error
        except ValueError as error:
            # A channel closed by another thread: before the frame went out, nothing was written and a read may go
            # again; after it, the request may have reached the server and is not sent again.
            self._drop(channel)
            if getattr(channel, 'wrote', False):
                raise Unbound('E_TRANSPORT', 'The shared-memory channel closed after the request was sent.') from error
            raise Closed('E_TRANSPORT', 'The shared-memory channel was closed before the request.') from error
        if (not isinstance(reply, dict) or set(reply) - REPLY_FIELDS or reply.get('protocol') != PROTOCOL
                or type(reply.get('ok')) is not bool):
            raise Unbound('E_TRANSPORT', 'The shared-memory reply is outside the protocol.')
        error = reply.get('error') if isinstance(reply.get('error'), dict) else {}
        if reply.get('request_id') != request_id:
            # A startup or framing refusal answers no request; it is reported, never applied to one.
            code = error.get('code') if reply.get('request_id') is None and reply['ok'] is False else None
            raise Unbound(str(code or 'E_TRANSPORT'),
                          str(error.get('message') or 'The reply does not answer this request.'))
        if reply['ok']:
            return True, reply.get('result')
        if not isinstance(error.get('code'), str) or type(error.get('retryable')) is not bool:
            raise Unbound('E_TRANSPORT', 'The refusal names no server code or retryability.')
        return False, {'code': error['code'], 'message': str(error.get('message', '')),
                       'retryable': error['retryable'], 'cut': error.get('cut') is True}

    def _connect(self):
        # One thread connects; the others wait for its channel instead of starting their own, each no longer than
        # its own deadline.
        with self._waiting_for(self._connecting, 'was connecting'):
            channel = self._channel
            if channel is not None and getattr(channel, 'dropped', False):
                self._channel = channel = None  # dropped by a caller that could not wait for the connect
            if channel is not None and getattr(channel, 'concurrent', False) and not channel.alive:
                # It ended between two requests: the next one starts a new channel, as after a failed request.
                self._channel = channel = None
            if channel is None:
                channel, hello = self._hello_channel()
                # The hello first: a status read takes the channel without the connect lock, and the channel's
                # operations must already be known when it sees the channel.
                self.server = hello
                self._channel = channel
            return channel

    def _hello_channel(self):
        """A new channel whose hello named this client's authority, and that hello; closed on any failure."""
        self._left_before_send()
        try:
            channel = self._factory()
        except Unbound:
            raise
        except KelmoError as error:
            raise (Late if self._deadline_passed() else Unbound)(error.code, str(error)) from error
        except OSError as error:
            raise Unbound('E_TRANSPORT', 'The configured shared-memory channel could not be started.') from error
        try:
            ok, hello = self._send(channel, 'hello', {}, None)
            if not ok:
                raise Unbound(hello['code'], hello['message'])
            if not isinstance(hello, dict) or hello.get('authority_id') != self.profile.authority_id:
                raise Unbound('E_AUTHORITY', 'The channel reached a different memory authority than '
                                             'this client is pinned to; nothing was sent.')
        except BaseException as error:
            if isinstance(channel, StdioChannel):
                channel.grace = 0
            channel.close()
            if isinstance(error, Unbound) and not isinstance(error, Unsent) and self._deadline_passed():
                # The hello ran out of the deadline: nothing of a queued write was sent.
                raise Late(error.code, str(error)) from error
            raise
        return channel, hello

    def call(self, op, args=None):
        """A read: no outbox, and a transport failure is reported, never answered from the cache. Over a
        channel that carries several requests it does not wait for the owner of the outbox; on one that carries
        a single request it keeps the owner while it waits, so a hook queued meanwhile goes before a delivery.
        `kelmo status` reads with `read_aside` instead.

        A read whose channel fails under it (the server's kelmod restarting, the bridge to it cut) is sent
        once more within the active deadline: a read has no effect to repeat. Reconnecting starts the
        profile's command again, so it is tried with a growing pause for at most RECONNECT_SECONDS."""
        limit = time.monotonic() + self.remaining()
        try:
            return self._read_once(op, args)
        except KelmoError as error:
            if (isinstance(error, Unsent) or error.code != 'E_TRANSPORT' or time.monotonic() >= limit
                    or not _replayable_read(op)):
                raise
            failed = error
        # Only the channel this read failed on: another thread may already have opened the next one.
        self._drop(getattr(failed, 'channel', None) or _NO_CHANNEL)
        window, pause = min(limit, time.monotonic() + RECONNECT_SECONDS), RECONNECT_FIRST_PAUSE
        while True:
            try:
                with self.deadline(window - time.monotonic()):
                    self._connect()
                break
            except Unbound as error:
                if error.code != 'E_TRANSPORT':  # a refusal (another authority, a bad profile) stays one
                    raise
                failed = error
                if time.monotonic() + pause >= window:
                    raise failed from None
                self.pause(pause)
                pause = min(pause * 2, RECONNECT_LAST_PAUSE)
        with self.deadline(limit - time.monotonic()):
            return self._read_once(op, args, resend=True)

    def _read_once(self, op, args, resend=False):
        if self._multiplex:
            channel = self._connect()
            if getattr(channel, 'concurrent', False):
                return self._read(op, args, channel)
        if not resend or not isinstance(self._lock, _RLOCK):  # the edge core's gate bounds its own wait
            with self._lock:
                return self._read(op, args)
        # The resend waits for another request only until the deadline the first try left it.
        if not self._lock.acquire(timeout=self.remaining()):
            raise Unsent('E_TRANSPORT', 'The deadline passed while another request held the shared client.')
        try:
            return self._read(op, args)
        finally:
            self._lock.release()

    def read_aside(self, op, args=None):
        """A read that must not make the client's writes wait for it (`kelmo status`): over the open kelmo/2
        channel, which carries several requests at once, when there is one; otherwise over a channel of its own,
        closed after, so it holds neither the connect nor the turn of the channel a delivery needs."""
        channel = self._channel
        if (channel is not None and getattr(channel, 'concurrent', False) and channel.alive
                and not getattr(channel, 'dropped', False)):
            try:
                return self._read(op, args, channel=channel)
            except Closed:
                pass  # closed under this read before it went out: once more, on a channel of its own
            except Unbound:
                if channel.alive:
                    raise
                # The channel ended under this read after it went out: a read is safe to repeat, on a channel of
                # its own.
        channel, hello = self._hello_channel()
        try:
            ok, value = self._send(channel, op, args or {}, None, server=hello)
        finally:
            if hasattr(channel, 'grace'):
                channel.grace = max(0, min(channel.grace, self._seconds_left()))
            channel.close()
        if ok:
            return value
        raise KelmoError(value['code'], value['message'])

    def _read(self, op, args, channel=None):
        given = channel is not None
        try:
            if channel is None:
                channel = self._connect()
            try:
                ok, value = self._send(channel, op, args or {}, None)
            except Closed:
                if given:
                    raise
                # Closed under this read while it waited for its turn: once more, over a new channel.
                channel = self._connect()
                ok, value = self._send(channel, op, args or {}, None)
        except Unbound as error:
            if channel is not None and (not isinstance(error, Unsent) or getattr(channel, 'ended', False)):
                self._drop(channel)  # a local refusal leaves the channel healthy, unless it ended the channel
            raise
        if ok:
            return value
        refused = KelmoError(value['code'], value['message'])
        refused.channel = channel  # SharedClient.call drops this channel, and only this one, before a resend
        raise refused

    def write_through(self, op, args, key, *, longest=None):
        """A write that is sent now or refused: it never waits in the outbox. Whatever is already queued
        is delivered first, so this write cannot overtake an earlier one. With no connection nothing
        is sent and the transport error is reported; a lost answer is settled by sending again.

        The answer is waited for up to `longest` seconds (the profile timeout): a page command publishes before
        it answers, which takes minutes on a large wiki. Over a channel that carries several requests at once
        the client is free for others meanwhile."""
        with self._lock:
            self.flush()
            channel = self._connect()
            reply = (None if getattr(channel, 'concurrent', False)
                     else self._send(channel, op, args, key, longest=longest))
        ok, value = reply or self._send(channel, op, args, key, longest=longest)
        if ok:
            return value
        raise KelmoError(value['code'], value['message'])

    def submit(self, op, args, key):
        """Persist first, then deliver everything queued in order; report this entry's state."""
        # The frame this entry will be sent as, checked before it is queued: an entry that can never fit
        # one bounded frame would block every write behind it.
        try:
            encode_frame({'protocol': PROTOCOL, 'request_id': uuid.uuid4().hex, 'op': op, 'args': args,
                          'idempotency_key': key})
        except KelmoError as error:
            raise KelmoError('E_INPUT', 'This request does not fit one bounded frame; it was not queued.') from error
        with self._lock:
            sent = self.outbox.enqueue(op, args, key)
            self.flush()
            result = self._entry_result(self.outbox.get(key))
        if op == 'create' and sent['state'] == 'delivered':
            self._refuse_withdrawn(result['operation']['id'])
        return result

    def _refuse_withdrawn(self, operation_id):
        """Refuse a note the outbox answers as accepted when it was cancelled or forgotten since. The server knows;
        out of its reach, the stored answer stands."""
        from .service import WITHDRAWN
        try:
            trace = self.call('trace', {'operation_id': operation_id})
        except KelmoError:
            return
        if trace['operation']['state'] == 'withdrawn':
            raise KelmoError('E_STATE', WITHDRAWN)

    @contextmanager
    def _flush_lock(self):
        """One flusher per client root across processes, waited for within the active deadline."""
        with (self.profile.state / 'flush.lock').open('a') as lock:
            limit = time.monotonic() + self.remaining()
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= limit:
                        yield False
                        return
                    time.sleep(0.05)
            yield True

    def flush(self, *, wait_for_holder=True):
        """Deliver pending entries in order. A bound refusal the server calls final settles its entry; a
        retryable one, or no verdict at all (launcher, channel, hello, a reply bound to no request), leaves
        it and everything after it pending and stops. `reached` says whether a channel was open. `pending`
        is None when the outbox stayed held. Without `wait_for_holder` (a background pass), the outbox is taken
        with one try: an outbox another caller holds, or waits for, ends the call with `E_BUSY` at once, leaving
        the delivery to that caller."""
        if self._multiplex:
            pending = self._pending_within()
            if pending == 0:
                # Nothing to deliver: a read that only wants its own writes sent first does not wait for the
                # owner of the outbox. Whoever is delivering holds entries that are still pending.
                return {'delivered': 0, 'refused': [], 'pending': 0, 'stopped': None, 'reached': None}
            if pending is None and not wait_for_holder:
                return {'delivered': 0, 'refused': [], 'pending': None, 'stopped': 'E_BUSY', 'reached': None}
        if not wait_for_holder:
            if not self._lock.acquire(blocking=False):
                return {'delivered': 0, 'refused': [], 'pending': pending if self._multiplex else None,
                        'stopped': 'E_BUSY', 'reached': None}
            try:
                result = self._flush_owned()
            finally:
                self._lock.release()
        else:
            try:
                with self._lock:
                    result = self._flush_owned()
            except Busy:  # another owner of the outbox is delivering; the entries stay pending for it
                result = 'E_BUSY'
        if isinstance(result, str):
            # Stopped before delivering: the pending count is read with the owner released, so a caller queued for
            # it does not wait for that read.
            return {'delivered': 0, 'refused': [], 'pending': self._pending_within(), 'stopped': result,
                    'reached': None}
        return result

    def _flush_owned(self):
        """The delivery once the owner of the outbox is held: one flusher per client root across processes.
        Returns the delivery's result, or the code it stopped on before delivering."""
        try:
            with self._flush_lock() as acquired:
                if acquired:
                    return self._deliver()
                return 'E_BUSY'
        except Unbound as error:  # the deadline passed before the lock was even tried
            return error.code

    def _pending_within(self):
        """The number of pending entries, waiting for the outbox only briefly and never past the active deadline.
        None when another caller keeps it (a rewrite in this process, or another process's lock on the file)."""
        wait = min(OUTBOX_FILE_TRY_SECONDS, self._seconds_left())
        limit = time.monotonic() + wait
        if not self.outbox._serial.acquire(timeout=wait):
            return None
        try:
            # What waiting for another thread in the outbox took counts against the same wait.
            with self.outbox.waiting(max(0.0, limit - time.monotonic())):
                return self.outbox.pending_count()
        except sqlite3.OperationalError as error:
            if not sqlite_busy(error):
                raise  # a disk or I/O error is reported as itself
            return None
        finally:
            self.outbox._serial.release()

    def _before_send(self, method, *args):
        """An outbox read or write a pass makes before it sends, or a note it may skip: another thread in the
        outbox, or another process's lock on the file, is waited for no longer than the active deadline, then
        the pass ends with E_BUSY and nothing is sent."""
        if not self.outbox._serial.acquire(timeout=self._seconds_left()):
            raise Unsent('E_BUSY', 'Another caller held the outbox past this pass\'s deadline; the entry stays '
                                   'pending.')
        try:
            with self.outbox.waiting(self._seconds_left()):
                return method(*args)
        except sqlite3.OperationalError as error:
            if not sqlite_busy(error):
                raise  # a disk or I/O error is reported as itself
            raise Unsent('E_BUSY', 'Another process held the outbox file past this pass\'s deadline; the entry '
                                   'stays pending.') from error
        finally:
            self.outbox._serial.release()

    def _record(self, method, *args):
        """What a server's answer changes in the outbox (settle, cut): waited for no longer than the pass's time
        left, as the steps before a send. Then `_GAVE_UP`: the entry stays pending, and the server, which keeps its
        answer under the key, gives the same answer again on a later pass, with no second effect."""
        try:
            return self._before_send(method, *args)
        except Unsent:
            return _GAVE_UP

    def _if_free(self, method, *args):
        """A note or a correction of the attempt count, made only while the file is free within the deadline: the
        entry stays pending either way, so a held file never keeps the pass past its deadline."""
        try:
            self._before_send(method, *args)
        except Unsent:
            pass  # the file is still held: the entry keeps what it had

    def _note_if_free(self, key, code):
        """The code of a retryable answer, noted only while the file is free within the deadline."""
        self._if_free(self.outbox.note, key, code)

    def _deliver(self):
        """One pass over what was queued when it began, one entry in memory at a time: an entry queued
        meanwhile waits for the next pass, so a pass never chases a steady writer."""
        delivered, refused, stopped, reached = 0, [], None, None
        try:
            high = self._before_send(self.outbox.last_seq)
        except Unsent as error:
            return {'delivered': 0, 'refused': [], 'pending': None, 'stopped': error.code, 'reached': None}
        after = 0
        while True:
            try:
                entry = self._before_send(self.outbox.next_pending, after, high)
            except Unsent as error:
                # Our own held outbox may hide a write of ours still queued: no reached server, as below.
                stopped, reached = error.code, False if reached else reached
                break
            if entry is None:
                break
            after, key, args = entry['seq'], entry['idempotency_key'], None
            channel, attempted, sending = None, False, False
            try:
                channel = self._connect()
                reached = True
                # The body is read only once a channel is open: a pass that reaches no server reads none. It is
                # read before the attempt is counted, so an entry whose body could not be read counts none.
                args = json.loads(self._before_send(self.outbox.body, after))
                self._before_send(self.outbox.attempt, key)
                attempted = sending = True
                ok, value = self._send(channel, entry['op'], args, key)
            except Unbound as error:
                if channel is not None and (not isinstance(error, Unsent) or getattr(channel, 'ended', False)):
                    self._drop(channel)  # a local refusal leaves the channel healthy, unless it ended the channel
                if isinstance(error, (Closed, Unsent)) and attempted:
                    self._if_free(self.outbox.attempt, key, -1)  # refused here before a byte went out: no attempt
                held = isinstance(error, Unsent) and error.code == 'E_BUSY'
                if isinstance(error, (Closed, Late)):
                    # A channel closed or dropped before the request, or a deadline that passed before it went out:
                    # nothing about this entry failed, so an earlier refusal stays. When no channel came up in time
                    # (the server's hello did not answer), an entry with no refusal is told why it still waits.
                    if channel is None:
                        self._if_free(self.outbox.note_if_unset, key, error.code)
                elif held:
                    # A busy turn or a busy outbox keeps no refusal either. A pass that gave up while another
                    # caller's hello did not answer (no channel came up for it) tells an entry with no refusal why
                    # it still waits.
                    if channel is None:
                        self._if_free(self.outbox.note_if_unset, key, 'E_TRANSPORT')
                else:
                    self._note_if_free(key, error.code)
                # Our own held outbox kept our queued writes back: no reached server, so the session hook serves
                # the cache rather than a context that may predate them.
                stopped, reached = error.code, bool(reached) and not (held and not sending)
                break
            if ok:
                if self._record(self.outbox.settle, key, 'delivered', value) is _GAVE_UP:
                    stopped, reached = 'E_BUSY', False  # our own held outbox: the entry stays pending
                    break
                delivered += 1
                continue
            if value['cut']:
                # The bridge lost its server after the write was sent and ended: the next pass opens a new
                # bridge and sends it again under its key. A write that ends the channel every time it is
                # delivered would hold every write behind it, so on its CUT_LIMIT-th cut it is refused with its
                # effect unknown, as a cut write was before.
                self._drop(channel)
                cuts = self._record(self.outbox.cut, key)
                if cuts is _GAVE_UP:
                    stopped, reached = 'E_BUSY', False
                    break
                if cuts < CUT_LIMIT:
                    self._note_if_free(key, value['code'])
                    stopped = value['code']
                    break
                value = dict(value, message=f'{value["message"]} It was cut {CUT_LIMIT} times and is not sent '
                                            'again.')
            elif value['retryable']:
                if value['code'] == 'E_TRANSPORT':
                    # The bridge may have lost its server and ended: the next pass opens a new one. A server's
                    # own retryable E_TRANSPORT is no cut and leaves the write pending.
                    self._drop(channel)
                self._note_if_free(key, value['code'])
                stopped = value['code']
                break
            outcome = {'code': value['code'], 'message': value['message']}
            # The server does not hold the bytes a refused piece followed: the next capture starts over, recorded
            # with the refusal itself.
            reset = ((args['provider'], args['native_id'])
                     if entry['op'] == 'session_append' and value['code'] == 'E_CAPTURE_BASE' else None)
            if self._record(self.outbox.settle, key, 'refused', outcome, reset) is _GAVE_UP:
                stopped, reached = 'E_BUSY', False
                break
            refused.append(dict(outcome, idempotency_key=key, op=entry['op']))
        return {'delivered': delivered, 'refused': refused, 'pending': self._pending_within(),
                'stopped': stopped, 'reached': reached}

    def _entry_result(self, entry):
        # A resent refusal is answered as the note it went out as (`client resend`), down a chain of resends.
        seen = set()
        while entry['state'] == 'resent' and entry['idempotency_key'] not in seen:
            seen.add(entry['idempotency_key'])
            successor = self.outbox.get(json.loads(entry['outcome'] or '{}').get('resent_as') or '')
            if successor is None:
                break
            entry = successor
        if entry['state'] == 'delivered':
            return json.loads(entry['outcome'])
        if entry['state'] in ('refused', 'dismissed'):
            outcome = json.loads(entry['outcome'])
            raise KelmoError(outcome['code'], outcome['message'])
        return {'queued': True, 'accepted': False, 'op': entry['op'], 'idempotency_key': entry['idempotency_key'],
                'pending_reason': entry['last_error'],
                'next_step': 'Stored in the local outbox; it is delivered, or the server\'s answer to it is '
                             'recorded, under the same key on the next successful contact.'}

    def local_status(self):
        return {'profile': self.profile.as_dict(), 'outbox': self.outbox.summary_within(self._seconds_left())}

    def _seconds_left(self):
        """Seconds left before the active deadline, 0 once it has passed (never raises)."""
        try:
            return self.remaining()
        except Unbound:
            return 0.0

    def probe(self):
        """Verify a fresh channel's identity without flushing any queued write. The probe opens a channel of
        its own and closes it, so it neither waits for the owner of the outbox nor replaces the channel the
        client's requests use."""
        began = time.monotonic()
        channel, hello = self._hello_channel()
        if hasattr(channel, 'grace') and self._deadline is not None:
            channel.grace = max(0, min(channel.grace, self._deadline - time.monotonic()))
        channel.close()
        return {'verified': True, 'authority_id': hello['authority_id'],
                'client_id': hello.get('client_id'), 'machine_tag': hello.get('machine_tag'),
                'fenced': hello.get('fenced'), 'writer_id': hello.get('writer_id'),
                'writer_epoch': hello.get('writer_epoch'),
                'archive': hello.get('archive'),
                'elapsed_ms': round((time.monotonic() - began) * 1000, 1),
                'writes_flushed': False}

    # Context delivery

    def _cache_path(self, key):
        return self.profile.state / 'cache' / ('context-' + key + '.json')

    def context(self, cwd=None, *, unreachable=None, binding=None):
        """Current context from the server, or the labelled stale cache when there is no server verdict.

        `unreachable` is a failure the caller already met in this deadline; the cache is read without
        another connection attempt. `binding` is the caller's local_binding(cwd) when it resolved it first."""
        if binding is None:
            binding = local_binding(cwd, deadline=self._deadline)
        args = {name: binding[name] for name in ('repository', 'work', 'work_project', 'branch', 'binding_status')}
        if binding.get('repositories'):
            args['repositories'] = binding['repositories']
        key_parts = {name: binding[name] for name in ('repository', 'work', 'work_project')}
        if binding.get('repositories'):
            key_parts['repositories'] = binding['repositories']
        key = digest(canonical(key_parts))
        if unreachable is not None:
            return self._stale(key, binding, unreachable)
        try:
            result = self.call('context', args)
        except KelmoError as error:
            if error.code not in CACHE_FALLBACK and not isinstance(error, Unbound):
                raise
            return self._stale(key, binding, error)
        result = dict(result, local_binding=binding)
        if result.get('configured') is False:
            return result
        with self.files:
            return self._remember(key, result)

    def _remember(self, key, result):
        """Checks a delivered context, installs its HOT set and writes the cache entry a later stale read uses."""
        header, blocks = verify_context(result)
        hub_set = result.get('hub_set')
        if hub_set is not None:
            generation = result['generation']
            if (hub_set.get('generation') != generation['publication_id']
                    or hub_set.get('manifest_sha256') != generation['manifest_sha256']
                    or generation['authority_id'] != self.profile.authority_id):
                raise KelmoError('E_CACHE', 'HOT set and context name different generations.')
        record = {'schema': CACHE_SCHEMA, 'key': key, 'authority_id': self.profile.authority_id,
                  'generation': result['generation'], 'header': header, 'pages': blocks,
                  'context_sha256': result['context_sha256'],
                  'mandatory': result['mandatory'], 'project': result['project'],
                  'binding_status': result.get('binding_status'), 'work_status': result.get('work_status'),
                  'fetched_at': utc_now()}
        if hub_set is not None:
            record.update(hub_generation=hub_set['generation'], hub_revision=hub_set['enrollment_revision'],
                          hub_work=result.get('hub_work', ''), hub_work_path=result.get('hub_work_path'),
                          pending=result.get('pending', []))
            record['hub_extra_sha256'] = digest(canonical([record['hub_generation'], record['hub_revision'],
                                                           record['hub_work'], record['hub_work_path'], record['pending']]))
        try:
            _sealed(record, key, self.profile.authority_id)
        except (KeyError, TypeError, ValueError) as failure:
            raise KelmoError('E_CACHE', 'Delivered context does not carry its mandatory pages first; nothing '
                                       'was cached.') from failure
        if hub_set is not None:
            from .hub_delivery import install_set
            directory = install_set(self.profile.state / 'hot', hub_set, keep=self._cached_set_names)
            record['hub_set_name'] = directory.name
            result['hub_directory'] = str(directory)
        _atomic_write(self._cache_path(key), canonical(record).encode('utf-8'))
        return result

    def _cached_set_names(self):
        """The HOT sets the cached contexts were delivered with: a stale delivery reads its set by name. Run by
        the daily HOT sweep, it also removes a cached context no delivery, online or from the cache, has used for
        CACHE_RETAIN_SECONDS: its binding has not been used since, and its set loses the hold."""
        names, now = set(), time.time()
        for path in (self.profile.state / 'cache').glob('context-*.json'):
            try:
                if now - path.stat().st_mtime > CACHE_RETAIN_SECONDS:
                    path.unlink()
                    continue
                name = json.loads(path.read_bytes()).get('hub_set_name')
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(name, str):
                names.add(name)
        return names

    def _stale(self, key, binding, error):
        from .hub_delivery import reading
        with self.files, reading(self.profile.state / 'hot'):
            return self._cached(key, binding, error)

    def _cached(self, key, binding, error):
        path = self._cache_path(key)
        reason = ('the connected shared kelmo server does not advertise the required capability'
                  if error.code == 'E_CAPABILITY' else 'the shared kelmo server could not be reached')
        missing = KelmoError(error.code, reason[0].upper() + reason[1:] + '; this repository has no '
                             'cached generation, so nothing was delivered.')
        if not path.is_file():
            raise missing
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise missing from None  # another process's daily sweep removed it after the look above
        except OSError as failure:
            raise KelmoError('E_CACHE', 'The cached generation failed its hash or binding check; '
                                       'nothing was delivered.') from failure
        try:
            record = json.loads(data)
            generation = _sealed(record, key, self.profile.authority_id)
        except (OSError, KeyError, TypeError, ValueError, UnicodeError) as failure:
            raise KelmoError('E_CACHE', 'The cached generation failed its hash or binding check; '
                                       'nothing was delivered.') from failure
        mandatory = record['mandatory']
        header = (f'Kelmo HOT STALE CACHE ({error.code}): {reason}. '
                  f'This is generation {generation.publication_id} (manifest '
                  f'{generation.manifest_sha256[:12]}) cached at {record["fetched_at"]}; it is not current '
                  'state and not proof of it. Writes stay queued in the local outbox and are not accepted '
                  'yet. Mandatory person pages: ' + (', '.join(mandatory) or 'none') + '.')
        context = '\n\n'.join([header, *('## ' + page['path'] + '\n\n' + page['text'] for page in record['pages'])])
        result = {'configured': True, 'project': record['project'], 'context': context,
                'pages': [{'path': page['path'], 'sha256': page['sha256'],
                           'bytes': len(page['text'].encode('utf-8'))} for page in record['pages']],
                'bytes': len(context.encode('utf-8')), 'generation': record['generation'],
                'freshness': 'stale', 'complete': False, 'mandatory': mandatory,
                'cache': {'fetched_at': record['fetched_at'], 'reason': error.code},
                'binding_status': record.get('binding_status'), 'work_status': record.get('work_status'),
                'local_binding': binding}
        if 'hub_generation' not in record and os.path.lexists(self.profile.state / 'hot/current'):
            raise KelmoError('E_CACHE', 'Legacy cached context predates the known HOT enrollment; reconnect first.')
        if 'hub_generation' in record:
            from .hub_delivery import read_set, _set_metadata
            if record.get('hub_extra_sha256') != digest(canonical([record['hub_generation'], record['hub_revision'],
                                                                    record['hub_work'], record['hub_work_path'],
                                                                    record['pending']])):
                raise KelmoError('E_CACHE', 'Cached work and pending state failed its hash check.')
            _, current = _set_metadata(self.profile.state / 'hot', 'current')
            if current['enrollment_revision'] != record['hub_revision']:
                raise KelmoError('E_CACHE', 'Cached context predates the latest enrollment revision.')
            name = record.get('hub_set_name', 'current')
            try:
                snapshot = read_set(self.profile.state / 'hot', name)
            except KelmoError:
                if name == 'current' or os.path.lexists(self.profile.state / 'hot' / name):
                    raise
                # The retention sweep removed the set this cached context names: no cached generation is left.
                raise KelmoError(error.code, reason[0].upper() + reason[1:] + '; the HOT set of this '
                                 "repository's cached generation was removed, so there is no cached generation "
                                 'and nothing was delivered.') from None
            if (snapshot['generation'] != record['hub_generation']
                    or snapshot['enrollment_revision'] != record['hub_revision']
                    or snapshot['manifest_sha256'] != generation.manifest_sha256):
                raise KelmoError('E_CACHE', 'Cached binding and HOT set name different generations.')
            result.update(hub_set=snapshot, hub_work=record['hub_work'], hub_work_path=record['hub_work_path'],
                          pending=record['pending'],
                          hub_directory=str(self.profile.state / 'hot' / record.get('hub_set_name', 'current')),
                          hub_work_pointer=str(path) + ' (hub_work field; STALE CACHE)')
        try:
            os.utime(path)  # used now: the daily sweep measures a cached context's age from its last use
        except OSError:
            pass
        return result

    # Transcript capture

    def capture_session(self, provider, action, payload, *, deliver=True, restart=True, internal_job=None):
        """Queue the transcript named by a native lifecycle event, in pieces from the last delivered
        position, and deliver the queue unless the caller hands delivery to a detached flusher.

        A transcript has no size ceiling here. Returns the server result of the final piece when it was
        delivered, or the queued state (`queued`, `pieces`, `generation`). `internal_job` is the hook
        process's own guard when the caller is a daemon core, whose environment cannot show it.
        """
        if internal_job is None:
            internal_job = os.environ.get('KELMO_INTERNAL_JOB') == '1'
        if internal_job:
            # The recursion guard: a transcript of Kelmo's own executor job is never captured. The skip
            # is recorded (outbox `skips`, `client status`), so a guard in the wrong environment shows.
            native = payload.get('session_id') if isinstance(payload, dict) else None
            try:
                self.outbox.record_skip(provider if isinstance(provider, str) else None, str(action)[:40],
                                        native[:120] if isinstance(native, str) else None, 'internal-job')
            except sqlite3.Error:
                pass  # the guard still holds when the record cannot be written
            return {'captured': False, 'skipped': 'internal-job'}
        from .session_transcripts import enrolled_transcript, parse
        if provider not in ('claude', 'codex') or action not in EVENTS:
            raise KelmoError('E_INPUT', 'Unsupported provider or session lifecycle event.')
        if not isinstance(payload, dict) or not isinstance(payload.get('transcript_path'), str):
            raise KelmoError('E_TRANSCRIPT', 'Native event lacks a transcript path; session capture was not accepted.')
        source = enrolled_transcript(payload['transcript_path'], self.profile.sessions.get(provider, ()),
                                     'Native transcript is outside enrolled provider locations.')
        native = payload.get('session_id') or payload.get('thread_id')
        if not isinstance(native, str) or not NATIVE_ID.fullmatch(native):
            raise KelmoError('E_INPUT', 'Native session identity is missing or invalid.')
        raw, info = _stable_read(source)
        if parse(provider, raw)['headless']:
            # A headless run (a helper, a scripted call) reports to the session that started it; its own
            # transcript never leaves this machine. Recorded like the guard above.
            try:
                self.outbox.record_skip(provider, str(action)[:40], native[:120], 'headless')
            except sqlite3.Error:
                pass
            return {'captured': False, 'skipped': 'headless'}
        identity, event = f'{info.st_dev}:{info.st_ino}', EVENTS[action]

        def pieces(generation, offset, restarts):
            """Every piece after `offset`, each naming the bytes it follows; an event without new bytes
            still sends one empty final piece so the server records it."""
            running, queued, position = hashlib.sha256(raw[:offset]), [], offset
            while True:
                end = min(position + PIECE_BYTES, len(raw))
                piece, base = raw[position:end], running.hexdigest()
                running.update(piece)
                args = {'provider': provider, 'native_id': native, 'event': event, 'file_identity': identity,
                        'client_generation': generation, 'offset': position, 'base_sha256': base,
                        'content': base64.b64encode(piece).decode('ascii'), 'size': len(piece),
                        'sha256': running.hexdigest(), 'final': end == len(raw)}
                # Refused before anything is queued: an entry that can never fit one frame would block the
                # outbox. A piece is bounded by PIECE_BYTES, so only a shrunken frame limit refuses here.
                try:
                    encode_frame({'protocol': PROTOCOL, 'request_id': 'x' * 32, 'op': 'session_append',
                                  'args': args, 'idempotency_key': 'x' * 64})
                except KelmoError as error:
                    raise KelmoError('E_INPUT', 'A transcript piece does not fit one bounded frame; nothing '
                                               'was queued.') from error
                # Equal bytes in a later generation, or after a restart, are a new capture; a retry of the
                # same capture keeps the same keys and fingerprints.
                key = digest(canonical(['session', provider, native, identity, generation, restarts, event,
                                        position, args['sha256']]))
                queued.append((key, 'session_append', args))
                position = end
                if args['final']:
                    return queued

        with self._lock:
            generation, keys = self.outbox.queue_transcript(provider, native, identity, raw, pieces)
            if not deliver:
                return {'queued': True, 'accepted': False, 'pieces': len(keys), 'generation': generation}
            self.flush()
            try:
                return self._entry_result(self.outbox.get(keys[-1]))
            except KelmoError as error:
                if error.code != 'E_CAPTURE_BASE' or not restart:
                    raise
        # The server does not hold the bytes this capture followed; the delivery reset the sent position,
        # so the whole transcript goes once more from its start.
        return self.capture_session(provider, action, payload, deliver=True, restart=False)


class ClientService:
    """The Service-shaped surface the CLI and MCP adapters call in shared mode."""

    def __init__(self, client):
        self.client = client
        self.root = client.profile.root

    def pause(self, seconds):
        # The edge core's client lends its owner lock out while it waits; a session client has nothing to lend.
        getattr(self.client, 'pause', time.sleep)(seconds)

    def capture(self, content, filename, role='unknown', intent='archive', idempotency_key=None, supersedes=None):
        """Service.capture's shape: the accepted operation's fields, or the explicit queued result while
        the server has not accepted it (queued true, accepted false, the pending reason)."""
        captured, _ = self._capture(content, filename, role, intent, idempotency_key, supersedes)
        return captured['operation'] if 'operation' in captured else captured

    def create(self, content, filename='memory.md', *, project, selected=(), rule_change=False,
               budget_tokens=None, idempotency_key=None, wait=False, wait_timeout=300, new_work=None,
               pending=None):
        if wait and (not math.isfinite(wait_timeout) or wait_timeout < 0):
            raise KelmoError('E_INPUT', 'Wait timeout must be a finite, nonnegative number of seconds.')
        args = {'content': content, 'filename': filename, 'project': project, 'selected': list(selected),
                'rule_change': rule_change}
        if budget_tokens is not None:
            args['budget_tokens'] = budget_tokens
        if new_work is not None:
            args['new_work'] = new_work
        if pending is not None:
            args['pending'] = pending
        key = _caller_key(idempotency_key, self.client) or digest(canonical(['create', args]))
        result = self.client.submit('create', args, key)
        return self.wait(result, wait_timeout) if wait and 'operation' in result else result

    def add(self, content, filename, role='unknown', intent='archive', idempotency_key=None, supersedes=None,
            *, wait=False, wait_timeout=300):
        """Capture durably, then optionally observe the server worker without queuing another write."""
        if wait and (not math.isfinite(wait_timeout) or wait_timeout < 0):
            raise KelmoError('E_INPUT', 'Wait timeout must be a finite, nonnegative number of seconds.')
        captured, _ = self._capture(content, filename, role, intent, idempotency_key, supersedes)
        if not wait or 'operation' not in captured:
            return captured
        return self.wait(captured, wait_timeout)

    def wait(self, captured, timeout=300):
        """Observe accepted work; a deadline or channel failure cannot undo its capture."""
        result = captured
        limit = time.monotonic() + timeout
        with self.client.deadline(max(timeout, 0.001)):
            while True:
                operation = result['operation']
                # Failed on a held lock is a turn in the queue: the worker requeues it, so keep watching.
                queued = operation['state'] == 'failed' and operation.get('error_code') == 'E_BUSY'
                if (operation['terminal'] and not queued) or operation['state'] == 'captured':
                    if operation['state'] == 'captured':
                        result = dict(result, processing_scheduled=False,
                                      next_step='Captured evidence is not scheduled; an authorized writer '
                                                'must submit it for archival or checked promotion.')
                    return result
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    if queued:
                        return dict(result, accepted=True, processing_deferred=True, wait_timed_out=True,
                                    waiting_turn=True,
                                    next_step=f'Queued behind another writer; the worker retries it by itself. '
                                              f'kelmo trace {operation["id"]} shows when it lands.')
                    return dict(result, accepted=True, processing_deferred=True, wait_timed_out=True,
                                next_step=f'Work remains on the server. Inspect kelmo trace {operation["id"]}.')
                try:
                    trace = self.trace(operation['id'])
                except Unbound as error:
                    return dict(result, accepted=True, processing_deferred=True,
                                wait_error={'code': error.code, 'message': str(error)},
                                next_step=f'Capture was accepted. Inspect kelmo trace {operation["id"]} '
                                          'after reconnecting; do not recapture it.')
                result = {key: value for key, value in trace.items() if key != 'events'}
                following = result['operation']
                if ((not following['terminal'] or (following['state'] == 'failed'
                                                   and following.get('error_code') == 'E_BUSY'))
                        and following['state'] != 'captured'):
                    try:
                        self.client.pause(max(0, min(0.25, limit - time.monotonic())))
                    except Busy as error:
                        if limit - time.monotonic() <= 0:
                            continue  # the wait's own deadline ended it: reported as a timed-out wait
                        raise Busy(f'{error} Operation {operation["id"]} was accepted; kelmo trace '
                                   f'{operation["id"]} shows it, and the same command again reuses its '
                                   'idempotency key.') from error

    def _capture(self, content, filename, role, intent, idempotency_key, supersedes):
        if intent not in ('archive', 'promote'):
            raise KelmoError('E_INPUT', 'Unknown operation intent.')
        if not isinstance(content, str):
            raise KelmoError('E_INPUT', 'Source must contain text within the one MiB intake limit.')
        # The same identity a local capture without a key derives from its input.
        key = _caller_key(idempotency_key, self.client) or digest(
            canonical(['capture', digest(content), filename, role, intent, supersedes]))
        return self.client.submit('capture', {'content': content, 'filename': filename, 'role': role,
                                              'promote': intent == 'promote', 'supersedes': supersedes}, key), key

    def search(self, query, limit=10, *, with_metadata=False, project=None, tags=None, since=None, until=None,
               client=None):
        # MCP display metadata does not select the shared channel's authenticated client identity.
        result = self.client.call('search', {'query': query, 'limit': limit, 'project': project,
                                             'tags': list(tags) if tags else None, 'since': since, 'until': until})
        return result if with_metadata else result['items']

    def reconcile(self, text, target):
        return self.client.call('reconcile', {'text': text, 'target': target})

    def register(self, targets, *, kind='topic', summary='', apply=False, idempotency_key=None):
        args = {'targets': list(targets), 'kind': kind, 'summary': summary}
        if not apply:
            return self.client.call('register_preview', args)
        return self.client.submit('register', args,
                                  _caller_key(idempotency_key, self.client) or digest(canonical(['register', args])))

    def remove_pages(self, targets, *, apply=False, plan_sha256=None, accept_dangling_links=False,
                     accept_text_loss=False, archive_text=False, idempotency_key=None):
        args = {'targets': list(targets), 'accept_dangling_links': accept_dangling_links,
                'accept_text_loss': accept_text_loss, **({'archive_text': True} if archive_text else {})}
        if not apply and plan_sha256 is None:
            return self.client.call('remove_preview', args)
        if not apply or plan_sha256 is None:
            raise KelmoError('E_INPUT', 'Apply a removal with both --apply and --plan-sha256 PLAN_SHA256, the '
                                       'value its preview printed; without them the command only previews.')
        args['plan_sha256'] = plan_sha256
        # Sent now or not at all: a removal never waits in the outbox to run hours later. The server
        # recognises a plan it already published, so a retry needs no stable key of its own.
        return self.client.write_through('remove', args,
                                         _caller_key(idempotency_key, self.client) or uuid.uuid4().hex,
                                         longest=PUBLICATION_SECONDS)

    def move_pages(self, sources, project, *, apply=False, plan_sha256=None, idempotency_key=None):
        args = {'sources': list(sources), 'project': project}
        if not apply and plan_sha256 is None:
            return self.client.call('move_preview', args)
        if not apply or plan_sha256 is None:
            raise KelmoError('E_INPUT', 'Apply a move with both --apply and --plan-sha256 PLAN_SHA256, the '
                                       'value its preview printed; without them the command only previews.')
        # Sent now or not at all, as a removal is; the server recognises a plan it already published.
        return self.client.write_through('move', dict(args, plan_sha256=plan_sha256),
                                         _caller_key(idempotency_key, self.client) or uuid.uuid4().hex,
                                         longest=PUBLICATION_SECONDS)

    def merge_pages(self, sources, into, *, merge_file=None, apply=False, plan_sha256=None,
                    accept_text_loss=False, accept_dangling_links=False, idempotency_key=None):
        args = {'sources': list(sources), 'into': into, 'merge_file': merge_file,
                'accept_text_loss': accept_text_loss, 'accept_dangling_links': accept_dangling_links}
        if not apply and plan_sha256 is None:
            return self.client.call('merge_preview', args)
        if not apply or plan_sha256 is None or merge_file is None:
            raise KelmoError('E_INPUT', 'Apply a merge with --file, --apply and --plan-sha256 PLAN_SHA256, the '
                                       'value its preview of that file printed.')
        args['plan_sha256'] = plan_sha256
        # Sent now or not at all, as a removal is: the server finishes a merge it already began.
        return self.client.write_through('merge', args,
                                         _caller_key(idempotency_key, self.client) or uuid.uuid4().hex,
                                         longest=PUBLICATION_SECONDS)

    def page_index(self, projects=None):
        return self.client.call('pages', {'projects': projects})

    def page_facts(self, target):
        return self.client.call('page', {'target': target})

    def editor_context(self, project, budget_tokens, selected=()):
        return self.client.call('editor_context', {'project': project, 'budget_tokens': budget_tokens,
                                                  'selected': list(selected)})

    def status(self):
        server = self.client.read_aside('status')
        return dict(server, outbox=self.client.outbox.summary_within(self.client._seconds_left()))

    def trace(self, operation_id):
        return self.client.call('trace', {'operation_id': operation_id})

    def show(self, memory_id):
        return self.client.call('show', {'memory_id': memory_id})

    def doctor(self):
        """The server vault's health checks, with this client's undelivered writes beside them. A write
        that has waited over OUTBOX_STALL_SECONDS holds every later one back (the outbox delivers in order),
        so it is named: a server lock that never frees would otherwise stall this client in silence."""
        report = self.client.call('doctor')
        outbox = self.client.outbox.summary()
        warning = outbox_stall_warning(outbox)
        if warning:
            report = dict(report, warnings=[*report.get('warnings', []), warning])
        return dict(report, outbox=outbox)

    def list(self, limit=20, offset=0):
        return self.client.call('list', {'limit': limit, 'offset': offset})

    def forget(self, memory_id, *, reason=None):
        return self.client.submit('forget', {'memory_id': memory_id, 'reason': reason}, uuid.uuid4().hex)

    def retry(self, operation_id):
        """`queue retry`: one repair request, queued and delivered like any write, scoped to this client."""
        return self.client.submit('retry', {'operation_id': operation_id}, uuid.uuid4().hex)

    def cancel_notes(self, operation_ids, *, reason):
        # Sent now or not at all: a cancellation that waits in the outbox would meet a note already published.
        return self.client.write_through('cancel', {'operation_ids': list(operation_ids), 'reason': reason},
                                         uuid.uuid4().hex)

    def apply_action(self, update, idempotency_key):
        from .contracts import ActionUpdate
        try:
            checked = ActionUpdate.from_dict(update).to_dict()
        except (TypeError, ValueError) as error:
            raise KelmoError('E_INPUT', 'Provide a complete ActionUpdate with an exact evidence reference.') from error
        return self.client.submit('state_apply', {'update': checked}, _caller_key(idempotency_key, self.client))

    def graph_query(self, **kwargs):
        return self.client.call('graph_query', {'params': kwargs})

    def graph_stats(self):
        return self.client.call('graph_stats')

    def graph_rebuild(self):
        return self.client.call('graph_rebuild')

    def graph_read(self, entity_id):
        return self.client.call('graph_read', {'entity_id': entity_id})

    def compat(self, tool, arguments):
        from .mcp import COMPAT_WRITES
        if not isinstance(arguments, dict):
            raise KelmoError('E_INPUT', 'Compatibility arguments must be an object.')
        if tool in COMPAT_WRITES:
            # A write keeps its observation time and identity across every retry.
            arguments = dict(arguments)
            arguments.setdefault('observed_at', utc_now())
            return self.client.submit('compat', {'tool': tool, 'arguments': arguments}, uuid.uuid4().hex)
        return self.client.call('compat', {'tool': tool, 'arguments': arguments})

    def sessions(self):
        return self.client.call('sessions_inspect')


def _stable_read(source):
    """The transcript's bytes and the stat they belong to. A provider appends to its transcript while a
    lifecycle hook runs, so a read that sees the file change is repeated a few times; when it keeps
    growing, the bytes up to the first observed size are the capture (append-only JSONL, the next event
    carries the rest), and only a file that shrank during the read is refused (the check reads the opened descriptor)."""
    for attempt in range(CAPTURE_READ_ATTEMPTS):
        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                os.close(descriptor)
                raise KelmoError('E_INPUT', 'Transcript is not a regular file.')
            with os.fdopen(descriptor, 'rb') as stream:
                raw = stream.read(info.st_size + 1)
                after = os.fstat(stream.fileno())
        except FileNotFoundError as error:
            raise KelmoError('E_TRANSCRIPT_ABSENT', 'The provider has not written this transcript; '
                                                   'nothing to capture.') from error
        except OSError as error:
            raise KelmoError('E_INPUT', 'Transcript could not be opened for capture.') from error
        if len(raw) == info.st_size and (after.st_size, after.st_mtime_ns) == (info.st_size, info.st_mtime_ns):
            return raw, info
        if attempt + 1 < CAPTURE_READ_ATTEMPTS:
            time.sleep(CAPTURE_READ_PAUSE_SECONDS)
    if len(raw) >= info.st_size and after.st_size >= info.st_size and after.st_ino == info.st_ino:
        return raw[:info.st_size], info
    raise KelmoError('E_CAPTURE_RETRY', 'Transcript changed while reading; retry capture.')


def hook(client, action, payload, provider=None, *, flusher=None, acknowledge=None, internal_job=None):
    """Native lifecycle events against the shared authority. `flusher` is an argv started detached, or a
    callable that wakes a long-lived deliverer; either way the hook itself never waits for delivery."""
    if not isinstance(payload, dict):
        raise KelmoError('E_INPUT', 'Hook payload must be a JSON object.')
    if action in ('start', 'prompt'):
        try:
            # One deadline under the hook timeout covers the binding, the flush, at most one connection and
            # the context.
            with client.deadline(START_DEADLINE_SECONDS):
                # The binding first: it names the exact cache entry, so a flush that uses up its share of
                # the deadline still leaves the labelled cache for this repository and work.
                binding = local_binding(payload.get('cwd'), deadline=client._deadline)
                # Queued writes go next, so a reconnect does not deliver context older than our own writes;
                # the flush stops a reserve early, whatever holds it (the flush lock, a slow write or a
                # reply that never comes).
                unreachable = None
                reserve = min(CONTEXT_RESERVE_SECONDS, START_DEADLINE_SECONDS / 3)
                share = client._deadline - time.monotonic() - reserve
                try:
                    if share <= 0:
                        flushed = {'reached': None, 'stopped': 'E_TRANSPORT'}
                    else:
                        with client.deadline(share):
                            flushed = client.flush()
                except sqlite3.Error:
                    # The local outbox cannot be read, so our queued writes were not delivered: the
                    # labelled cache, never a current context that may predate them.
                    flushed = {'reached': False, 'stopped': 'E_STATE'}
                if flushed['stopped'] is not None and (flushed['reached'] is not True or client._channel is None):
                    # No open channel after the flush stopped (unreachable, lock held elsewhere, deadline,
                    # a dropped channel): the cache, not a second attempt.
                    unreachable = Unbound(flushed['stopped'], 'The shared kelmo server could not be reached '
                                                              'in time, or the local outbox was busy or could not '
                                                              'be read.')
                delivered = client.context(payload.get('cwd'), unreachable=unreachable, binding=binding)
                context = _session_context(client, payload, delivered, binding, provider, acknowledge, action)
        except (KelmoError, OSError, ValueError, sqlite3.Error) as error:
            code = (error.code if isinstance(error, KelmoError)
                    else 'E_STATE' if isinstance(error, sqlite3.Error) else 'E_HOT')
            state = 'incomplete' if code == 'E_BUDGET' else 'unavailable'
            context = f'Kelmo HOT {state} ({code}). No selected pages were delivered.'
            if code in ('E_BUDGET', 'E_GENERATION', 'E_BINDING', 'E_CACHE', 'E_AUTHORITY', 'E_TRANSPORT'):
                context += ' ' + str(error)
        return {'hookSpecificOutput': {'hookEventName': 'SessionStart' if action == 'start' else 'UserPromptSubmit',
                                      'additionalContext': context}}
    if action == 'capture':
        message = payload.get('last_assistant_message')
        if isinstance(message, str) and message.strip():
            if len(message.encode()) > 1048576:
                raise KelmoError('E_INPUT', 'Hook evidence exceeds the intake limit; submit a scoped note.')
            ClientService(client).capture(message, 'session-evidence.md', role='collector',
                                          idempotency_key=digest(str(payload.get('session_id', '')) + message))
        return {}
    if action in EVENTS:
        # The hook runs under a provider's short hook timeout: it queues the transcript locally and
        # returns; a detached flusher carries the queue to the server, outliving the hook process.
        try:
            client.capture_session(provider, action, payload, deliver=flusher is None,
                                   internal_job=internal_job)
        except KelmoError as error:
            if error.code not in CAPTURE_SKIPS:
                raise
            # Nothing to deliver from this event; the next event captures the file as it then is.
            # Recorded, so a repeated skip shows in `client status` instead of as a hook failure.
            native = payload.get('session_id') or payload.get('thread_id')
            try:
                client.outbox.record_skip(provider, str(action)[:40],
                                          native[:120] if isinstance(native, str) else None,
                                          CAPTURE_SKIPS[error.code])
            except sqlite3.Error:
                pass
            return {}
        if callable(flusher):
            flusher()
        elif flusher is not None:
            detach(flusher)
        return {}
    raise KelmoError('E_INPUT', 'Unsupported hook action.')


def _session_context(client, payload, delivered, binding, provider, acknowledge, action):
    """The text a start or prompt hook hands to the session, from a delivered (or cached) context. It reads and
    writes this client's HOT files, one caller at a time."""
    with client.files:
        if 'hub_set' in delivered:
            from .hub_delivery import prepare
            stale = delivered.get('freshness') != 'current'
            work_status = delivered.get('work_status')
            binding_status = binding.get('binding_status')
            notice = ''
            if work_status and work_status != 'bound':
                notice = 'Bound work was not delivered: ' + work_status + '.'
            elif binding_status in ('pending', 'invalid-binding', 'stale-branch'):
                notice = 'Work binding is ' + binding_status + '; no work page was delivered.'
            context = prepare(client.profile, payload, delivered['hub_set'], delivered.get('project'),
                              delivered.get('hub_work', ''), delivered.get('pending', []),
                              provider=provider or 'claude',
                              current=delivered.get('hub_directory', client.profile.state / 'hot' / 'current'),
                              stale=stale, acknowledge=acknowledge, work_path=delivered.get('hub_work_path'),
                              notice=notice, aliases=delivered.get('project_aliases'),
                              work_pointer=delivered.get('hub_work_pointer'), action=action)
        else:
            from .hub_delivery import legacy_delivery
            context = legacy_delivery(client.profile.state, delivered, delivered.get('pending', []),
                                      provider=provider or 'claude', action=action)
        return context


def detach(argv):
    """Start `argv` in its own session with no inherited streams; its outcome is the outbox's, not ours."""
    try:
        subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError:
        pass  # the entries stay pending; the next hook or SessionStart flush delivers them


def dispatch(root, args, read_source, client=None):
    """CLI commands a shared client serves; everything else runs on the server and is refused here. Inside the
    edge core `client` is the core's own SharedClient, the one owner of the outbox."""
    import sys
    from contextlib import nullcontext
    command = args.command
    with (nullcontext(client) if client is not None else SharedClient(ClientProfile.load(root))) as client:
        service = ClientService(client)
        if command == 'client':
            if args.action == 'flush':
                # The detached flusher, outside any hook deadline, also gives back the space settled
                # transcript pieces left behind.
                # Under an edge core its deliverer gives the space back in steps, never under this command's
                # hold on the outbox; a client running on its own compacts here.
                edge = getattr(client, 'compactor', None)
                if edge is not None:
                    edge.wake()
                    return dict(client.flush(), compacted=0)
                return dict(client.flush(), compacted=client.outbox.compact())
            if args.action == 'resend':
                items = client.outbox.resend(tuple(args.code or ('E_INPUT',)), apply=args.apply)
                result = {'applied': args.apply, 'resent': items}
                return dict(result, flushed=client.flush()) if args.apply and items else result
            if args.action == 'dismiss':
                return {'applied': args.apply,
                        'dismissed': client.outbox.dismiss(tuple(args.code), tuple(args.key), apply=args.apply)}
            result = client.local_status()
            if getattr(args, 'probe', False):
                result['connection'] = client.probe()
            return result
        if command == 'hook':
            raw = sys.stdin.read(1048577)
            if len(raw.encode()) > 1048576:
                raise KelmoError('E_INPUT', 'Hook input exceeds size limit.')
            launcher = getattr(args, 'launcher', None)
            flusher = [str(launcher), 'client', 'flush', '--vault', str(root)] if launcher else None
            return hook(client, args.action, json.loads(raw or '{}'), args.provider, flusher=flusher,
                        acknowledge=getattr(args, '_kelmo_acknowledge', None))
        if command == 'hot':
            if args.check_all:
                raise KelmoError('E_CAPABILITY', 'Selection checks run on the server.')
            return client.context(str(args.cwd) if args.cwd else None)
        if command in ('add', 'promote'):
            content, filename = read_source(args.file)
            return service.add(content, filename, args.role, 'promote' if command == 'promote' else 'archive',
                               args.idempotency_key, supersedes=args.supersedes, wait=args.wait,
                               wait_timeout=args.wait_timeout)
        if command == 'create':
            content, filename = read_source(args.file) if args.file else (args.text, 'memory.md')
            from .creation import requested_work
            return service.create(content, filename, project=args.project, selected=args.target,
                                  rule_change=args.rule_change, budget_tokens=args.budget_tokens,
                                  idempotency_key=args.idempotency_key, wait=args.wait,
                                  wait_timeout=args.wait_timeout, new_work=requested_work(args, content),
                                  pending=args.pending)
        if command == 'status':
            return service.status()
        if command == 'reconcile':
            return service.reconcile(args.text, args.target)
        if command == 'register':
            return service.register(args.targets, kind=args.kind, summary=args.summary, apply=args.apply,
                                    idempotency_key=args.idempotency_key)
        if command == 'remove':
            return service.remove_pages(args.targets, apply=args.apply, plan_sha256=args.plan_sha256,
                                        accept_dangling_links=args.accept_dangling_links,
                                        accept_text_loss=args.accept_text_loss, archive_text=args.archive_text,
                                        idempotency_key=args.idempotency_key)
        if command == 'move':
            return service.move_pages(args.sources, args.to_project, apply=args.apply,
                                      plan_sha256=args.plan_sha256, idempotency_key=args.idempotency_key)
        if command == 'merge':
            from .creation import merge_file
            return service.merge_pages(args.sources, args.into, merge_file=merge_file(args, read_source),
                                       apply=args.apply, plan_sha256=args.plan_sha256,
                                       accept_text_loss=args.accept_text_loss,
                                       accept_dangling_links=args.accept_dangling_links,
                                       idempotency_key=args.idempotency_key)
        if command == 'pages':
            return service.page_index(args.projects)
        if command == 'page':
            return service.page_facts(args.target)
        if command == 'context':
            return service.editor_context(args.project, args.budget_tokens, args.selected)
        if command == 'action':
            raw, _ = read_source(args.file)
            return service.apply_action(json.loads(raw), args.idempotency_key)
        if command == 'search':
            return service.search(args.query, args.limit, with_metadata=True, project=args.project,
                                  tags=args.tags, since=args.since, until=args.until)
        if command == 'list':
            return service.list(args.limit, args.offset)
        if command == 'show':
            return service.show(args.memory_id)
        if command in ('trace', 'logs'):
            trace = service.trace(args.operation_id if command == 'trace' else args.operation)
            return trace if command == 'trace' else {'events': trace['events']}
        if command == 'forget':
            return service.forget(args.memory_id)
        if command == 'queue' and args.action == 'retry':
            # The repair a failed operation names: the server requeues it for this client's origin only.
            return service.retry(args.operation_id)
        if command == 'queue' and args.action == 'cancel':
            return service.cancel_notes(args.operation_ids, reason=args.reason)
        if command == 'compat':
            raw = sys.stdin.read(8 * 1048576 + 1)
            if len(raw.encode()) > 8 * 1048576:
                raise KelmoError('E_INPUT', 'Compatibility input exceeds size limit.')
            return {'result': service.compat(args.tool, json.loads(raw or '{}'))}
        if command == 'graph':
            if args.graph_action == 'stats':
                return service.graph_stats()
            if args.graph_action == 'rebuild':
                return service.graph_rebuild()
            if args.graph_action == 'read':
                return service.graph_read(args.entity_id)
            return service.graph_query(action=args.query_action, entity_id=args.entity_id, query=args.query,
                                       target_id=args.target_id, radius=args.radius,
                                       relation_filter=args.relation_filter, limit=args.limit)
        if command == 'sessions' and args.action in ('list', 'show'):
            result = service.sessions()
            if args.action == 'show':
                job = next((item for item in result['jobs'] if item['id'] == args.job_id), None)
                if job is None:
                    raise KelmoError('E_NOT_FOUND', 'Session job not found.')
                return job
            return result
    raise KelmoError('E_CAPABILITY', '`kelmo ' + command + '` runs on the server; the shared client does not '
                                    'provide it.')
