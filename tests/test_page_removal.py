"""Removal of wiki files through the one publisher, so the generation stays readable."""
import pytest

from test_editor_scoping import DRAFT, FEATURE, HUB, REVIEW, build_world


@pytest.fixture
def world(tmp_path, monkeypatch):
    yield from build_world(tmp_path, monkeypatch)


def remove(world, targets, **accepted):
    plan = world.service.remove_pages(targets, **accepted)
    assert 'plan_sha256' in plan, plan
    return world.service.remove_pages(targets, apply=True, plan_sha256=plan['plan_sha256'], **accepted)


def commit_by_hand(world, files):
    from kelmo.wiki import engine
    for name, text in files.items():
        (world.service.config.wiki / name).write_text(text)
        engine.git(world.root, 'add', '--', 'knowledge/wiki/' + name)
    engine.git(world.root, 'commit', '-q', '-m', 'docs: Add hand-written pages')


def test_an_unregistered_file_leaves_in_one_publication_and_reads_keep_working(world):
    from kelmo.config import Config
    from kelmo.wiki import engine, pages
    wiki = world.service.config.wiki
    registry = world.registry()
    before = pages.KnowledgeReader(Config.load(world.root)).generation().publication_id
    # The whole file is hand-written text, so its loss is accepted by name.
    refused = world.service.remove_pages([DRAFT])
    assert 'plan_sha256' not in refused and '--accept-text-loss' in refused['refused'][0]['message']

    plan = world.service.remove_pages([DRAFT], accept_text_loss=True)
    assert plan['text'][DRAFT] == (wiki / DRAFT).read_text()[:2000] and plan['accepted_loss']
    assert plan['apply_command'] == ('kelmo remove ' + DRAFT + ' --accept-text-loss --apply --plan-sha256 '
                                     + plan['plan_sha256'])
    applied = world.service.remove_pages([DRAFT], apply=True, plan_sha256=plan['plan_sha256'], accept_text_loss=True)

    assert applied['applied'] is True and not (wiki / DRAFT).exists()
    assert world.registry() == registry
    assert engine.git(world.root, 'status', '--porcelain') == ''
    assert applied['commit'] == engine.git(world.root, 'rev-parse', 'HEAD')
    message = engine.git(world.root, 'log', '-1', '--format=%B')
    assert message.startswith('chore(knowledge): Remove ' + DRAFT + '\n')
    assert 'Removed file ' + DRAFT in message and 'Kelmo-Removal-Plan: ' + plan['plan_sha256'] in message
    changed = engine.git(world.root, 'show', '--name-only', '--format=', 'HEAD').splitlines()
    assert 'knowledge/wiki/' + DRAFT in changed
    assert not [path for path in changed if path.startswith('knowledge/wiki/') and not path.endswith(DRAFT)]
    # The manifest describes the tree without the file: every reader accepts the new generation.
    assert pages.KnowledgeReader(Config.load(world.root)).generation().publication_id == before + 1
    # Sent again after a lost answer, the same plan answers as done, with the commit that did it.
    again = world.service.remove_pages([DRAFT], apply=True, plan_sha256=plan['plan_sha256'], accept_text_loss=True)
    assert again == {'applied': True, 'already_applied': True, 'commit': applied['commit'],
                     'plan_sha256': plan['plan_sha256']}
    # A path with no file was never a plan: it reads as a mistyped name, not as a removal.
    assert world.service.remove_pages([DRAFT], accept_text_loss=True)['refused'][0]['code'] == 'E_NOT_FOUND'


def test_an_empty_registered_page_leaves_and_its_path_stays_reserved(world):
    from kelmo.config import Config
    from kelmo.errors import KelmoError
    from kelmo.wiki import engine, pages
    wiki = world.service.config.wiki
    before = world.registry()

    plan = world.service.remove_pages([REVIEW])
    assert plan['accepted_loss'] == [] and plan['apply_on_server_host'] is False
    applied = world.service.remove_pages([REVIEW], apply=True, plan_sha256=plan['plan_sha256'])

    after = world.registry()
    assert applied['applied'] is True and REVIEW not in after['pages'] and not (wiki / REVIEW).exists()
    # No fact and no narrative left with the page.
    assert after['facts'] == before['facts'] and after['narratives'] == before['narratives']
    # The path is reserved for good by a tombstone, and by a redirect that earlier versions read.
    stone = after['compatibility']['removed'][REVIEW]
    assert (stone['page_id'], stone['project'], stone['plan_sha256']) == (
        before['pages'][REVIEW]['page_id'], 'app', plan['plan_sha256'])
    assert stone['removed_at'] and after['redirects'] == {REVIEW: before['pages'][HUB]['page_id']}
    assert pages.KnowledgeReader(Config.load(world.root)).generation().publication_id
    assert engine.git(world.root, 'status', '--porcelain') == ''
    # A note that names the removed page is refused; it is never written against the project map unasked.
    with pytest.raises(KelmoError, match='was removed on') as refused:
        world.service.create('The review covers the export cutover.', project='app', selected=[REVIEW])
    assert refused.value.code == 'E_INPUT'
    # Named again, the page is reported as already removed and nothing is left to do.
    later = world.service.remove_pages([REVIEW])
    assert later['already_removed'] == [REVIEW] and later['pages'] == []
    assert world.service.remove_pages([REVIEW], apply=True, plan_sha256=later['plan_sha256'])['applied'] is False


