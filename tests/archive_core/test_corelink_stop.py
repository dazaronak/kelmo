"""A core's channel when it is told to stop or asked to recycle.

admin.stop is a drain: the core's own calls still get their replies until its work has ended, and only then does
the channel close. admin.recycle is the core's consent: busy work declines. admin.status never holds the reader,
so heartbeats are answered while a status probe waits.
"""
import socket
import threading
import uuid

import pytest

from archive_core_support import Peer

from kelmo.core import wire
from kelmo.core.context import Context
from kelmo.core.corelink import CoreLink

# These waits separate the code's 2 s stop bound from a write held until the test releases it. The assertions allow
# 20 s for a stop that should finish by the bound; a still-held write then cannot decide the result.
GRANT = 10.0
HOLD = 60.0
STOP_BOUND = 2.0
SEPARATE = 20.0


def _can_block(args, kwargs):
    """Whether a `Lock.acquire` call with these arguments may wait."""
    blocking = kwargs.get('blocking', args[0] if args else True)
    timeout = kwargs.get('timeout', args[1] if len(args) > 1 else -1)
    return bool(blocking) and timeout != 0


def serve(link):
    thread = threading.Thread(target=link.serve, daemon=True)
    thread.start()
    return thread


def answer(peer, header, body):
    peer.sock.sendall(wire.encode(*wire.reply(header['id'], body)))


def test_a_stopping_core_still_gets_the_reply_to_its_own_call_and_closes_after_its_work():
    parent, child = socket.socketpair()
    told, replied = threading.Event(), {}
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    def work():
        # Background work of the owner: it ends once told to stop, after one more call to another core.
        told.wait(30)
        future = link.call('archive.echo', {'n': 1}, Context.local(uuid.uuid4().hex, 30))
        replied['body'] = future.result(30)

    worker = threading.Thread(target=work, daemon=True)
    link.begin_stop = told.set
    link.wait_stopped = lambda: worker.join(30)
    worker.start()
    serving = serve(link)
    peer = Peer(parent)
    try:
        peer.frame()  # hello
        header, body = peer.call('admin.stop', {})
        assert body == {'stopping': True}
        call, _ = peer.frame()
        assert call['op'] == 'archive.echo'
        assert serving.is_alive(), 'the channel stays open while the core drains'
        answer(peer, call, {'echo': 1})
        serving.join(30)
        assert not serving.is_alive()
        assert replied['body'] == {'echo': 1}
    finally:
        parent.close()


def test_a_call_that_arrives_while_the_core_drains_is_refused_as_retryable():
    parent, child = socket.socketpair()
    release = threading.Event()
    link = CoreLink.from_descriptor(child.detach(), handlers={'state.echo': (lambda context, body: body, 'read')},
                                    lanes={'read': 1})
    link.wait_stopped = lambda: release.wait(30)
    serving = serve(link)
    peer = Peer(parent)
    try:
        peer.frame()
        peer.call('admin.stop', {})
        header, _ = peer.call('state.echo', {'x': 1})
        assert header['ok'] is False
        assert header['error']['code'] == 'E_UNAVAILABLE' and header['error']['retryable'] is True
    finally:
        release.set()
        parent.close()
        serving.join(30)


def test_when_kelmod_closes_the_channel_the_core_hears_of_the_stop_before_its_calls_fail():
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    future.add_done_callback(lambda _: order.append('failed'))
    serving = serve(link)
    Peer(parent).frame()
    parent.close()
    serving.join(30)
    assert order == ['stop', 'failed']


def test_a_channel_closed_before_the_hello_still_stops_the_core_and_fails_its_calls():
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    future.add_done_callback(lambda _: order.append('failed'))
    parent.close()
    serving = serve(link)
    serving.join(30)
    assert not serving.is_alive()
    assert order == ['stop', 'failed']


