"""Merge of pages: the calling session writes the merged facts, Kelmo checks that each is accounted for."""
import pytest

from test_editor_scoping import DRAFT, FEATURE, HUB, NOTES, OTHER, REVIEW, Scripted, build_world, proposal


@pytest.fixture
def world(tmp_path, monkeypatch):
    yield from build_world(tmp_path, monkeypatch)


ATTESTATION = {'model': 'synthetic-test-model', 'statement': 'I read every listed fact; each is kept or folded.'}


def merge_file(**overrides):
    value = {'facts': [{'fact_key': 'app.notes-scope',
                        'text': 'Notes cover the export pipeline; archive notes are frozen.'}],
             'merged': [{'fact_key': 'app.archive', 'into': 'app.notes-scope'}],
             'attestation': ATTESTATION}
    value.update(overrides)
    return value


def test_a_merge_lists_the_facts_then_publishes_the_session_text_and_the_source_leaves(world):
    from kelmo.wiki import engine
    wiki = world.service.config.wiki
    before = world.registry()
    # Without a file the preview lists what the session must account for; it cannot be applied.
    listing = world.service.merge_pages([OTHER], NOTES)
    assert listing['facts'] == {'app.archive': {'text': 'Archive notes are frozen.', 'status': 'active',
                                                'revision': before['facts']['app.archive']['revision'],
                                                'target': OTHER}}
    assert list(listing['into_facts']) == ['app.notes-scope'] and 'apply_command' not in listing

    plan = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file())
    assert plan['accepted_loss'] == [] and 'prepared' not in plan
    applied = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file(), apply=True,
                                        plan_sha256=plan['plan_sha256'])

    after = world.registry()
    assert applied['applied'] is True and applied['commit'] == engine.git(world.root, 'rev-parse', 'HEAD')
    kept, folded = after['facts']['app.notes-scope'], after['facts']['app.archive']
    assert kept['text'] == 'Notes cover the export pipeline; archive notes are frozen.' and kept['target'] == NOTES
    # The folded fact is not deleted: it is retired on the kept page, with its own text and history.
    assert (folded['status'], folded['target'], folded['text']) == ('retired', NOTES, 'Archive notes are frozen.')
    assert set(after['facts']) == set(before['facts'])
    # The rewritten fact cites the archived merge note, where the attestation lives.
    note = after['notes'][kept['note_id']]
    assert note['filename'] == 'merge-' + plan['plan_sha256'][:12] + '.md'
    # The source left into the kept page: its path redirects there and its file is gone.
    assert OTHER not in after['pages'] and not (wiki / OTHER).exists()
    assert after['redirects'][OTHER] == before['pages'][NOTES]['page_id']
    assert OTHER not in engine.removed_paths(after)
    assert 'Kelmo-Merge-Plan: ' + plan['plan_sha256'] in engine.git(world.root, 'log', '-1', '--format=%B')
    assert engine.git(world.root, 'status', '--porcelain') == ''
    # Sent again, the merge answers as done with the same commit.
    again = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file(), apply=True,
                                      plan_sha256=plan['plan_sha256'])
    assert again == {'applied': True, 'already_applied': True, 'commit': applied['commit'],
                     'plan_sha256': plan['plan_sha256']}


def explained(world, target, narrative_id, fact_key):
    """A narrative on `target` that depends on one fact."""
    source, _ = world.archive('Why ' + fact_key + '.', key=narrative_id)
    narrative = dict(narrative_id=narrative_id, target=target, text='The archive froze after the audit.',
                     expected_revision=None, depends_on={'facts': [fact_key], 'actions': []})
    assert world.edit(source, Scripted(proposal(narratives=[narrative])), key=narrative_id,
                      selected=(target,)).outcome == 'published'
    return world.registry()['narratives'][narrative_id]