def test_a_registered_page_with_hand_written_text_leaves_only_when_the_loss_is_accepted(world):
    wiki = world.service.config.wiki
    world.service.register([DRAFT], apply=True)
    refused = world.service.remove_pages([DRAFT])
    assert refused['refused'][0]['code'] == 'E_INPUT' and 'hand-written text' in refused['refused'][0]['message']
    assert (wiki / DRAFT).is_file() and DRAFT in world.registry()['pages']
    plan = world.service.remove_pages([DRAFT], accept_text_loss=True)
    # The reviewer reads the text that goes, not only its size.
    assert plan['text'][DRAFT] and plan['items'][DRAFT]['text_bytes'] == len(plan['text'][DRAFT].encode())
    assert remove(world, [DRAFT], accept_text_loss=True)['applied'] is True
    assert DRAFT not in world.registry()['pages'] and not (wiki / DRAFT).exists()


def test_an_empty_feature_page_passes_the_ownership_guard_only_by_the_exact_transform(world):
    from kelmo.wiki import engine
    previous = world.registry()
    stub = 'projects/app/stub.md'
    entry = dict(previous['pages'][FEATURE], page_id='app-stub', feature_id='app-stub', title='Stub',
                 links=['app'], previous_revision=None)
    entry['revision'] = engine.entity_revision(entry)
    previous['pages'][stub] = entry
    hub = previous['pages'][HUB]
    hub['links'] = [*hub['links'], 'app-stub']
    hub['revision'] = engine.entity_revision(hub)
    engine.validate_registry(previous)
    stamp = {'removed_at': '2026-01-01T00:00:00+00:00', 'plan_sha256': 'a' * 64}

    result = engine.apply_page_removals(previous, [stub], stamp)

    assert stub not in result['pages'] and 'app-stub' not in result['pages'][HUB]['links']
    assert result['redirects'][stub] == 'app' and result['compatibility']['removed'][stub]['page_id'] == 'app-stub'
    ops = {'pages': [stub], 'stamp': stamp}
    assert engine._preserve_v3(previous, result, world.root, None, page_ops=ops) == result
    # The same registry handed over as another removal, or under another plan, is refused.
    for other in ({'pages': [], 'stamp': stamp}, {'pages': [stub], 'stamp': dict(stamp, plan_sha256='b' * 64)}):
        with pytest.raises(engine.OwnershipConflict, match='exact page transform'):
            engine._preserve_v3(previous, result, world.root, None, page_ops=other)
    # The reserved path never becomes a page again.
    assert stub in engine.removed_paths(result)
    again = dict(result, pages=dict(result['pages'], **{stub: entry}))
    with pytest.raises(ValueError, match='invalid removed pages'):
        engine.validate_registry(again)


def test_a_page_of_the_controller_enrollment_is_not_removed(world, monkeypatch):
    """Its removal would leave the enrollment naming a page that is gone."""
    assert 'refused' not in world.service.remove_pages([REVIEW])
    subject = world.registry()['pages'][REVIEW]['page_id']
    monkeypatch.setattr(world.service, '_enrolled_subjects', lambda: {subject: 'feature'})
    [refused] = world.service.remove_pages([REVIEW])['refused']
    assert refused['target'] == REVIEW and 'enrolled feature' in refused['message']


