"""The session stores give back disk space and lose no captured byte."""
from contextlib import nullcontext
import os
from pathlib import Path
import time

import pytest

from kelmo import session_storage
from kelmo.client import hook
from kelmo.config import Config
from kelmo.errors import KelmoError
from kelmo.sessions import Sessions
from test_client_outbox import _pieces, _transcript, _user
from test_client_outbox import shared as shared, world_factory as world_factory  # noqa: F401
from test_session_capture import lines, setup
from test_shared_context import server_config


def later(days=8):
    return lambda: time.time() + days * 86400


def tidy(config, **options):
    return session_storage.tidy(config, **{'step': nullcontext, 'clock': later(), **options})


def transcripts(config):
    return config.internal('.state/sessions/transcripts')


def grown_session(tmp_path):
    """A session of two snapshots, the second a delta on the first."""
    sessions, enrolled, source = setup(tmp_path)
    first = lines('claude', 40)
    source.write_bytes(first)
    base = sessions.capture('claude', 'native', source, enrolled, 'PreCompact')['snapshot_hash']
    grown = first + lines('claude', 40)
    source.write_bytes(grown)
    delta = sessions.capture('claude', 'native', source, enrolled, 'PreCompact')['snapshot_hash']
    return sessions, enrolled, source, {base: first, delta: grown}


def test_settled_snapshots_are_compressed_and_read_back_exactly(tmp_path):
    sessions, enrolled, source, stored = grown_session(tmp_path)
    before = sum(path.stat().st_size for path in transcripts(sessions.config).iterdir())
    report = tidy(sessions.config)
    files = list(transcripts(sessions.config).iterdir())
    after = sum(path.stat().st_size for path in files)
    assert {path.name for path in files} == {checksum + '.jsonl.gz' for checksum in stored}
    assert report == {'compressed': 2, 'spools_removed': 0, 'bytes_freed': before - after, 'failed': 0}
    assert after < before / 2
    assert all(sessions.snapshot(checksum) == raw for checksum, raw in stored.items())

    more = source.read_bytes() + lines('claude', 1)
    source.write_bytes(more)
    result = sessions.capture('claude', 'native', source, enrolled, 'PreCompact')
    assert result['generation'] == 1 and sessions.snapshot(result['snapshot_hash']) == more
    sessions.close()


def test_a_fresh_file_and_a_file_the_journal_does_not_record_stay(tmp_path):
    sessions, _enrolled, _source, stored = grown_session(tmp_path)
    assert tidy(sessions.config, clock=time.time)['compressed'] == 0
    stray = transcripts(sessions.config) / ('0' * 64 + '.jsonl')
    stray.write_bytes(b'an interrupted capture')
    assert tidy(sessions.config)['compressed'] == len(stored) and stray.read_bytes() == b'an interrupted capture'
    sessions.close()


def test_a_stage_file_a_killed_process_left_goes_after_a_day(tmp_path):
    sessions, _enrolled, _source, _stored = grown_session(tmp_path)
    spools = sessions.config.state / 'client-sessions' / 'one'
    spools.mkdir(parents=True)
    left = [transcripts(sessions.config) / '.stage-left', spools / '.stage-left']
    for path in left:
        path.write_bytes(b'half a file')
    session_storage.tidy(sessions.config, step=nullcontext)
    assert all(path.exists() for path in left)
    tidy(sessions.config)
    assert not any(path.exists() for path in left)
    sessions.close()


def test_a_crash_between_the_two_files_is_finished_by_the_next_pass(tmp_path, monkeypatch):
    sessions, _enrolled, _source, stored = grown_session(tmp_path)
    monkeypatch.setattr(Path, 'unlink', _refuse_jsonl(Path.unlink))
    assert tidy(sessions.config)['failed'] == 2
    assert all(sessions.snapshot(checksum) == raw for checksum, raw in stored.items())
    monkeypatch.undo()
    assert tidy(sessions.config)['compressed'] == 2
    assert all(sessions.snapshot(checksum) == raw for checksum, raw in stored.items())
    sessions.close()


def _refuse_jsonl(unlink):
    def refuse(path, missing_ok=False):
        if path.suffix == '.jsonl':
            raise OSError('killed here')
        unlink(path, missing_ok=missing_ok)
    return refuse


@pytest.mark.parametrize('cut', [12, -9])
def test_a_copy_that_does_not_read_back_leaves_the_original(tmp_path, monkeypatch, cut):
    from kelmo import session_storage
    sessions, _enrolled, _source, stored = grown_session(tmp_path)
    opened = session_storage.gzip.open

    def damaged(path, mode):
        data = bytearray(path.read_bytes())
        path.write_bytes(data[:cut] if cut < 0 else data[:cut] + b'\xff' * 8 + data[cut + 8:])
        return opened(path, mode)

    monkeypatch.setattr(session_storage.gzip, 'open', damaged)
    report = tidy(sessions.config)
    assert (report['compressed'], report['failed']) == (0, len(stored))
    names = {path.name for path in transcripts(sessions.config).iterdir()}
    assert names == {checksum + '.jsonl' for checksum in stored}
    sessions.close()