def test_the_narratives_of_a_source_go_to_the_kept_page(world):
    before = explained(world, OTHER, 'app.archive-why', 'app.archive')
    explained(world, NOTES, 'app.notes-why', 'app.notes-scope')
    removal = world.service.remove_pages([OTHER])
    assert 'refused' in removal
    listing = world.service.merge_pages([OTHER], NOTES)
    assert listing['narratives'] == {'app.archive-why': {
        'text': before['text'], 'state': 'current', 'revision': before['revision']}}
    plan = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file())
    assert 'refused' not in plan, plan
    world.service.merge_pages([OTHER], NOTES, merge_file=merge_file(), apply=True, plan_sha256=plan['plan_sha256'])
    after = world.registry()
    kept = after['narratives']['app.archive-why']
    assert kept['page_id'] == after['pages'][NOTES]['page_id'] and OTHER not in after['pages']
    assert (kept['text'], kept['evidence_refs']) == (before['text'], before['evidence_refs'])
    assert kept['state'] == 'stale', 'the fact it explains was folded, so the page shows it as a past explanation'
    page = (world.service.config.wiki / NOTES).read_text()
    assert page.count('The archive froze after the audit.') == 2


def test_every_fact_of_a_source_is_accounted_for_exactly_once(world):
    service = world.service
    for broken, words in (
            (merge_file(merged=[]), 'is not in the merge file'),
            (merge_file(facts=[{'fact_key': 'app.notes-scope', 'text': 'x'},
                               {'fact_key': 'app.archive', 'text': 'y'}]), 'named more than once'),
            (merge_file(merged=[{'fact_key': 'app.archive', 'into': 'app.missing'}]), 'not a fact the kept page'),
            (merge_file(merged=[{'fact_key': 'app.archive', 'into': 'app.notes-scope'},
                                {'fact_key': 'app.export', 'into': 'app.notes-scope'}]), 'neither on a merged page'),
            (merge_file(attestation={'model': 'm'}), 'attestation'),
            (merge_file(facts=[{'fact_key': 'app.notes-scope', 'text': 'See [[archive-notes]].'}]),
             'links to a page that leaves'),
            (merge_file(facts=[{'fact_key': 'app.notes-scope', 'text': 'x' * 401}]), '1 to 400 characters')):
        refused = service.merge_pages([OTHER], NOTES, merge_file=broken)
        assert 'plan_sha256' not in refused and any(words in row['message'] for row in refused['refused']), refused


def test_open_work_folds_only_into_open_work(world):
    from kelmo.wiki import engine
    registry = world.registry()
    registry['facts']['app.archive']['status'] = 'in-progress'
    _, refused = engine.merge_changes(registry, [OTHER], NOTES, merge_file())
    assert any('open work' in message and 'ordinary note' in message for _, message in refused)
    registry['facts']['app.notes-scope']['status'] = 'backlog'
    # Open work that stays needs a work page under it, or the publication of the facts would refuse it.
    _, refused = engine.merge_changes(registry, [OTHER], NOTES, merge_file())
    assert ['not a work page' in message for _, message in refused] == [True]
    registry['pages'][NOTES]['kind'] = 'work'
    prepared, refused = engine.merge_changes(registry, [OTHER], NOTES, merge_file())
    assert refused == [] and prepared['changes'][-1]['status'] == 'retired'


def test_a_merge_refuses_other_projects_maps_and_itself(world):
    refused = world.service.merge_pages([HUB, NOTES, 'projects/ops/runbook.md'], NOTES)['refused']
    messages = ' '.join(row['message'] for row in refused)
    assert 'project map' in messages and 'into itself' in messages and 'not registered' in messages
    assert 'project map' in ' '.join(row['message'] for row in world.service.merge_pages([NOTES], HUB)['refused'])
    # A page that shows an action would hand that link to the kept page, against the action's enrollment.
    from kelmo.wiki import engine
    registry = world.registry()
    registry['pages'][OTHER]['links'] = ['app-feature']
    assert engine._merge_sources(registry, [OTHER], NOTES) == []
    assert engine._merge_sources(registry, [NOTES], FEATURE) == []
    # The controller enrollment and repositories hold a page as an accepted action does.
    assert 'enrolled feature' in engine._merge_sources(registry, [OTHER], NOTES, {'app-feature': 'feature'})[0][1]
    registry['pages'][REVIEW]['repositories'] = ['repo-1']
    assert 'repository' in engine._merge_sources(registry, [REVIEW], NOTES)[0][1]
    registry['actions']['review'] = {'subject_id': 'app-feature', 'subject_kind': 'feature'}
    assert 'shows an action' in engine._merge_sources(registry, [OTHER], NOTES)[0][1]


