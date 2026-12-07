import json
import os
import signal
import sys
import time

import pytest

from kelmo.cli import call

# A descendant stays alive for 60 s unless the broker reaps its group; process-exit checks get 10 s to observe it.
GRANT = 10.0
HOLD = 60.0
PAST_A_GRACE = 6.0


def gone(pid, seconds=GRANT):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def kill_group(pid_file):
    try:
        os.killpg(int(pid_file.read_text()), signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError, ValueError):
        pass


def wait_for(predicate, seconds=GRANT):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def test_broker_pipes_reach_only_the_wrapped_command_and_are_reaped(tmp_path):
    broker, child, pid = tmp_path / "broker.py", tmp_path / "child.py", tmp_path / "broker.pid"
    command_pid, descendant_pid = tmp_path / "command.pid", tmp_path / "descendant.pid"
    survived = tmp_path / "descendant-survived"
    broker.write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "for line in sys.stdin:\n"
        " message=json.loads(line); print(json.dumps({'id':message['id'],'ok':True}),flush=True)\n")
    child.write_text(
        "import json,os,subprocess,sys\n"
        "request,answer=map(int,os.environ['KELMO_EMBED_FDS'].split(','))\n"
        "from pathlib import Path\n"
        "Path(sys.argv[2]).write_text(str(os.getpid()))\n"
        "os.write(request,b'{\"id\":\"synthetic\",\"kind\":\"health\",\"texts\":[]}\\n')\n"
        "assert json.loads(os.fdopen(answer).readline())=={'id':'synthetic','ok':True}\n"
        "code=\"import os,signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
        f"Path({str(descendant_pid)!r}).write_text(str(os.getpid())); print('ready',flush=True); "
        f"time.sleep({HOLD}); Path({str(survived)!r}).write_text('alive')\"\n"
        "p=subprocess.Popen([sys.executable,'-c',code],stdout=subprocess.PIPE,text=True)\n"
        "assert p.stdout.readline().strip()=='ready'\n"
        "raise SystemExit(7)\n")
    try:
        code = call(["broker", "--command-json", json.dumps([sys.executable, str(broker), str(pid)]),
                     "--", sys.executable, str(child), str(survived), str(command_pid)])
        assert code == 7
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        assert gone(int(descendant_pid.read_text())), 'the broker left its descendant process running'
        assert not survived.exists()
    finally:
        kill_group(command_pid)


def test_sigterm_reaches_the_wrapped_command_and_the_launcher_waits_for_its_exit(tmp_path):
    import subprocess
    broker, child = tmp_path / "broker.py", tmp_path / "child.py"
    finished, signaled, release = tmp_path / "finished", tmp_path / "signaled", tmp_path / "release"
    command_pid = tmp_path / "command.pid"
    broker.write_text("import sys\nfor line in sys.stdin: pass\n")
    child.write_text(
        "import os,signal,sys,time\nfrom pathlib import Path\n"
        "Path(sys.argv[3]).write_text(str(os.getpid()))\n"
        "stop=[]\n"
        "def on_term(*_): Path(sys.argv[2]).write_text('signaled'); stop.append(1)\n"
        "signal.signal(signal.SIGTERM,on_term)\n"
        "print('ready',flush=True)\n"
        "while not stop: time.sleep(.05)\n"
        "while not Path(sys.argv[4]).exists(): time.sleep(.02)\n"
        "Path(sys.argv[1]).write_text('done')\n")
    launcher = ("import sys\nfrom kelmo.cli import call\n"
                "sys.exit(call(['broker','--command-json',sys.argv[1],'--',sys.executable,*sys.argv[2:]]))\n")
    process = subprocess.Popen([sys.executable, "-c", launcher, json.dumps([sys.executable, str(broker)]),
                                str(child), str(finished), str(signaled), str(command_pid), str(release)],
                               stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "ready"
        process.send_signal(signal.SIGTERM)
        assert wait_for(signaled.exists), 'the wrapped command did not receive SIGTERM'
        # Twice a 3 s termination grace: a launcher that killed the command after one has returned by now.
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=PAST_A_GRACE)
        release.touch()
        assert process.wait(timeout=GRANT) == 0
        assert finished.read_text() == "done"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        kill_group(command_pid)