@pytest.mark.parametrize('damage', [b'not gzip', b''])
def test_a_damaged_compressed_file_is_reported_not_served(tmp_path, damage):
    sessions, _enrolled, _source, stored = grown_session(tmp_path)
    tidy(sessions.config)
    for checksum in stored:
        (transcripts(sessions.config) / (checksum + '.jsonl.gz')).write_bytes(damage)
        with pytest.raises(KelmoError) as error:
            sessions.snapshot(checksum)
        assert error.value.code == 'E_STATE'
    sessions.close()


@pytest.fixture
def captured(shared, tmp_path):  # noqa: F811
    """A client session whose transcript the server spooled and snapshotted."""
    server_config(shared.world.root, sessions='archive-only')
    shared.hub.reset()
    root = tmp_path / 'projects'
    root.mkdir()
    client = shared.client(sessions={'claude': [str(root)]})
    source = root / 'session.jsonl'
    source.write_bytes(_transcript([_user('Captured before the pass.')]))
    payload = {'transcript_path': str(source), 'session_id': 'idle'}
    hook(client, 'session-checkpoint', payload, 'claude')
    config = Config.load(shared.world.root)
    [spool] = (config.state / 'client-sessions').rglob('*.jsonl')
    return client, source, payload, config, spool


def test_an_idle_spool_goes_and_its_session_continues(captured):
    client, source, payload, config, spool = captured
    earlier = _pieces(client)[-1]
    size = spool.stat().st_size
    report = tidy(config)
    assert (report['spools_removed'], report['failed']) == (1, 0) and size > report['bytes_freed'] > 0
    assert not spool.exists()
    grown = source.read_bytes() + _transcript([_user('Written after the pass.')])
    source.write_bytes(grown)
    hook(client, 'session-checkpoint', payload, 'claude')
    final = _pieces(client, earlier['seq'])[-1]
    assert final['state'] == 'delivered' and final['outcome']['generation'] == 1
    sessions = Sessions(config)
    try:
        assert sessions.snapshot(final['outcome']['snapshot_hash']) == grown
        assert sessions.job(final['outcome']['job_id'])['start_record'] == earlier['outcome']['records']
    finally:
        sessions.close()


def test_a_tail_queued_before_the_spool_went_still_arrives(captured):
    """The client was away when its session ended; the hooks only queue, and no later event ever comes."""
    client, source, payload, config, spool = captured
    earlier = _pieces(client)[-1]
    grown = source.read_bytes() + _transcript([_user('Written while the server was out of reach.')])
    source.write_bytes(grown)
    hook(client, 'session-stop', payload, 'claude', flusher=lambda: None)
    hook(client, 'session-end', payload, 'claude', flusher=lambda: None)
    assert tidy(config)['spools_removed'] == 1 and not spool.exists()
    client.flush()
    tail = _pieces(client, earlier['seq'])
    assert len(tail) == 2 and {piece['state'] for piece in tail} == {'delivered'}, tail
    sessions = Sessions(config)
    try:
        assert sessions.snapshot(tail[-1]['outcome']['snapshot_hash']) == grown == spool.read_bytes()
        assert tail[-1]['outcome']['generation'] == 1
    finally:
        sessions.close()


def test_a_removed_spool_is_not_restored_for_bytes_the_snapshot_does_not_hold(captured):
    client, source, payload, config, spool = captured
    earlier = _pieces(client)[-1]
    assert tidy(config)['spools_removed'] == 1
    [snapshot] = transcripts(config).iterdir()
    snapshot.write_bytes(b'damaged')
    source.write_bytes(source.read_bytes() + _transcript([_user('After the damage.')]))
    hook(client, 'session-stop', payload, 'claude', flusher=lambda: None)
    client.flush()
    [refused] = _pieces(client, earlier['seq'])
    assert (refused['state'], refused['outcome']['code']) == ('refused', 'E_CAPTURE_BASE')


def test_a_spool_stays_while_it_may_be_the_only_copy(captured):
    _client, _source, _payload, config, spool = captured
    assert tidy(config, clock=later(6))['spools_removed'] == 0, 'not idle for a week yet'
    whole = spool.read_bytes()
    spool.write_bytes(whole + b'{"a piece": "no intake read"}\n')
    assert tidy(config)['spools_removed'] == 0 and spool.exists()
    spool.write_bytes(whole)
    [snapshot] = transcripts(config).iterdir()
    snapshot.write_bytes(b'damaged')
    report = tidy(config)
    assert (report['spools_removed'], report['failed']) == (0, 1) and spool.read_bytes() == whole


def test_a_spool_written_while_it_was_compared_stays(captured):
    _client, _source, _payload, config, spool = captured

    def write_first():
        with spool.open('ab') as stream:
            stream.write(b'{}\n')
        return nullcontext()
    assert tidy(config, step=write_first)['spools_removed'] == 0 and spool.exists()


def test_a_stop_ends_the_pass_before_the_next_file(tmp_path):
    sessions, _enrolled, _source, _stored = grown_session(tmp_path)
    answers = iter([False, True])
    assert tidy(sessions.config, should_stop=lambda: next(answers))['compressed'] == 1
    assert len([name for name in os.listdir(transcripts(sessions.config)) if name.endswith('.gz')]) == 1
    sessions.close()
