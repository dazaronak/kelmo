"""Plain-text intake through the existing archive, editor and operation journal."""
from contextlib import nullcontext
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import outcomes, quota, stopping
from .daemon import BATCH_TIMEOUT_CEILING, execute, validate_config
from .errors import VAULT_REFUSALS, HeadRefusal, KelmoError, Stopping, VaultFailure, sqlite_busy
from .executor import ModelOutcome, normalize_answer
from .wiki import engine, pages


class CommandExecutor:
    """An installed executor adapter selected by the vault owner.

    A batch takes the model longer than one note, so each note after the first adds `note_seconds` to the time
    the command gets, up to BATCH_TIMEOUT_CEILING. The command is told that time (`deadline_seconds`), or a
    limit of its own would end the call first."""

    def __init__(self, argv, timeout=120, should_stop=None, note_seconds=0):
        self.argv, self.timeout, self.should_stop, self.note_seconds = argv, timeout, should_stop, note_seconds

    def execute(self, job):
        if self.should_stop is not None and self.should_stop():
            raise Stopping()
        try:
            payload = dict(job.payload, task=job.task)
            if job.conversation is not None:
                # `kelmo executor` takes it back out of the payload before the model sees anything.
                payload['conversation'] = job.conversation
            timeout, notes = self.timeout, len(job.payload.get('sources') or ())
            if self.note_seconds and notes > 1:
                timeout = min(timeout + self.note_seconds * (notes - 1), BATCH_TIMEOUT_CEILING)
                payload['deadline_seconds'] = timeout
            answer = quota.checked(execute(self.argv, payload, timeout=timeout))
            return normalize_answer(answer)
        except quota.QuotaWait as wait:
            return ModelOutcome('deferred', reset_at=wait.reset_at)
        except KelmoError as error:
            return ModelOutcome('failure', error_code=error.code, reason=str(error))


# What each executor command last said of its instructions, for this process:
# {(command, ours): (monotonic time, what it named, its version)}; what it named is a dict of digests, 'own',
# or None when it named nothing. An answer that names this build's instructions is believed for ten minutes,
# so a worker that looks for work every few seconds starts one more process in ten minutes and not one per
# look. One that names other instructions is believed for a minute: the repair is a person's, and the pass
# after it should not wait long to see it. One that names none, or says its instructions are its own, is
# believed for an hour, here and across processes (`UNIDENTIFIED_SECONDS`): on a Kelmo older than 0.3.1 the
# question is answered as a job, which costs one small model call, and a repaired executor is seen within
# the hour.
_STANDINGS = {}
_BELIEVED = {'same': 600, 'differs': 60, 'unidentified': 3600, 'own': 3600}
UNIDENTIFIED_SECONDS = 3600
IDENTIFY_TIMEOUT = 120
# A question that failed is put again after a minute, then two, four, up to an hour: {key: (monotonic time,
# failures in a row)}. A worker that looks for work every few seconds does not start a failing command on
# every look. After `FAILURES_TOLD` failures in a row the command counts as one that names no instructions.
_UNASKED = {}
UNASKED_SECONDS = 60
FAILURES_TOLD = 3
# The instructions each kind of work has the model read (`executor.identity` names them the same way).
EDITOR_TASKS = ('edit_pages', 'edit_pages_covered')
DREAM_TASKS = ('dream',)
SESSION_TASKS = ('extract', 'reconcile_session')
RESOLVE_TASKS = ('resolve',)


def require_same_instructions(executor, config=None, tasks=None, work='notes'):
    """`instructions_standing` for an executor object. Only a configured command is asked: an object handed
    in by a caller (a test double, an embedding application) owns its instructions. Without `tasks` the
    editor's are meant: the plain instructions, and the accounting ones only where `[editor] coverage`
    has the editor send them."""
    if not isinstance(executor, CommandExecutor):
        return None
    if tasks is None:
        tasks = EDITOR_TASKS if config is None or config.coverage else EDITOR_TASKS[:1]
    return instructions_standing(executor.argv, executor.timeout, config, tasks, work)


def instructions_standing(argv, timeout=IDENTIFY_TIMEOUT, config=None, tasks=None, work='notes'):
    """Whether the executor command gives the model this Kelmo's instructions for `tasks` (all of them when
    None): `same`, `own`, `unidentified` or `unasked`. A known difference raises `VaultFailure` with
    `E_EXECUTOR`; `work` names what is then kept from the command, for the owner's message.

    `kelmo executor` builds the model's instructions and answer schema from the Kelmo it is installed in;
    this process checks the answers against its own. A command that runs from another install (another
    account, a runtime of its own) and was left on another build makes the model answer under rules this
    worker never wrote, and nothing in an answer shows it. So the command is asked what it gives the model
    (`executor.identity`) before work that would use it:

    - the digests asked about are this build's: `same`. The version alone is no difference, and neither is
      a digest of a task this caller does not use.
    - one of them differs: `VaultFailure`. Nothing can be done well with that executor until a person
      updates it, and no note caused it, so the caller stops and charges nothing. The owner is told here
      (`alerts.ExecutorWatch.refused`), once a day for each kind of work.
    - the command says its instructions are its own (`{"kelmo": {"instructions": "own"}}`, for a command
      that is not `kelmo executor`): `own`, and nothing is checked.
    - the command answers without naming its instructions: `unidentified`. A `kelmo executor` older than
      0.3.1 answers the question as a job. The work goes on, since a patch release must not stop a vault
      whose executor nobody has touched, and the owner is told at once and reminded daily
      (`alerts.ExecutorWatch.unidentified`).
    - the question itself fails: with a difference already known for this command and this build (in this
      process or on record) the refusal stands, since a command that stops answering has not been repaired.
      Otherwise `unasked`, with one line on stderr, and the work goes on: only a known difference stops
      it. The question is put again after a minute, then less and less often; after three failures in a
      row the command counts as `unidentified` and the owner is told.

    With `config` the answers are recorded in the state directory, where `kelmo dream status` reads them."""
    from .alerts import ExecutorWatch
    from .executor import IDENTIFY, identity
    ours = identity()
    mine = hashlib.sha256(json.dumps(ours['instructions'], sort_keys=True).encode()).hexdigest()
    command = hashlib.sha256(json.dumps(list(argv)).encode()).hexdigest()
    name = Path(str(argv[0])).name if argv else '?'
    key, clock = (command, mine), time.monotonic()
    watch = ExecutorWatch.for_config(config) if config is not None else None

    def differing(told, among):
        return sorted(task for task, digest in ours['instructions'].items()
                      if (among is None or task in among) and told.get(task) != digest)

    def judged(told, version, wrong=None):
        wrong = differing(told, tasks) if wrong is None else wrong
        if not wrong:
            return 'same'
        refusal = ('The executor command runs Kelmo ' + version + ' and gives the model other instructions '
                   'than this Kelmo (' + ours['version'] + ') for ' + ', '.join(wrong) + '. Its answers would be '
                   'checked against rules the model never read. Install this build where the executor command '
                   "runs from, or bring this worker to the executor's build; nothing was sent to the model and "
                   'nothing was charged.')
        if watch is not None:
            watch.refused(command, name, work, refusal)
        raise VaultFailure('E_EXECUTOR', refusal)

    def standing_of(told):
        return ('unidentified' if told is None else 'own' if told == 'own'
                else 'differs' if differing(told, None) else 'same')

    held = _STANDINGS.get(key)
    if held is not None:
        asked, told, version = held
        if clock - asked < _BELIEVED[standing_of(told)]:
            return judged(told, version) if isinstance(told, dict) else standing_of(told)
    entry = watch.entry(command) if watch is not None else None

    def unanswered(failures):
        """What stands while the command cannot be asked. A difference already known for this command and
        this build, in this process or on record, stands until an answer lifts it: a command that stops
        answering was not repaired. With none known the work goes on, and after three failures in a row the
        command counts as one that names no instructions."""
        if held is not None and isinstance(held[1], dict) and differing(held[1], tasks):
            return judged(held[1], held[2])
        known = entry is not None and entry['standing'] == 'differs' and entry.get('ours') == mine
        still = sorted(task for task in (entry.get('differing') or []) if tasks is None or task in tasks) \
            if known else []
        if still:
            return judged({}, str(entry.get('executor_version')), still)
        return 'unidentified' if failures >= FAILURES_TOLD and not known else 'unasked'

    failed = _UNASKED.get(key)
    if failed is not None:
        # While a difference is known the question is put again every minute, however often it failed:
        # the refusal stands until an answer lifts it, and a repaired command should be seen soon.
        refusing = ((held is not None and isinstance(held[1], dict) and differing(held[1], None))
                    or (entry is not None and entry['standing'] == 'differs' and entry.get('ours') == mine))
        wait = UNASKED_SECONDS if refusing else min(UNASKED_SECONDS * 2 ** (failed[1] - 1), 3600)
        if clock - failed[0] < wait:
            return unanswered(failed[1])
    if (entry is not None and entry['standing'] in ('unidentified', 'own') and entry.get('ours') == mine
            and isinstance(entry.get('asked_at'), (int, float))
            and 0 <= time.time() - entry['asked_at'] < UNIDENTIFIED_SECONDS):
        if entry['standing'] == 'unidentified':
            watch.unidentified(command, name, mine, str(entry.get('reason')), asked=False)
        _STANDINGS[key] = (clock, None if entry['standing'] == 'unidentified' else 'own', None)
        return entry['standing']
    try:
        answer = execute(argv, {'task': IDENTIFY}, timeout=min(timeout, IDENTIFY_TIMEOUT))
    except Stopping:
        raise
    except (KelmoError, OSError) as error:
        reason = ('the question failed (' + (error.code if isinstance(error, KelmoError)
                                            else type(error).__name__) + ': '
                  + ' '.join(str(error).split())[:200] + ')')
        failures = watch.failed(command, name, mine) if watch is not None else (failed[1] + 1 if failed else 1)
        _UNASKED[key] = (clock, failures)
        print('kelmo: the executor command ' + name + ' could not be asked which instructions it gives the '
              'model: ' + reason + '; they are not checked this time', file=sys.stderr)
        standing = unanswered(failures)
        if standing == 'unidentified' and watch is not None:
            watch.unidentified(command, name, mine, reason + ', ' + str(failures) + ' times in a row',
                               failures=failures)
        return standing
    _UNASKED.pop(key, None)
    theirs = answer.get('kelmo') if isinstance(answer, dict) else None
    told = theirs.get('instructions') if isinstance(theirs, dict) else None
    if told == 'own':
        if watch is not None:
            watch.own(command, name, mine)
        _STANDINGS[key] = (clock, 'own', None)
        return 'own'
    if isinstance(told, dict):
        told = {task: digest for task, digest in told.items() if isinstance(digest, str)}
    if not isinstance(told, dict) or not any(task in told for task in ours['instructions']):
        reason = 'it answered the question as a job'
        print('kelmo: the executor command ' + name + ' does not name the instructions it gives the model: '
              + reason + ' (a `kelmo executor` older than 0.3.1 does); they are not checked against this build',
              file=sys.stderr)
        if watch is not None:
            watch.unidentified(command, name, mine, reason)
        _STANDINGS[key] = (clock, None, None)
        return 'unidentified'
    version = str(theirs.get('version'))[:40]
    _STANDINGS[key] = (clock, dict(told), version)
    wrong = differing(told, None)
    if watch is not None:
        if wrong:
            watch.differs(command, name, mine, version, 'other instructions for ' + ', '.join(wrong), wrong)
        else:
            watch.same(command, name, mine, version)
    return judged(told, version)


