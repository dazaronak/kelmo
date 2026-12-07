"""A one-request (stdio) channel whose deadline passes before any byte of a request is written refuses it as
Late: nothing reached the server, so a queued write counts no attempt and keeps its earlier refusal."""

import os
import sys
from types import SimpleNamespace

import pytest

from kelmo import client as client_module
from kelmo.client import Late, StdioChannel


def _silent(timeout=2.0):
    """A server that never reads its standard input."""
    return StdioChannel([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=timeout)


def _fill(channel):
    descriptor = channel.process.stdin.fileno()
    while True:
        try:
            os.write(descriptor, b'x' * 65536)
        except BlockingIOError:
            return


def test_a_request_whose_pipe_stays_full_past_its_deadline_is_late():
    channel = _silent()
    try:
        _fill(channel)
        with pytest.raises(Exception) as raised:
            channel.request({'protocol': client_module.PROTOCOL, 'request_id': 'r1', 'op': 'status', 'args': {}})
        assert isinstance(raised.value, Late), repr(raised.value)
    finally:
        channel.grace = 0
        channel.close()


def test_a_request_whose_encoding_outlasts_its_deadline_sends_nothing(monkeypatch):
    channel = _silent(timeout=2.0)
    now = [100.0]
    real = client_module.encode_frame

    def slow(frame):
        now[0] += 3.0  # encoding moves the injected clock past the request's deadline
        return real(frame)

    writes = []
    real_write = os.write

    def observe_write(descriptor, data):
        if descriptor == channel.process.stdin.fileno():
            writes.append(bytes(data))
        return real_write(descriptor, data)

    monkeypatch.setattr(client_module, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(client_module, 'encode_frame', slow)
    monkeypatch.setattr(client_module.os, 'write', observe_write)
    try:
        with pytest.raises(Exception) as raised:
            channel.request({'protocol': client_module.PROTOCOL, 'request_id': 'r2', 'op': 'status', 'args': {}})
        assert isinstance(raised.value, Late), repr(raised.value)
        assert writes == [], 'the expired request wrote bytes to the pipe'
    finally:
        channel.grace = 0
        channel.close()


def test_a_pipe_that_closes_before_a_byte_of_the_request_goes_out_refuses_it_as_unsent(monkeypatch):
    """The server exited before the request's first byte: nothing was written, so the request is unsent (no attempt,
    no refusal kept) and the channel is ended, never reused."""
    import errno

    from kelmo.client import Unsent
    channel = _silent()
    descriptor = channel.process.stdin.fileno()
    real = os.write

    def write(fd, data):
        if fd != descriptor:
            return real(fd, data)
        raise BrokenPipeError(errno.EPIPE, 'Broken pipe')

    monkeypatch.setattr(client_module.os, 'write', write)
    try:
        with pytest.raises(Exception) as raised:
            channel.request({'protocol': client_module.PROTOCOL, 'request_id': 'r3', 'op': 'status', 'args': {}})
        monkeypatch.undo()
        assert isinstance(raised.value, Unsent), repr(raised.value)
        assert channel.ended, 'a channel whose server is gone was left for reuse'
    finally:
        monkeypatch.undo()
        channel.grace = 0
        channel.close()
