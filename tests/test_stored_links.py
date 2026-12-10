"""A fact change may keep the wikilinks its stored text already has, never add one (editor.normalize)."""
import pytest

from test_dreaming_batched import fact_change, fact_entry, page_entry, registry_with

STORED = 'Exports run nightly, see [[backlog/old-plan]] and [[runbook]].'


def changed(text=STORED, status='active'):
    from kelmo.editor import normalize
    registry = registry_with(facts=[fact_entry(text=STORED)], pages=page_entry())
    item = dict(fact_change(text=text), status=status)
    check = {'fact_key': 'app.notes-scope',
             'verified_match': {'result': 'existing', 'fact_key': 'app.notes-scope', 'revision': 'b' * 64}}
    return normalize({'facts': [item], 'fact_checks': [check]}, ['projects/app/notes.md'], registry,
                     rule_change=False, project='app')


def test_a_status_change_of_a_linked_fact_passes():
    delta, _ = changed(status='shipped')
    assert delta['facts'][0]['status'] == 'shipped'


def test_dropping_one_of_two_stored_links_passes():
    delta, _ = changed(text='Exports run nightly, see old-plan and [[runbook]].')
    assert delta['facts'][0]['text'].endswith('[[runbook]].')


@pytest.mark.parametrize('text', [
    'Exports run nightly, see [[backlog/old-plan]], [[runbook]] and [[other-page]].',
    'Exports run nightly, see [[runbook]] and [[runbook]] and [[backlog/old-plan]].',
])
def test_a_new_or_repeated_link_is_refused(text):
    from kelmo.editor import ProposalError
    with pytest.raises(ProposalError, match='page link'):
        changed(text=text)


def test_a_stored_code_span_does_not_license_a_link():
    from kelmo.editor import ProposalError, normalize
    registry = registry_with(facts=[fact_entry(text='Write `[[runbook]]` to link it.')], pages=page_entry())
    check = {'fact_key': 'app.notes-scope',
             'verified_match': {'result': 'existing', 'fact_key': 'app.notes-scope', 'revision': 'b' * 64}}
    with pytest.raises(ProposalError, match='page link'):
        normalize({'facts': [fact_change(text='Write [[runbook]] to link it.')], 'fact_checks': [check]},
                  ['projects/app/notes.md'], registry, rule_change=False, project='app')
