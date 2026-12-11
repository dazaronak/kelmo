"""kelmo mark: page status, page priority and fact links changed by command, in reviewed chunks."""
import pytest

from test_editor_scoping import FEATURE, NOTES, OPS, OTHER, build_world


@pytest.fixture
def world(tmp_path, monkeypatch):
    yield from build_world(tmp_path, monkeypatch)


def apply(world, **kwargs):
    plan = world.service.mark_pages(reason='test', **kwargs)
    assert 'plan_sha256' in plan, plan['refused']
    return plan, world.service.mark_pages(reason='test', apply=True, plan_sha256=plan['plan_sha256'], **kwargs)


def test_world_feature_is_a_work_page(world):
    assert world.registry()['pages'][FEATURE]['kind'] == 'work'


def test_a_fact_opens_then_its_page_closes_and_leaves_wip(world):
    from kelmo.wiki import pages
    _, done = apply(world, facts=['app.export'], status='in-progress')
    assert done['applied'] and world.fact('app.export')['status'] == 'in-progress'
    registry = world.registry()
    assert pages.hot_section(FEATURE, registry['pages'][FEATURE], registry['facts']) == 'WIP'
    plan, done = apply(world, targets=[FEATURE], status='shipped')
    assert [item['fact_key'] for item in plan['facts']] == ['app.export'] and done['chunks'] == 1
    registry = world.registry()
    assert registry['facts']['app.export']['status'] == 'shipped'
    assert pages.hot_section(FEATURE, registry['pages'][FEATURE], registry['facts']) is None


def test_priority_is_set_and_cleared_and_a_noop_is_refused(world):
    apply(world, targets=[FEATURE], priority='H3')
    assert world.registry()['pages'][FEATURE]['priority'] == 'H3'
    assert world.service.mark_pages(targets=[FEATURE], priority='H3', reason='test')['refused']
    apply(world, targets=[FEATURE], priority='none')
    assert world.registry()['pages'][FEATURE]['priority'] == ''


def test_an_open_status_on_a_topic_page_and_a_topic_page_close_are_refused(world):
    assert any('not a work page' in text for text in
               world.service.mark_pages(facts=['app.notes-scope'], status='backlog', reason='t')['refused'])
    assert any('not a work page' in text for text in
               world.service.mark_pages(targets=[NOTES], status='shipped', reason='t')['refused'])


def test_a_protected_fact_is_skipped_and_listed(world):
    plan = world.service.mark_pages(facts=['rule.release-review'], status='retired', reason='t')
    assert plan['skipped'] and plan['refused']  # skipped, and nothing else is left to change


def test_a_fact_moves_to_another_page_with_its_text_and_status(world):
    before = world.fact('app.archive')
    plan, done = apply(world, facts=['app.archive'], to=NOTES.removesuffix('.md'))
    [item] = plan['facts']
    assert (item['previous_target'], item['target'], item['status']) == (OTHER, NOTES, before['status'])
    assert item['previous_archive_id'] == before['ark_id']
    after = world.fact('app.archive')
    assert done['applied'] and (after['target'], after['text'], after['status']) == (
        NOTES, before['text'], before['status'])
    wiki = world.service.config.wiki
    assert before['text'] in (wiki / NOTES).read_text() and before['text'] not in (wiki / OTHER).read_text()
    plan, _ = apply(world, facts=['app.archive'], to=FEATURE, status='backlog')
    assert (world.fact('app.archive')['target'], world.fact('app.archive')['status']) == (FEATURE, 'backlog')


def test_a_fact_moves_into_another_project(tmp_path, monkeypatch):
    for world in build_world(tmp_path, monkeypatch, other_project=True):
        apply(world, facts=['app.archive'], to=OPS)
        assert world.fact('app.archive')['target'] == OPS


def test_a_fact_move_names_what_stops_it(world):
    from kelmo.errors import KelmoError
    apply(world, facts=['app.export'], status='backlog')

    def refused(**kwargs):
        return ' '.join(world.service.mark_pages(reason='t', **kwargs)['refused'])
    assert 'not a work page' in refused(facts=['app.export'], to=NOTES)
    assert 'is not registered' in refused(facts=['app.export'], to='projects/app/absent.md')
    assert 'Nothing to change' in refused(facts=['app.export'], to=FEATURE)
    for wrong in (dict(targets=[FEATURE], to=NOTES), dict(facts=['app.export'], to=' ')):
        with pytest.raises(KelmoError) as error:
            world.service.mark_pages(reason='t', **wrong)
        assert error.value.code == 'E_INPUT'
    world.service.create('The notes cover imports.', project='app', selected=[NOTES])
    assert 'waits for the editor' in refused(facts=['app.archive'], to=NOTES)


