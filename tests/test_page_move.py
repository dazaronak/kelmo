"""Move of pages between projects: a page keeps its identity and facts, and its old path redirects to it."""
import pytest

from test_editor_scoping import FEATURE, HUB, OPS, OTHER, build_world

MOVED = 'projects/ops/archive-notes.md'


@pytest.fixture
def world(tmp_path, monkeypatch):
    yield from build_world(tmp_path, monkeypatch, other_project=True)


def move(world, sources, project):
    plan = world.service.move_pages(sources, project)
    assert 'refused' not in plan, plan
    return world.service.move_pages(sources, project, apply=True, plan_sha256=plan['plan_sha256'])


def test_a_page_moves_whole_and_its_old_path_redirects_to_it(world):
    from kelmo import creation
    from kelmo.projects import resolve_bound_work
    from kelmo.wiki import engine
    wiki = world.service.config.wiki
    before = world.registry()
    text = (wiki / OTHER).read_text()

    plan = world.service.move_pages([OTHER], 'ops')
    assert plan['applied'] is False and plan['moves'] == {OTHER: MOVED} and plan['facts'] == ['app.archive']
    assert plan['accepted_loss'] == [] and plan['apply_command'].endswith('--plan-sha256 ' + plan['plan_sha256'])
    assert world.registry() == before and (wiki / OTHER).is_file()
    applied = world.service.move_pages([OTHER], 'ops', apply=True, plan_sha256=plan['plan_sha256'])

    after = world.registry()
    assert applied['applied'] is True and applied['commit'] == engine.git(world.root, 'rev-parse', 'HEAD')
    # The same page, under a new path: identity, title and facts are the ones it had.
    assert OTHER not in after['pages'] and after['pages'][MOVED]['page_id'] == before['pages'][OTHER]['page_id']
    assert set(after['facts']) == set(before['facts']) and after['facts']['app.archive']['target'] == MOVED
    assert after['facts']['app.archive']['text'] == before['facts']['app.archive']['text']
    assert after['redirects'][OTHER] == 'app-archive' and OTHER not in engine.removed_paths(after)
    # The file moved with every managed line it had; only the frontmatter names the new place.
    assert not (wiki / OTHER).exists() and 'Archive notes are frozen.' in (wiki / MOVED).read_text()
    assert text.split('---\n', 2)[2] == (wiki / MOVED).read_text().split('---\n', 2)[2]
    assert 'Kelmo-Move-Plan: ' + plan['plan_sha256'] in engine.git(world.root, 'log', '-1', '--format=%B')
    assert engine.git(world.root, 'status', '--porcelain') == ''
    # A name that still spells the old path arrives at the page: a note's target, a worktree's bound work.
    assert creation.resolve_target(after, OTHER) == MOVED
    assert resolve_bound_work(after, 'app', None, 'archive-notes') == MOVED
    assert resolve_bound_work(after, 'app', None, 'no-such-page') is None
    read = world.service.page_facts(OTHER)['page']
    assert read['target'] == MOVED and [fact['fact_key'] for fact in read['facts']] == ['app.archive']
    # Sent again, as after a lost answer, the move answers as done.
    again = world.service.move_pages([OTHER], 'ops', apply=True, plan_sha256=plan['plan_sha256'])
    assert again == {'applied': True, 'already_applied': True, 'commit': applied['commit'],
                     'plan_sha256': plan['plan_sha256']}

    # A move back takes the page home and turns the redirect around.
    assert move(world, [MOVED], 'app')['applied'] is True
    home = world.registry()
    assert home['pages'][OTHER] == before['pages'][OTHER] and home['redirects'] == {MOVED: 'app-archive'}
    assert home['facts']['app.archive']['target'] == OTHER and (wiki / OTHER).is_file()
    # The first plan fits again, so it is published again: its old commit does not answer for it.
    third = world.service.move_pages([OTHER], 'ops', apply=True, plan_sha256=plan['plan_sha256'])
    assert 'already_applied' not in third and third['commit'] != applied['commit']
    assert MOVED in world.registry()['pages']


