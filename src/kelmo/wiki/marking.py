"""`kelmo mark`: page status, page priority, a fact's page and its links changed by command, without a model.

The plan names every fact and page change with the revision it expects, cut into chunks the editor accepts
in one declared proposal. Facts the editor would refuse are skipped and listed, never half-changed.
"""
import json

from . import engine, links, pages

FACT_LIMIT = 30   # fact changes per declared proposal (engine.validate_changes)
PAGE_LIMIT = 10   # page changes per declared proposal (editor LIMITS['pages'])
NOTE_FENCE = 'kelmo-mark'
TRAILER = 'Kelmo-Mark-Plan: '


def unlinked(text, spans):
    """`text` with the given wikilink spans replaced by their label, or by the link's last path segment."""
    parts, last = [], 0
    for start, end, name, *_ in sorted(spans):
        inner = text[start + 2:end - 2]
        label = inner.split('|', 1)[1].strip() if '|' in inner else name.split('#', 1)[0].rsplit('/', 1)[-1]
        parts += [text[last:start], label]
        last = end
    return ''.join(parts) + text[last:]


def mark_plan(vault, wiki_root, *, targets=(), facts=(), status=None, to=None, priority=None, unlink=(), reason='',
              waiting=()):
    """The reviewed plan of one `kelmo mark` call, or its refusals; nothing is written."""
    from ..editor import _guarded
    registry = engine.load_registry(vault)
    person = engine.person_targets(registry)
    registered, known = registry['pages'], registry['facts']
    refused, skipped, wanted, page_changes = [], [], {}, []
    value = '' if priority == 'none' else priority
    if priority is not None and (priority == '' or value not in pages.PRIORITIES):
        refused.append('Priority must be H1, H2, H3 or none.')
    held = {target for _, selected in waiting for target in selected}

    def page_of(target):
        if target not in registered:
            refused.append(f'Page {target} is not registered.')
        elif target in held:
            refused.append(f'Page {target} is selected by a note that waits for the editor; mark it after that note.')
        else:
            return registered[target]
        return None

    def want(key, fact, new_status, text=None, target=None):
        text, target = fact['text'] if text is None else text, target or fact['target']
        if new_status == fact['status'] and text == fact['text'] and target == fact['target']:
            return
        if _guarded(fact, person):
            skipped.append(f'Fact {key} is a protected rule or a person fact; change it with a rule-change note.')
        elif fact.get('evidence_resolution') != 'exact':
            skipped.append(f'Fact {key} has unresolved evidence; change it with a note.')
        elif ((new_status != fact['status'] or target != fact['target']) and new_status in engine.OPEN_STATUSES
              and registered.get(target, {}).get('kind') != 'work'):
            refused.append(f'Page {target} is not a work page; fact {key} cannot be {new_status} there.')
        else:
            wanted[key] = {'fact_key': key, 'target': target, 'text': text, 'status': new_status,
                           'expected_revision': fact['revision'], 'replaces': [], 'previous_status': fact['status'],
                           'previous_archive_id': fact['ark_id'],
                           **({'previous_target': fact['target']} if target != fact['target'] else {})}

    for target in targets:
        entry = page_of(target)
        if entry is None:
            continue
        if entry['kind'] != 'work':
            refused.append(f'Page {target} is not a work page.')
            continue
        if status is not None:
            for key, fact in known.items():
                if fact['target'] == target and fact['status'] in engine.OPEN_STATUSES:
                    want(key, fact, status)
        if priority is not None and value != entry['priority']:
            if target in person:
                skipped.append(f'Page {target} is a person page; its entry changes with a rule-change note.')
            else:
                page_changes.append({'target': target, 'expected_revision': entry['revision'],
                                     'priority': value, 'previous_priority': entry['priority']})
    if to is not None and page_of(to) is not None and to in person:
        refused.append(f'Page {to} is a person page; a fact reaches it only through a rule-change note.')
    for key in facts:
        fact = known.get(key)
        if fact is None:
            refused.append(f'Fact {key} is not registered.')
        elif page_of(fact['target']) is not None:
            want(key, fact, status or fact['status'], target=to)
    moved = [key for key, item in wanted.items() if 'previous_target' in item and '[[' in item['text']]
    if moved:
        index = links.LinkIndex(links.snapshot(wiki_root))
        for key in moved:
            try:
                names = links.links_not_kept(index, known[key]['text'], known[key]['target'], to)
            except ValueError as error:
                refused.append(f'Links cannot be resolved: {error}')
                break
            refused += [f'Fact {key}: [[{name}]] would not reach its page from {to}; give the link its full path first.'
                        for name in names]
    blocked, ready, dangling = {}, [], {}
    if unlink:
        for path in unlink:
            if path in registered:
                refused.append(f'{path} is a registered page; --unlink takes unregistered files only.')
            elif not (wiki_root / path).is_file():
                refused.append(f'{path} is not a file of the wiki.')
        if not refused:
            try:
                found = links.fact_links(wiki_root, unlink, known)
            except ValueError as error:
                refused.append(f'Links cannot be resolved: {error}')
                found = {}
            stays = set()  # paths a link keeps pointing at after this plan
            for key, spans in sorted(found.items()):
                sole = [span for span in spans if span[3]]
                for span in spans:
                    if not span[3]:
                        blocked.setdefault(key, f'Fact {key}: [[{span[2]}]] is ambiguous and stays linked.')
                        stays |= span[4]
                if sole:
                    before = len(skipped)
                    want(key, known[key], known[key]['status'], unlinked(known[key]['text'], sole))
                    if len(skipped) > before:
                        blocked[key] = skipped.pop()
                        stays |= set().union(*(span[4] for span in sole))
                    elif key in wanted and not wanted[key]['text'].strip():
                        refused.append(f'Fact {key} would be left with no text.')
            # A path no fact links to any more is ready, unless hand-written text still links to it: then
            # `kelmo remove` needs --accept-dangling-links, and the links are listed here first.
            contents = links.snapshot(wiki_root)
            for path in unlink:
                if path in stays:
                    continue
                hand = links.inbound(wiki_root, [path], registry, contents)['hand_written']
                if hand:
                    dangling[path] = [list(row) for row in hand]
                else:
                    ready.append(path)
    if not refused and not wanted and not page_changes:
        refused.append('Nothing to change: every named fact and page already has what was asked.')
    result = {'facts': sorted(wanted.values(), key=lambda item: item['fact_key']), 'pages': page_changes,
              'skipped': skipped, 'blocked': sorted(blocked.values()), 'ready_for_remove': ready,
              'ready_with_dangling_links': dangling, 'refused': refused}
    if refused:
        return result
    result['chunks'] = chunks(result['facts'], page_changes)
    result['plan_sha256'] = engine.digest(engine.encoded({'verb': 'mark', 'reason': reason,
                                                         'chunks': result['chunks']}))
    return result