def test_recycle_is_declined_while_the_owner_is_busy_and_agreed_when_it_is_not():
    parent, child = socket.socketpair()
    busy = ['dream']
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1}, recycle=lambda: list(busy))
    serving = serve(link)
    peer = Peer(parent)
    try:
        peer.frame()
        _, body = peer.call('admin.recycle', {})
        assert body == {'recycle': False, 'busy': ['dream']}
        busy.clear()
        _, body = peer.call('admin.recycle', {})
        assert body == {'recycle': True}
    finally:
        parent.close()
        serving.join(30)


def test_a_failing_recycle_probe_is_a_decline():
    parent, child = socket.socketpair()

    def broken():
        raise RuntimeError('probe')

    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1}, recycle=broken)
    serving = serve(link)
    peer = Peer(parent)
    try:
        peer.frame()
        _, body = peer.call('admin.recycle', {})
        assert body['recycle'] is False and body['busy'] == ['probe failed: RuntimeError']
    finally:
        parent.close()
        serving.join(30)


def test_heartbeats_are_answered_while_a_status_probe_waits():
    parent, child = socket.socketpair()
    release = threading.Event()

    def slow_status():
        release.wait(30)
        return {'slow': True}

    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1}, status=slow_status)
    serving = serve(link)
    peer = Peer(parent)
    try:
        peer.frame()
        status_id = peer.send('admin.status', {})
        header, body = peer.call('admin.ping', {}, timeout=5)
        assert header['ok'] is True and 'pid' in body
        release.set()
        _, status = peer.reply(status_id)
        assert status['slow'] is True
    finally:
        release.set()
        parent.close()
        serving.join(30)


def test_a_frame_the_core_cannot_decode_ends_the_channel_as_a_stop_not_a_crash(capfd):
    """kelmod sends bytes that are not a frame (here a prefix over the frame bound): the channel ends the way a
    closed channel does, the owner is asked to stop, and `serve` returns instead of raising."""
    import struct
    parent, child = socket.socketpair()
    asked, raised = threading.Event(), []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = asked.set

    def run():
        try:
            link.serve()
        except Exception as error:  # noqa: BLE001 - the test asserts that nothing escapes
            raised.append(error)

    serving = threading.Thread(target=run, daemon=True)
    serving.start()
    peer = Peer(parent)
    try:
        peer.frame()  # hello
        parent.sendall(struct.pack('>I', wire.MAX_FRAME + 1))
        serving.join(30)
        assert not serving.is_alive()
        assert raised == [], raised
        assert asked.is_set()
        assert 'E_LIMIT' in capfd.readouterr().err
    finally:
        parent.close()


def _raw_frame(header, body_bytes):
    import json
    import struct
    head = json.dumps(header).encode()
    payload = struct.pack('>H', len(head)) + head + body_bytes
    return struct.pack('>I', len(payload)) + payload


@pytest.mark.parametrize('shape', ['unhashable body type', 'unhashable kind', 'nested past the recursion limit'])
def test_a_frame_whose_header_or_body_breaks_the_decoder_ends_the_channel_as_a_stop(capfd, shape):
    """Inside the frame bound, a header field of the wrong JSON type or a body nested deeper than the decoder can go
    is refused like any other bad frame: the owner is asked to stop and `serve` returns."""
    header, _ = wire.decode(wire.encode(*wire.reply(uuid.uuid4().hex, {})))
    body = b'{}'
    if shape == 'unhashable body type':
        header['body_type'] = {}
    elif shape == 'unhashable kind':
        header['kind'] = []
    else:
        body = b'[' * 100_000 + b']' * 100_000
    parent, child = socket.socketpair()
    asked, raised = threading.Event(), []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = asked.set

    def run():
        try:
            link.serve()
        except BaseException as error:  # noqa: BLE001 - the test asserts that nothing escapes
            raised.append(error)

    serving = threading.Thread(target=run, daemon=True)
    serving.start()
    peer = Peer(parent)
    try:
        peer.frame()  # hello
        parent.sendall(_raw_frame(header, body))
        serving.join(30)
        assert not serving.is_alive()
        assert raised == [], raised
        assert asked.is_set()
        assert 'E_PROTOCOL' in capfd.readouterr().err
    finally:
        parent.close()


