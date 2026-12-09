"""A fake clock for one module of the code under test.

`monkeypatch.setattr(module.time, 'sleep', fake)` replaces `sleep` in the shared `time` module, so every
thread of the test process runs on the fake clock: a background thread that sleeps then spends the deadline
a test is measuring, or spins. `own_clock` gives the one module a `time` of its own instead.
"""
import time


class _ModuleClock:
    def __init__(self, replaced):
        self.__dict__.update(replaced)

    def __getattr__(self, name):
        return getattr(time, name)


def own_clock(monkeypatch, module, **replaced):
    """Replace the named `time` functions for `module` only; every other name stays the real one. A second
    call for the same module keeps what the first replaced."""
    kept = vars(module.time) if isinstance(module.time, _ModuleClock) else {}
    monkeypatch.setattr(module, 'time', _ModuleClock({**kept, **replaced}))