def test_the_service_applies_only_the_plan_that_was_reviewed(world):
    from kelmo.errors import KelmoError
    from kelmo.wiki import engine
    wiki = world.service.config.wiki
    head = engine.git(world.root, 'rev-parse', 'HEAD')
    preview = world.service.remove_pages([DRAFT[:-3], REVIEW], accept_text_loss=True)
    assert preview['applied'] is False and engine.git(world.root, 'rev-parse', 'HEAD') == head
    assert (preview['files'], preview['pages']) == ([DRAFT], [REVIEW])
    assert preview['items'][DRAFT]['kind'] == 'file' and preview['items'][REVIEW]['redirect'] == 'app'
    # The hash and the word go together; one without the other writes nothing.
    for half in ({'apply': True}, {'plan_sha256': preview['plan_sha256']}):
        with pytest.raises(KelmoError, match='both --apply and --plan-sha256') as refused:
            world.service.remove_pages([DRAFT, REVIEW], accept_text_loss=True, **half)
        assert refused.value.code == 'E_INPUT'
    # Another plan's hash publishes nothing, and neither does this plan under other flags.
    with pytest.raises(KelmoError, match='plan changed') as refused:
        world.service.remove_pages([DRAFT, REVIEW], apply=True, plan_sha256='0' * 64, accept_text_loss=True)
    assert refused.value.code == 'E_CONFLICT' and (wiki / DRAFT).is_file()
    with pytest.raises(KelmoError, match='plan changed'):
        world.service.remove_pages([DRAFT, REVIEW], apply=True, plan_sha256=preview['plan_sha256'],
                                   accept_text_loss=True, accept_dangling_links=True)
    # One of the pages left in another publication after the review: the reviewed plan no longer applies.
    assert remove(world, [REVIEW])['applied'] is True
    with pytest.raises(KelmoError, match='plan changed'):
        world.service.remove_pages([DRAFT, REVIEW], apply=True, plan_sha256=preview['plan_sha256'],
                                   accept_text_loss=True)
    assert (wiki / DRAFT).is_file()


def test_links_to_a_removed_page_refuse_unless_the_caller_accepts_them(world, monkeypatch):
    from kelmo.wiki import links
    rows = [('projects/app/feature.md', 3, 'draft.md'), ('projects/app/feature.md', 3, 'projects/app/draft')]
    monkeypatch.setattr(links, 'inbound', lambda wiki, names, registry=None: {
        'managed': [], 'hand_written': list(rows) if DRAFT in names else []})
    refused = world.service.remove_pages([DRAFT], accept_text_loss=True)
    assert 'plan_sha256' not in refused and len(refused['refused']) == 2
    assert all(row['code'] == 'E_INPUT' and 'projects/app/feature.md:3' in row['message']
               and '--accept-dangling-links' in row['message'] for row in refused['refused'])
    accepted = world.service.remove_pages([DRAFT], accept_text_loss=True, accept_dangling_links=True)
    assert 'plan_sha256' in accepted, accepted.get('refused')
    assert accepted['dangling_links'] == [list(row) for row in rows]
    assert '2 links left dangling' in accepted['accepted_loss']
    # A link that appears after the review changes the plan: the reviewed hash no longer applies.
    rows.append(('projects/app/app.md', 9, 'draft'))
    later = world.service.remove_pages([DRAFT], accept_text_loss=True, accept_dangling_links=True)
    assert len(later['dangling_links']) == 3 and later['plan_sha256'] != accepted['plan_sha256']
    # A link from a registered fact is never accepted: the fact changes through a note first.
    monkeypatch.setattr(links, 'inbound', lambda wiki, names, registry=None: {
        'managed': [('projects/app/feature.md', 12, 'draft')], 'hand_written': []})
    managed = world.service.remove_pages([DRAFT], accept_text_loss=True, accept_dangling_links=True)['refused']
    assert len(managed) == 1 and 'registered fact links' in managed[0]['message']


def test_a_link_is_counted_on_every_line_and_beside_a_page_with_broken_metadata(world):
    from kelmo.wiki import links
    wiki = world.service.config.wiki
    commit_by_hand(world, {
        'projects/app/broken.md': '---\ntitle: [unclosed\n---\n# Broken\n\nIt points at [[draft]] too.\n',
        'projects/app/pointer.md': '# Pointer\n\nSee [[draft]] and [the draft](draft.md).\n\n'
                                   '<!-- kb -->\n- A fact names [[draft]].\n<!-- /kb -->\n\nOnce more: [[draft]].\n'})
    contents = {path.relative_to(wiki).as_posix(): path.read_bytes() for path in wiki.glob('**/*.md')}
    assert links.LinkIndex(contents).metadata_errors
    found = links.inbound(wiki, [DRAFT], world.registry())
    # The short name cannot be resolved while a page has broken metadata; it still counts, on each line,
    # and the same name inside a fact is the fact's link, not hand-written text.
    assert found['hand_written'] == [('projects/app/broken.md', 6, 'draft'), ('projects/app/pointer.md', 3, 'draft'),
                                     ('projects/app/pointer.md', 3, 'draft.md'),
                                     ('projects/app/pointer.md', 9, 'draft')]
    assert found['managed'] == [('projects/app/pointer.md', 6, 'draft')]
    # A page that leaves together with its target is not an inbound link.
    assert links.inbound(wiki, [DRAFT, 'projects/app/pointer.md', 'projects/app/broken.md'], world.registry()) == {
        'managed': [], 'hand_written': []}