def test_a_call_that_cannot_be_sent_on_a_closed_channel_tells_the_core_of_the_stop_first():
    """kelmod closed the channel and the reader has not reached its end yet: a call sent now fails on the write.
    The core hears of the stop before that call fails, so the failure is counted as the stop's."""
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    parent.close()
    future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    future.add_done_callback(lambda _: order.append('failed'))
    assert order == ['stop', 'failed'], order
    assert future.exception().code == 'E_TRANSPORT'


def test_the_core_hears_of_the_stop_before_the_unsent_call_is_failed(monkeypatch):
    """The order inside `call`: the stop is asked for before the call's future is failed, not only before the
    caller looks at it."""
    import kelmo.core.corelink as corelink
    parent, child = socket.socketpair()
    order = []

    class Recorded(corelink.Future):
        def set_exception(self, error):
            order.append('failed')
            super().set_exception(error)

    monkeypatch.setattr(corelink, 'Future', Recorded)
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    parent.close()
    link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    assert order == ['stop', 'failed'], order


def test_a_second_unsent_call_does_not_fail_before_the_core_has_heard_of_the_stop():
    """Two calls meet the closed channel at once: the second must not fail while the first is still telling the
    core of the stop, or the second's failure is counted as an ordinary one."""
    parent, child = socket.socketpair()
    order, entered, release, second_waiting = [], threading.Event(), threading.Event(), threading.Event()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    first_thread = None
    second_thread = None
    owner_stop_lock = link._owner_stop_lock

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            if threading.current_thread() is second_thread:
                second_waiting.set()
            return owner_stop_lock.acquire(*args, **kwargs)

        def release(self):
            owner_stop_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_):
            self.release()

    link._owner_stop_lock = ObservedLock()

    def begin_stop():
        entered.set()
        release.wait(HOLD)
        order.append('stop')

    link.begin_stop = begin_stop
    parent.close()
    first_thread = threading.Thread(target=link.call,
                                    args=('archive.echo', {}, Context.local(uuid.uuid4().hex, 30)), daemon=True)

    started = threading.Event()

    def second():
        started.set()
        link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        order.append('second failed')

    second_thread = threading.Thread(target=second, daemon=True)
    try:
        first_thread.start()
        assert entered.wait(GRANT)
        second_thread.start()
        assert started.wait(GRANT)
        assert second_waiting.wait(GRANT), 'the second call never waited for the first stop request'
        assert order == [], order
    finally:
        release.set()
        if second_thread is not None:
            second_thread.join(GRANT)
        if first_thread is not None:
            first_thread.join(GRANT)
        parent.close()
    assert order == ['stop', 'second failed'], order


def test_an_os_error_while_encoding_a_call_does_not_stop_the_core():
    """Only a write that fails on the channel means kelmod is gone; an OSError raised while the body is encoded,
    before anything is written, fails the call alone."""
    parent, child = socket.socketpair()
    order = []

    class Odd(dict):
        def values(self):
            raise OSError('not a channel error')

    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    try:
        future = link.call('archive.echo', Odd(x=1), Context.local(uuid.uuid4().hex, 30))
        assert future.exception() is not None
        assert order == [], order
        assert future.exception().code == 'E_TRANSPORT', 'an encoder error that is not a KelmoError fails as before'
    finally:
        parent.close()


def test_an_unsent_call_fails_though_the_stop_request_and_its_report_both_fail(monkeypatch):
    """`begin_stop` raises and stderr is closed: the call still returns a failed future instead of raising."""
    import io
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    def begin_stop():
        raise RuntimeError('synthetic')

    link.begin_stop = begin_stop
    closed = io.StringIO()
    closed.close()
    monkeypatch.setattr('sys.stderr', closed)
    parent.close()
    future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    assert future.exception().code == 'E_TRANSPORT'


