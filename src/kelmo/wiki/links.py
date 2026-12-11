#!/usr/bin/env python3
"""Validate wiki links and derive backlinks without rewriting the wiki."""
import argparse
import json
import os
import posixpath
import stat
from pathlib import Path, PurePosixPath
import re

from kelmo.store.graph.parser import lookup_keys, parse_text, slugify, target_key


class LinkIndex:
    """Resolve literal paths before source-relative paths, suffixes and aliases.

    The index contains supplied snapshot bytes only; resolving a link never opens
    its target. All ambiguous candidates survive, including colliding aliases.
    """

    def __init__(self, contents):
        self.exact = {}
        self.candidates = {}
        self.metadata_errors = []
        for path, raw in sorted(contents.items()):
            parsed = parse_text(raw)
            identity = target_key(path)
            self.exact.setdefault(identity, set()).add(path)
            if parsed['error']:
                self.metadata_errors.append(path)
                continue
            for key in lookup_keys(identity, parsed['aliases']):
                self.candidates.setdefault(key, set()).add(path)

    def resolve(self, value, source=None):
        if not isinstance(value, str):
            return ()
        raw = value.strip()
        if raw.startswith('[[') and raw.endswith(']]'):
            raw = raw[2:-2]
        raw = raw.split('|', 1)[0].split('#', 1)[0].strip().removeprefix('wiki/')
        name = target_key(raw, allow_parent=True)
        if not name or name.casefold().startswith(('tag:', 'unresolved:')):
            return ()
        relative = raw.startswith(('./', '../')) or '..' in PurePosixPath(raw).parts
        if not relative and name in self.exact:
            return tuple(sorted(self.exact[name]))
        if source is not None:
            contextual = posixpath.normpath(posixpath.join(posixpath.dirname(source), name))
            if contextual == '..' or contextual.startswith(('../', '/')):
                return ()
            matches = self.exact.get(contextual)
            if matches:
                return tuple(sorted(matches))
        if relative:
            return ()
        if self.metadata_errors:
            raise ValueError('Alias metadata is incomplete; use an exact qualified page path.')
        return tuple(sorted(self.candidates.get(slugify(name), ())))


def _markdown_files(root):
    """Every Markdown file below `root` that is reached through no symbolic link, the file itself included."""
    return [Path(directory, name) for directory, _folders, names in os.walk(root) for name in names
            if name.endswith('.md') and stat.S_ISREG(os.lstat(os.path.join(directory, name)).st_mode)]


def _within_root(path, root):
    return path.is_relative_to(root) and not any(
        part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(root)
    )


def audit(vault, overlays=None, wiki_root=None, source_paths=None, *, source_texts=None):
    overlays = overlays or {}
    root = Path(wiki_root).resolve() if wiki_root is not None else vault / 'knowledge/wiki'
    # An overlay of None is a page this publication removes: it is absent, not a page with bad metadata.
    removed = {p for p, text in overlays.items() if text is None}
    files = set(_markdown_files(root))
    # A file found above needs no second look at its path; a publication overlays every page.
    files = (files | {p for p in overlays if p not in files and _within_root(p, root)}) - removed
    relative = {str(p.relative_to(root)): p for p in files}
    contents = {name: overlays[path] if path in overlays else path.read_bytes()
                for name, path in relative.items()}
    index = LinkIndex(contents)
    broken, ambiguous, edges = [], [], []
    unresolved = []
    sources = files if source_paths is None else {
        root / path for path in source_paths if root / path in files
    }
    for path in sorted(sources):
        source = str(path.relative_to(root))
        text = (source_texts or {}).get(path, contents[source])
        parsed = parse_text(text)
        if parsed['error']:
            raise ValueError('Cannot audit malformed Markdown metadata: ' + source)
        for link in parsed['links']:
            raw = link['target']
            reason = None
            try:
                candidates = () if link['invalid'] else index.resolve(raw, source)
            except ValueError as error:
                candidates, reason = (), str(error)
            if not candidates:
                broken.append((source, raw))
            elif len(candidates) > 1:
                ambiguous.append((source, raw))
            else:
                edges.append((source, candidates[0]))
            if len(candidates) != 1:
                concept = (posixpath.normpath(posixpath.join(posixpath.dirname(source), raw))
                           if link['relative'] else raw)
                unresolved.append({'source': source, 'line': link['line'], 'link': raw,
                                   'concept': 'unresolved:' + concept,
                                   'kind': 'unavailable' if reason else 'ambiguous' if candidates else 'missing',
                                   'reason': reason,
                                   'candidates': list(candidates)})
    backlinks = {}
    for source, target in edges:
        backlinks.setdefault(target, set()).add(source)
    return {'broken': sorted(set(broken)), 'ambiguous': sorted(set(ambiguous)),
            'edges': len(edges), 'pages_with_backlinks': len(backlinks),
            'unresolved': unresolved, 'metadata_errors': index.metadata_errors}


MARKDOWN_LINK = re.compile(r'\]\(\s*<?([^)\s>#]+\.md)(?:#[^)\s>]*)?>?[^)]*\)')


WIKILINK = re.compile(r'\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]')


def _names(target, registry):
    """Every spelling a wikilink may use for `target` when the alias index cannot answer."""
    stem = target[:-3] if target.endswith('.md') else target
    names = {stem, stem.rsplit('/', 1)[-1]}
    entry = (registry or {}).get('pages', {}).get(target) or {}
    names.update(str(alias) for alias in entry.get('aliases') or ())
    if entry.get('page_id'):
        names.add(entry['page_id'])
    return {slugify(name) for name in names} | {name.casefold() for name in names}