def test_a_page_that_a_waiting_note_selected_stays_until_the_note_is_published(world):
    world.service.create('The review covers the export cutover.', project='app', selected=[REVIEW])
    refused = world.service.remove_pages([REVIEW])['refused']
    assert [(row['target'], row['code']) for row in refused] == [(REVIEW, 'E_CONFLICT')]
    assert 'waiting note selects' in refused[0]['message']


def test_a_page_selected_for_hot_stays_until_the_selection_is_taken_out():
    from types import SimpleNamespace
    from kelmo.errors import KelmoError
    from kelmo.wiki import engine
    selection = {'pages': ['notes/global.md'], 'projects': {'app': {'pages': [DRAFT]}}}
    for target in ('notes/global.md', DRAFT):
        with pytest.raises(KelmoError, match='selected for HOT') as refused:
            engine._refuse_hot_selection(SimpleNamespace(hot=selection), target)
        assert refused.value.code == 'E_INPUT'
    engine._refuse_hot_selection(SimpleNamespace(hot=selection), REVIEW)
    engine._refuse_hot_selection(SimpleNamespace(hot=None), DRAFT)


def test_the_cli_previews_then_removes(world, capsys):
    import json
    from kelmo.cli import call
    root = str(world.root)
    assert call(['remove', DRAFT, '--accept-text-loss', '--vault', root, '--json']) == 0
    plan = json.loads(capsys.readouterr().out)['result']
    assert plan['applied'] is False and plan['files'] == [DRAFT]
    # --apply is a plain switch here as everywhere; alone it is an error, not a preview.
    assert call(['remove', DRAFT, '--accept-text-loss', '--vault', root, '--apply', '--json']) != 0
    capsys.readouterr()
    assert (world.service.config.wiki / DRAFT).is_file()
    assert call(['remove', DRAFT, '--accept-text-loss', '--vault', root, '--apply', '--plan-sha256',
                 plan['plan_sha256'], '--json']) == 0
    assert json.loads(capsys.readouterr().out)['result']['applied'] is True
    assert not (world.service.config.wiki / DRAFT).exists()


def test_the_removed_text_is_archived_first_and_a_shared_client_may_apply_that(world, monkeypatch):
    from kelmo.errors import KelmoError
    from kelmo.server import ClientSession, ServerProfile
    from kelmo.wiki import engine
    wiki = world.service.config.wiki
    text = (wiki / DRAFT).read_text()
    plan = world.service.remove_pages([DRAFT, REVIEW], archive_text=True)
    assert plan['accepted_loss'] == [] and plan['apply_on_server_host'] is False
    assert '--archive-text' in plan['apply_command']
    with pytest.raises(KelmoError):
        world.service.remove_pages([DRAFT], archive_text=True, accept_text_loss=True)
    profile = ServerProfile(world.bindings, world.contexts(), {}, {}, False, 'in-process')
    body = {'targets': [DRAFT, REVIEW], 'archive_text': True, 'plan_sha256': plan['plan_sha256']}
    with ClientSession(world.root, profile, 'requester') as session:
        def cut(*args, **kwargs):
            raise KelmoError('E_IO', 'synthetic cut after the text was archived')
        with monkeypatch.context() as patched:
            patched.setattr(engine, 'remove_pages', cut)
            with pytest.raises(KelmoError, match='synthetic cut'):
                session._dispatch('remove', body, 'remove-1')
        assert (wiki / DRAFT).is_file()
        written = session._dispatch('remove', body, 'remove-2')
        assert written['ok'], written
    # The empty page had no text to keep; the retry archived nothing twice.
    [(target, archive_id)] = written['result']['archived'].items()
    assert target == DRAFT and not (wiki / DRAFT).exists() and not (wiki / REVIEW).exists()
    record = world.service.show(archive_id)
    assert record['content'].endswith('# Removed from the wiki: ' + DRAFT + '\n\n' + text)
    assert record['project'] == 'app' and 'archived)' in engine.git(world.root, 'log', '-1', '--format=%B')
    noted = [row for row in world.service.list(limit=100)['items'] if 'Removed from the wiki' in row['content']]
    assert len(noted) == 1


