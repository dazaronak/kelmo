"""A shared client over a real `kelmod attach --protocol 1` when the daemon behind the bridge goes away.

The daemon is `scripted_daemon.ScriptedDaemon`: it answers each `state.client_request` with a
`kelmo-client/1` reply body, as the state core does, or cuts the connection where its script says. The
bridge is the `kelmod attach` binary built from this tree; the client is a real `SharedClient` whose
profile command is that bridge, so every reconnect starts a new bridge process.

A read cut after it was sent is sent once more and answers. A keyed write cut after it was sent stays
pending in the outbox, and the next flush sends it under the same key. A request without a key that was
cut after it was sent is refused as having an unknown effect.
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

DAEMON_TESTS = Path(__file__).resolve().parents[1] / 'daemon'
if str(DAEMON_TESTS) not in sys.path:
    sys.path.insert(0, str(DAEMON_TESTS))

from daemon_harness import KELMOD  # noqa: E402
from scripted_daemon import ANSWER, CLOSE, Connection, ScriptedDaemon  # noqa: E402

from kelmo.client import SharedClient, prepare_profile  # noqa: E402
from kelmo.config import ClientProfile  # noqa: E402
from kelmo.errors import KelmoError  # noqa: E402
from kelmo.server import PROTOCOL  # noqa: E402

AUTHORITY = '0b1e6b0c-6f7a-4d4e-9c1a-5a3d2f1e0c9b'
CLIENT_ID = 'mac-attach'
GRANT = 10.0  # time for another test thread to take a client lock under load
HOLD = 60.0  # keeps the client lock held beyond the request deadline


def v1_answer(header, body, number):
    """The `/1` reply the state core would give: hello names the authority, every other request echoes its
    op, its key and the call number."""
    request = body['request']
    if request['op'] == 'hello':
        result = {'authority_id': AUTHORITY, 'client_id': CLIENT_ID,
                  'operations': ['hello', 'search', 'create', 'status', 'reconcile', 'graph_rebuild']}
    else:
        result = {'op': request['op'], 'key': request.get('idempotency_key'), 'call': number}
    return {'protocol': PROTOCOL, 'request_id': request['request_id'], 'ok': True, 'result': result}


def requests(daemon):
    """(op, header key, request key) of every call the daemon read, hellos left out."""
    seen = []
    for header, body in daemon.calls:
        request = body['request']
        if request['op'] != 'hello':
            seen.append((request['op'], header.get('key'), request.get('idempotency_key')))
    return seen


@pytest.fixture
def bridge(tmp_path):
    if not KELMOD.is_file():
        pytest.fail(f'kelmod is missing at {KELMOD}: build it with tools/build_kelmod.sh', pytrace=False)
    made = []

    def make(*script, answer=v1_answer, timeout_seconds=20):
        daemon = ScriptedDaemon(*script, answer=answer)
        command = [str(KELMOD), 'attach', '--client-id', CLIENT_ID, '--protocol', '1',
                   '--runtime-dir', str(daemon.directory)]
        root = tmp_path / f'client-{len(made)}'
        prepare_profile(root, AUTHORITY, command, timeout_seconds=timeout_seconds)
        client = SharedClient(ClientProfile.load(root))
        made.append((daemon, client))
        return daemon, client
    yield make
    for daemon, client in made:
        client.close()
        daemon.close()


def test_a_read_cut_after_it_was_sent_is_sent_again_and_answers(bridge):
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    try:
        with client.deadline(10):
            result = client.call('search', {'query': 'q'})
    except KelmoError as error:
        result = {'refused': error.code, 'message': str(error)}
    assert result.get('op') == 'search', result
    assert requests(daemon) == [('search', None, None), ('search', None, None)]
    assert daemon.connections == 2


def test_a_read_cut_twice_gives_a_typed_error_inside_the_deadline(bridge):
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    with pytest.raises(KelmoError) as error, client.deadline(6):
        client.call('search', {'query': 'q'})
    assert error.value.code == 'E_TRANSPORT', error.value
    assert requests(daemon) == [('search', None, None), ('search', None, None)]


def test_a_reconcile_cut_after_it_was_sent_is_not_sent_again(bridge):
    # reconcile goes through `call` but writes a receipt on the server (replay class `never`): a cut leaves
    # its effect unknown, so it is not sent a second time.
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    try:
        with client.deadline(10):
            result = client.call('reconcile', {'text': 'A fact.', 'targets': []})
    except KelmoError as error:
        result = {'refused': error.code}
    assert result == {'refused': 'E_TRANSPORT'}, result
    assert requests(daemon) == [('reconcile', None, None)]


def test_a_graph_rebuild_cut_after_it_was_sent_is_not_sent_again(bridge):
    # The server's table lists graph_rebuild as a read, the state core runs it as a write (it rewrites the
    # graph index): only what both call a read goes again, so a cut rebuild leaves its effect unknown.
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    try:
        with client.deadline(10):
            result = client.call('graph_rebuild', {})
    except KelmoError as error:
        result = {'refused': error.code}
    assert result == {'refused': 'E_TRANSPORT'}, result
    assert requests(daemon) == [('graph_rebuild', None, None)]


def test_a_reconnect_that_reaches_another_authority_fails_at_once(bridge, monkeypatch):
    from kelmo import client as module
    monkeypatch.setattr(module, 'RECONNECT_SECONDS', 10.0)

    def other_authority_on_reconnect(header, body, number):
        answer = v1_answer(header, body, number)
        if body['request']['op'] == 'hello' and number > 1:
            answer['result']['authority_id'] = '9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f'
        return answer
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    daemon.answer = other_authority_on_reconnect
    started = time.monotonic()
    try:
        with client.deadline(30):
            result = client.call('search', {'query': 'q'})
    except KelmoError as error:
        result = {'refused': error.code}
    assert result == {'refused': 'E_AUTHORITY'}, result
    # At once, not after trying the other authority again until the 30 s deadline.
    assert time.monotonic() - started < GRANT, time.monotonic() - started


def test_a_keyed_write_cut_after_it_was_sent_stays_pending_and_goes_again_under_its_key(bridge):
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    try:
        queued = client.submit('create', {'content': 'Kept across a restart.', 'filename': 'kept.md'}, 'k-1')
    except KelmoError as error:
        queued = {'refused': error.code, 'message': str(error)}
    assert queued.get('queued') is True, queued
    assert client.outbox.get('k-1')['state'] == 'pending'
    flushed = client.flush()
    assert flushed['delivered'] == 1, flushed
    assert client.outbox.get('k-1')['state'] == 'delivered'
    assert requests(daemon) == [('create', 'k-1', 'k-1'), ('create', 'k-1', 'k-1')]


def test_a_keyed_request_cut_after_it_was_sent_reads_as_final_to_a_client_that_does_not_count_cuts(bridge):
    # The bridge runs on the server and cannot tell an older client: that one reads `retryable` alone and would
    # send a write that cuts every time without end. So the refusal stays not retryable, as before this change,
    # and `cut` is what a client that counts cuts goes by.
    daemon, _ = bridge(Connection(CLOSE))
    command = [str(KELMOD), 'attach', '--client-id', CLIENT_ID, '--protocol', '1',
               '--runtime-dir', str(daemon.directory)]
    line = json.dumps({'protocol': PROTOCOL, 'request_id': 'r-1', 'op': 'create', 'idempotency_key': 'k-1',
                       'args': {'content': 'Keyed.', 'filename': 'keyed.md'}}) + '\n'
    finished = subprocess.run(command, input=line.encode(), capture_output=True, timeout=30)
    reply = json.loads(finished.stdout.decode().splitlines()[0])
    assert reply['request_id'] == 'r-1' and reply['ok'] is False, reply
    assert reply['error']['code'] == 'E_TRANSPORT' and reply['error']['retryable'] is False, reply
    assert reply['error']['cut'] is True, reply
    assert daemon.connections == 1 and len(daemon.calls) == 1


def test_a_keyless_request_cut_after_it_was_sent_is_refused_as_unknown(bridge):
    daemon, _ = bridge(Connection(CLOSE))
    command = [str(KELMOD), 'attach', '--client-id', CLIENT_ID, '--protocol', '1',
               '--runtime-dir', str(daemon.directory)]
    line = json.dumps({'protocol': PROTOCOL, 'request_id': 'r-1', 'op': 'create',
                       'args': {'content': 'No key.', 'filename': 'nokey.md'}}) + '\n'
    finished = subprocess.run(command, input=line.encode(), capture_output=True, timeout=30)
    reply = json.loads(finished.stdout.decode().splitlines()[0])
    assert reply['request_id'] == 'r-1' and reply['ok'] is False, reply
    assert reply['error']['code'] == 'E_TRANSPORT' and reply['error']['retryable'] is False, reply
    assert 'unknown' in reply['error']['message'], reply
    assert daemon.connections == 1 and len(daemon.calls) == 1


def test_a_resend_that_waits_for_the_client_lock_ends_inside_its_deadline(bridge):
    # The read is cut after it was sent; before its resend another request takes the client (a write's flush
    # waiting on a silent server). The resend gives up at the read's deadline instead of waiting for the writer.
    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER))
    held, release, holder_done = threading.Event(), threading.Event(), threading.Event()

    def holder():
        with client._lock:
            held.set()
            release.wait(HOLD)
            holder_done.set()
    real_drop = client._drop

    def drop(*args):
        real_drop(*args)
        if not held.is_set():
            threading.Thread(target=holder, daemon=True).start()
            assert held.wait(GRANT)
    client._drop = drop
    try:
        with client.deadline(5):
            result = client.call('search', {'query': 'q'})
    except KelmoError as error:
        result = {'refused': error.code}
    try:
        assert result == {'refused': 'E_TRANSPORT'}, result
        assert not holder_done.is_set(), 'the resend waited until the client lock was released'
        assert requests(daemon) == [('search', None, None)]
    finally:
        release.set()


def test_a_resend_with_no_deadline_set_waits_for_the_client_lock_only_until_the_profile_timeout(bridge, monkeypatch):
    # An MCP server's shared client calls with no deadline of its own: the profile timeout is the read's limit.
    # Time spent before the resend counts against it, so the resend's wait for the lock ends at that limit.
    import kelmo.client as client_module

    daemon, client = bridge(Connection(ANSWER, CLOSE), Connection(ANSWER, ANSWER), timeout_seconds=5)
    held, release = threading.Event(), threading.Event()

    class TrackingRLock:
        def __init__(self):
            self.lock = threading.RLock()
            self.timeouts = []

        def acquire(self, blocking=True, timeout=-1):
            if timeout != -1:
                self.timeouts.append(timeout)
            return self.lock.acquire(blocking, timeout)

        def release(self):
            self.lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_):
            self.release()

    lock = client._lock = TrackingRLock()
    monkeypatch.setattr(client_module, '_RLOCK', TrackingRLock)

    def holder():
        with client._lock:
            held.set()
            release.wait(HOLD)
    real_drop = client._drop

    def drop(*args):
        real_drop(*args)
        if not held.is_set():
            threading.Thread(target=holder, daemon=True).start()
            assert held.wait(GRANT)
            now = time.monotonic() + 4.0
            monkeypatch.setattr(client_module, 'time', SimpleNamespace(monotonic=lambda: now,
                                                                        sleep=time.sleep))
    client._drop = drop
    try:
        result = client.call('search', {'query': 'q'})
    except KelmoError as error:
        result = {'refused': error.code}
    try:
        assert result == {'refused': 'E_TRANSPORT'}, result
        assert len(lock.timeouts) == 1 and lock.timeouts[0] < 2.0, lock.timeouts
    finally:
        release.set()


def test_a_keyed_write_cut_every_time_is_refused_on_its_third_cut_and_the_writes_behind_it_go(bridge):
    # A write whose every delivery ends kelmod's channel (one that crashes the daemon, say) must not hold the
    # outbox forever: on its third cut it is refused as having an unknown effect, as any cut write was before.
    daemon, client = bridge(*[Connection(ANSWER, CLOSE) for _ in range(3)], Connection(ANSWER, ANSWER, ANSWER))
    outcomes = []
    for args, key in (({'content': 'Cut every time.', 'filename': 'cut.md'}, 'k-a'),
                      ({'content': 'Queued behind it.', 'filename': 'behind.md'}, 'k-b')):
        try:
            outcomes.append(client.submit('create', args, key))
        except KelmoError as error:
            outcomes.append({'refused': error.code})
    flushed = client.flush()
    assert client.outbox.get('k-a')['state'] == 'refused', (outcomes, flushed)
    assert json.loads(client.outbox.get('k-a')['outcome'])['code'] == 'E_TRANSPORT'
    assert client.outbox.get('k-b')['state'] == 'delivered', (outcomes, flushed)
    assert requests(daemon) == [('create', 'k-a', 'k-a')] * 3 + [('create', 'k-b', 'k-b')]


def test_a_keyed_write_the_server_refuses_retryable_e_transport_stays_pending_past_three_refusals(bridge):
    # The bridge answers a server's own refusal and keeps its channel: that is no cut, so however often the
    # server says E_TRANSPORT, retryable, the write stays pending and goes once the server takes it.
    creates = []

    def answer(header, body, number):
        request = body['request']
        if request['op'] == 'create':
            creates.append(number)
            if len(creates) <= 3:
                return {'protocol': PROTOCOL, 'request_id': request['request_id'], 'ok': False,
                        'error': {'code': 'E_TRANSPORT', 'message': 'A call between cores was cut.',
                                  'retryable': True}}
        return v1_answer(header, body, number)

    daemon, client = bridge(*[Connection(ANSWER, ANSWER) for _ in range(4)], answer=answer)
    try:
        client.submit('create', {'content': 'Refused by the server.', 'filename': 'refused.md'}, 'k-a')
    except KelmoError:
        pass
    for _ in range(6):
        if client.outbox.get('k-a')['state'] != 'pending' or len(creates) >= 4:
            break
        client.flush()
    assert client.outbox.get('k-a')['state'] == 'delivered', (creates, client.outbox.get('k-a'))
    assert requests(daemon) == [('create', 'k-a', 'k-a')] * 4
