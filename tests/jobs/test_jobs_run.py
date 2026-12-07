"""Running a job in the state core: an interactive write passes a job's model call, one job per kind
at a time, the claims of a job end with it, stop waits for a running job, an executor's process group
is recorded while its call runs, and a worker pass completes on an empty vault."""
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from daemon_harness import wait_for
from jobs_support import claim_rows
from test_action_state import world_factory as world_factory  # noqa: F401

from kelmo.core.jobs import JobBusy
from kelmo.daemon import execute, process_start

# The gate keeps the subprocess in flight until released; GRANT is the tested response bound and SEPARATE is
# cleanup slack after release.
GRANT = 10.0
HOLD = 60.0
SEPARATE = 20.0


def gated_executor(marker, gate):
    """An executor that records its pid, then stays in flight until the test releases its file lock."""
    script = marker.parent / 'gated_executor.py'
    script.write_text(
        'import fcntl, json, os\n'
        f'open({str(marker)!r}, "w").write(str(os.getpid()))\n'
        f'with open({str(gate)!r}, "a") as held:\n'
        '    fcntl.flock(held, fcntl.LOCK_EX)\n'
        'print(json.dumps({"done": True}), flush=True)\n')
    return [sys.executable, str(script)]


def record_of(path):
    """The JSON object in an executor record, or None while it is missing or being written."""
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def test_interactive_write_finishes_during_a_job_model_call(world_factory, core_factory, tmp_path):
    """The child stays behind a file lock for 60 s; the interactive write must finish within 10 s."""
    core = core_factory(world_factory().root)
    marker = tmp_path / 'executor.pid'
    gate = tmp_path / 'executor.gate'
    gate.touch()
    argv = gated_executor(marker, gate)
    errors, write_errors = [], []
    write_done = threading.Event()

    def job():
        try:
            with core.jobs.step():
                execute(argv, {}, timeout=HOLD)
        except Exception as error:
            errors.append(error)

    def write():
        try:
            core.storage.write(lambda writer: writer.capture('Written during a model call.', 'during.md',
                                                              role='collector'))
        except Exception as error:
            write_errors.append(error)
        finally:
            write_done.set()

    import fcntl
    thread = threading.Thread(target=job)
    writer = None
    with gate.open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        thread.start()
        try:
            wait_for(marker.exists, timeout=SEPARATE, what='the model call to start')
            writer = threading.Thread(target=write)
            writer.start()
            assert write_done.wait(GRANT), 'the interactive write waited for the held model call'
            assert thread.is_alive(), 'the model call ended before the interactive write finished'
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            thread.join(SEPARATE)
            if writer is not None:
                writer.join(SEPARATE)
    assert not thread.is_alive() and (writer is None or not writer.is_alive())
    assert errors == []
    assert write_errors == []


def test_second_job_of_a_running_kind_is_refused_busy(world_factory, core_factory, monkeypatch):
    core = core_factory(world_factory().root)
    started, release = threading.Event(), threading.Event()

    def graph(options):
        started.set()
        release.wait(HOLD)
        return 'graph-done'

    monkeypatch.setattr(core.jobs, '_graph', graph)
    monkeypatch.setattr(core.jobs, '_reembed', lambda options: 'reembed-done')
    thread = threading.Thread(target=core.jobs.run, args=('graph',))
    thread.start()
    try:
        assert started.wait(SEPARATE)
        with pytest.raises(JobBusy) as refused:
            core.jobs.run('graph')
        assert refused.value.code == 'E_BUSY'
        assert refused.value.retryable is True
        assert core.jobs.run('reembed') == 'reembed-done'
    finally:
        release.set()
        thread.join(SEPARATE)


@pytest.mark.parametrize('fails', [False, True], ids=['returns', 'raises'])
def test_claim_taken_by_a_job_is_gone_when_the_job_ends(world_factory, core_factory, monkeypatch,
                                                        fails):
    core = core_factory(world_factory().root)
    operation = core.storage.write(lambda writer: writer.capture(
        'Claimed by a job.', 'claimed.md', role='implementer')['id'])
    tokens, held = [], []

    def graph(options):
        with core.jobs.step():
            tokens.append(core.storage.writer.journal.claim(operation))
        held.append(claim_rows(core, tokens[0]))
        if fails:
            raise RuntimeError('The job failed after its claim.')
        return 'done'

    monkeypatch.setattr(core.jobs, '_graph', graph)
    if fails:
        with pytest.raises(RuntimeError):
            core.jobs.run('graph')
    else:
        assert core.jobs.run('graph') == 'done'
    assert held == [1]
    assert claim_rows(core, tokens[0]) == 0