def test_a_call_that_cannot_be_encoded_does_not_stop_the_core():
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    try:
        future = link.call('archive.echo', {'x': object()}, Context.local(uuid.uuid4().hex, 30))
        assert future.exception() is not None
        assert future.exception().code == 'E_PROTOCOL', future.exception()
        assert order == [], order
    finally:
        parent.close()


def test_a_local_write_error_with_kelmod_still_there_does_not_stop_the_core():
    """Only an error that says the peer is gone stops the core; a local one (no buffer space) fails the call
    alone, as before."""
    import errno
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')

    class Full:
        def __init__(self, sock):
            self.sock = sock

        def sendall(self, _data):
            raise OSError(errno.ENOBUFS, 'No buffer space available')

        def __getattr__(self, name):
            return getattr(self.sock, name)

    link.sock = Full(link.sock)
    try:
        future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        assert future.exception().code == 'E_TRANSPORT'
        assert order == [] and not link._stopping.is_set(), order
    finally:
        parent.close()


def test_an_unsent_call_already_failed_by_the_stop_returns_its_failed_future(monkeypatch):
    """The reader's end of the channel fails every open call; a call whose write fails just after that returns its
    failed future instead of raising InvalidStateError."""
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    parent.close()

    class FailedFirst:
        def __init__(self, sock):
            self.sock = sock

        def sendall(self, data):
            with link._state:
                pending = list(link._outgoing.values())
            for future in pending:  # as `_finish` does when the reader reaches the end first
                future.set_exception(RuntimeError('failed by the stop'))
            return self.sock.sendall(data)

        def __getattr__(self, name):
            return getattr(self.sock, name)

    link.sock = FailedFirst(link.sock)
    future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    assert future.exception() is not None


def test_the_stop_does_not_break_on_a_call_failed_while_it_fails_the_open_calls():
    """A call thread fails its own future between the stop's look at it and the stop's own failure of it: the stop
    goes on (closing the channel, stopping the pools) instead of raising out of the reader."""
    from concurrent.futures import InvalidStateError
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    class FailedMeanwhile:
        def done(self):
            return False

        def set_exception(self, error):
            raise InvalidStateError('failed by the call thread meanwhile')

    link._outgoing['racing'] = FailedMeanwhile()
    parent.close()
    try:
        link._finish()
    except InvalidStateError as error:
        raise AssertionError(f'the stop broke on a call failed meanwhile: {error}') from error


def test_any_error_while_encoding_a_call_fails_that_call_alone(monkeypatch):
    import kelmo.core.corelink as corelink
    parent, child = socket.socketpair()
    stops = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: stops.append('stop')

    def deep(header, body):
        raise RecursionError('maximum recursion depth exceeded while encoding')

    monkeypatch.setattr(corelink.wire, 'encode', deep)
    try:
        future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    except RecursionError as error:
        raise AssertionError('an encoder error escaped the call') from error
    finally:
        parent.close()
    assert future.exception().code == 'E_TRANSPORT'
    assert link._outgoing == {} and stops == []


def test_a_write_error_that_is_not_an_os_error_fails_that_call_alone():
    parent, child = socket.socketpair()
    stops = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: stops.append('stop')

    class Refusing:
        def sendall(self, data):
            raise ValueError('the channel refused the write')

        def close(self):
            pass

    real, link.sock = link.sock, Refusing()
    try:
        future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    except ValueError as error:
        raise AssertionError('a write error escaped the call') from error
    finally:
        real.close()
        parent.close()
    assert future.exception().code == 'E_TRANSPORT'
    assert link._outgoing == {} and stops == []


def test_a_stop_hook_that_raises_out_of_the_call_leaves_no_call_waiting():
    """A BaseException from begin_stop leaves the call without returning its future; nothing may stay registered
    for a reply that cannot come."""
    import pytest
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    def begin_stop():
        raise SystemExit(3)

    link.begin_stop = begin_stop
    parent.close()
    with pytest.raises(SystemExit):
        link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    assert link._outgoing == {}