def configured_executor(service):
    path = Path(service.config.sessions.get('executor_config') or
                service.config.internal('.state/executor.json'))
    if not path.exists():
        return None
    try:
        config = validate_config(json.loads(path.read_text(encoding='utf-8')))
    except (OSError, ValueError, UnicodeError) as error:
        raise KelmoError('E_CONFIG', 'The configured executor file is not readable JSON.') from error
    return CommandExecutor(config['argv'], config['timeout_seconds'],
                           note_seconds=config['batch_note_seconds']) if config['argv'] else None


WORK_SLUG = re.compile(r'[a-z0-9][a-z0-9-]{2,80}')


_FRONTMATTER_PRIORITY = re.compile(r'\A---\n(?:.*\n)*?priority:[ \t]*["\']?(H[123])["\']?[ \t]*\n(?:.*\n)*?---(?:\n|\Z)')


def merge_file(args, read_source):
    """The JSON merge file `kelmo merge --file` names, parsed; None when the command only lists the facts."""
    if not args.file:
        return None
    try:
        return json.loads(read_source(args.file)[0])
    except ValueError as error:
        raise KelmoError('E_INPUT', 'The merge file is not valid JSON.') from error


def requested_work(args, content=None):
    """The `--new-work SLUG --title … [--summary …] [--priority …]` arguments as one request field, or None.

    Without `--priority`, a `priority: H1|H2|H3` line in the note's leading frontmatter sets the page
    priority, so a note written for the editor carries it once.
    """
    priority = getattr(args, 'priority', None)
    if args.new_work is None:
        if args.title is not None or args.summary is not None or priority is not None:
            raise KelmoError('E_INPUT', '--title, --summary and --priority describe a page opened with --new-work.')
        return None
    if args.title is None:
        raise KelmoError('E_INPUT', '--new-work needs --title.')
    work = {'slug': args.new_work, 'title': args.title}
    if args.summary is not None:
        work['summary'] = args.summary
    if priority is None and isinstance(content, str):
        match = _FRONTMATTER_PRIORITY.match(content)
        priority = match.group(1) if match else None
    if priority is not None:
        work['priority'] = priority
    return work


def slug_of(text):
    """A work page slug derived from free text (a title, a filename stem): lowercase words joined by
    hyphens, at least three characters, or None when nothing usable is left."""
    words = re.findall(r'[a-z0-9]+', str(text).lower())
    slug = '-'.join(words)[:81].rstrip('-')
    return slug if WORK_SLUG.fullmatch(slug) else None


def _taken(service, registry, target, page_id):
    return (target in registry['pages'] or target in registry['redirects']
            or target in engine.removed_paths(registry)
            or page_id in engine.identity_namespace(registry) or os.path.lexists(service.config.wiki / target))


def new_work_page(service, registry, project, new_work, *, allocate=False, existing=None):
    """The work page one request opens: a fresh target and identity under the project's entry page.

    A work page comes to exist through `kelmo create --new-work` or through the editor asking for
    one (`open_work`); the model never writes the entry itself. The page hangs from the project map,
    or from the project's own index page when it has no map. A registered target, a taken page ID or
    any existing file at the target is refused, so an unregistered legacy page is never claimed;
    with `allocate` (the editor's path) the slug takes a `-2`, `-3`, … suffix instead.
    """
    if (not isinstance(new_work, dict) or not {'slug', 'title'} <= new_work.keys()
            or new_work.keys() - {'slug', 'title', 'summary', 'priority'}
            or not all(isinstance(value, str) for value in new_work.values())):
        raise KelmoError('E_INPUT', 'A new work page names a slug and a title, and optionally a summary '
                                    'and a priority.')
    slug, title = new_work['slug'], new_work['title'].strip()
    summary = (new_work.get('summary') or title).strip()
    priority = new_work.get('priority', '')
    if priority not in pages.PRIORITIES:
        raise KelmoError('E_INPUT', 'A work page priority is H1, H2 or H3.')
    if not WORK_SLUG.fullmatch(slug):
        raise KelmoError('E_INPUT', 'A work page slug uses 3-81 lowercase letters, digits and hyphens.')
    for name, value, limit in (('title', title, 120), ('summary', summary, 200)):
        if not value or len(value) > limit or '\n' in value or '\r' in value:
            raise KelmoError('E_INPUT', f'A new work page {name} is one plain line of at most {limit} characters.')
    parent = pages.project_entry(registry, project)
    if parent is None:
        raise KelmoError('E_INPUT', 'No project map or index page is registered for ' + project + ' under '
                        + pages.project_directory(project) + '/, and a new work page hangs from one; select '
                        'an existing page of ' + project + ' with --target instead.')
    directory = pages.project_directory(project)
    candidates = [slug] + ([f'{slug[:77]}-{number}' for number in range(2, 100)] if allocate else [])
    for candidate in candidates:
        target, page_id = f'{directory}/{candidate}.md', f'{directory.replace("/", "-")}-{candidate}'
        opened = {'target': target, 'page_id': page_id, 'title': title, 'summary': summary, 'parent': parent}
        if priority:
            opened['priority'] = priority
        if existing is not None and all(existing.get(key) == value for key, value in opened.items()
                                        if key != 'page_id'):
            return dict(existing)
        if not _taken(service, registry, target, page_id):
            return opened
    target = f'{directory}/{slug}.md'
    if (target in registry['pages'] or target in registry['redirects']
            or target in engine.removed_paths(registry)):
        raise KelmoError('E_INPUT', 'Page ' + target + ' is already registered; select it with --target.')
    if f'{directory.replace("/", "-")}-{slug}' in engine.identity_namespace(registry):
        raise KelmoError('E_INPUT', 'Page ID ' + f'{directory.replace("/", "-")}-{slug}'
                        + ' already names a page, narrative or action.')
    raise KelmoError('E_INPUT', 'An unregistered file already exists at ' + target + '; a new work page '
                               'never claims it. Choose another slug.')


def resolve_target(registry, name):
    """The registered page one selection names, in any spelling the read tools hand out.

    graph_query and graph_read name a page by its wiki path without `.md`; the registry keys keep it;
    a page also answers to its page ID and its aliases. Exactly one page must match, else the
    selection is refused with the nearest registered targets as the repair.
    """
    registered = registry['pages']
    by_id = {entry.get('page_id'): target for target, entry in registered.items()}
    stripped = name.strip().lstrip('/')
    candidates = [stripped, stripped + '.md'] if not stripped.endswith('.md') else [stripped]
    removed = engine.removed_paths(registry)
    for candidate in candidates:
        if candidate in registered:
            return candidate
        if candidate in removed:
            raise KelmoError('E_INPUT', 'Page ' + candidate + ' was removed on '
                             + str(removed[candidate].get('removed_at'))[:10]
                             + '. Select another registered page, or name no target to write to the '
                               'project map.')
        # A redirect names the page ID that now holds a moved target.
        moved = registry.get('redirects', {}).get(candidate)
        if moved in by_id:
            return by_id[moved]
    key = stripped[:-3] if stripped.endswith('.md') else stripped
    matches = sorted({target for target, entry in registered.items()
                      if entry.get('page_id') == key or key in (entry.get('aliases') or ())})
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise KelmoError('E_INPUT', 'Target ' + name + ' names several pages: ' + ', '.join(matches[:5])
                        + '; select one by its path.')
    import difflib
    near = difflib.get_close_matches(key + '.md', list(registered), n=3, cutoff=0.6)
    raise KelmoError('E_INPUT', 'Page is not registered: ' + name
                    + ('; nearest registered: ' + ', '.join(near) if near else '')
                    + '. Select a registered page, register an existing file with `kelmo register PAGE --apply`, '
                      'or open a new work page with --new-work.')


