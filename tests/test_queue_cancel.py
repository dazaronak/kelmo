"""kelmo queue cancel: a waiting note leaves the editor's queue and stays in the archive."""
import json
import subprocess
import sys

import pytest

from kelmo.cli import main
from kelmo.errors import KelmoError
from kelmo.server import ClientSession, ServerProfile
from test_dreaming_apply import nightly, refused_note
from test_editor_scoping import build_world


@pytest.fixture
def world(tmp_path, monkeypatch):
    for built in build_world(tmp_path, monkeypatch):
        nightly(built)
        yield built


def waiting(world, text='Exports run at 23:50.'):
    operation = world.service.create(text, project='app', pending='The export time moves.')
    return world.service.run(operation['id'])


def test_a_cancelled_note_leaves_the_queue_and_stays_searchable(world, capsys):
    from kelmo.creation import pending_operations, pending_summaries
    note, other = waiting(world), waiting(world, 'Exports run at 23:55.')
    command = ['queue', 'cancel', note['id'], '--reason', 'Sent twice.', '--vault', str(world.root), '--json']
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)['result'] == {'cancelled': [note['id']], 'already_cancelled': []}
    assert main(command) == 0, 'a repeated call after a lost answer is no error'
    assert json.loads(capsys.readouterr().out)['result'] == {'cancelled': [], 'already_cancelled': [note['id']]}

    assert [operation['id'] for operation, _request in pending_operations(world.service)] == [other['id']]
    assert [line['operation_id'] for line in pending_summaries(world.service)] == [other['id']]
    assert note['id'] not in [row['id'] for row in world.service.queue()]
    assert world.service.run(note['id'])['state'] == 'withdrawn', 'no later attempt takes it up'
    trace = world.service.trace(note['id'])
    event = trace['events'][-1]
    assert (event['stage'], event['details']) == ('withdrawn', {'by': 'the vault owner', 'reason': 'Sent twice.'})
    assert trace['operation']['outcome']['disposition'] == 'archive-only'
    assert world.service.show(note['archive_id'])['content'].startswith('Exports run at 23:50.')


def test_a_note_that_failed_in_the_editor_is_cancelled_too(world):
    operation_id, _token, _keys, states = refused_note(world, 'Exports run at 23:50.')
    assert states[-1] == 'failed'
    assert world.service.failed_operations()
    world.service.cancel_notes([operation_id], reason='Replaced by a newer note.')
    assert world.service.failed_operations() == []
    assert all(row['state'] != 'open' for row in world.service.journal.semantic_requests(operation_id))
    with pytest.raises(KelmoError) as refused:
        world.service.retry(operation_id)
    assert refused.value.code == 'E_STATE'


def test_a_batch_publishes_nothing_of_a_note_cancelled_while_it_rendered(world, monkeypatch):
    """Its claim had run out and gone, so the cancel went through: the commit being prepared must not carry it."""
    from kelmo.editor import Editor
    from test_dreaming_batched_apply import BatchModel, capture, counted, editor_mode, facts_of, notes, pending_pass
    editor_mode(world)
    ids = capture(world, notes(3))
    render, cancelled = Editor._project, []

    def slow_render(self, *args, **kwargs):
        if not cancelled:
            journal = world.service.journal
            with journal.conn:
                journal.conn.execute('DELETE FROM claims WHERE operation_id=?', (ids[1],))
            cancelled.extend(world.service.cancel_notes([ids[1]], reason='Wrong.')['cancelled'])
        return render(self, *args, **kwargs)

    monkeypatch.setattr(Editor, '_project', slow_render)
    report = pending_pass(world, counted(BatchModel(world)))
    assert cancelled == [ids[1]] and sorted(report['applied']) == sorted([ids[0], ids[2]]), report
    cited = {fact['ark_id'] for fact in facts_of(world).values()}
    assert len(cited) == 2 and world.service.journal.get(ids[1])['archive_id'] not in cited


def test_a_claim_of_a_dead_process_does_not_stop_a_cancel(world):
    gone = subprocess.Popen([sys.executable, '-c', ''])
    gone.wait()
    note = waiting(world)
    journal = world.service.journal
    assert journal.claim(note['id'], lease_seconds=3600)
    with pytest.raises(KelmoError) as refused:
        world.service.cancel_notes([note['id']], reason='Wrong.')
    assert refused.value.code == 'E_BUSY'
    with journal.conn:
        journal.conn.execute('UPDATE claims SET owner_pid=?', (gone.pid,))
    assert world.service.cancel_notes([note['id']], reason='Wrong.')['cancelled'] == [note['id']]
    assert journal.conn.execute('SELECT COUNT(*) FROM claims').fetchone()[0] == 0


def test_a_cancelled_note_sent_again_is_refused_until_it_has_a_new_key(world):
    note = waiting(world)
    world.service.cancel_notes([note['id']], reason='Wrong.')
    with pytest.raises(KelmoError) as refused:
        waiting(world)
    assert refused.value.code == 'E_STATE' and 'new idempotency key' in str(refused.value)
    again = world.service.create('Exports run at 23:50.', project='app', pending='The export time moves.',
                                 idempotency_key='again')
    again = world.service.run(again['id'])
    assert again['id'] != note['id'] and again['state'] == 'archived' and not again['terminal']


def test_one_note_that_cannot_be_cancelled_cancels_none(world, monkeypatch):
    note, held = waiting(world), waiting(world, 'Exports run at 23:55.')
    fresh = world.service.create('Not archived yet.', project='app')
    evidence = world.service.capture('Evidence only.', 'evidence.md', 'lead')
    evidence = world.service.run(evidence['id'])
    world.service.journal.claim(held['id'])
    decided = waiting(world, 'Exports run at 23:57.')
    monkeypatch.setattr(world.service.editor, 'publication_decided', lambda item: item == decided['id'])
    for blocker, code in ((held, 'E_BUSY'), (fresh, 'E_BUSY'), (decided, 'E_BUSY'), (evidence, 'E_STATE')):
        with pytest.raises(KelmoError) as refused:
            world.service.cancel_notes([note['id'], blocker['id']], reason='Sent twice.')
        assert refused.value.code == code
        assert world.service.journal.get(note['id'])['state'] == 'archived'
    for arguments in (([], 'x'), ([note['id']], ' '), ([note['id']], 'x' * 301)):
        with pytest.raises(KelmoError) as refused:
            world.service.cancel_notes(arguments[0], reason=arguments[1])
        assert refused.value.code == 'E_INPUT'


def test_a_shared_client_cancels_only_its_own_notes(world):
    note = waiting(world)
    profile = ServerProfile(world.bindings, world.contexts(), {}, {}, False, 'in-process')
    owner = world.service.journal.origin_record(note['id'])['client_id']
    other = next(name for name in ('requester', 'editor') if name != owner)
    body = {'operation_ids': [note['id']], 'reason': 'Sent twice.'}
    with ClientSession(world.root, profile, other) as session:
        written = session._dispatch('cancel', body, 'cancel-1')
        assert not written['ok'] and written['error']['code'] == 'E_NOT_FOUND'
    with ClientSession(world.root, profile, owner) as session:
        written = session._dispatch('cancel', body, 'cancel-2')
        assert written['ok'] and written['result']['cancelled'] == [note['id']], written
    assert world.service.trace(note['id'])['events'][-1]['details']['by'] == owner