def _spells(name, spellings):
    key = name[:-3] if name.endswith('.md') else name
    keys = {key.casefold(), slugify(key), slugify(key.rsplit('/', 1)[-1])}
    return any(keys & spelled for spelled in spellings)


def spelled_links(text, targets, registry=None):
    """The wikilinks of `text` that spell one of `targets`: its path, last segment, page ID or an alias."""
    spellings = [_names(target, registry) for target in targets]
    return [name for name in (match.group(1).strip() for match in WIKILINK.finditer(text))
            if _spells(name, spellings)]


def snapshot(wiki_root):
    """Every Markdown file of the wiki as bytes, by wiki-relative path, as the link checks read them."""
    root = Path(wiki_root).resolve()
    files = sorted(_markdown_files(root))
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in files}


def links_not_kept(index, text, source, target):
    """The wikilinks of `text` that do not reach one page from `target`, the same one as from `source`."""
    names = dict.fromkeys(match.group(1).strip() for match in WIKILINK.finditer(text))
    return [name for name in names
            if len(index.resolve(name, target)) != 1 or index.resolve(name, source) != index.resolve(name, target)]


def fact_links(wiki_root, targets, facts):
    """The wikilinks registered facts spell to `targets`, as a link check of their rendered pages reads them.

    A fact's text renders on its `target` page and, when it has one, on its `index_target` page, and a link
    resolves from the page it stands on, so both are asked. Returns {fact_key: [(start, end, name, sole, hit)]}
    for every link that resolves to a target from either page: `hit` is the set of targets it reaches, and
    `sole` is False when the name also resolves to a page that is not a target (ambiguous: rewriting it would
    drop a live link). Raises ValueError when
    some page's metadata is broken and a name cannot be resolved without it."""
    targets = set(targets)
    index = LinkIndex(snapshot(wiki_root))
    found = {}
    for key, fact in facts.items():
        sources = [fact['target']] + ([fact['index_target']] if fact.get('index_target') else [])
        for match in WIKILINK.finditer(fact['text']):
            name = match.group(1).strip()
            resolved = [set(index.resolve(name, source)) for source in sources]
            hit = set().union(*(targets & candidates for candidates in resolved))
            if hit:
                sole = all(candidates <= targets for candidates in resolved if targets & candidates)
                found.setdefault(key, []).append((match.start(), match.end(), name, sole, hit))
    return found


def inbound(wiki_root, targets, registry=None, contents=None):
    """Links to any of `targets` from other wiki files, split by who owns the linking text.

    `managed` are `[[wikilinks]]` inside a kb region: text of registered facts, which only a note can
    change. `hand_written` are wikilinks and relative Markdown links outside kb regions. Each is
    (source, line, link). Relative Markdown links inside a kb region are the navigation the publisher
    renders from the registry and follow it, so they are not counted.

    Every line of every file is read here, so a link is counted on each line it stands on and a file
    with broken metadata is read like any other. When the alias index cannot resolve a name because
    some file has broken metadata, the name counts as a link to a target it could spell: the target's
    path, its last segment, its page ID or a registered alias. That errs toward reporting a link.
    `contents` is a `snapshot` already taken, for several calls over one unchanged wiki.
    """
    targets = set(targets)
    contents = snapshot(wiki_root) if contents is None else contents
    index = LinkIndex(contents)
    spellings = {target: _names(target, registry) for target in targets}
    managed, hand_written = [], []
    for source, raw in contents.items():
        if source in targets:
            continue
        text = raw.decode('utf-8', 'replace')
        inside, resolved = False, {}
        for number, line in enumerate(text.split('\n'), 1):
            if '<!-- kb -->' in line:
                inside = True
            kb = inside
            if '<!-- /kb -->' in line:
                inside = False
            for match in WIKILINK.finditer(line):
                name = match.group(1).strip()
                if name not in resolved:
                    try:
                        resolved[name] = bool(targets.intersection(index.resolve(name, source)))
                    except ValueError:
                        resolved[name] = _spells(name, spellings.values())
                if resolved[name]:
                    (managed if kb else hand_written).append((source, number, name))
            if kb:
                continue
            for match in MARKDOWN_LINK.finditer(line):
                href = match.group(1)
                if '://' in href:
                    continue
                if posixpath.normpath(posixpath.join(posixpath.dirname(source), href)) in targets:
                    hand_written.append((source, number, href))
    return {'managed': sorted(set(managed)), 'hand_written': sorted(set(hand_written))}


def audit_managed(vault, registry, wiki_root=None, overlays=None):
    facts = registry.get('facts', {})
    sources = {fact['target'] for fact in facts.values()}
    sources |= {fact['index_target'] for fact in facts.values() if 'index_target' in fact}
    root = Path(wiki_root).resolve() if wiki_root is not None else vault / 'knowledge/wiki'
    managed = dict(overlays or {})
    source_texts = {}
    for target in sources:
        path = root / target
        if path not in managed and not path.is_file():
            continue
        text = managed[path] if path in managed else path.read_text(encoding='utf-8')
        block = re.search(r'<!-- kb -->(.*?)<!-- /kb -->', text, re.DOTALL)
        source_texts[path] = ('\n' * text[:block.start(1)].count('\n') + block[1]) if block else ''
    return audit(vault, managed, wiki_root, sources, source_texts=source_texts)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vault', type=Path, default=Path.home() / '.vault')
    args = parser.parse_args()
    report = audit(args.vault.expanduser().resolve())
    print(json.dumps(report, indent=2))
    raise SystemExit(bool(report['broken'] or report['ambiguous']))