def test_a_reply_kelmod_sent_before_closing_still_reaches_its_call_after_a_write_found_it_gone():
    """kelmod answered call A and closed the channel; call B's write then fails on the closed channel. The reader
    still reads A's reply, which is already in the channel, before it reaches the end."""
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.hold_hello = True  # no hello: the test plays kelmod's side by hand
    peer = Peer(parent)
    serving = None
    try:
        first = link.call('archive.echo', {'n': 1}, Context.local(uuid.uuid4().hex, 30))
        header, _ = peer.frame()
        answer(peer, header, {'echo': 1})
        parent.shutdown(socket.SHUT_RDWR)
        parent.close()
        second = link.call('archive.echo', {'n': 2}, Context.local(uuid.uuid4().hex, 30))
        assert second.exception().code == 'E_TRANSPORT'
        serving = serve(link)
        assert first.result(10) == {'echo': 1}, 'a reply already in the channel was lost'
    finally:
        if serving is not None:
            serving.join(10)


def test_a_call_made_once_the_link_is_stopping_fails_at_once_without_being_sent():
    """After the reader reached the channel's end (`_finish` failed the open calls), a new call is never registered
    where nothing will fail it: it fails at once, after the owner has heard of the stop, and writes nothing."""
    parent, child = socket.socketpair()
    order = []
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    link._stopping.set()  # as `_finish` leaves it, its snapshot of the open calls taken
    try:
        future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        future.add_done_callback(lambda _: order.append('failed'))
        assert future.done(), 'a call made while the link stops waited for a reply that cannot come'
        assert future.exception().code == 'E_TRANSPORT'
        assert order == ['stop', 'failed'], order
        assert link._outgoing == {}
        parent.setblocking(False)
        try:
            leaked = parent.recv(65536)
        except BlockingIOError:
            leaked = b''
        assert leaked == b'', 'the call was written to a stopping channel'
    finally:
        parent.close()


def test_a_call_whose_body_cannot_be_encoded_fails_as_a_stopped_call_once_the_link_is_stopping():
    """Criterion 1 holds whatever the body: once the link stops, a call fails with E_TRANSPORT at once, before its
    body is even encoded."""
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: None
    link._stopping.set()
    try:
        future = link.call('archive.echo', {'x': object()}, Context.local(uuid.uuid4().hex, 30))
        assert future.done()
        assert future.exception().code == 'E_TRANSPORT', future.exception().code
    finally:
        parent.close()


def test_a_call_made_once_the_link_is_stopping_does_not_wait_for_an_earlier_write(monkeypatch):
    """An earlier call still holds the write lock (kelmod stopped reading) when the link stops: a new call fails at
    once instead of queueing behind that write. Every stop bound outlasts GRANT, so a call that waited any of them
    is seen."""
    import threading
    from kelmo.core import corelink
    monkeypatch.setattr(corelink, 'CLOSE_WAIT_SECONDS', HOLD)
    monkeypatch.setattr(corelink, 'STOP_WRITE_WAIT_SECONDS', HOLD)
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: None
    held, release = threading.Event(), threading.Event()

    def writer():
        with link._write_lock:
            held.set()
            release.wait(HOLD)

    thread = threading.Thread(target=writer, daemon=True)
    returned, result = threading.Event(), {}

    def call_while_stopping():
        result['future'] = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        returned.set()

    calling = threading.Thread(target=call_while_stopping, daemon=True)
    try:
        thread.start()
        assert held.wait(GRANT)
        link._stopping.set()
        calling.start()
        assert returned.wait(GRANT), 'the call waited behind an earlier write on a stopping link'
        assert result['future'].exception().code == 'E_TRANSPORT'
    finally:
        release.set()
        if calling.ident is not None:
            calling.join(GRANT)
        if thread.ident is not None:
            thread.join(GRANT)
        parent.close()


