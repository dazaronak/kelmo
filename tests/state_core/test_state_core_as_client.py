"""On the server host the operator applies a capturing command as an enrolled requester client (--as-client)."""
import json

import pytest
from state_core_support import profile_path

from kelmo.core.context import Context, Origin
from kelmo.errors import KelmoError
from test_action_state import APP_PAGE, world_factory as world_factory  # noqa: F401
from test_shared_context import profile_value, shared as shared  # noqa: F401


def cli(core, argv):
    return core.handle_cli(Context.local('operator', 60, origin=Origin('local')), {'argv': argv})


def test_mark_apply_needs_an_enrolled_requester_on_the_server_host(shared, core_factory):
    value = profile_value(shared.world, shared.tmp_path)
    path = profile_path(shared, value)
    core = core_factory(shared.world.root, profile_path=path)
    vault = ['--vault', str(shared.world.root)]
    base = ['mark', APP_PAGE, '--priority', 'H3', '--reason', 'test', *vault]
    plan = cli(core, base)
    assert plan['plan_sha256'], plan
    apply = [*base, '--apply', '--plan-sha256', plan['plan_sha256']]
    for argv, needle in ((apply, '--as-client'),
                         ([*apply, '--as-client', 'mac-a'], 'requester'),
                         ([*apply, '--as-client', 'nobody'], 'not enrolled')):
        with pytest.raises(KelmoError) as error:
            cli(core, argv)
        assert error.value.code == 'E_ORIGIN' and needle in str(error.value), argv
    done = cli(core, [*apply, '--as-client', 'requester-client'])
    assert done['applied'] is True

    # A client removed from the profile on disk is refused although the daemon still has it loaded.
    value['clients'] = [client for client in value['clients'] if client['client_id'] != 'requester-client']
    path.write_text(json.dumps(value))
    again = ['mark', APP_PAGE, '--priority', 'H1', '--reason', 'test', *vault]
    plan = cli(core, again)
    with pytest.raises(KelmoError) as error:
        cli(core, [*again, '--apply', '--plan-sha256', plan['plan_sha256'], '--as-client', 'requester-client'])
    assert error.value.code == 'E_ORIGIN'