def test_a_child_follows_to_the_new_project_map_and_the_old_parent_lets_go(world):
    from kelmo.wiki import engine
    registry = world.registry()
    # A page with no parent is still listed by its project's map, and that listing moves with it.
    assert registry['pages'][OTHER]['parent'] == '' and 'app-archive' in registry['pages'][HUB]['links']
    result, _ = engine.apply_page_moves(registry, [OTHER], 'ops')
    assert result['pages'][MOVED]['parent'] == '' and 'app-archive' not in result['pages'][HUB]['links']
    assert 'app-archive' in result['pages']['projects/ops/ops.md']['links']
    child = registry['pages'][OTHER]
    child.update(parent=HUB, links=['app'], revision=None)
    child['revision'] = engine.entity_revision(child)
    result, _ = engine.apply_page_moves(registry, [OTHER], 'ops')
    assert (result['pages'][MOVED]['parent'], result['pages'][MOVED]['links']) == ('projects/ops/ops.md', ['ops'])
    # The publisher hands the moved file over as its bytes, so hand-written line endings survive.
    from kelmo.wiki import pages
    hand = 'Hand-written line one.\r\nHand-written line two.\r\n'
    page = (world.service.config.wiki / OTHER).read_bytes().decode('utf-8') + hand
    assert pages.render_v3_page(MOVED, page, result).endswith(hand)
    # A child left behind stops its parent.
    registry['pages'][OTHER]['parent'] = ''
    registry['pages'][FEATURE]['parent'] = OTHER
    for name in (OTHER, FEATURE):
        registry['pages'][name]['revision'] = engine.entity_revision(registry['pages'][name])
    assert 'child pages outside this move' in engine.page_moves(registry, [OTHER], 'ops')[1][0][1]


def test_a_feature_page_moves_with_its_id_and_the_pages_that_link_to_it(world):
    from kelmo.projects import resolve_bound_work
    before = world.registry()
    feature_id = before['pages'][FEATURE]['page_id']
    assert sorted(t for t, e in before['pages'].items() if feature_id in e['links']) == ['projects/app/app.md']

    assert move(world, [FEATURE], 'ops')['applied'] is True
    after = world.registry()
    moved = 'projects/ops/feature.md'
    assert FEATURE not in after['pages'] and after['pages'][moved]['page_id'] == feature_id
    assert after['pages'][moved]['layout'] == 'feature' and after['redirects'][FEATURE] == feature_id
    # The old project map lets the feature go and the destination map lists it.
    assert sorted(t for t, e in after['pages'].items() if feature_id in e['links']) == ['projects/ops/ops.md']
    assert resolve_bound_work(after, 'app', None, 'feature') == moved


def test_a_move_refuses_a_page_that_shows_an_action(world):
    from kelmo.wiki import engine
    registry = world.registry()
    registry['actions']['review'] = {'subject_id': registry['pages'][OTHER]['page_id'], 'subject_kind': 'feature'}
    [(target, message)] = engine.page_moves(registry, [OTHER], 'ops')[1]
    assert target == OTHER and 'shows an action' in message


def test_a_feature_in_the_controller_enrollment_does_not_move(world):
    import pytest as _pytest
    from kelmo.wiki import engine
    from kelmo.wiki.engine import BindingConflict
    # Enrolled by the controller, with no accepted action yet: its enrolled pages are paths, so it stays.
    world.service.context_bindings = world.contexts(features={})
    [row] = world.service.move_pages([FEATURE], 'ops')['refused']
    assert row['target'] == FEATURE and 'enrolled feature' in row['message']
    # A stale plan cannot slip past the guard: an enrolled subject keeps its strict check.
    registry = world.registry()
    result = engine.apply_page_moves(registry, [FEATURE], 'ops')[0]
    enrolled = {'app-feature': 'feature'}
    with _pytest.raises(BindingConflict):
        engine.ownership_guard(registry, result, enrollment=engine._feature_enrollment(registry, result, enrolled),
                               subjects=enrolled)