PENDING_MAX = 240


def pending_line(pending):
    """The one-line summary a note carries while it waits for publication, or None."""
    if pending is None:
        return None
    if not isinstance(pending, str):
        raise KelmoError('E_INPUT', 'A pending summary is one plain line of text.')
    line = ' '.join(pending.split())
    if not line or len(line) > PENDING_MAX:
        raise KelmoError('E_INPUT', f'A pending summary is one plain line of 1 to {PENDING_MAX} characters.')
    return line


def request(service, project, selected, rule_change, budget_tokens, new_work=None, pending=None, *, previous=None):
    if not isinstance(project, str) or not pages.PROJECT.fullmatch(project):
        raise KelmoError('E_INPUT', 'Provide a project name using lowercase letters, digits, _ or -.')
    if (type(rule_change) is not bool or type(budget_tokens) is not int or budget_tokens <= 0
            or not isinstance(selected, (list, tuple))
            or not all(isinstance(target, str) for target in selected)):
        raise KelmoError('E_INPUT', 'Select page targets and a positive integer context budget.')
    pending = pending_line(pending)
    registry = engine.load_registry(service.root)
    known = {pages.project_of(target) for target in registry['pages']}
    known.discard(None)
    known.add('person')
    if project not in known:
        from .projects import canonical_project
        project = canonical_project(registry, project) or project
    if project not in known:
        raise KelmoError('E_INPUT', 'No project map is registered for ' + project + '. Known projects: '
                         + (', '.join(sorted(known)) or 'none') + '. Use kelmo project add ' + project + '.')
    selected = list(dict.fromkeys(resolve_target(registry, target) for target in selected))
    if not selected:
        selected = sorted(target for target, page in registry['pages'].items()
                          if pages.project_of(target) == project and page.get('layout') == 'project-map')
        if not selected and project == 'person':
            selected = sorted(engine.person_targets(registry))
        if not selected and project + '/' + project + '.md' in registry['pages']:
            # A project kept at the wiki top level (`<project>/`) is entered through its own index page.
            selected = [project + '/' + project + '.md']
    if not selected:
        raise KelmoError('E_INPUT', 'No project map is registered for ' + project + '; select an existing '
                                   'page with --target, or enroll its project map first.')
    if rule_change:
        try:
            service.bindings.require_requester(service.origin)
        except ValueError as error:
            raise KelmoError('E_ORIGIN', 'Rule changes need a requester-capable enrolled origin.') from error
    selection = {'project': project, 'selected': selected, 'rule_change': rule_change,
                 'budget_tokens': budget_tokens}
    if new_work is not None:
        saved_work = current_request(registry, previous).get('new_work') if previous else None
        opened = new_work_page(service, registry, project, new_work, existing=saved_work)
        if opened['parent'] not in selected:
            selected.append(opened['parent'])
        selection['new_work'] = opened
    if pending is not None:
        selection['pending'] = pending
    return selection


# Editor attempts a source gets before its refusal is final: each is one model consultation, the next
# one carrying the previous refusal as its hint. Infrastructure failures (E_BUSY, E_CLAIM, quota) are
# never charged.
PARK_ATTEMPTS = 3
UNCHARGED = ('E_BUSY', 'E_CLAIM')
PENDING_STATES = ('archived', 'parked')


def current_request(registry, request):
    """Follow published project redirects without rewriting captured source metadata."""
    from .projects import canonical_project
    previous = request.get('project')
    current = canonical_project(registry, previous)
    if current is None or current == previous:
        return request
    result = dict(request, project=current)
    result['selected'] = [resolve_target(registry, target) for target in request.get('selected', [])]
    if request.get('new_work') is not None:
        work = dict(request['new_work'])
        prefix = pages.project_directory(previous) + '/'
        if work['target'].startswith(prefix):
            work['target'] = pages.project_directory(current) + '/' + work['target'][len(prefix):]
        work['parent'] = resolve_target(registry, work['parent'])
        result['new_work'] = work
    return result


def opened_work_page(registry, project, new_work):
    """The registered page a stored `new_work` already opened, or None when its target holds no work page.

    A work page registered at the request's target, in this project's own directory, is the page the request
    opened, whatever its title, summary or parent say now: the slug was checked against the live registry
    when the note was captured, so a page at that target was opened after it, by a note about the same work
    or by the request's own earlier attempt, and the editor may have retitled it since. The page is used as
    the registry holds it and never re-created under the request's identity. A page of another kind at the
    target is no work page, and a target outside the project's directory belongs to another project: both
    stay unresolved, and the editor refuses the request."""
    if not isinstance(new_work, dict):
        return None
    target = new_work.get('target')
    entry = registry['pages'].get(target)
    if entry is None or pages.project_of(target) != project or entry.get('kind') != 'work':
        return None
    return target


def _editor_request(service, request):
    """The keyword arguments Editor.edit takes from one stored creation request.

    The budget is the larger of the stored one and the vault's current `[editor] budget_tokens`: a
    note captured before the budget was raised is edited under the raised budget, not refused under
    the one that no longer holds the mandatory pages.

    A `new_work` whose page another note already opened is resolved here, the one place both the
    single-source and the batched path read a stored request: the request keeps `new_work` and selects
    that page, which is how the editor tells an opening request from one whose page is already there.
    A request never rewrites its captured metadata, exactly as `current_request` never does; a target
    registered as a page of another kind is left unresolved and stays the editor's refusal.

    The working registry is the vault's: a registry that cannot be read names no note (`VaultFailure`)."""
    try:
        registry = engine.load_registry_view(service.root)
    except KelmoError as error:
        if error.code in UNCHARGED or isinstance(error, VaultFailure):
            raise
        raise VaultFailure(error.code, 'The working registry could not be read: ' + str(error)) from error
    except (engine.WikiProblem, ValueError, OSError) as error:
        raise VaultFailure('E_IO' if isinstance(error, OSError) else 'E_CONFLICT',
                           'The working registry could not be read: ' + str(error)) from error
    request = current_request(registry, request)
    result = {name: value for name, value in request.items() if name not in ('pending',)}
    result['budget_tokens'] = max(request['budget_tokens'], service.config.editor_budget)
    opened = opened_work_page(registry, request['project'], request.get('new_work'))
    if opened is not None and opened not in result['selected']:
        result['selected'] = [*result['selected'], opened]
    return result


# Refusals the vault itself causes (`errors.VAULT_REFUSALS`): the generation moved while the model was
# consulted (E_STALE), the outcome store refused the reason of a publication (E_OUTCOME), the controller
# enrollment did not match the pages a proposal would change (E_BINDING), the note's stored request changed
# under the request its attempt had opened, because the vault's budget was raised or its project renamed
# since (E_IDEMPOTENCY), the commit of a batch was refused as a whole, which names none of its notes (E_UNION).
# None of them is the note's own content, so the note is parked and retried with a fresh baseline under a
# new key like any refusal; the first FREE_STALE_REFUSALS of them are not charged, so a busy wiki or a
# changed configuration delays a note without failing it, and a note that meets the same refusal forever
# still ends in the owner's alert instead of consulting the model endlessly. Its claim is still to come, so
# its project waits for it for the rest of the pass (`apply_pending`). A failure under which no note can be
# published at all (`VaultFailure`) parks nothing: the pass leaves every note waiting and stops.
UNCHARGED_REFUSALS = VAULT_REFUSALS
FREE_STALE_REFUSALS = 5


def _budget_events(trace):
    """The events of this source's current attempt budget: everything after its last `retry_budget_reset`.

    `kelmo queue retry` records that event, and the attempts it renewed must not be spent by the parks an
    earlier run of the same note accumulated: a retried note gets PARK_ATTEMPTS again, not one."""
    events = trace['events']
    reset = max((index for index, event in enumerate(events) if event['stage'] == 'retry_budget_reset'),
                default=-1)
    return events[reset + 1:]


def _parked(trace):
    """(parked attempts so far, attempts charged among them, the last parked event's details or None).

    Counted over `_budget_events`, so a retry's reset starts the count again."""
    parked = [event for event in _budget_events(trace) if event['stage'] == 'parked']
    details = [event.get('details') or event for event in parked]
    free = 0
    charged = 0
    for detail in details:
        if detail.get('error_code') in UNCHARGED_REFUSALS and free < FREE_STALE_REFUSALS:
            free += 1
        else:
            charged += 1
    return len(parked), charged, details[-1] if details else None


def _free_refusal(trace, error):
    """Whether this refusal is one of the uncharged refusals a note may still spend.

    The FREE_STALE_REFUSALS already spent belong to the current budget: after a `retry_budget_reset` the
    note has them again."""
    if error.code not in UNCHARGED_REFUSALS:
        return False
    spent = sum((event.get('details') or event).get('error_code') in UNCHARGED_REFUSALS
                for event in _budget_events(trace) if event['stage'] == 'parked')
    return spent < FREE_STALE_REFUSALS