def test_a_call_failed_by_the_stop_before_its_write_is_not_written():
    """The call was registered, then the stop failed it (the reader reached the channel's end) before the call took
    the write lock: the frame is never written, since its reply would go nowhere."""
    import kelmo.core.corelink as corelink
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    real = link._write_lock

    class StopFirst:
        def __enter__(self):
            link._stopping.set()  # what `_finish` does, then it fails every open call
            with link._state:
                pending, link._outgoing = list(link._outgoing.values()), {}
            for future in pending:
                corelink._fail(future, corelink.KelmoError('E_TRANSPORT', 'The channel to kelmod closed.'))
            return real.__enter__()

        def __exit__(self, *exc):
            return real.__exit__(*exc)

    link._write_lock = StopFirst()
    try:
        future = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        assert future.exception().code == 'E_TRANSPORT'
        parent.setblocking(False)
        try:
            leaked = parent.recv(65536)
        except BlockingIOError:
            leaked = b''
        assert leaked == b'', 'a call the stop had already failed was written'
    finally:
        parent.close()


def test_a_call_after_one_that_found_kelmod_gone_does_not_try_to_write():
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    real, writes = link.sock, []

    class Counted:
        def sendall(self, data):
            writes.append(len(data))
            return real.sendall(data)

        def close(self):
            real.close()

    link.sock = Counted()
    parent.close()
    first = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    second = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    try:
        assert first.exception().code == 'E_TRANSPORT' and second.exception().code == 'E_TRANSPORT'
        assert len(writes) == 1, f'{len(writes)} writes: the call after kelmod was found gone still wrote'
    finally:
        real.close()


def test_a_call_refused_while_stopping_tells_the_core_before_its_future_fails(monkeypatch):
    import kelmo.core.corelink as corelink
    parent, child = socket.socketpair()
    order = []

    class Recorded(corelink.Future):
        def set_exception(self, error):
            order.append('failed')
            super().set_exception(error)

    monkeypatch.setattr(corelink, 'Future', Recorded)
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    link.begin_stop = lambda: order.append('stop')
    link._stopping.set()
    try:
        link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
        assert order == ['stop', 'failed'], order
    finally:
        parent.close()


def test_waking_a_closed_confined_channel_writes_into_no_reused_descriptor(tmp_path):
    import os
    from kelmo.core.corelink import DescriptorChannel
    parent, child = socket.socketpair()
    channel = DescriptorChannel(child.detach())
    wake = channel._wake_write
    channel.close()
    opened = []
    try:
        for index in range(16):  # take the freed numbers back, the wake pipe's write end among them
            opened.append(os.open(tmp_path / f'file-{index}', os.O_WRONLY | os.O_CREAT, 0o600))
            if opened[-1] == wake:
                break
        assert wake in opened, 'the descriptor number was not reused in this process'
        channel.shutdown(socket.SHUT_RD)
        sizes = {index: os.path.getsize(tmp_path / f'file-{index}') for index in range(len(opened))}
        assert not any(sizes.values()), f'the wake byte went into a reused descriptor: {sizes}'
    finally:
        for descriptor in opened:
            os.close(descriptor)
        parent.close()