def test_stop_waits_for_a_running_job(world_factory, core_factory, monkeypatch):
    """The explicit release holds the job through the stop's lock attempt, so lock ordering decides the result."""
    core = core_factory(world_factory().root)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    waiting_for_job_lock, stop_done = threading.Event(), threading.Event()
    order = []

    def graph(options):
        started.set()
        if not release.wait(HOLD):
            raise AssertionError('the test never released the running job')
        finished.set()
        order.append('job finished')
        return {}

    def stop():
        core.jobs.stop()
        order.append('stop returned')
        stop_done.set()

    class ObservedLock:
        def __init__(self, lock):
            self.lock = lock

        def acquire(self, blocking=True, timeout=-1):
            if threading.current_thread().name == 'test-job-stop':
                waiting_for_job_lock.set()
            return self.lock.acquire(blocking) if timeout == -1 else self.lock.acquire(blocking, timeout)

        def release(self):
            self.lock.release()

        def locked(self):
            return self.lock.locked()

    monkeypatch.setattr(core.jobs, '_graph', graph)
    core.jobs._running['graph'] = ObservedLock(core.jobs._running['graph'])
    thread = threading.Thread(target=core.jobs.run, args=('graph',))
    thread.start()
    stopper = threading.Thread(target=stop, name='test-job-stop')
    try:
        assert started.wait(SEPARATE), 'the graph job never started'
        stopper.start()
        assert waiting_for_job_lock.wait(GRANT), 'stop never waited for the running job lock'
        assert not finished.is_set() and not stop_done.is_set(), 'stop returned before the job finished'
    finally:
        release.set()
        if thread.ident is not None:
            thread.join(SEPARATE)
        if stopper.ident is not None:
            stopper.join(SEPARATE)
    assert order == ['job finished', 'stop returned'], order
    assert not thread.is_alive() and not stopper.is_alive()


def test_executor_process_group_is_recorded_while_its_call_runs(world_factory, core_factory,
                                                                tmp_path):
    """A 60 s file-lock gate keeps the executor group alive until its record is inspected."""
    root = world_factory().root
    core_factory(root)  # the state core records its executor groups under its own directory
    groups = root / '.state' / 'executors' / 'state'
    marker = tmp_path / 'executor.pid'
    gate = tmp_path / 'executor.gate'
    gate.touch()
    argv = gated_executor(marker, gate)
    pool = ThreadPoolExecutor(max_workers=1)
    import fcntl
    with gate.open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        pending = pool.submit(execute, argv, {}, timeout=HOLD)
        try:
            pid = wait_for(lambda: marker.exists() and marker.read_text(), timeout=SEPARATE,
                           what='the executor to start')
            # The record is named by the group id and holds the start time of the group's leader.
            record = wait_for(lambda: record_of(groups / pid), timeout=SEPARATE,
                              what='the process group record')
            assert [entry.name for entry in groups.iterdir()] == [pid]
            assert record == {'pgid': int(pid), 'start': process_start(int(pid))}
            assert isinstance(record['start'], str) and record['start']
            assert not pending.done()
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            pool.shutdown(wait=True)
    assert pending.result(timeout=SEPARATE) == {'done': True}
    assert list(groups.iterdir()) == []


def test_worker_pass_on_an_empty_vault_completes_and_is_recorded(world_factory, core_factory):
    core = core_factory(world_factory().root)
    assert core.storage.read(lambda reader: reader.queued()) == []
    result = core.jobs.run('worker')
    assert result['operations'] == 0
    assert result['resolutions'] == 0
    assert core.jobs.history[-1]['kind'] == 'worker'
    assert core.jobs.history[-1]['state'] == 'finished'
    assert core.jobs.history[-1]['result'] == result