def park(service, operation_id, error, token, attempts):
    """Hold a source whose editor attempt was refused, for the next `kelmo dream apply` pass.

    Content refusals (a malformed proposal, a wrong receipt, a stale generation, an executor that
    produced no answer) are never final on their own: the source keeps its archive and outcome
    `unresolved` under state `parked`, and the next pass consults the model again with this refusal
    as the hint. The first FREE_STALE_REFUSALS refusals the vault itself causes (UNCHARGED_REFUSALS)
    spend none of the source's attempts, so a broken outcome store or a moved enrollment never fails a
    note that the model placed correctly. After PARK_ATTEMPTS charged attempts the refusal is final:
    the source fails and the vault owner is alerted, since a note the model cannot place three times,
    or one the vault refuses again and again, needs a person. Both counts run over the attempts since
    the source's last `retry_budget_reset`, so `kelmo retry` gives them back.

    The source's next attempt runs under a new request key, so the open requests of this one are closed
    here with the refusal that parked it, before the source changes state: a pass that dies in between
    finds a refused request and parks the source for it on its next turn.

    A source whose publication is decided is never parked, whatever the refusal: a prepared intent carries
    it (the recovery finishes or refuses it under the key it has now), or a finished batch intent carries it
    while its own row still waits to be settled from that commit (its next turn settles it with no model
    call). Parking it would consult the model again under a new key while its facts are published under this
    one. It raises `E_BUSY` instead, which every caller treats as a wait that charges nothing.
    """
    if (operation_id in service.editor.awaiting_publication()
            or service.editor.published_by_batch(operation_id)):
        raise KelmoError('E_BUSY', 'The publication of this note is decided; it settles from that publication '
                                   'before the note is consulted again.')
    service.journal.refuse_open_semantic(operation_id, error.code, str(error))
    reason = outcomes.repair_reason(error.code, error)
    if not _free_refusal(service.trace(operation_id), error) and attempts + 1 >= PARK_ATTEMPTS:
        service.journal.stage(operation_id, 'failed', terminal=True, error_code=error.code, phase='editor',
                              claim_token=token, outcome=('unresolved', reason))
        from .alerts import LoginWatch
        LoginWatch.for_service(service).send(
            f'note {operation_id} could not be placed after {attempts + 1} editor attempts ({error.code}): '
            + ' '.join(str(error).split())[:300] + '. Requeue it with a target, or dismiss it.')
    else:
        service.journal.stage(operation_id, 'parked', error_code=error.code, phase='editor', claim_token=token,
                              outcome=('unresolved', reason))
    return service.journal.get(operation_id)


def _attempt(service, operation_id):
    """(idempotency key, hint, charged attempts) of this source's next editor attempt, from its own trace.

    The key counts this source's own queued and parked attempts, so a batch never shares a key between
    members and a source's attempt accounting stays per source. The parked part restarts after a
    `retry_budget_reset` while the queued part counts every queued event the source ever had, so an
    attempt of a retried note is never the key an earlier attempt already finished under.
    """
    trace = service.trace(operation_id)
    parked, attempts, last = _parked(trace)
    queued = sum(event['stage'] == 'queued' for event in trace['events'])
    key = f'create:{operation_id}:{queued}' + (f':park{parked}' if parked else '')
    hint = ({'code': last.get('error_code'), 'reason': (service.journal.get(operation_id).get('outcome') or {})
             .get('reason', '')} if last else None)
    return key, hint, attempts


def publish(service, operation_id, request, executor=None, *, now=False):
    """Run the editor on one archived source: resume its open attempt, or open the next one.

    In the vault's `nightly` editor mode a source waits (event `awaiting_dreaming`) until `kelmo dream
    apply` runs with `now`; in `immediate` mode the worker publishes it as soon as it is archived.
    """
    if service.config.editor_mode == 'nightly' and not now:
        service.journal.event_once(operation_id, 'awaiting_dreaming',
                                   check_writer=service.archive_api.assert_writer,
                                   reason='The next kelmo dream apply pass publishes this source.')
        return service.journal.get(operation_id)
    executor = executor or configured_executor(service)
    if executor is None:
        service.journal.event_once(operation_id, 'awaiting_executor',
                                   check_writer=service.archive_api.assert_writer,
                                   reason='Configure an executor and run the worker to publish this source.')
        return service.journal.get(operation_id)
    token = service.journal.claim(operation_id, lease_seconds=3600)
    if token is None:
        raise KelmoError('E_BUSY', 'This source is already being edited.')
    try:
        if service.editor.settle_published(operation_id):
            # A publication settled this note and the pass that made it died before staging it: it is staged
            # from that publication before its origin or its stored request is read, so neither can refuse it.
            service.journal.stage(operation_id, 'applied', terminal=True, claim_token=token)
            return service.journal.get(operation_id)
        # Before an attempt is opened and before any model call: an executor that gives the model another
        # build's instructions edits no note. The failure is the vault's, so the note keeps its place and
        # its attempts, and the claim is released on the way out.
        require_same_instructions(executor, service.config)
        key, hint, attempts = _attempt(service, operation_id)
        try:
            service.editor.edit(operation_id, origin=service._operation_origin(operation_id),
                                idempotency_key=key, executor=executor, contexts=service.context_bindings,
                                hint=hint, own_key=True, **_editor_request(service, request))
        except quota.QuotaWait:
            return service.journal.get(operation_id)
        except KelmoError as error:
            if stopping.requested():
                raise Stopping() from error  # the core's stop caused it; the note waits, uncharged
            if error.code in UNCHARGED or isinstance(error, VaultFailure):
                # Contention, or a vault that takes no publication: the note keeps its key and its row.
                raise
            return park(service, operation_id, error, token, attempts)
        service.journal.stage(operation_id, 'applied', terminal=True, claim_token=token)
        return service.journal.get(operation_id)
    finally:
        service.journal.release(operation_id, token)


def _batchable(service, operation, request):
    """The origin this source may be edited under in a batch, or None when it stays single-source.

    A source is left out of the batch when its quota deferral has not reset, or when its owning origin
    cannot be read. A source whose own stored request opens a work page joins the batch: the page is
    opened with the batch's commit, named in the payload with the source whose request opened it, so the
    note that needs a page is not left on the path where a lost conversation leaves it with nothing.
    A batch carries one origin, because a rule change is attributable only to the origin that archived
    its source.
    """
    if service.editor.deferred_until(operation['id']) is not None:
        return None
    try:
        return service._operation_origin(operation['id'])
    except KelmoError:
        return None


def batch_members(service, waiting, ceiling, alone=frozenset()):
    """The batch one apply pass takes from the head of its waiting list, in capture order.

    The oldest waiting source names the batch — its project and its owning origin — and later waiting
    sources of that project and origin join it up to the ceiling. When the head cannot join a batch the
    pass publishes it alone and the next batch starts with the next pass: a batch never passes an older
    note, and a source left out keeps its place in the pass's order. A later source of the same project
    that cannot join (its quota deferral has not reset, or it belongs to another origin) ends the batch
    there, because the notes after it would overtake it; a source of another project is skipped, since
    it waits for its own batch anyway.

    `alone` names the sources this pass already sent through a batch whose answer never accounted for
    them (see `apply_pending`): each of them runs the single-source path in this same pass, so none of
    them joins a batch again. As the head it ends the batch, because the pass publishes it alone first;
    later in the batch's own project it ends the batch there, exactly as a source that cannot join does,
    because the notes after it would overtake a note that is about to be published alone.
    """
    if not waiting or ceiling < 1:
        return []
    first, first_request = waiting[0]
    if first['id'] in alone:
        return []
    origin = _batchable(service, first, first_request)
    if origin is None:
        return []
    batch = [(first, first_request, origin)]
    for operation, request in waiting[1:]:
        if len(batch) >= ceiling:
            break
        if request.get('project') != first_request['project']:
            continue
        if operation['id'] in alone:
            break
        if _batchable(service, operation, request) != origin:
            break
        batch.append((operation, request, origin))
    return batch