def test_the_channel_is_closed_only_after_a_write_in_progress_has_ended():
    """A descriptor closed under a write still in progress could be reused by another open before that write runs,
    and the write would land in the wrong file: the stop closes the channel only once the write has ended. The write
    here is a reply (an admin answer) that starts after the stop flag is up, while the stop waits for the owner."""
    parent, child = socket.socketpair()
    events, writing, release, waiting_to_close, closed = [], threading.Event(), threading.Event(), \
        threading.Event(), threading.Event()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    write_lock = link._write_lock
    stopper = None

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            if writing.is_set() and threading.current_thread() is stopper:
                waiting_to_close.set()
            return write_lock.acquire(*args, **kwargs)

        def release(self):
            write_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_):
            self.release()

    link._write_lock = ObservedLock()

    class Slow:
        def __init__(self, sock):
            self.sock = sock

        def sendall(self, data):
            events.append('write')
            writing.set()
            release.wait(HOLD)
            events.append('written')
            return self.sock.sendall(data)

        def close(self):
            events.append('close')
            closed.set()
            self.sock.close()

        def __getattr__(self, name):
            return getattr(self.sock, name)

    link.sock = Slow(link.sock)
    caller = threading.Thread(target=link._reply, args=(uuid.uuid4().hex, {'status': 'ok'}), daemon=True)
    owner_wait = link._wait_for_owner

    def reply_while_the_owner_stops():
        caller.start()  # an admin reply begins after the stop flag is up, before the channel closes
        assert writing.wait(GRANT)
        owner_wait()

    link._wait_for_owner = reply_while_the_owner_stops
    stopper = threading.Thread(target=link._finish, daemon=True)
    try:
        stopper.start()
        assert writing.wait(GRANT)
        assert waiting_to_close.wait(GRANT), 'the stop never reached its close step'
        assert 'close' not in events, events
        release.set()
        assert closed.wait(GRANT), 'the channel did not close after the write ended'
        stopper.join(GRANT)
        caller.join(GRANT)
        assert events == ['write', 'written', 'close'], events
    finally:
        release.set()
        parent.close()


def test_a_write_stuck_past_the_close_bound_still_ends_before_the_channel_closes(monkeypatch):
    """A 2 s close bound ends the stop while a 60 s held write is still active; shutdown happens first, and the
    descriptor closes only after the test releases the write."""
    from kelmo.core import corelink
    monkeypatch.setattr(corelink, 'CLOSE_WAIT_SECONDS', STOP_BOUND)
    parent, child = socket.socketpair()
    events, writing, release, stopped, closed = [], threading.Event(), threading.Event(), threading.Event(), \
        threading.Event()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})

    class Stuck:
        def __init__(self, sock):
            self.sock = sock

        def sendall(self, data):
            events.append('write')
            writing.set()
            release.wait(HOLD)
            events.append('written')

        def shutdown(self, how):
            events.append(f'shutdown-{how}')

        def close(self):
            events.append('close')
            closed.set()
            self.sock.close()

        def __getattr__(self, name):
            return getattr(self.sock, name)

    link.sock = Stuck(link.sock)
    caller = threading.Thread(target=link._reply, args=(uuid.uuid4().hex, {'status': 'ok'}), daemon=True)
    owner_wait = link._wait_for_owner

    def reply_while_the_owner_stops():
        caller.start()
        assert writing.wait(GRANT)
        owner_wait()

    link._wait_for_owner = reply_while_the_owner_stops

    def finish():
        link._finish()
        stopped.set()

    stopper = threading.Thread(target=finish, daemon=True)
    try:
        stopper.start()
        assert stopped.wait(SEPARATE), 'the stop waited for a write held past its close bound'
        assert 'close' not in events, f'the channel was closed under a write still in progress: {events}'
        assert f'shutdown-{socket.SHUT_RDWR}' in events, f'the stuck write was not cut short: {events}'
        release.set()
        assert closed.wait(GRANT), 'the channel did not close after the stuck write ended'
        caller.join(GRANT)
        assert events.index('written') < events.index('close'), events
    finally:
        release.set()
        parent.close()