def chunks(facts, page_changes):
    """Chunks of one project each, at most FACT_LIMIT facts and PAGE_LIMIT page changes."""
    by_project = {}
    for item in facts:
        by_project.setdefault(pages.project_of(item['target']), {'facts': [], 'pages': []})['facts'].append(item)
    for item in page_changes:
        by_project.setdefault(pages.project_of(item['target']), {'facts': [], 'pages': []})['pages'].append(item)
    out = []
    for project, items in sorted(by_project.items()):
        fact_groups = [items['facts'][i:i + FACT_LIMIT] for i in range(0, len(items['facts']), FACT_LIMIT)]
        page_groups = [items['pages'][i:i + PAGE_LIMIT] for i in range(0, len(items['pages']), PAGE_LIMIT)]
        for index in range(max(len(fact_groups), len(page_groups))):
            out.append({'project': project,
                        'facts': fact_groups[index] if index < len(fact_groups) else [],
                        'pages': page_groups[index] if index < len(page_groups) else []})
    return out


def note(reason, plan_sha256, index, count, chunk):
    """The evidence note of one chunk: why, which plan, and the exact changes with the prior values."""
    held = {'index': index, 'count': count, 'chunk': chunk}
    return '\n'.join([f'# Mark, chunk {index + 1} of {count}', '', 'Reason: ' + ' '.join(reason.split()), '',
                      TRAILER + plan_sha256, '', '```' + NOTE_FENCE,
                      json.dumps(held, indent=1, ensure_ascii=False), '```', ''])


def chunk_of(text):
    """{index, count, chunk} as an evidence note holds them."""
    body = text.split('```' + NOTE_FENCE + '\n', 1)[1].rsplit('\n```', 1)[0]
    return json.loads(body)


def proposal(chunk):
    """The declared changes, checks and page changes the editor publishes for one chunk."""
    changes = [{name: item[name] for name in engine.FIELDS} for item in chunk['facts']]
    checks = [{'fact_key': item['fact_key'], 'verified_match': {
        'result': 'existing', 'fact_key': item['fact_key'], 'revision': item['expected_revision']}}
        for item in chunk['facts']]
    page_items = [{key: item[key] for key in ('target', 'expected_revision', 'priority')} for item in chunk['pages']]
    return changes, checks, page_items