def publish_batch(service, batch, executor):
    """One model consultation and one publication for a batch of waiting sources of one project.

    Each member is claimed under its own token, so a batch never holds a lock over a source it does not
    settle, and a member another attempt holds ends the batch there: the sources after it stay out too,
    because a batch never passes an older note it could not claim. A member whose stored request cannot
    be read ends the batch there as well, and is refused on its own turn at the head of a later batch.
    `Editor.edit_batch` holds one conversation with the model and settles every member on its own request row; each
    disposition then reaches that source's journal exactly as a single source's does: `applied` for a
    receipt (its own or one this pass replayed), `parked`/`failed` for a refusal charged to that source's
    own attempt count, and nothing at all for a source the batch dropped or left busy: it spends no
    attempt. A dropped source stays waiting for the next batch of the same pass; one another attempt holds
    waits for the next pass, with the notes of its project behind it.

    A refusal that is the head's alone (`HeadRefusal`, raised where the head's own evidence, selection,
    origin, dismissal or budget is what fails, or the head's own unreadable request) charges the head and
    leaves the rest waiting. Ownership decides, never the code: the same code raised by the conversation
    names no note. The head is the source the editor led with, which is a
    later one when the oldest is settled already. A later source with such a problem of its own (its key
    names a different request, its selection names a page that is gone, its evidence cannot be read) ends
    the batch before it and meets that refusal at the head of a later batch. A failure under which no note
    can be published (`VaultFailure`: a prepared publication the recovery cannot finish, a commit that
    cannot be written, a dirty working tree, a wiki over its budget or unrenderable as it stands) refuses no
    member: each keeps its key and its row and waits, named with the failure (`blocked`), and the pass stops.
    Any other refusal raised for the batch as a whole names no member either: each one is handed back to run
    alone in the same pass (`alone`), uncharged, where it meets whatever is its own. A member whose
    publication is decided is never parked (`park`): it waits (`E_BUSY`), uncharged, with the notes of its
    project behind it. Whatever refusal ends the call, a member whose row finished in it, or before it, has
    published and is staged `applied` here; after a fault that is no refusal, such a member is staged on its
    own turn in the same pass, from the commit, with no model call (`settle_published`).

    Returns {operation_id: {'state': 'applied' | 'parked' | 'failed' | 'deferred' | 'waiting',
    'code': the refusal or contention code, or None}} for every source of the batch, and `'blocked'` (the
    failure's text) on every member a vault failure left waiting. A `waiting` source
    spent no attempt: it is still in the waiting list and may join the next batch of the same pass, except
    the one the answer named `alone`, which carries `'alone': True` and is sent through the single-source
    path by this same pass (see `apply_pending`).
    """
    claimed, attempts, items, origins = {}, {}, [], {}

    def parked(operation_id, error):
        """Park a claimed source for `error` and name where that left it. A source whose publication is
        decided is not parked (`park` raises `E_BUSY`): a prepared one is finished or refused by the recovery,
        a committed one settles from its commit, so it waits, uncharged."""
        try:
            row = park(service, operation_id, error, claimed[operation_id], attempts[operation_id])
        except KelmoError as busy:
            if busy.code not in UNCHARGED:
                raise
            return {'state': 'waiting', 'code': busy.code}
        return {'state': 'failed' if row['state'] == 'failed' else 'parked', 'code': error.code}

    def applied(operation_id):
        service.journal.stage(operation_id, 'applied', terminal=True, claim_token=claimed[operation_id])
        return {'state': 'applied', 'code': None}

    def published(error):
        """The members whose rows finished before `error` ended the call: published, so they settle now."""
        return {operation_id: applied(operation_id) for operation_id in getattr(error, 'settled', ())
                if operation_id in claimed}

    # What ended the batch early: 'E_CLAIM' when another attempt holds the next source, which holds the
    # sources behind it back; None when the next source's own request could not be read, which only ends
    # the batch there, so that source takes its turn as the head of a later one.
    cut = None
    try:
        for operation, request, origin in batch:
            token = service.journal.claim(operation['id'], lease_seconds=3600)
            if token is None:
                cut = 'E_CLAIM'
                break
            claimed[operation['id']] = token
            key, hint, charged = _attempt(service, operation['id'])
            attempts[operation['id']] = charged
            origins[operation['id']] = origin
            try:
                entry = {'source_operation_id': operation['id'], 'idempotency_key': key,
                         'request': _editor_request(service, request)}
            except KelmoError as error:
                if stopping.requested():
                    raise Stopping() from error
                if error.code in UNCHARGED or isinstance(error, VaultFailure):
                    raise
                if items:
                    # A later source whose stored request cannot be read ends the batch before it. It is
                    # refused on its own turn, as the head of the next batch, never with the notes ahead of it.
                    break
                # The head's own request is the refusal: it is charged for it alone, as `publish` charges it.
                return {member['id']: (parked(operation['id'], error) if member['id'] == operation['id']
                                       else {'state': 'waiting', 'code': None,
                                             'reason': 'the head of its batch was refused for its own request '
                                                       'before the batch opened; it was not consulted'})
                        for member, _request, _origin in batch}
            if hint is not None:
                entry['request']['hint'] = hint
            items.append(entry)
        head = items[0]['source_operation_id'] if items else batch[0][0]['id']
        waiting = {operation['id']: {'state': 'waiting', 'code': cut,
                                     'reason': ('another attempt holds a source of the batch; this one was not '
                                                'consulted and waits behind it' if cut else
                                                'the batch ended before a source whose stored request could not '
                                                'be read; this one was not consulted')}
                   for operation, _request, _origin in batch if operation['id'] not in claimed}
        if not items:
            return waiting
        try:
            result = service.editor.edit_batch(items, origin=origins[head], executor=executor,
                                               contexts=service.context_bindings)
        except quota.QuotaWait as wait:
            done = published(wait)
            return dict(waiting, **{operation_id: {'state': 'deferred', 'code': 'E_QUOTA'}
                                    for operation_id in claimed if operation_id not in done}, **done)
        except KelmoError as error:
            if stopping.requested():
                raise Stopping() from error  # the core's stop caused it; every member waits, uncharged
            done = published(error)
            if error.code in UNCHARGED:
                if done:
                    # Contention ends the call, and the notes it published settle anyway; the rest wait.
                    return dict(waiting, **{operation_id: {'state': 'waiting', 'code': error.code,
                                                           'reason': str(error)}
                                            for operation_id in claimed if operation_id not in done}, **done)
                raise
            if isinstance(error, VaultFailure):
                # No note can be published until the vault is repaired. None of them is refused for that: each
                # keeps its key and its row, and the pass stops at it (`blocked` names the failure).
                return dict(waiting, **{operation_id: {'state': 'waiting', 'code': error.code,
                                                       'blocked': str(error)}
                                        for operation_id in claimed if operation_id not in done}, **done)
            if isinstance(error, HeadRefusal):
                # The batch itself could not be opened (its head is dismissed, unarchivable, unowned), or it
                # shrank to a head the budget cannot carry: only the head is charged for it, exactly as a
                # single source would be. The head is the source the editor led with, which is a later one
                # when the oldest was settled by a pass that died before it recorded that.
                head = getattr(error, 'lead', head)
                return dict(waiting, **{operation_id: {'state': 'waiting', 'code': error.code,
                                                       'reason': 'the head of its batch was refused (' + str(error)
                                                                 + '); it was not consulted'}
                                        for operation_id in claimed if operation_id not in done and operation_id != head},
                            **done, **({head: parked(head, error)} if head not in done else {}))
            # Any other refusal raised for the batch as a whole names no note of it, like a fault that is no
            # Kelmo refusal: each note not settled takes the single-source path in this same pass, uncharged, and
            # meets there whatever is its own. A note a commit of this batch carried settles from it there.
            return dict(waiting, **{operation_id: {'state': 'waiting', 'code': error.code, 'alone': True,
                                                   'reason': str(error)}
                                    for operation_id in claimed if operation_id not in done}, **done)
        outcome = dict(waiting)
        for operation, _request, _origin in batch:
            operation_id = operation['id']
            if operation_id not in claimed:
                continue
            disposition = result['dispositions'].get(operation_id) or {}
            kind = disposition.get('disposition')
            if kind in ('applied', 'settled', 'archive-only'):
                outcome[operation_id] = applied(operation_id)
            elif kind == 'refused':
                outcome[operation_id] = parked(operation_id, KelmoError(disposition['code'], disposition['reason']))
            elif kind == 'alone':
                # The batch answer left this source unaccounted for and ended its attempt without a refusal:
                # it spent no attempt and stays waiting, and the pass names it here so the same pass
                # consults it alone instead of sending it into a later batch of the same pass.
                outcome[operation_id] = {'state': 'waiting', 'code': disposition.get('code'), 'alone': True,
                                         'reason': disposition.get('reason')}
            else:
                # `reason` says why the batch left it waiting (dropped for the budget, behind an older note,
                # held by another attempt); the pass reports it, since nothing else of this call outlives it.
                # The source the batch ended before was claimed and never sent: its own request is why.
                reason = disposition.get('reason') or (
                    None if any(entry['source_operation_id'] == operation_id for entry in items) else
                    'its stored request could not be read, so the batch ended before it; it takes its own turn')
                outcome[operation_id] = {'state': 'waiting', 'code': disposition.get('code'),
                                         **({'reason': reason} if reason else {})}
        return outcome
    finally:
        for operation_id, token in claimed.items():
            service.journal.release(operation_id, token)


def _smaller_batch(outcome):
    """The size to ask a batch's oldest notes at again when the model gave no answer to the whole batch, or None.

    Most often the executor's time ran out, and fewer notes take less of it. The batch loses its two newest notes
    each time, down to one note at a time; a batch that published, refused or deferred anything got an answer."""
    unanswered = [item for item in outcome.values() if item.get('alone') and item.get('code') == 'E_EXECUTOR']
    if not unanswered or any(item['state'] != 'waiting' for item in outcome.values()):
        return None
    return max(1, len(unanswered) - 2)