def test_an_admin_stop_waits_for_one_stuck_write_only_once(monkeypatch):
    """`admin.stop` waits 2 s for one stuck write, then the later stop steps take the lock nonblocking. The write
    stays held for 60 s, so scheduling never decides whether the stop waited once or several times."""
    from kelmo.core import corelink
    monkeypatch.setattr(corelink, 'CLOSE_WAIT_SECONDS', STOP_BOUND)
    monkeypatch.setattr(corelink, 'STOP_WRITE_WAIT_SECONDS', STOP_BOUND)
    parent, child = socket.socketpair()
    events, writing, release, stopped, closed = [], threading.Event(), threading.Event(), threading.Event(), \
        threading.Event()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    write_lock = link._write_lock
    acquisitions = []
    stopper = None

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            if threading.current_thread() is stopper:
                acquisitions.append((args, kwargs))
            return write_lock.acquire(*args, **kwargs)

        def release(self):
            write_lock.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *_):
            self.release()

    link._write_lock = ObservedLock()

    class Stuck:
        def __init__(self, sock):
            self.sock = sock

        def sendall(self, data):
            events.append('write')
            writing.set()
            release.wait(HOLD)
            events.append('written')

        def shutdown(self, how):
            events.append(f'shutdown-{how}')

        def close(self):
            events.append('close')
            closed.set()
            self.sock.close()

        def __getattr__(self, name):
            return getattr(self.sock, name)

    link.sock = Stuck(link.sock)
    caller = threading.Thread(target=link._reply, args=(uuid.uuid4().hex, {'status': 'ok'}), daemon=True)

    def stop_as_admin_stop_does():
        link._drain()
        link._finish()
        stopped.set()

    stopper = threading.Thread(target=stop_as_admin_stop_does, daemon=True)
    try:
        caller.start()
        assert writing.wait(GRANT)
        acquisitions.clear()
        stopper.start()
        assert stopped.wait(SEPARATE), 'the stop waited for the same stuck write more than once'
        assert len([call for call in acquisitions if _can_block(*call)]) == 1, acquisitions
        assert 'close' not in events, f'the channel was closed under a write still in progress: {events}'
        assert f'shutdown-{socket.SHUT_RDWR}' in events, f'the stuck write was not cut short: {events}'
        release.set()
        assert closed.wait(GRANT), 'the channel did not close after the stuck write ended'
        caller.join(GRANT)
        assert events.index('written') < events.index('close'), events
    finally:
        release.set()
        parent.close()


def test_the_stop_flag_waits_for_a_write_already_past_its_check():
    """A call passed the stop check and is writing when the reader reaches the channel's end: `_finish` sets the stop
    only once that write is done, so no call checks the flag, finds it clear and writes after the stop."""
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    entered, go = threading.Event(), threading.Event()

    class SlowSocket:
        """The link's socket, whose write pauses until the test lets it go."""

        def __init__(self, sock):
            self._sock = sock

        def __getattr__(self, name):
            return getattr(self._sock, name)

        def sendall(self, data):
            entered.set()
            go.wait(HOLD)
            return self._sock.sendall(data)

    link.sock = SlowSocket(link.sock)
    calling = threading.Thread(target=lambda: link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30)),
                               daemon=True)
    waiting_for_write = threading.Event()
    take_write_lock = link._take_write_lock_for_stop

    def observe_stop_wait(seconds):
        waiting_for_write.set()
        return take_write_lock(seconds)

    link._take_write_lock_for_stop = observe_stop_wait
    finishing = threading.Thread(target=link._finish, daemon=True)
    try:
        calling.start()
        assert entered.wait(GRANT), 'the call never reached its write'
        finishing.start()
        assert waiting_for_write.wait(GRANT), 'the stop never waited for the call already writing'
        assert not link._stopping.is_set(), 'the stop was set while a call that passed its check was still writing'
    finally:
        go.set()
        calling.join(GRANT)
        finishing.join(GRANT)
        parent.close()
    assert link._stopping.is_set()


def test_a_call_after_a_reply_that_found_kelmod_gone_does_not_try_to_write():
    parent, child = socket.socketpair()
    link = CoreLink.from_descriptor(child.detach(), handlers={}, lanes={'read': 1})
    real, writes = link.sock, []

    class Counted:
        def sendall(self, data):
            writes.append(len(data))
            return real.sendall(data)

        def close(self):
            real.close()

    link.sock = Counted()
    parent.close()
    link._reply(uuid.uuid4().hex, {})  # a handler's reply finds kelmod gone
    call = link.call('archive.echo', {}, Context.local(uuid.uuid4().hex, 30))
    try:
        assert call.exception().code == 'E_TRANSPORT'
        assert len(writes) == 1, f'{len(writes)} writes: the call after a reply found kelmod gone still wrote'
    finally:
        real.close()