def test_a_feature_in_the_controller_enrollment_does_not_merge(world):
    world.service.context_bindings = world.contexts(features={})
    refused = world.service.merge_pages([FEATURE], NOTES)['refused']
    assert any(row['target'] == FEATURE and 'enrolled feature' in row['message'] for row in refused)
    # Nor does a page merge into it: the preview refuses before any fact moves.
    refused = world.service.merge_pages([OTHER], FEATURE)['refused']
    assert any(row['target'] == FEATURE and 'enrolled feature' in row['message'] for row in refused)


def test_a_page_merges_into_a_feature_page(world):
    plan = world.service.merge_pages([OTHER], FEATURE, merge_file=merge_file(
        facts=[{'fact_key': 'app.export', 'text': 'Exports run nightly; archive notes are frozen.'}],
        merged=[{'fact_key': 'app.archive', 'into': 'app.export'}]))
    assert 'refused' not in plan, plan
    applied = world.service.merge_pages([OTHER], FEATURE, merge_file=merge_file(
        facts=[{'fact_key': 'app.export', 'text': 'Exports run nightly; archive notes are frozen.'}],
        merged=[{'fact_key': 'app.archive', 'into': 'app.export'}]), apply=True, plan_sha256=plan['plan_sha256'])
    after = world.registry()
    assert applied['applied'] is True and OTHER not in after['pages']
    assert after['pages'][FEATURE]['layout'] == 'feature' and after['redirects'][OTHER] == 'app-feature'
    assert (after['facts']['app.archive']['status'], after['facts']['app.archive']['target']) == ('retired', FEATURE)


def test_a_feature_page_merges_into_another_page_and_its_path_redirects(world):
    from kelmo.projects import resolve_bound_work
    changes = dict(facts=[{'fact_key': 'app.notes-scope', 'text': 'Notes cover the export pipeline; it runs nightly.'}],
                   merged=[{'fact_key': 'app.export', 'into': 'app.notes-scope'}])
    # The fixture's feature page carries hand-written prose, so the caller accepts its loss.
    plan = world.service.merge_pages([FEATURE], NOTES, merge_file=merge_file(**changes), accept_text_loss=True)
    assert 'refused' not in plan, plan.get('refused')
    applied = world.service.merge_pages([FEATURE], NOTES, merge_file=merge_file(**changes), apply=True,
                                        plan_sha256=plan['plan_sha256'], accept_text_loss=True)
    after = world.registry()
    assert applied['applied'] is True and FEATURE not in after['pages']
    assert after['redirects'][FEATURE] == 'app-notes' and after['facts']['app.export']['target'] == NOTES
    assert resolve_bound_work(after, 'app', None, 'feature') == NOTES


def test_the_applied_plan_is_the_reviewed_one(world):
    from kelmo.errors import KelmoError
    plan = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file())
    other = merge_file(facts=[{'fact_key': 'app.notes-scope', 'text': 'Another text.'}])
    with pytest.raises(KelmoError, match='plan changed') as refused:
        world.service.merge_pages([OTHER], NOTES, merge_file=other, apply=True, plan_sha256=plan['plan_sha256'])
    assert refused.value.code == 'E_CONFLICT' and OTHER in world.registry()['pages']
    with pytest.raises(KelmoError, match='--file, --apply and --plan-sha256'):
        world.service.merge_pages([OTHER], NOTES, apply=True, plan_sha256=plan['plan_sha256'])


def test_a_merge_cut_after_its_facts_moved_finishes_on_the_same_request_only(world, monkeypatch):
    from kelmo.errors import KelmoError
    from kelmo.wiki import engine
    plan = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file())
    request = dict(merge_file=merge_file(), apply=True, plan_sha256=plan['plan_sha256'])

    def cut(*args, **kwargs):
        raise RuntimeError('synthetic cut before the page publication')
    with monkeypatch.context() as patched:
        patched.setattr(engine, 'merge_pages', cut)
        with pytest.raises(RuntimeError):
            world.service.merge_pages([OTHER], NOTES, **request)
    half = world.registry()
    assert half['facts']['app.archive']['target'] == NOTES and OTHER in half['pages']
    # The reviewed hash names its own pages: it does not carry another page out.
    with pytest.raises(KelmoError):
        world.service.merge_pages([REVIEW], NOTES, **request)
    assert REVIEW in world.registry()['pages']
    done = world.service.merge_pages([OTHER], NOTES, **request)
    assert done['applied'] is True and OTHER not in world.registry()['pages']