def _report_unsettled(report, batch, outcome):
    """Name, in the pass report and the worker log, the notes a batch consulted and did not settle, with why.

    Such a note stays waiting and is consulted again, alone or in the next batch, so no bucket of the report
    holds it; without this the conversation the batch paid for leaves no word of how it ended. `unsettled`
    appears in the report only when a batch left a note: `{'operation_id', 'lead', 'error_code', 'reason'}`.
    """
    lead = batch[0][0]['id']
    # Every note the call left waiting is named, on one line each: a reason it did not carry is said to be
    # missing, never left out of the count.
    left = [{'operation_id': operation_id, 'lead': lead, 'error_code': item.get('code'),
             'reason': ' '.join(str(item.get('reason') or item.get('blocked')
                                    or 'no reason was recorded for it').split())}
            for operation_id, item in outcome.items() if item['state'] == 'waiting']
    if not left:
        return
    report.setdefault('unsettled', []).extend(left)
    reasons = list(dict.fromkeys(item['reason'] for item in left))
    try:
        print(f'kelmo: the batch of {len(batch)} notes led by {lead} left {len(left)} of them waiting '
              f'({len(outcome) - len(left)} settled, deferred or parked): ' + ' | '.join(reasons[:3])
              + (f' (+{len(reasons) - 3} more reasons)' if len(reasons) > 3 else ''), file=sys.stderr, flush=True)
    except OSError:
        pass  # the report carries the same notes; a log that cannot be written ends no pass


def pending_operations(service, project=None, *, include_unarchived=False, registry=None):
    """Creation sources awaiting publication, oldest first: (operation, request) pairs. Oldest is the order the
    journal recorded them in (`rowid`), never their stamps, which a clock step moves.

    Editor batches select archived or parked sources. Context delivery also includes durable
    captures still waiting for archival, without making those captures eligible for editing.
    """
    states = ('captured', 'queued', 'archived', 'parked') if include_unarchived else ('archived', 'parked')
    placeholders = ','.join('?' for _ in states)
    rows = service.journal.conn.execute(
        "SELECT id FROM operations WHERE intent='create' AND terminal=0 AND state IN ("
        + placeholders + ') ORDER BY rowid', states).fetchall()
    result = []
    if registry is None and rows:
        registry = engine.load_registry_view(service.root)
    for row in rows:
        operation = service.journal.get(row['id'])
        saved = service.journal.source_metadata(row['id'])
        request = (saved or {}).get('metadata', {}).get('editor_request')
        if request is None:
            continue
        request = current_request(registry, request)
        if project is not None and request.get('project') != project:
            continue
        result.append((operation, request))
    return result


# A held note is published only after every older note has left the intake, so the editor reads notes
# in the order they were captured, and a note that meets a held lock is retried in its place instead of
# being passed. A pass spends at most ORDER_WAIT_SECONDS waiting in all, and passes at once an older note
# no worker has touched for ORPHAN_SECONDS. Either is named in `stalled`, so one stuck note never stops
# the wiki, and kelmo doctor names the wait.
ORDER_WAIT_SECONDS = 3600
ORDER_POLL_SECONDS = 5
PUBLISH_RETRY_SECONDS = 30
ORPHAN_SECONDS = 86400


def notes_in_intake(service, operation_id):
    """Create notes captured before the note `operation_id` that the worker is still bringing to the editor's queue:
    queued (waiting or being archived), or failed on a cause it retries by itself, and not settled.
    A note waiting on a person (needs_review, needs_resolution) holds nothing back. Each row carries
    `moved_at`, the time of its last recorded event."""
    from .daemon import TRANSIENT_FAILURES
    connection = service.journal.conn
    outcomes.schema(connection)
    rows = connection.execute(
        "SELECT o.id, o.state, o.error_code, o.created_at, "
        "(SELECT MAX(e.created_at) FROM events e WHERE e.operation_id=o.id) AS moved_at "
        "FROM operations o WHERE o.intent='create' AND o.rowid < (SELECT rowid FROM operations WHERE id=?) "
        "AND (o.state='queued' OR o.state='failed') ORDER BY o.rowid", (operation_id,)).fetchall()
    return [dict(row) for row in rows
            if (row['state'] == 'queued' or row['error_code'] in TRANSIENT_FAILURES)
            and outcomes.get(connection, row['id']) is None]


def _age(stamp, clock):
    return clock() - datetime.fromisoformat(stamp).timestamp()


class _Turns:
    """The waiting one pass does: one shared budget of time spent waiting (not time spent editing), so
    N stuck notes cost one ORDER_WAIT_SECONDS, not N."""

    def __init__(self, report, sleep, clock):
        self.report, self.sleep, self.clock, self.waited = report, sleep, clock, 0.0

    def _nap(self, seconds):
        before = self.clock()
        self.sleep(seconds)
        self.waited += max(self.clock() - before, 0.0)

    def left(self):
        return self.waited < ORDER_WAIT_SECONDS

    def _stall(self, operation_id):
        if operation_id not in self.report['stalled']:
            self.report['stalled'].append(operation_id)

    def ahead(self, row):
        """Wait one poll for an older note still in the intake, or name it stalled."""
        if self.left() and _age(row['moved_at'] or row['created_at'], self.clock) < ORPHAN_SECONDS:
            self._nap(ORDER_POLL_SECONDS)
        else:
            self._stall(row['id'])

    def held(self, operation_id):
        """Wait before retrying a note that met a held lock; False once the pass budget is spent."""
        if self.left():
            self._nap(PUBLISH_RETRY_SECONDS)
            return True
        self._stall(operation_id)
        return False

    def busy_listing(self):
        """Wait out a busy database while the pending list is read; False once the budget is spent."""
        if self.left():
            self._nap(ORDER_POLL_SECONDS)
            return True
        return False


def first_pass_by_project(pairs):
    """{project: [operation_id]} of the (operation, request) pairs that wait for their first pass.

    Only state `archived` counts: a parked note is a retry, not a first pass, so it never makes a project
    ready and never stands in the way of the number a scheduler reads. Pairs keep the order they came in,
    which is capture order for the pending list.
    """
    waiting = {}
    for operation, request in pairs:
        project = request.get('project')
        if project is not None and operation['state'] == 'archived':
            waiting.setdefault(project, []).append(operation['id'])
    return waiting


def waiting_by_project(connection, registry=None):
    """{project: [operation_id]} of the notes waiting for their first pass, read from a journal connection.

    The same count `first_pass_by_project` makes from the pairs a pass already holds, answered straight
    from the journal so the caller opens no Service, no store and no model: `kelmo dream status` uses it to
    name how many first-pass notes each project has and which projects `dream apply --ready` would take
    now, so a scheduler can skip a tick it would publish nothing in. Rows come in capture order, so each
    project's first entry is its oldest waiting note and the mapping's own order is the order a ready pass
    would run its projects in. The stored request is read in Python rather than with SQLite's JSON
    functions, because a vault whose SQLite has no JSON1 still has to answer. `registry` (optional) follows
    published project redirects exactly as the pass does, so the number a scheduler reads is the number the
    pass counts. The connection must read rows as mapping rows (`sqlite3.Row`).
    """
    rows = connection.execute(
        "SELECT o.id, o.state, s.metadata FROM operations o "
        "JOIN operation_sources s ON s.operation_id = o.id "
        "WHERE o.intent='create' AND o.terminal=0 AND o.state='archived' ORDER BY o.rowid").fetchall()
    pairs = []
    for row in rows:
        request = (json.loads(row['metadata']) or {}).get('editor_request')
        if request is None:
            continue
        pairs.append(({'id': row['id'], 'state': row['state']},
                      current_request(registry, request) if registry is not None else request))
    return first_pass_by_project(pairs)


# Why the pass left the note it could not get past, by the code it stopped at.
HELD_REASONS = {'E_CLAIM': 'held by another attempt',
                'E_BUSY': 'busy: another attempt, or its own prepared publication, holds it'}


def capture_boundary(connection):
    """The journal's last operation by the order it was recorded in. Operations are only appended (none is ever
    deleted, and the journal is never vacuumed), so a row with a larger rowid was captured later whatever its
    stamp says."""
    return connection.execute('SELECT COALESCE(MAX(rowid), 0) FROM operations').fetchone()[0]