def test_a_fact_whose_link_would_reach_another_page_does_not_move():
    from kelmo.wiki import links
    index = links.LinkIndex({'projects/a/notes.md': b'# A\n', 'projects/b/notes.md': b'# B\n',
                             'projects/a/plan.md': b'# Plan\n'})
    text = 'See [[notes]], [[plan]], [[projects/a/notes]] and [[notes|again]].'
    assert links.links_not_kept(index, text, 'projects/a/work.md', 'projects/b/work.md') == ['notes']
    assert links.links_not_kept(index, text, 'projects/a/work.md', 'projects/a/other.md') == []
    assert links.links_not_kept(index, 'See [[gone]].', 'projects/a/work.md', 'projects/b/work.md') == ['gone'], (
        'the publication counts a broken link on its new page as a new one')


def test_the_preview_of_a_move_refuses_such_a_link(world, monkeypatch):
    from kelmo.wiki import engine
    registry = world.registry()
    registry['facts']['app.archive']['text'] = 'See [[notes]].'
    monkeypatch.setattr(engine, 'load_registry', lambda _vault: registry)
    monkeypatch.setattr('kelmo.wiki.links.links_not_kept', lambda *_args: ['notes'])
    plan = world.service.mark_pages(facts=['app.archive'], to=NOTES, reason='t')
    assert ['[[notes]] would not reach its page' in text for text in plan['refused']] == [True]


def test_the_reviewed_plan_is_the_applied_one(world):
    from kelmo.errors import KelmoError
    plan = world.service.mark_pages(facts=['app.export'], status='backlog', reason='t')
    apply(world, facts=['app.export'], status='in-progress')
    with pytest.raises(KelmoError) as error:
        world.service.mark_pages(facts=['app.export'], status='backlog', reason='t', apply=True,
                                 plan_sha256=plan['plan_sha256'])
    assert error.value.code == 'E_CONFLICT'


def test_a_retry_finishes_from_the_captured_notes(world, monkeypatch):
    from kelmo.errors import KelmoError
    from kelmo.service import Service
    plan = world.service.mark_pages(facts=['app.export'], status='backlog', reason='t')
    real = Service.propose_archived_note

    def crash(self, *args, **kwargs):
        raise KelmoError('E_BUSY', 'synthetic crash before publication')
    monkeypatch.setattr(Service, 'propose_archived_note', crash)
    with pytest.raises(KelmoError):
        world.service.mark_pages(facts=['app.export'], status='backlog', reason='t', apply=True,
                                 plan_sha256=plan['plan_sha256'])
    monkeypatch.setattr(Service, 'propose_archived_note', real)
    done = world.service.mark_pages(facts=['app.export'], status='backlog', reason='t', apply=True,
                                    plan_sha256=plan['plan_sha256'])
    assert done['applied'] and world.fact('app.export')['status'] == 'backlog'
    again = world.service.mark_pages(facts=['app.export'], status='backlog', reason='t', apply=True,
                                     plan_sha256=plan['plan_sha256'])
    assert again['applied'], 'a replay of a finished plan answers applied'


def test_a_retry_after_a_lost_second_note_recaptures_it_from_the_reviewed_plan(world, monkeypatch):
    from kelmo.errors import KelmoError
    from kelmo.service import Service
    from kelmo.wiki import marking
    monkeypatch.setattr(marking, 'FACT_LIMIT', 1)
    keys = ['app.archive', 'app.export']
    plan = world.service.mark_pages(facts=keys, status='retired', reason='t')
    assert len(plan['chunks']) == 2
    real = Service.capture

    def lose_second(self, text, name, **kwargs):
        if name.endswith('-1.md'):
            raise KelmoError('E_BUSY', 'synthetic crash before the second note')
        return real(self, text, name, **kwargs)
    monkeypatch.setattr(Service, 'capture', lose_second)
    with pytest.raises(KelmoError):
        world.service.mark_pages(facts=keys, status='retired', reason='t', apply=True,
                                 plan_sha256=plan['plan_sha256'])
    assert all(world.fact(key)['status'] != 'retired' for key in keys), 'nothing publishes before every note'
    monkeypatch.setattr(Service, 'capture', real)
    done = world.service.mark_pages(facts=keys, status='retired', reason='t', apply=True,
                                    plan_sha256=plan['plan_sha256'])
    assert done['chunks'] == 2 and all(world.fact(key)['status'] == 'retired' for key in keys)