def test_links_to_a_page_that_leaves_refuse_unless_the_caller_accepts_them(world, monkeypatch):
    from kelmo.wiki import links
    found = {'managed': [], 'hand_written': [('projects/app/app.md', 7, 'archive-notes')]}
    monkeypatch.setattr(links, 'inbound', lambda *args, **kwargs: found)
    refused = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file())
    assert 'plan_sha256' not in refused and '--accept-dangling-links' in refused['refused'][0]['message']
    plan = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file(), accept_dangling_links=True)
    assert plan['accepted_loss'] == ['1 links left dangling'] and plan['apply_on_server_host'] is True
    assert '--accept-dangling-links' in plan['apply_command']
    # A link from a registered fact is never accepted: the publication that removes the page would refuse it.
    found['managed'] = [('projects/app/feature.md', 9, 'archive-notes')]
    refused = world.service.merge_pages([OTHER], NOTES, merge_file=merge_file(), accept_dangling_links=True)
    assert 'change that fact through a note first' in refused['refused'][0]['message']


def test_the_cli_previews_then_merges(world, tmp_path, capsys):
    import json
    from kelmo.cli import call
    root, path = str(world.root), tmp_path / 'merge.json'
    path.write_text(json.dumps(merge_file()))
    command = ['merge', OTHER, '--into', NOTES, '--file', str(path), '--vault', root, '--json']
    assert call(command) == 0
    plan = json.loads(capsys.readouterr().out)['result']
    assert plan['applied'] is False and plan['apply_on_server_host'] is False
    assert call([*command, '--apply', '--plan-sha256', plan['plan_sha256']]) == 0
    assert json.loads(capsys.readouterr().out)['result']['applied'] is True
    assert OTHER not in world.registry()['pages']
    path.write_text('{not json')
    assert call(command) != 0


def test_a_shared_client_applies_only_a_merge_without_loss_and_only_as_requester(world):
    from kelmo.server import ClientSession, ServerProfile
    world.service.register([DRAFT], apply=True)
    profile = ServerProfile(world.bindings, world.contexts(), {}, {}, False, 'in-process')
    body = {'sources': [OTHER], 'into': NOTES, 'merge_file': merge_file()}
    lossy = dict(body, sources=[OTHER, DRAFT], accept_text_loss=True)
    with ClientSession(world.root, profile, 'editor') as session:
        # Any enrolled client reads the plan; it cannot apply it.
        plan = session._dispatch('merge_preview', body, None)['result']
        written = session._dispatch('merge', dict(body, plan_sha256=plan['plan_sha256']), 'editor-1')
        assert not written['ok'] and written['error']['code'] == 'E_ORIGIN'
    with ClientSession(world.root, profile, 'requester') as session:
        # The hand-written text of a page that leaves is a loss: the server host applies such a plan.
        refused = session._dispatch('merge_preview', dict(lossy, accept_text_loss=False), None)['result']
        assert any('hand-written text' in row['message'] for row in refused['refused'])
        loss = session._dispatch('merge_preview', lossy, None)['result']
        assert loss['apply_on_server_host'] is True and loss['text'][DRAFT]
        written = session._dispatch('merge', dict(lossy, plan_sha256=loss['plan_sha256']), 'requester-1')
        assert not written['ok'] and written['error']['code'] == 'E_ORIGIN'
        assert {OTHER, DRAFT} <= set(world.registry()['pages'])
        written = session._dispatch('merge', dict(body, plan_sha256=plan['plan_sha256']), 'requester-2')
        assert written['ok'] and written['result']['applied'] is True
        again = session._dispatch('merge', dict(body, plan_sha256=plan['plan_sha256']), 'requester-3')
        assert again['ok'] and again['result']['already_applied'] is True
    assert OTHER not in world.registry()['pages'] and DRAFT in world.registry()['pages']


def test_a_merge_never_reads_as_a_project_rename(world):
    from kelmo.projects import project_aliases
    registry = world.registry()
    registry['redirects']['projects/old/page.md'] = registry['pages'][HUB]['page_id']
    assert project_aliases(registry) == {}
    registry['redirects']['projects/old/old.md'] = registry['pages'][HUB]['page_id']
    assert project_aliases(registry) == {'old': 'app'}
    assert FEATURE in registry['pages']
