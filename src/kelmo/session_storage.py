"""Keeps the session stores from growing without bound, and loses no captured byte.

Two stores hold every captured session: the snapshots (`.state/sessions/transcripts`), which are the record, and
on a server the spools (`.state/client-sessions`), where a client's transcript is put together before its intake.
A settled snapshot file is kept compressed. A spool is a second copy of its snapshot once the intake has read it,
so an idle one goes; the intake writes it again from the snapshot when the session goes on (`session_capture`).
"""
import gzip
import hashlib
import shutil
import sqlite3
import stat
import sys
import time
import zlib
from contextlib import closing

from .errors import KelmoError
from .sessions import read_snapshot, staged

SPOOL_IDLE_SECONDS = 7 * 86400
# A capture writes its snapshot file before the journal records it; a file this old is settled either way.
SETTLED_SECONDS = 3600
STAGE_SECONDS = 86400


def _regular(path):
    """The path's lstat when it is a regular file, else None."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) else None


def _recorded(connection, checksum):
    return connection.execute('SELECT 1 FROM session_snapshots WHERE hash=?', (checksum,)).fetchone() is not None


def _compress(path):
    """Replaces one snapshot file by `<name>.gz`, read back before the original goes. Returns the bytes saved.

    Both files are streamed: a transcript has no size ceiling."""
    packed = path.with_name(path.name + '.gz')
    with path.open('rb') as source, staged(packed) as stream:
        with gzip.GzipFile(filename='', mode='wb', compresslevel=6, fileobj=stream, mtime=0) as target:
            shutil.copyfileobj(source, target, 1 << 20)
        source.seek(0)
        original = hashlib.file_digest(source, 'sha256').digest()
    try:
        with gzip.open(packed, 'rb') as stream:
            same = hashlib.file_digest(stream, 'sha256').digest() == original
    except (EOFError, zlib.error):
        same = False
    if not same:
        packed.unlink()
        raise KelmoError('E_STATE', 'A compressed session snapshot does not read back; the original stays.')
    saved = path.stat().st_size - packed.stat().st_size
    path.unlink()
    return saved


def _drop_spool(config, connection, path, info, step):
    """Removes one idle spool whose exact bytes the snapshots hold. Returns the bytes freed, 0 when it stays."""
    # A spool that is no session's last snapshot stays: a piece never reached the intake, or the session went on
    # in another file. One of a size no such snapshot has is not read at all.
    latest = {row[0] for row in connection.execute(
        'SELECT hash FROM session_snapshots WHERE size=? AND hash IN (SELECT latest_hash FROM sessions)',
        (info.st_size,))}
    if not latest:
        return 0
    with path.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    if checksum not in latest:
        return 0
    read_snapshot(config, connection, checksum)  # raises unless the snapshot rebuilds to these very bytes
    with step():
        # A spool is written only by the writer this step holds, so one unchanged here is the one just compared.
        now = _regular(path)
        if now is None or (now.st_ino, now.st_size, now.st_mtime_ns) != (info.st_ino, info.st_size, info.st_mtime_ns):
            return 0
        path.unlink()
    return info.st_size


def tidy(config, *, step, clock=time.time, should_stop=lambda: False):
    """One pass over both stores, one file at a time. `step` holds the writer for the moment a spool goes.

    A file that fails stays as it is and is counted; the pass goes on with the next."""
    report = {'compressed': 0, 'spools_removed': 0, 'bytes_freed': 0, 'failed': 0}
    journal = config.internal('.state/journal.sqlite3')
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='session_snapshots'").fetchone() is None:
            return report
        work = (('compressed', config.internal('.state/sessions/transcripts'), '*.jsonl', SETTLED_SECONDS,
                 lambda path, _info: _compress(path) if _recorded(connection, path.stem) else 0),
                ('spools_removed', config.internal('.state/client-sessions'), '*/*.jsonl', SPOOL_IDLE_SECONDS,
                 lambda path, info: _drop_spool(config, connection, path, info, step)))
        for path in (found for _name, root, *_rest in work for found in root.rglob('.stage-*')):
            # What a process killed while it wrote a file left behind; a live one is far younger.
            info = _regular(path)
            if info is not None and clock() - info.st_mtime >= STAGE_SECONDS:
                path.unlink(missing_ok=True)
        for name, root, pattern, idle, settle in work:
            for path in sorted(root.glob(pattern)):
                if should_stop():
                    return report
                try:
                    info = _regular(path)
                    if info is None or clock() - info.st_mtime < idle:
                        continue
                    freed = settle(path, info)
                except (KelmoError, OSError, sqlite3.Error) as error:
                    report['failed'] += 1
                    print(f'kelmo: session file {path.name} was left as it is: {error}', file=sys.stderr, flush=True)
                    continue
                if not path.exists():
                    report[name] += 1
                    report['bytes_freed'] += freed
    return report