def test_chunks_respect_the_editor_limits():
    from kelmo.wiki import marking
    facts = [{'fact_key': f'app.f{i:03d}', 'target': 'projects/app/feature.md'} for i in range(75)]
    page_changes = [{'target': f'projects/app/p{i}.md'} for i in range(12)]
    chunks = marking.chunks(facts, page_changes)
    assert [len(c['facts']) for c in chunks] == [30, 30, 15] and [len(c['pages']) for c in chunks] == [10, 2, 0]


def test_unlinked_keeps_labels_and_last_segments():
    from kelmo.wiki import marking
    text = 'See [[backlog/old|the old plan]] and [[backlog/other-thing#Status]] here.'
    spans = [(4, 32, 'backlog/old', True, set()), (37, 67, 'backlog/other-thing', True, set())]
    assert marking.unlinked(text, spans) == 'See the old plan and other-thing here.'


def test_unlink_plans_a_rewrite_and_reports_ready_and_blocked_paths(world, monkeypatch):
    from test_editor_scoping import DRAFT
    from kelmo.wiki import links
    fact = world.fact('app.export')
    text = fact['text']

    def found(wiki_root, targets, facts):
        assert targets == [DRAFT]
        return {'app.export': [(0, 0, 'draft', True, {DRAFT})]}
    monkeypatch.setattr(links, 'fact_links', found)
    monkeypatch.setattr('kelmo.wiki.marking.unlinked', lambda value, spans: value + ' (unlinked)')
    plan = world.service.mark_pages(unlink=[DRAFT], reason='t')
    assert plan['ready_for_remove'] == [DRAFT] and plan['facts'][0]['text'] == text + ' (unlinked)'

    monkeypatch.setattr(links, 'inbound', lambda root, targets, registry, contents: {
        'managed': [], 'hand_written': [('projects/app/notes.md', 3, 'draft')]})
    plan = world.service.mark_pages(unlink=[DRAFT], reason='t')
    assert plan['ready_for_remove'] == []
    assert plan['ready_with_dangling_links'] == {DRAFT: [['projects/app/notes.md', 3, 'draft']]}

    def ambiguous(wiki_root, targets, facts):
        return {'app.export': [(0, 0, 'draft', False, {DRAFT})]}
    monkeypatch.setattr(links, 'fact_links', ambiguous)
    plan = world.service.mark_pages(unlink=[DRAFT], reason='t')
    assert plan['ready_for_remove'] == [] and plan['blocked'] and plan['refused']


def test_fact_links_resolves_from_the_page_and_its_index_page(tmp_path):
    from kelmo.wiki import links
    for path, text in {'projects/p/backlog/old.md': '# Old\n', 'projects/q/old.md': '# Other old\n',
                       'projects/p/work.md': '# Work\n'}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    facts = {'p.one': {'target': 'projects/p/work.md', 'text': 'See [[backlog/old]] now.'},
             'p.two': {'target': 'projects/p/work.md', 'text': 'Also [[old]].'}}
    found = links.fact_links(tmp_path, ['projects/p/backlog/old.md'], facts)
    assert found['p.one'][0][3] is True, 'an exact contextual link is the sole target'
    assert found['p.two'][0][3] is False, 'a bare slug that also names another page is ambiguous'


def test_a_link_in_a_code_span_is_found_and_unlinked_because_remove_counts_it(tmp_path):
    from kelmo.wiki import links, marking
    (tmp_path / 'projects/p/backlog').mkdir(parents=True)
    (tmp_path / 'projects/p/backlog/old.md').write_text('# Old\n')
    (tmp_path / 'projects/p/work.md').write_text('<!-- kb -->\nRun `see [[backlog/old]]` first.\n<!-- /kb -->\n')
    text = 'Run `see [[backlog/old]]` first.'
    found = links.fact_links(tmp_path, ['projects/p/backlog/old.md'],
                             {'p.one': {'target': 'projects/p/work.md', 'text': text}})
    assert links.inbound(tmp_path, ['projects/p/backlog/old.md'])['managed'], 'remove refuses on this link'
    assert marking.unlinked(text, found['p.one']) == 'Run `see old` first.'