def test_a_move_refuses_what_it_cannot_carry(world):
    refused = world.service.move_pages([HUB, FEATURE, OPS, 'projects/app/missing.md'], 'app')['refused']
    messages = {}
    for row in refused:
        messages[row['target']] = messages.get(row['target'], '') + row['message']
    assert 'project map' in messages[HUB] and 'already in project app' in messages[FEATURE]
    assert 'shows' not in messages[FEATURE] and 'protected rules' in messages[OPS]
    assert 'not registered' in messages['projects/app/missing.md']
    [unknown] = world.service.move_pages([OTHER], 'nowhere')['refused']
    assert 'has no project map' in unknown['message']
    # The destination path is free only when nothing ever stood there.
    registry = world.registry()
    from kelmo.wiki import engine
    registry['redirects'][MOVED] = 'ops-runbook'
    assert 'cannot move to ' + MOVED in engine.page_moves(registry, [OTHER], 'ops')[1][0][1]


def test_the_applied_move_is_the_reviewed_one(world):
    from kelmo.errors import KelmoError
    plan = world.service.move_pages([OTHER], 'ops')
    with pytest.raises(KelmoError, match='plan changed') as refused:
        world.service.move_pages([OTHER], 'ops', apply=True, plan_sha256='0' * 64)
    assert refused.value.code == 'E_CONFLICT' and OTHER in world.registry()['pages']
    with pytest.raises(KelmoError, match='--apply and --plan-sha256'):
        world.service.move_pages([OTHER], 'ops', apply=True)
    with pytest.raises(KelmoError, match='--apply and --plan-sha256'):
        world.service.move_pages([OTHER], 'ops', plan_sha256=plan['plan_sha256'])


def test_the_cli_previews_then_moves(world, capsys):
    import json
    from kelmo.cli import call
    command = ['move', OTHER, '--to-project', 'ops', '--vault', str(world.root), '--json']
    assert call(command) == 0
    plan = json.loads(capsys.readouterr().out)['result']
    assert plan['applied'] is False and OTHER in world.registry()['pages']
    assert call([*command, '--apply', '--plan-sha256', plan['plan_sha256']]) == 0
    assert json.loads(capsys.readouterr().out)['result']['applied'] is True
    assert MOVED in world.registry()['pages']


def test_a_shared_client_previews_a_move_and_only_a_requester_applies_it(world):
    from kelmo.server import ClientSession, ServerProfile
    profile = ServerProfile(world.bindings, world.contexts(), {}, {}, False, 'in-process')
    body = {'sources': [OTHER], 'project': 'ops'}
    with ClientSession(world.root, profile, 'editor') as session:
        plan = session._dispatch('move_preview', body, None)['result']
        written = session._dispatch('move', dict(body, plan_sha256=plan['plan_sha256']), 'editor-1')
        assert not written['ok'] and written['error']['code'] == 'E_ORIGIN'
    with ClientSession(world.root, profile, 'requester') as session:
        written = session._dispatch('move', dict(body, plan_sha256=plan['plan_sha256']), 'requester-1')
        assert written['ok'] and written['result']['applied'] is True
        again = session._dispatch('move', dict(body, plan_sha256=plan['plan_sha256']), 'requester-2')
        assert again['ok'] and again['result']['already_applied'] is True
    assert MOVED in world.registry()['pages']


def test_a_redirect_names_a_renamed_project_only_from_its_map(world):
    from kelmo.projects import canonical_project, project_aliases
    registry = world.registry()
    registry['redirects']['projects/old/page.md'] = 'app'
    assert project_aliases(registry) == {} and canonical_project(registry, 'old') is None
    registry['redirects']['projects/old/old.md'] = 'app'
    assert project_aliases(registry) == {'old': 'app'} and canonical_project(registry, 'old') == 'app'