def apply_pending(service, executor, *, limit=100, sleep=time.sleep, clock=time.time, ready=False,
                  should_stop=None, step=None, boundary=None):
    """One `kelmo dream apply` pass: publish every note captured before the pass began through the
    editor, oldest first. `boundary` (`capture_boundary`) says where "before" ends; a caller whose first step
    waits for the journal reads it before that wait. A pass given a `step` and no `boundary` is refused
    with TypeError before it enters a step; without a step the pass reads it in its first unit.

    Each source gets one attempt here; a refused one is parked for the next pass or fails after its
    last charged attempt (see `park`). A note waits while an older note is still in the intake, and a
    note that meets a held lock or a busy database is retried in its place (see ORDER_WAIT_SECONDS).
    With `[editor] batch_apply` on, the head of the waiting list and the later sources of its project
    are published as one batch (see `publish_batch`), never more of them than this pass may still
    handle; with the flag off every source goes through `publish` alone, exactly as before. A batch
    never passes an older note of its own project, and that rule holds across the batches of one pass:
    when a note is left waiting — a batch could not claim it, its quota deferral is still ahead, or the
    pass spent its waiting budget on it — the notes of its project captured after it are held back for the
    rest of the pass and named in `skipped`, so no newer note is published ahead of the older one in a
    batch or alone. The notes ahead of it are older and keep their turn. A source of another project keeps
    its own turn. A note whose turn fails with a fault that is no Kelmo refusal holds nothing back: it is
    named `E_INTERNAL` and the pass goes on (see below). When that fault ends a batch, it names no note of
    it: each one runs the single-source path in the same pass, as after a batch that settles none of them.
    A source a batch answer left unaccounted for (see `publish_batch` and `Editor._settle_batch`) is kept
    in this pass's own `alone` set for the rest of it (a batch the executor did not answer at all is first asked
    again with two notes fewer, see `_smaller_batch`): `batch_members` never takes it into a batch again,
    and the same pass runs it through the single-source path with a real model call, so a note never
    spends a second batch conversation in the pass that already sent it alone. The result counts what
    happened, by operation id, and names in `waiting` what it left: {project: notes of this pass's own
    snapshot it did not settle}, so a scheduler can read how much work remains without a second pass.

    A failure under which no note can be published (`VaultFailure`) ends the pass where it is met: every note
    still waiting keeps its key, its row and its place, and none is charged, because none caused it. The
    result names it in `blocked` ({operation_id, error_code, reason}), and the vault owner is told once when
    such an outage starts, once a day while it lasts and once when a pass applies a note again, or gets past
    the vault's checks and stops at nothing (`alerts.VaultWatch`). The failure is checked before any model
    is asked, where it can be (the recovery, a dirty working tree and, for a batch, the whole wiki's render
    and budget); a single note keeps the answer it paid for, so a vault that stays broken costs no
    conversation on later passes.

    With `ready` (the CLI's `--ready`) the pass runs over ready projects only: a project is ready when at
    least `[editor] batch_ready_sources` of its notes wait for their first pass (state `archived`; a parked
    note is a retry and counts towards no readiness number). Readiness is counted once, from the notes
    captured before the pass began, so a note that arrives during the pass counts towards no pass that is
    already running and a project that was not ready at the start stays out of it. Ready projects run in
    the order of their oldest waiting note, because the pass still takes the head of the waiting list.
    Inside a ready project the pass still works oldest first, in batches of at most `batch_max_sources`,
    and leaves that project once fewer than `batch_ready_sources` of its first-pass notes remain, so what
    is left waits for the next pass: 17 notes at 8 and 8 give two batches and one note left, 10 notes at
    ready 10 and 8 per batch give one batch of 8 and two left. A ready project whose oldest waiting note
    is left waiting is skipped for the rest of the pass (see the held-back rule above) while the other
    ready projects still run. A note a batch of the pass sent alone runs its single-source turn even when
    its project has dropped below the number since: the pass took it, so it does not leave it behind. The
    one exception keeps the order: once an older note of that project waits ahead of it (a note the batch
    left behind a silent one), the note sent alone waits with it for the next pass.

    In the state core `step` is the job step: each note, or each batch, is one step, so an interactive
    write waits for one unit at most, and the pass lets the baton go while it waits for an older note.
    `should_stop` is read before every unit and after every wait; once it is true the pass raises
    Stopping, with no note held.
    """
    if type(limit) is not int or limit < 1:
        raise KelmoError('E_INPUT', 'The apply limit is a positive integer.')
    if ready and not service.config.batch_apply:
        # Refused in the engine, not only in the CLI, so every caller of the ready pass meets the same
        # error: a ready project is published in batches, and with the flag off it would take no note.
        raise KelmoError('E_CONFIG', 'The ready apply pass needs [editor] batch_apply: it publishes a ready '
                                     'project in batches of batch_max_sources, and with batch_apply off it '
                                     'would take no note of that project.')
    if step is not None and boundary is None:
        raise TypeError('A pass that enters a caller step needs its boundary: read capture_boundary '
                        'before the first step, which may wait for the journal.')
    ready_at = service.config.batch_ready_sources if ready else 0
    report = {'applied': [], 'parked': [], 'failed': [], 'deferred': [], 'skipped': [], 'stalled': [],
              'waiting': {}}
    step = step or nullcontext

    def rest(seconds):
        # A wait holds no journal transaction: interactive writes go first meanwhile.
        from .core.baton import model_call
        with model_call():
            sleep(seconds)
        if should_stop is not None and should_stop():
            raise Stopping()

    turns = _Turns(report, rest, clock)
    # The notes that exist when the pass begins are its own; one captured later belongs to the next pass. Which
    # is which comes from the order the journal recorded them in, never from their stamps, which a clock step
    # moves. A caller with a step reads `boundary` before that step can wait; a pass with no step reads it in
    # its first unit, together with the set of notes.
    own = None
    # `held_back` names, per project, the note the pass could not get past. Every note captured after it has
    # left the pass, so a note that is held later is older than the one named: the newest hold replaces it.
    seen, held_back = set(), {}
    # The vault failure the pass stopped at, as (note, code, reason): no note can be published past it.
    stopped = None
    # Whether a consultation of this pass got past the vault's checks (`Editor.vault_passed`).
    service.editor.vault_passed = False
    # What the answers of this pass accounted for, note by note (`[editor] coverage`).
    service.editor.accounted = {}
    # Whether the executor command was asked which instructions it gives the model (once a pass).
    # The sources this pass already sent through a batch whose answer never accounted for them: each of
    # them runs the single-source path in this same pass, so `batch_members` never takes one of them into
    # a batch again and no later batch of the pass spends a second conversation on a note that is about
    # to be published alone.
    alone = set()
    # The batch size this pass came down to, for each project whose batch the model did not answer, and the
    # notes of those batches: with --ready they keep their turn in this pass, like a note sent alone.
    sizes, unanswered = {}, set()
    # The notes this pass began with, by project: `waiting` is read over them, so a note captured during
    # the pass belongs to the next one and is not counted as left behind. With --ready, the projects that
    # reached the number in that same first read (readiness is counted once, not re-counted per round).
    snapshot, ready_projects = None, None
    while len(seen) < limit:
        if should_stop is not None and should_stop():
            raise Stopping()
        with step():
            try:
                if own is None:
                    if boundary is None:
                        boundary = capture_boundary(service.journal.conn)
                    own = {row['id'] for row in service.journal.conn.execute(
                        "SELECT id FROM operations WHERE intent='create' AND terminal=0 AND rowid<=?",
                        (boundary,)).fetchall()}
                pending = [(operation, request) for operation, request in pending_operations(service)
                           if operation['id'] in own]
                if snapshot is None:
                    snapshot = {operation['id']: request.get('project') for operation, request in pending}
                waiting = [(operation, request) for operation, request in pending if operation['id'] not in seen]
                # The later sources of a project this pass could not get past: they stay waiting, named here
                # before anything else narrows the list, so one blocked note never lets the notes behind it
                # overtake it inside the same pass and is never silently dropped from the pass's own report.
                # Only the notes captured after the blocker are held: a note ahead of it is older, overtakes
                # nothing, and one of them a batch sent alone still owes its single-source turn to this pass.
                place = {operation['id']: index for index, (operation, _request) in enumerate(pending)}
                for project, (blocker, code) in held_back.items():
                    if blocker not in place:
                        continue  # another attempt settled it meanwhile: nothing is left to overtake
                    first_held = place[blocker]
                    for operation, request in waiting:
                        if (request.get('project') != project or operation['id'] in seen
                                or place[operation['id']] < first_held):
                            continue
                        seen.add(operation['id'])
                        reason = (HELD_REASONS.get(code, 'left waiting (' + str(code) + ')')
                                  if operation['id'] == blocker else 'held back by the older note ' + blocker)
                        report['skipped'].append({'operation_id': operation['id'], 'error_code': code,
                                                  'reason': reason})
                waiting = [(operation, request) for operation, request in waiting if operation['id'] not in seen]
                if ready:
                    if ready_projects is None:
                        ready_projects = {project for project, ids in first_pass_by_project(waiting).items()
                                          if len(ids) >= ready_at}
                    remaining = first_pass_by_project(waiting)
                    active = {project for project in ready_projects
                              if len(remaining.get(project, ())) >= ready_at}
                    # A note a batch of this pass sent alone stays in the pass whatever its project's count
                    # has dropped to: the pass took it into that batch, so it owes it the single-source turn.
                    # It keeps that turn only while no older note of its project waits ahead of it: the pass
                    # takes no more batches of that project, and the note alone would pass the older one.
                    kept, left, owed = [], set(), alone | unanswered
                    for operation, request in waiting:
                        project = request.get('project')
                        if project in active or (operation['id'] in owed and project not in left):
                            kept.append((operation, request))
                        else:
                            left.add(project)
                    waiting = kept
                if not waiting:
                    break
                operation, request = waiting[0]
                # Polling the intake alone is cheap. Once an older note leaves it, the pending list is read
                # again, because that note now goes first.
                moved = False
                while True:
                    # A note captured after the pass began is newer than every note of the pass, whatever its
                    # stamp says after a clock step: it is never ahead of one.
                    ahead = [row for row in notes_in_intake(service, operation['id'])
                             if row['id'] not in report['stalled'] and row['id'] in own]
                    if not ahead:
                        break
                    moved = True
                    turns.ahead(ahead[0])
            except sqlite3.Error as error:
                # The journal is busy before any note was chosen: wait, or leave the rest for the next pass.
                if not sqlite_busy(error):
                    raise
                if turns.busy_listing():
                    continue
                break
            if moved:
                continue
            batch = []
            try:
                # Before each note or batch is consulted, and only when there is one: the executor must give
                # the model this build's instructions (`instructions_standing`, which remembers its answer, so
                # the command is started once in ten minutes and not once a note).
                require_same_instructions(executor or configured_executor(service), service.config)
                # A head whose publication is decided takes the single-source turn, which settles it from that
                # publication before anything else of the turn can refuse it (`publish`).
                ceiling = sizes.get(request['project'], service.config.batch_max_sources)
                batch = (batch_members(service, waiting, min(ceiling, limit - len(seen)), alone=alone)
                         if service.config.batch_apply and not service.editor.publication_decided(operation['id'])
                         else [])
                if len(batch) > 1:
                    # One conversation and one commit for the head of the waiting list and the later sources
                    # of its project; each member still settles on its own row and in its own bucket.
                    outcome = publish_batch(service, batch, executor)
                    moved, sent_alone = False, False
                    _report_unsettled(report, batch, outcome)
                    smaller = _smaller_batch(outcome)
                    if smaller is not None:
                        sizes[request['project']] = smaller
                        unanswered.update(outcome)
                        continue
                    for operation_id, item in outcome.items():
                        if item['state'] == 'waiting':
                            if item.get('alone'):
                                alone.add(operation_id)
                                sent_alone = True
                            continue
                        seen.add(operation_id)
                        report[item['state']].append(operation_id)
                        moved = True
                    blocked = [member['id'] for member, _request, _origin in batch
                               if (outcome.get(member['id']) or {}).get('blocked')]
                    if blocked:
                        # No note can be published until the vault is repaired: every note keeps its turn.
                        stopped = (blocked[0], outcome[blocked[0]]['code'], outcome[blocked[0]]['blocked'])
                        break
                    # The earliest member this batch could not claim, one its quota deferral left unconsulted,
                    # or one parked for a refusal the vault caused (its claim is still to come, as on the
                    # single-source path below) holds the rest of its project back for the rest of the pass: a
                    # batch never passes an older note, and the pass must not start a later batch of that
                    # project that does. A source the batch dropped for its own budget (`E_BUDGET`, which no
                    # other attempt stands behind) or left behind an older note (no code) keeps its place in
                    # the next batch.
                    for member, _request, _origin in batch:
                        item = outcome.get(member['id']) or {}
                        if (item.get('state') == 'deferred'
                                or item.get('state') == 'waiting' and item.get('code') in UNCHARGED
                                or item.get('state') == 'parked' and item.get('code') in UNCHARGED_REFUSALS):
                            held_back[batch[0][1]['project']] = (member['id'], item.get('code') or 'E_CLAIM')
                            break
                    if not moved and not sent_alone:
                        # Nothing this batch touched left the waiting list: name the head and move on, so a
                        # source another attempt holds never spins the pass. A member the answer sent alone
                        # did leave it — the same pass publishes it on the single-source path — so the head
                        # of an exhausted batch is never named here: it would spend the pass's waiting budget
                        # on a note the batch charged nothing for, and the notes behind it would never be
                        # consulted.
                        seen.add(operation['id'])
                        report['skipped'].append({'operation_id': operation['id'],
                                                  'error_code': outcome[operation['id']]['code'] or 'E_BUSY'})
                    continue
                if service.editor.deferred_until(operation['id']) is not None:
                    # The head waits for its quota reset. Its project is held back for the rest of the pass,
                    # because the next note of that project would otherwise become the head and be published
                    # ahead of the older one.
                    seen.add(operation['id'])
                    report['deferred'].append(operation['id'])
                    held_back[request['project']] = (operation['id'], 'E_QUOTA')
                    continue
                result = publish(service, operation['id'], request, executor, now=True)
            except VaultFailure as error:
                # No note can be published until the vault is repaired, so no further note is tried: each one
                # would meet the same failure. This note keeps its key, its row and its turn.
                stopped = (operation['id'], error.code, str(error))
                break
            except (KelmoError, sqlite3.Error) as error:
                contention = (sqlite_busy(error) if isinstance(error, sqlite3.Error)
                              else error.code in UNCHARGED)
                if not contention:
                    raise
                if turns.held(operation['id']):
                    continue
                seen.add(operation['id'])
                code = 'E_BUSY' if isinstance(error, sqlite3.Error) else error.code
                report['skipped'].append({'operation_id': operation['id'], 'error_code': code})
                # The pass spent its waiting budget on this note and left it waiting: its project is held
                # back for the rest of the pass, so the notes behind it wait for it instead of overtaking it.
                held_back[request['project']] = (operation['id'], code)
                continue
            except AssertionError:
                raise  # a broken invariant (the baton's, a shared registry changed in place) ends the pass
            except Exception as error:  # noqa: BLE001 - one note's fault must not end the pass for every note
                if len(batch) > 1:
                    # The fault is the batch's and names no note of it, like a conversation that ends with no
                    # proposal the editor can read: each note takes the single-source path in this same pass.
                    # Asking them as a batch again would spend one more conversation per note still waiting,
                    # on every pass, for as long as the fault lasts. A note that faults alone too is named
                    # below, on its own turn.
                    print(f'kelmo: a batch of {len(batch)} notes led by {operation["id"]} failed in the apply pass '
                          f'({type(error).__name__}: {error}); each of them is tried alone', file=sys.stderr,
                          flush=True)
                    alone.update(member['id'] for member, _request, _origin in batch)
                    continue
                # The note keeps its journal state: a publication it already committed is finished by recovery
                # on its next turn, as after a crash. It is named here, and the pass goes on with the next note,
                # of its own project too: unlike a held claim or a quota wait, a fault does not clear by
                # itself, so holding the project back behind it would stall that project on every pass.
                print(f'kelmo: note {operation["id"]} failed in the apply pass ({type(error).__name__}: {error}); '
                      'it is tried again on the next pass', file=sys.stderr, flush=True)
                seen.add(operation['id'])
                report['skipped'].append({'operation_id': operation['id'], 'error_code': 'E_INTERNAL'})
                continue
            seen.add(operation['id'])
            state = result['state']
            bucket = ('applied' if state == 'applied' else 'parked' if state == 'parked'
                      else 'failed' if state == 'failed' else 'deferred')
            report[bucket].append(operation['id'])
            if bucket == 'deferred':
                # The consultation met a quota signal and the note is still archived: its project waits for
                # its reset instead of letting the notes behind it publish ahead of it.
                held_back[request['project']] = (operation['id'], 'E_QUOTA')
            elif bucket == 'parked' and result.get('error_code') in UNCHARGED_REFUSALS:
                # Refused for a reason the vault caused (a generation that moved, a request that changed under
                # its open row, a union refused whole): the note is asked again on the next pass and its claim
                # is still to come, so its project waits for it. A newer note may correct an older one, and the
                # other order would leave the older claim standing.
                held_back[request['project']] = (operation['id'], result['error_code'])
    from .alerts import VaultWatch
    if report['applied']:
        # A note published in this pass ends any outage on record, also when a new one stops the pass later:
        # the owner hears that the old one is over and then, at once, of the new one.
        VaultWatch.for_service(service).published()
    elif stopped is None and service.editor.vault_passed:
        # Nothing was published, but the vault took a publication check and nothing stopped the pass: the
        # outage on record is over, so a new one is told when it starts, not at the old one's reminder.
        VaultWatch.for_service(service).published(applied=False)
    published = [service.editor.accounted[operation_id] for operation_id in report['applied']
                 if operation_id in service.editor.accounted]
    if published:
        # What became of the units of the notes this pass published: how many reached an item, how many
        # were left under each reason, and how many are in neither. The last is the loss nobody decided on,
        # so it is said aloud; each note's trace names its own units.
        from . import coverage
        report['coverage'] = coverage.totals(published)
        if report['coverage']['open']:
            try:
                print(f"kelmo: the answers of this pass left {report['coverage']['open']} of "
                      f"{report['coverage']['units']} units of {report['coverage']['notes']} notes in no item and "
                      "under no reason; `kelmo trace` of a note names its own", file=sys.stderr, flush=True)
            except OSError:
                pass
    if stopped is not None:
        operation_id, code, reason = stopped
        report['blocked'] = {'operation_id': operation_id, 'error_code': code, 'reason': reason}
        print(f'kelmo: the apply pass stopped at note {operation_id}: no note can be published ({code}: {reason}); '
              'every waiting note keeps its turn and is not charged', file=sys.stderr, flush=True)
        if code != 'E_EXECUTOR':
            # An executor that gives the model other instructions has its own record and its own daily
            # message (`instructions_standing`); the vault's outage record is not opened or closed for it.
            VaultWatch.for_service(service).blocked(operation_id, code, reason)
    if snapshot is not None:
        # What this pass left, by project: the notes it began with that it did not settle. A note that was
        # deferred, held or stopped short of the pass's own limit still waits, so it is named here.
        settled = set(report['applied']) | set(report['parked']) | set(report['failed'])
        left = {}
        for operation_id, project in snapshot.items():
            if operation_id not in settled:
                left[project] = left.get(project, 0) + 1
        report['waiting'] = left
    return report


def pending_summaries(service, project=None, limit=20, *, registry=None):
    """The pending lines of waiting notes, newest last, for a project (or every project)."""
    lines = []
    for operation, request in pending_operations(service, project, include_unarchived=True, registry=registry):
        if request.get('pending'):
            lines.append({'operation_id': operation['id'], 'project': request.get('project'),
                          'state': operation['state'], 'pending': request['pending']})
    return lines[-limit:]