def test_the_header_a_registered_page_came_with_is_archived_with_its_text(world):
    from kelmo.wiki import engine
    path = world.service.config.wiki / REVIEW
    path.write_text('---\ntitle: Old review\ntags: [exports]\n---\nKept by hand.\n')
    item = {'kind': 'page', 'text_bytes': 13}
    note = engine.removal_notes(world.root, {'items': {REVIEW: item}})[REVIEW]
    assert note.endswith('\n\n---\ntitle: Old review\ntags: [exports]\n---\nKept by hand.')


def test_a_file_the_archive_cannot_keep_as_text_is_refused(world):
    from kelmo.wiki import engine
    path = world.service.config.wiki / DRAFT
    path.write_bytes(b'\xff\xfe not text')
    engine.git(world.root, 'commit', '-qam', 'binary')
    [refused] = world.service.remove_pages([DRAFT], archive_text=True)['refused']
    assert 'not UTF-8' in refused['message']


def test_a_shared_client_applies_only_a_plan_without_loss_and_only_as_requester(world):
    from kelmo.errors import KelmoError
    from kelmo.server import ClientSession, ServerProfile
    wiki = world.service.config.wiki
    profile = ServerProfile(world.bindings, world.contexts(), {}, {}, False, 'in-process')
    with ClientSession(world.root, profile, 'editor') as session:
        # Any enrolled client reads the plan; it cannot apply it.
        preview = session._dispatch('remove_preview', {'targets': [REVIEW]}, None)
        assert preview['ok'] and preview['result']['pages'] == [REVIEW]
        written = session._dispatch('remove', {'targets': [REVIEW],
                                               'plan_sha256': preview['result']['plan_sha256']}, 'editor-1')
        assert not written['ok'] and written['error']['code'] == 'E_ORIGIN'
        with pytest.raises(KelmoError):
            session._dispatch('remove', {'targets': [REVIEW]}, 'editor-2')
    assert (wiki / REVIEW).is_file()
    with ClientSession(world.root, profile, 'requester') as session:
        # A plan that accepts a loss is applied on the server host, by the command the refusal names.
        lossy = {'targets': [DRAFT], 'accept_text_loss': True}
        plan = session._dispatch('remove_preview', lossy, None)['result']
        assert plan['apply_on_server_host'] is True
        written = session._dispatch('remove', dict(lossy, plan_sha256=plan['plan_sha256']), 'requester-1')
        assert not written['ok'] and written['error']['code'] == 'E_ORIGIN'
        assert plan['apply_command'] in written['error']['message'] and (wiki / DRAFT).is_file()
        # A plan without loss goes through.
        body = {'targets': [REVIEW], 'plan_sha256': preview['result']['plan_sha256']}
        written = session._dispatch('remove', body, 'requester-2')
        assert written['ok'] and written['result']['applied'] is True and not (wiki / REVIEW).exists()
        # Sent again under a new key, as after a lost answer, it answers as done.
        again = session._dispatch('remove', body, 'requester-3')
        assert again['ok'] and again['result']['already_applied'] is True
    # On the host the same lossy plan applies.
    done = world.service.remove_pages([DRAFT], apply=True, plan_sha256=plan['plan_sha256'], accept_text_loss=True)
    assert done['applied'] is True and not (wiki / DRAFT).exists()


def test_the_preview_names_every_refusal_at_once(world):
    from kelmo.wiki import engine
    wiki = world.service.config.wiki
    head = engine.git(world.root, 'rev-parse', 'HEAD')
    untracked = wiki / 'projects/app/untracked.md'
    untracked.write_text('# Untracked\n')
    targets = [FEATURE, HUB, 'person.md', 'projects/app/Missing Page.md', 'log.md', 'projects/app/untracked.md',
               'projects/app/never-there.md']
    refused = world.service.remove_pages(targets, accept_text_loss=True)['refused']
    assert [row['target'] for row in refused] == targets
    for row, words in zip(refused, ('holds 1 facts', 'project map', 'person page', 'wiki path', 'control file',
                                    'never committed', 'No wiki file exists')):
        assert words in row['message'], row
    untracked.unlink()
    # An edited file is uncommitted knowledge: the preview says so, as the apply would, and the edit stays.
    path = wiki / DRAFT
    path.write_text(path.read_text() + 'An uncommitted edit.\n')
    dirty = world.service.remove_pages([DRAFT], accept_text_loss=True)
    assert 'plan_sha256' not in dirty and dirty['refused'][0]['target'] is None
    assert path.read_text().endswith('An uncommitted edit.\n')
    assert engine.git(world.root, 'rev-parse', 'HEAD') == head
