"""Where the daemon's runtime directory lives, and that the CLI and kelmod derive the same one.

On macOS the per-user `$TMPDIR` loses files left untouched for about three days, so there the runtime directory
sits under `$HOME/.local/state` unless `XDG_RUNTIME_DIR` names one.
"""
import subprocess
import sys
from pathlib import Path

import pytest

DAEMON_TESTS = Path(__file__).resolve().parent / 'daemon'
if str(DAEMON_TESTS) not in sys.path:
    sys.path.insert(0, str(DAEMON_TESTS))

from daemon_harness import KELMOD  # noqa: E402

from kelmo.core import daemon_client  # noqa: E402
from kelmo.core.daemon_client import runtime_base  # noqa: E402


@pytest.mark.parametrize('platform', ['darwin', 'linux'])
def test_xdg_runtime_dir_wins_on_every_system(platform):
    environ = {'XDG_RUNTIME_DIR': '/run/user/501', 'HOME': '/Users/a', 'TMPDIR': '/var/tmp'}
    assert runtime_base(environ, platform) == Path('/run/user/501')


def test_macos_keeps_the_runtime_directory_out_of_its_purged_temp_directory():
    environ = {'HOME': '/Users/a', 'TMPDIR': '/var/folders/x/T'}
    assert runtime_base(environ, 'darwin') == Path('/Users/a/.local/state')


def test_other_systems_without_xdg_keep_tmpdir_then_tmp():
    assert runtime_base({'HOME': '/home/a', 'TMPDIR': '/var/tmp'}, 'linux') == Path('/var/tmp')
    assert runtime_base({'HOME': '/home/a'}, 'linux') == Path('/tmp')


def test_empty_values_count_as_unset():
    assert runtime_base({'XDG_RUNTIME_DIR': '', 'HOME': '', 'TMPDIR': ''}, 'darwin') == Path('/tmp')
    assert runtime_base({'XDG_RUNTIME_DIR': '', 'TMPDIR': '/var/tmp'}, 'darwin') == Path('/var/tmp')


@pytest.mark.parametrize('with_xdg', [False, True], ids=['home', 'xdg'])
def test_kelmod_derives_the_runtime_directory_the_cli_derives(tmp_path, monkeypatch, with_xdg):
    if not KELMOD.is_file():
        pytest.fail(f'kelmod is missing at {KELMOD}: build it with tools/build_kelmod.sh', pytrace=False)
    root = tmp_path / 'vault'
    root.mkdir()
    environ = {'PATH': '/usr/bin:/bin', 'HOME': str(tmp_path / 'home')}
    if with_xdg:
        environ['XDG_RUNTIME_DIR'] = str(tmp_path / 'xdg')
    for name in ('XDG_RUNTIME_DIR', 'HOME', 'TMPDIR'):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    expected = daemon_client.runtime_dir(root)
    # No daemon runs, so kelmod's refusal names the directory it derived.
    result = subprocess.run([str(KELMOD), 'status', '--root', str(root)], env=environ, capture_output=True,
                            text=True, timeout=30)
    assert result.returncode != 0
    assert str(expected) in result.stdout + result.stderr, result.stdout + result.stderr
