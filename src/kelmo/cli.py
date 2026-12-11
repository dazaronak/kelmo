"""The public CLI for humans, coding agents and local automation."""
import contextvars
import io
import json
import os
import shlex
import shutil
import sqlite3
import sys
import tempfile
import threading
from contextlib import nullcontext, redirect_stdout
from pathlib import Path

from . import __version__, timings
from .errors import KelmoError
from .interface import UsageError, build_parser, vault_from_environment

DEFAULT_ROOT = Path.home() / '.local/share/kelmo/default'
EXECUTOR_INPUT_LIMIT = 8 * 1048576


def selected_root(args):
    """The vault this call works on: `--vault`, else the vault named once by KELMO_VAULT, else the default."""
    return args.vault or vault_from_environment() or DEFAULT_ROOT


def _readonly_hook_journal(config):
    """Expose existing journal read methods without opening a writer or running schema setup."""
    from .journal import Journal
    path = config.state / 'journal.sqlite3'
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise KelmoError('E_STATE', 'Pending updates unavailable: operation journal path is unsafe.')
    if not path.exists():
        return None
    if not path.is_file():
        raise KelmoError('E_STATE', 'Pending updates unavailable: operation journal is not a regular file.')
    class Reader:
        get = Journal.get
        source_metadata = Journal.source_metadata
    reader = Reader()
    try:
        reader.conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)
        reader.conn.row_factory = sqlite3.Row
    except sqlite3.Error as error:
        raise KelmoError('E_STATE', 'Pending updates unavailable: operation journal could not be opened.') from error
    return reader


def read_source(name):
    lent = _BORROWED_INPUT.get()
    if lent is not None:
        # Inside the state core: the CLI read and checked the file on its side and sent the content.
        try:
            content, filename = lent['sources'][name]
        except (KeyError, TypeError, ValueError) as error:
            raise KelmoError('E_INPUT', 'The selected source was not sent with the command.') from error
        return content, filename
    if name == '-':
        return sys.stdin.read(1048577), 'stdin.md'
    path = Path(name).expanduser()
    if path.is_symlink() or any(part == '.env' or part.startswith('.env.') for part in path.resolve().parts):
        raise KelmoError('E_INPUT', 'This path cannot be used as a memory source.')
    if not path.exists():
        raise KelmoError('E_INPUT', 'The selected source file does not exist.')
    if not path.is_file():
        raise KelmoError('E_INPUT', 'The selected source must be a regular Markdown file.')
    if path.stat().st_size > 1048576:
        raise KelmoError('E_INPUT', 'Source exceeds the one MiB intake limit.')
    return path.read_text(encoding="utf-8"), path.name


def read_input(limit):
    """Standard input of the command, at most `limit` characters; inside the state core, what the CLI sent."""
    lent = _BORROWED_INPUT.get()
    if lent is not None:
        return (lent.get('stdin') or '')[:limit]
    return sys.stdin.read(limit)


def shared_opener(root, profile_path):
    """None for a local vault; under --server-profile, the opener of shared Services for that server
    (server.shared_service): background work without a client, a client's own work with its id."""
    if profile_path is None:
        return None
    from .server import ServerProfile, shared_service
    path = Path(profile_path)
    ServerProfile.load(path)

    def open_service(client_id):
        # Read again on every open, so a fence set after the worker started holds its next job.
        return shared_service(root, ServerProfile.load(path), client_id)

    def fenced():
        try:
            return ServerProfile.load(path).fenced
        except KelmoError:
            return True  # an unreadable profile writes nothing
    open_service.fenced = fenced
    return open_service


# Commands the installed CLI sends to the vault's daemon instead of opening the journal itself. A source
# file or standard input is read and checked by the CLI and sent as content. Hooks (phase 8), the worker
# and the operator verbs move with their phases.
DAEMON_COMMANDS = frozenset({'status', 'trace', 'logs', 'show', 'forget', 'list', 'search', 'graph', 'pages',
                             'page', 'queue', 'add', 'promote', 'create', 'reconcile', 'register', 'remove', 'move',
                             'merge', 'mark', 'tool', 'context', 'resolution', 'worker', 'dream', 'client'})
STDIN_COMMANDS = frozenset({'tool', 'resolution'})
# What a state core lends to a command it runs for the CLI (`state.cli`): its Service, and the command's
# sources and standard input as the CLI sent them.
_BORROWED_SERVICE = contextvars.ContextVar('kelmo_cli_service', default=None)
_BORROWED_INPUT = contextvars.ContextVar('kelmo_cli_input', default=None)
# What the edge core lends to a command it runs for the CLI (`edge.cli`): its SharedClient.
_BORROWED_CLIENT = contextvars.ContextVar('kelmo_cli_client', default=None)


class DaemonEmbedding:
    """The embedding provider's health as the vault's running daemon reports it. A provider started by
    `[embedding] command` lives behind the daemon's embedding core, so `kelmo doctor`, which checks the vault in
    its own process, cannot reach it and asks the daemon for that one answer."""

    def __init__(self, root):
        self.root = root

    def embedding_health(self):
        from .core import daemon_client
        return daemon_client.call(self.root, 'state.embedding_health', {}, seconds=30.0)


def daemon_embedding(root):
    """A DaemonEmbedding when a daemon owns this vault now, else None. Nothing is started for the question."""
    from .config import ClientProfile
    from .core.daemon_admin import lock_free
    resolved = Path(root).expanduser().resolve()
    try:
        if ClientProfile.selected(resolved) or lock_free(resolved):
            return None
    except (KelmoError, OSError):
        return None
    return DaemonEmbedding(resolved)


def routed(args):
    """True when the installed CLI sends this call to the daemon: `worker daemon` is the long-lived loop the
    daemon itself replaces, and Dreaming other than run and apply edits its settings locally."""
    if args.command not in DAEMON_COMMANDS or getattr(args, 'server_profile', None) is not None:
        return False
    if args.command == 'worker':
        return args.action == 'run'
    if args.command in ('client', 'hot', 'action', 'compat'):
        # On a client root these use the outbox or its caches, which the edge daemon owns; `client init` creates
        # the root. On a local vault `client`, `action` and `compat` are refused anyway, `hot` reads in place.
        from .config import ClientProfile
        if args.command == 'client' and args.action == 'init':
            return False
        return ClientProfile.selected(selected_root(args))
    if args.command == 'dream':
        # Dreaming runs on the server: a client root's daemon serves no dream job, and dispatch refuses it.
        from .config import ClientProfile
        return args.action in ('run', 'apply') and not ClientProfile.selected(selected_root(args))
    return True


def attach_client(root, profile, client_id, launcher, kelmod):
    """`serve-client` under the installed launcher: start the vault's daemon if none runs, then become
    `kelmod attach --protocol auto` for this client. A daemon that cannot start is answered as a /1 refusal."""
    from .core import daemon_client
    from .server import PROTOCOL, write_frame
    def refuse(code, message):
        write_frame(sys.stdout.buffer, {'protocol': PROTOCOL, 'request_id': None, 'ok': False,
                                        'error': {'code': code, 'message': message, 'retryable': True}})
        return 1
    try:
        daemon_client.ensure(root, kelmod=kelmod, launcher=launcher, server_profile=profile)
        runtime = daemon_client.runtime_dir(Path(root).expanduser().resolve())
        os.execv(kelmod, [str(kelmod), 'attach', '--client-id', client_id, '--protocol', 'auto',
                          '--runtime-dir', str(runtime)])
    except KelmoError as error:
        return refuse(error.code, str(error))
    except OSError as error:
        # The /1 channel is stdout: a traceback there would be read as a frame.
        return refuse('E_RUNTIME', f'The daemon could not be started: {error.strerror or error}')


def through_daemon(args, argv, launcher):
    """Runs a DAEMON_COMMANDS call in the vault's daemon, starting an ephemeral one when none runs. Dreaming
    runs as the daemon's dream job, so it never overlaps a scheduled run."""
    from .core import daemon_client
    root = selected_root(args)
    if args.command == 'dream':
        path = daemon_client.ensure(root, kelmod=Path(launcher).parent / 'kelmod', launcher=launcher)
        options = {'action': args.action}
        if getattr(args, 'ready', False):
            options['ready'] = True
        # A service daemon outlives this call, so the wait is only for the answer. A daemon started for the
        # call ends once nobody is connected and stops the pass with it: there the call waits for the pass.
        service = daemon_client.service_owned(root)
        try:
            result = daemon_client.call(root, 'state.job_run', {'job': 'dream', 'options': options}, path=path,
                                        seconds=WAIT_CALL_SECONDS if service
                                        else daemon_client.LONGEST_CALL_SECONDS)
        except KelmoError as error:
            if error.code == 'E_BUSY':
                return {'state': 'busy'}  # what the local run answers while another holds dreaming.lock
            if error.code == 'E_DEADLINE' and service:
                # The wait for the answer ended, the pass did not: the service's dream job runs to its end
                # whoever still listens, and a second call meets it as `busy`.
                return {'state': 'running',
                        'reason': 'The pass is still running in the daemon after '
                                  + str(int(WAIT_CALL_SECONDS // 60)) + ' minutes; `kelmo daemon status` '
                                  'shows it under jobs while it runs.'}
            raise
        if result.get('state') == 'unconfigured':
            raise KelmoError('E_CONFIG', 'Configure Dreaming before running it.')
        return result
    body = {'argv': list(argv) if args.vault else [*argv, '--vault', str(Path(root).expanduser().resolve())]}
    if getattr(args, 'file', None):
        body['sources'] = {args.file: list(read_source(args.file))}
    if args.command in STDIN_COMMANDS and not (args.command == 'resolution'
                                               and args.action in ('list', 'claim', 'reopen')):
        body['stdin'] = sys.stdin.read(EXECUTOR_INPUT_LIMIT + 1)
    path = daemon_client.ensure(root, kelmod=Path(launcher).parent / 'kelmod', launcher=launcher)
    from .config import ClientProfile
    op = 'edge.cli' if ClientProfile.selected(root) else 'state.cli'
    # After a cut, a command that changes nothing, or one whose own key the server settles once, may go again.
    resend = served_while_fenced(args) or (args.command in KEY_SETTLED_COMMANDS
                                           and bool(getattr(args, 'idempotency_key', None)))
    return daemon_client.call(root, op, body, path=path, resend=resend,
                              seconds=WAIT_CALL_SECONDS if getattr(args, 'wait', False) or (
                                  args.command in PAGE_COMMANDS and args.apply) else 60.0)


# Commands whose `state.cli` handler hands `--idempotency-key` to the service, which settles the key once: sent
# again after a cut, they answer what the first send did. `register` takes the option for shared clients only.
KEY_SETTLED_COMMANDS = frozenset({'create', 'add', 'promote'})

# A `--wait` call follows the operation through its model calls; a page command publishes before it answers, and the
# edge core waits for that up to `client.PUBLICATION_SECONDS`, so this stays the longer of the two.
PAGE_COMMANDS = frozenset({'remove', 'move', 'merge', 'mark'})
WAIT_CALL_SECONDS = 900.0


# What `state.cli` still runs on a fenced server: commands that change nothing a cutover or a copy depends on.
# Everything else waits for the fence to be lifted, as a client's write and a job do.
FENCED_COMMANDS = frozenset({'status', 'trace', 'logs', 'show', 'list', 'search', 'pages', 'page', 'context'})
FENCED_ACTIONS = {'queue': ('action', frozenset({'list'})), 'resolution': ('action', frozenset({'list'})),
                  'graph': ('graph_action', frozenset({'stats', 'read', 'query'}))}


def served_while_fenced(args):
    if args.command in FENCED_COMMANDS:
        return True
    field, allowed = FENCED_ACTIONS.get(args.command, (None, frozenset()))
    return field is not None and getattr(args, field, None) in allowed


# Standard output is process-wide: two borrowed parses at once silence it one after the other, or the second would
# restore the first one's buffer. A parse error raises UsageError (`interface.Parser.error`) without printing.
_SILENCED = threading.Lock()


def run_borrowed(service, argv, sources=None, stdin=None, *, fenced=False, lease=None):
    """`state.cli` in the state core: parse and dispatch one CLI call over the core's own Service. `fenced`:
    the server profile is fenced, so only commands that change nothing are run. `lease(reads_only)`, when
    given, is a context manager that yields the Service for this call: a command that changes nothing then
    need not wait for the writer, which a Dreaming pass can hold for minutes."""
    parser, commands = build_parser(__version__)
    try:
        with _SILENCED, redirect_stdout(io.StringIO()):
            args = parser.parse_args(argv)
    except SystemExit as error:
        raise UsageError('Invalid command arguments.') from error
    if not routed(args) or args.command == 'dream':
        raise KelmoError('E_INPUT', f'`{args.command}` is not run by the daemon this way.', 2)
    if fenced and not served_while_fenced(args):
        raise KelmoError('E_FENCED', 'This server profile is fenced; the command waits until the fence is lifted.')
    args._kelmo_acknowledge = lambda _: None
    args.launcher = 'kelmo'
    if lease is None:
        return _dispatch_borrowed(service, args, commands, sources, stdin)
    with lease(served_while_fenced(args)) as leased:
        return _dispatch_borrowed(leased, args, commands, sources, stdin)


def _dispatch_borrowed(service, args, commands, sources, stdin):
    token = _BORROWED_SERVICE.set(service)
    lent = _BORROWED_INPUT.set({'sources': sources or {}, 'stdin': stdin})
    try:
        return dispatch(args, commands)
    finally:
        _BORROWED_INPUT.reset(lent)
        _BORROWED_SERVICE.reset(token)


def leaves_outbox_free(argv):
    """True for a command the edge core runs without holding the outbox throughout; each step takes it only where it
    touches it. `status` and `client status` read the outbox and ask the server. A page command and `queue cancel`
    send one write that never enters the outbox, and a hook must not wait for the publication behind it."""
    parser, _commands = build_parser(__version__)
    try:
        with _SILENCED, redirect_stdout(io.StringIO()):
            args = parser.parse_args(argv)
    except (SystemExit, UsageError):  # the borrowed run refuses it with its own error
        return False
    return (args.command == 'status' or args.command in PAGE_COMMANDS
            or (args.command, getattr(args, 'action', None)) in (('client', 'status'), ('queue', 'cancel')))


def run_borrowed_client(client, argv, sources=None, stdin=None, *, root=None):
    """`edge.cli` in the edge core: parse and dispatch one CLI call over the core's own SharedClient, for the
    core's own client root only."""
    parser, commands = build_parser(__version__)
    try:
        with _SILENCED, redirect_stdout(io.StringIO()):
            args = parser.parse_args(argv)
    except SystemExit as error:
        raise UsageError('Invalid command arguments.') from error
    if not routed(args) or args.command == 'dream':
        raise KelmoError('E_INPUT', f'`{args.command}` is not run by the daemon this way.', 2)
    if root is not None and Path(selected_root(args)).expanduser().resolve() != Path(root).resolve():
        raise KelmoError('E_INPUT', 'The edge daemon runs commands for its own client root only.', 2)
    args._kelmo_acknowledge = lambda _: None
    args.launcher = 'kelmo'
    token = _BORROWED_CLIENT.set(client)
    lent = _BORROWED_INPUT.set({'sources': sources or {}, 'stdin': stdin})
    try:
        return dispatch(args, commands)
    finally:
        _BORROWED_INPUT.reset(lent)
        _BORROWED_CLIENT.reset(token)


def dispatch(args, commands):
    if args.command == 'executor':
        from .executor import IDENTIFY, identity, resolve
        from .quota import QuotaWait
        # A complete one-MiB source can expand sixfold when JSON-escaped.
        raw = sys.stdin.read(EXECUTOR_INPUT_LIMIT + 1)
        if len(raw.encode()) > EXECUTOR_INPUT_LIMIT:
            raise KelmoError('E_INPUT', 'Executor input exceeds size limit.')
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get('task') == IDENTIFY:
            # The worker asks which instructions this install gives a model. No provider is called.
            return {'kelmo': identity()}
        # The worker sends a job's conversation beside its payload; it is never model input.
        conversation = payload.pop('conversation', None) if isinstance(payload, dict) else None
        deadline = payload.pop('deadline_seconds', None) if isinstance(payload, dict) else None
        if args.provider_home is not None:
            if args.provider not in ('claude', 'codex'):
                raise KelmoError('E_CONFIG', 'Provider home applies to claude and codex.')
            # The native CLI reads its login and settings from this directory.
            os.environ['CLAUDE_CONFIG_DIR' if args.provider == 'claude' else 'CODEX_HOME'] = str(
                args.provider_home.expanduser().resolve())
        try:
            return resolve(args.provider, args.model, payload,
                           executable=str(args.provider_executable) if args.provider_executable else None,
                           command=json.loads(args.command_json) if args.command_json else None,
                           effort=args.effort, timeout=args.timeout, conversation=conversation,
                           deadline=deadline)
        except QuotaWait as wait:
            answer = {'outcome': 'quota_wait', 'reset_at': wait.reset_at}
            if wait.reason is not None:
                answer['reason'] = wait.reason
            return answer
    if args.command == 'setup':
        from .install.setup import setup
        args.vault = selected_root(args)
        return setup(args)
    if args.command == 'install':
        from .install.instructions import install_instructions
        return install_instructions(args.instructions, disable_native=args.disable_native_memory)
    if args.command == 'daemon':
        from .core import daemon_admin
        target = selected_root(args)
        if args.action == 'status':
            return daemon_admin.status(target)
        if args.action == 'start':
            return daemon_admin.start(target, args.home)
        if args.action == 'stop':
            return daemon_admin.stop(target)
        if args.action == 'run':
            daemon_admin.run(target)
        return daemon_admin.uninstall(target, args.home, apply=args.apply)
    if args.command == 'uninstall':
        from .install.removal import uninstall
        return uninstall(args)
    if args.command == 'core-spec':
        from .config import ClientProfile
        from .core.spec import build, build_edge
        if ClientProfile.selected(selected_root(args)):
            return build_edge(selected_root(args), runtime_dir=args.runtime_dir, http_port=args.http_port)
        return build(selected_root(args), server_profile=getattr(args, 'server_profile', None),
                     runtime_dir=args.runtime_dir, readers=args.readers, schedule=not args.no_schedule,
                     worker_config=args.worker_config, http_port=args.http_port)
    if args.command == 'version':
        return {'version': __version__}
    if args.command == 'help':
        return {'version': __version__, 'commands': sorted(commands.choices),
                    'writer_modes': ['local', 'shared'], 'remote': True, 'installer_parity_verified': False,
                    'output_schema_version': 1, 'shared_client_protocol': 'kelmo-client/1'}
    if args.command == 'completion':
        names = ' '.join(commands.choices)
        script = ('complete -W ' + repr(names) + ' kelmo\n' if args.shell == 'bash' else
                  '#compdef kelmo\n_arguments "1:command:(' + names + ')"\n')
        return {'script': script}
    root = selected_root(args)
    if args.command in ('project', 'projects', 'link', 'unlink'):
        from . import projects
        if args.command == 'project':
            return (projects.add(root, args.name) if args.action == 'add'
                    else projects.rename(root, args.old, args.new))
        if args.command == 'projects':
            return projects.list_projects(root)
        if args.command == 'link':
            return projects.link(root, args.project, args.directory)
        return projects.unlink(root, args.directory, project=args.project)
    if args.command == 'hub':
        from .config import Config, ClientProfile
        from .hub_embed import import_lines, select, write_block
        shared = ClientProfile.selected(root)
        config = ClientProfile.load(root) if shared else Config.load(root)
        current = args.current or (config.state / 'hot' / 'current' if shared else config.wiki.parent / 'hot')
        lines = import_lines(current, args.project, strict=getattr(args, 'strict', False),
                             scope=getattr(args, 'scope', 'both'))
        if args.action == 'import':
            if not args.file:
                return {'text': lines}
            result = write_block(args.file, lines)
            select(config, args.project, 'claude', args.file, current, scope=args.scope, strict=args.strict,
                   hook_file=args.hook_file)
            return result
        full = Path(current) / (args.project + '.full.md')
        if not full.is_file() or full.is_symlink():
            raise KelmoError('E_HOT', f'Combined project view is missing: {full}')
        text = full.read_text(encoding='utf-8').rstrip('\n')
        target = args.file or Path.cwd() / 'AGENTS.md'
        result = write_block(target, text)
        select(config, args.project, 'codex', target, current, hook_file=args.hook_file)
        return result
    if args.command == 'dream':
        from .config import ClientProfile
        if ClientProfile.selected(root):
            raise KelmoError('E_CAPABILITY', '`kelmo dream` runs on the server; the shared client does not provide it.')
        from .dreaming_cli import dispatch as dream_dispatch
        return dream_dispatch(root, args)
    if args.command == 'sync':
        from .knowledge_sync import synchronize
        return synchronize(root, args.remote, args.branch, apply=args.apply, push=args.push)
    if args.command == 'snapshot':
        from .core.instance import offline
        from .migration_cli import snapshot_command
        with offline(root, 'a snapshot'):
            return snapshot_command(root, args)
    if args.command == 'server':
        from . import server_admin as admin
        if args.action == 'init':
            return admin.initialize(root, args.profile, apply=args.apply)
        if args.action == 'status':
            return admin.inspect(root, args.profile)
        if args.action == 'enroll':
            return admin.enroll(root, args.profile, args.client_id, args.machine_tag,
                                repository_ids=args.repository_id, requester=args.requester,
                                replace=args.replace, apply=args.apply)
        if args.action == 'repository':
            return admin.enroll_repository(root, args.profile, args.repository_id, args.root,
                                           args.remote, project=args.project, apply=args.apply)
        if args.action == 'fence':
            return admin.set_fence(root, args.profile, args.fenced, apply=args.apply)
        from .core.instance import offline
        with offline(root, 'rotating the writer'):
            return admin.rotate(root, args.profile, args.writer_id, args.expect_epoch,
                                args.receipt, apply=args.apply)
    if args.command == 'models' and args.action == 'list':
        from .model_selection import catalog
        return catalog(args.query)
    if args.command == 'client' and args.action == 'init':
        from .client import prepare_profile
        try:
            command = json.loads(args.command_json)
            sessions = json.loads(args.sessions_json) if args.sessions_json else None
        except ValueError as error:
            raise KelmoError('E_INPUT', 'Channel command and sessions must be JSON.', 2) from error
        if not isinstance(command, list) or (sessions is not None and not isinstance(sessions, dict)):
            raise KelmoError('E_INPUT', 'Channel command must be a JSON array and sessions a JSON object.', 2)
        return prepare_profile(root, args.authority, command, sessions=sessions, timeout_seconds=args.timeout)
    from .config import ClientProfile
    if ClientProfile.selected(root):
        from .client import dispatch as client_dispatch
        return client_dispatch(root, args, read_source, client=_BORROWED_CLIENT.get())
    if args.command == 'action':
        raise KelmoError('E_CAPABILITY', 'Action CLI updates require an enrolled shared-client profile. '
                        'Local integrations use ActionState with explicit trusted bindings.')
    if args.command == 'client':
        raise KelmoError('E_NOT_INITIALIZED', 'No shared-client profile is configured here; this is a local vault '
                                             'or an empty directory.')
    if args.command=='sessions':
        if args.action == 'review':
            from .session_review import review
            return review(root, provider=args.provider, session_id=args.session_id,
                          transcript_path=args.transcript)
        from .session_control import configure, inspect
        from .session_worker import retry, tick
        if args.action=='pause':
            return configure(root,{'paused':True})
        if args.action=='resume':
            from .config import Config
            if Config.load(root).sessions['mode']=='off':
                raise KelmoError('E_STATE','Enable session memory through setup before resuming.')
            return configure(root,{'paused':False})
        if args.action=='retry':
            return retry(root,args.job_id)
        if args.action=='run':
            from .install.setup import read_json
            from .daemon import validate_config
            from .config import Config
            selected=(args.executor_config or Config.load(root).sessions.get('executor_config')
                      or Config.load(root).state/'executor.json')
            selected=Path(selected)
            config=validate_config(read_json(selected,required=True))
            return tick(root,config['argv'],timeout=config['timeout_seconds'],max_attempts=config['max_attempts'],
                        override_configured_executor=args.executor_config is not None,
                        open_service=shared_opener(root, args.server_profile))
        result=inspect(root)
        if args.action=='show':
            job=next((j for j in result['jobs'] if j['id']==args.job_id),None)
            if job is None:
                raise KelmoError('E_NOT_FOUND','Session job not found.')
            return job
        return result
    if args.command=='hook' and args.action.startswith('session-'):
        from .session_control import capture_hook
        raw=sys.stdin.read(1048577)
        if len(raw.encode())>1048576:
            raise KelmoError('E_INPUT','Hook payload exceeds the input ceiling.')
        return capture_hook(root,args.provider,args.action,json.loads(raw or '{}'))
    if args.command == 'hot':
        from .config import Config
        from .hot import check_all, render
        config = Config.load(root)
        return check_all(config) if args.check_all else render(config, args.cwd)
    if args.command == 'hook' and args.action in ('start', 'prompt'):
        from types import SimpleNamespace
        from .integration import hook, PENDING_WARNING
        from .config import Config
        raw = sys.stdin.read(1048577)
        if len(raw.encode()) > 1048576:
            raise KelmoError('E_INPUT', 'Hook input exceeds size limit.')
        payload = json.loads(raw or '{}')
        if args.provider and isinstance(payload, dict):
            payload['kelmo_provider'] = args.provider
        import inspect
        kwargs = ({'acknowledge': args._kelmo_acknowledge}
                  if hasattr(args, '_kelmo_acknowledge') and 'acknowledge' in inspect.signature(hook).parameters
                  else {})
        config = Config.load(root)
        pending_warning = ''
        try:
            journal = _readonly_hook_journal(config)
        except (KelmoError, sqlite3.Error, OSError):
            journal, pending_warning = None, PENDING_WARNING
        try:
            return hook(SimpleNamespace(root=root, journal=journal, pending_warning=pending_warning),
                        args.action, payload, **kwargs)
        finally:
            if journal is not None:
                journal.conn.close()
    if args.command == 'config':
        from .config import Config
        config = Config.load(root).as_dict()
        return dict(valid=True, **config) if args.action == 'validate' else config
    if args.command == 'models':
        from .model_store import ModelImportError, import_model
        try:
            if args.action == 'import':
                return import_model(root, args.source_directory)
            from .model_selection import local_profile, status, use
            if args.action == 'status':
                return status(root)
            if args.profile:
                if args.model or args.source_directory:
                    raise KelmoError('E_INPUT', 'Choose a profile or a model and local directory, not both.')
                from .install.setup import read_json
                profile = read_json(args.profile, required=True)
            else:
                if not args.model or not args.source_directory:
                    raise KelmoError('E_INPUT', 'Select MODEL --from DIRECTORY, or --profile FILE.')
                profile = local_profile(args.model, args.source_directory, pooling=args.pooling,
                                        normalization=args.normalization, projection=args.projection,
                                        dimension=args.dimension, query_prefix=args.query_prefix,
                                        document_prefix=args.document_prefix)
            return use(root, profile, dry_run=args.dry_run)
        except ModelImportError as error:
            raise KelmoError('E_MODEL_IMPORT', str(error)) from error
        except OSError:
            raise KelmoError('E_MODEL_IMPORT', 'Model files are missing or unreadable; provide complete verified files with --from.') from None
    if args.command == 'doctor':
        from .doctor import diagnose
        return diagnose(root, archive=daemon_embedding(root))
    if args.command == 'admin':
        from .archive_admin import READ_VERBS
        if args.admin_action in READ_VERBS:
            # Read verbs never open the archive writer: they work when the Service cannot.
            from .config import Config
            return administer(args, Config.load(root))
    with timings.stage('engine_import'):
        from .service import Service
    if args.command == 'init':
        interactive = sys.stdin.isatty() and not args.non_interactive and not args.json
        if args.vault is None and interactive:
            root = Path(input(f'Vault directory [{root}]: ').strip() or root)
        label = args.label
        if not label and interactive:
            label = input('Node label: ').strip()
        if not label:
            raise KelmoError('E_INPUT', 'A node label is required; enter one or provide --label.', 2)
        from .initialization import initialize
        return initialize(root, label, wiki_root=args.wiki, project=args.project,
                          git_name=args.git_name, git_email=args.git_email)
    open_service = shared_opener(root, getattr(args, 'server_profile', None))
    borrowed = _BORROWED_SERVICE.get()
    if borrowed is not None:
        # Inside the state core: never a second journal connection beside the core's own.
        if open_service is not None or Path(borrowed.root).resolve() != Path(root).resolve():
            raise KelmoError('E_INPUT', 'The daemon runs commands for its own vault only.', 2)
        opened = nullcontext(borrowed)
    else:
        opened = Service(root) if open_service is None else open_service(None)
    with opened as service:
        if args.command == 'graph':
            if args.graph_action == 'stats':
                return service.graph_stats()
            if args.graph_action == 'rebuild':
                return service.graph_rebuild()
            if args.graph_action == 'read':
                return service.graph_read(args.entity_id)
            return service.graph_query(action=args.query_action, entity_id=args.entity_id,
                                       query=args.query, target_id=args.target_id,
                                       radius=args.radius, relation_filter=args.relation_filter,
                                       limit=args.limit, community_id=args.community_id,
                                       exclude_god_nodes=args.exclude_god_nodes,
                                       min_surprise=args.min_surprise, snapshot=args.snapshot,
                                       assignment=args.assignment)
        if args.command == 'admin':
            return administer(args, service)
        if args.command == 'hook':
            from .integration import hook
            raw = read_input(1048577)
            if len(raw.encode()) > 1048576:
                raise KelmoError('E_INPUT', 'Hook input exceeds size limit.')
            return hook(service, args.action, json.loads(raw or '{}'))
        if args.command == 'resolution':
            from .resolution import Resolution
            resolver = Resolution(service)
            if args.action == 'list':
                return {'jobs': resolver.list()}
            if args.action == 'claim':
                return {'job': resolver.claim()}
            if args.action == 'reopen':
                return {'job': resolver.reopen(args.job_id)}
            raw = read_input(1048577)
            if len(raw.encode()) > 1048576:
                raise KelmoError('E_INPUT', 'Proposal exceeds size limit.')
            return {'operation': resolver.submit(args.job_id, args.token, json.loads(raw))}
        if args.command == 'reconcile':
            return service.reconcile(args.text, args.target)
        if args.command == 'register':
            return service.register(args.targets, kind=args.kind, summary=args.summary, apply=args.apply)
        if getattr(args, 'as_client', None):
            raise KelmoError('E_INPUT', '--as-client applies only on a server host, through its running daemon.')
        captures = (args.command == 'mark' or (args.command == 'merge' and args.file)
                    or (args.command == 'remove' and args.archive_text))
        if captures and args.apply and getattr(service, 'origin', True) is None:
            raise KelmoError('E_ORIGIN', f'On the server host `kelmo {args.command} --apply` archives an evidence '
                                         'note, which needs an origin: add --as-client CLIENT, an enrolled '
                                         'requester client of the server profile.')
        if args.command == 'remove':
            return service.remove_pages(args.targets, apply=args.apply, plan_sha256=args.plan_sha256,
                                        accept_dangling_links=args.accept_dangling_links,
                                        accept_text_loss=args.accept_text_loss, archive_text=args.archive_text)
        if args.command == 'move':
            return service.move_pages(args.sources, args.to_project, apply=args.apply,
                                      plan_sha256=args.plan_sha256)
        if args.command == 'merge':
            from .creation import merge_file
            return service.merge_pages(args.sources, args.into, merge_file=merge_file(args, read_source),
                                       apply=args.apply, plan_sha256=args.plan_sha256,
                                       accept_text_loss=args.accept_text_loss,
                                       accept_dangling_links=args.accept_dangling_links)
        if args.command == 'mark':
            return service.mark_pages(args.targets, facts=args.facts, status=args.status, to=args.to,
                                      priority=args.priority,
                                      unlink=args.unlink, reason=args.reason, apply=args.apply,
                                      plan_sha256=args.plan_sha256)
        if args.command == 'tool':
            from .mcp import compat
            raw = read_input(EXECUTOR_INPUT_LIMIT + 1)
            if len(raw.encode()) > EXECUTOR_INPUT_LIMIT:
                raise KelmoError('E_INPUT', 'Tool input exceeds size limit.')
            return {'result': compat(service, args.tool, json.loads(raw or '{}'))}
        if args.command == 'pages':
            return service.page_index(args.projects)
        if args.command == 'page':
            return service.page_facts(args.target)
        if args.command == 'context':
            return service.editor_context(args.project, args.budget_tokens, args.selected)
        if args.command == 'create':
            content, filename = read_source(args.file) if args.file else (args.text, 'memory.md')
            from .creation import requested_work
            operation = service.create(content, filename, project=args.project, selected=args.target,
                                       rule_change=args.rule_change, budget_tokens=args.budget_tokens,
                                       idempotency_key=args.idempotency_key, new_work=requested_work(args, content),
                                       pending=args.pending)
            if args.wait:
                try:
                    operation = service.run(operation['id'])
                except KelmoError as error:
                    if error.code not in ('E_BUSY', 'E_CLAIM'):
                        raise
                    return {'operation': service.journal.get(operation['id']), 'processing_deferred': True}
            return {'operation': operation, 'processing_deferred': not operation['terminal']}
        if args.command in {'add', 'promote'}:
            content, filename = read_source(args.file)
            operation = service.capture(content, filename, args.role,
                                        'promote' if args.command == 'promote' else 'archive',
                                        args.idempotency_key, supersedes=args.supersedes)
            if args.wait:
                try:
                    operation = service.run(operation['id'])
                except KelmoError as error:
                    if error.code not in ('E_BUSY', 'E_CLAIM'):
                        raise
                    return {'operation': service.journal.get(operation['id']),
                            'processing_deferred': True}
                if operation['state'] == 'captured':
                    return {'operation': operation, 'processing_scheduled': False,
                            'next_step': 'Captured evidence is not scheduled; an authorized writer must submit it for archival or checked promotion.'}
            return {'operation': operation}
        if args.command == 'status':
            return service.status()
        if args.command in {'trace', 'logs'}:
            trace = service.trace(args.operation_id if args.command == 'trace' else args.operation)
            return trace if args.command == 'trace' else {'events': trace['events']}
        if args.command == 'show':
            return service.show(args.memory_id)
        if args.command == 'forget':
            return service.forget(args.memory_id)
        if args.command == 'list':
            return service.list(args.limit, args.offset)
        if args.command == 'search':
            return service.search(args.query, args.limit, with_metadata=True, project=args.project,
                                  tags=args.tags, since=args.since, until=args.until,
                                  client='memory-cli/' + __version__)
        if args.command == 'worker':
            if args.action == 'daemon':
                from .daemon import run
                return run(service, args.executor_config, once=args.once, open_service=open_service)
            if not 1 <= args.limit <= 100:
                raise KelmoError('E_INPUT', 'Worker limit must be between 1 and 100.', 2)
            ids = [args.operation_id] if args.operation_id else service.queued()[:args.limit]
            operations, deferred = [], []
            for operation_id in ids:
                try:
                    operations.append(service.run(operation_id))
                except KelmoError as error:
                    if error.code not in ('E_BUSY', 'E_CLAIM'):
                        raise
                    operations.append(service.journal.get(operation_id))
                    deferred.append(operation_id)
            result = {'operations': operations}
            if deferred:
                result['deferred_operations'] = deferred
            return result
        if args.command == 'queue':
            if args.action == 'retry':
                return {'operation': service.retry(args.operation_id)}
            if args.action == 'cancel':
                return service.cancel_notes(args.operation_ids, reason=args.reason)
            return {'operations': service.queue()}
    raise KelmoError('E_USAGE', 'Unknown command.', 2)


def administer(args, target):
    """One operator verb under a grant naming only that verb; target is the Config for read verbs and the
    Service for the others. purge-authorize records a disposition under the purge capability and removes
    nothing; purge executes a disposition stored that way, read from the vault's journal."""
    from .archive_admin import ArchiveAdmin, operator_grant
    verb = args.admin_action
    config = getattr(target, 'config', target)
    admin = ArchiveAdmin(target, operator_grant(config, {'purge' if verb == 'purge-authorize' else verb}))
    if verb == 'dump':
        if args.output is not None:
            return admin.dump(args.output)
        if args.json:
            raise KelmoError('E_INPUT', 'A JSON response cannot carry database bytes; use --output PATH.', 2)
        directory = Path(tempfile.mkdtemp(prefix='kelmo-dump-'))
        try:
            admin.dump(directory / 'archive.db')
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return {'stream': str(directory / 'archive.db')}
    if verb in OFFLINE_ADMIN_VERBS:
        from .core.instance import offline
        with offline(config.root, f'`admin {verb}`'):
            return _admin_call(admin, verb, args)
    return _admin_call(admin, verb, args)


# Operator verbs that write the archive or the journal: they need the vault without a running daemon.
OFFLINE_ADMIN_VERBS = frozenset({'entity-index', 'reembed', 'backfill', 'purge-authorize', 'purge'})


def _admin_call(admin, verb, args):
    calls = {
        'count': admin.count, 'stats': admin.stats, 'graph': admin.graph,
        'entity-index': admin.entity_index,
        'doctor': lambda: admin.doctor(probe_embedding=args.probe_embedding),
        'backup': lambda: admin.backup(args.directory, args.keep),
        'reembed': lambda: admin.reembed(batch=args.batch, force=args.force),
        'backfill': lambda: admin.backfill(batch=args.batch),
        'search-log': lambda: admin.search_log(args.limit),
        'purge-plan': lambda: admin.purge_plan(args.memory_id),
        'purge-authorize': lambda: admin.authorize_purge(args.memory_id, args.disposition, args.plan_sha256),
        'purge': lambda: admin.purge_report(args.memory_id, args.disposition),
    }
    return calls[verb]()


def _print_admin(verb, result):
    """Plain text for count and backup; other verbs print their JSON on one line."""
    if verb == 'count':
        print(result['count'])
    elif verb == 'backup':
        print(f"{result['path']} {result['bytes']} bytes")
        for name in result['rotated']:
            print(f'rotated out {name}')
    elif verb == 'search-log':
        for record in result['searches']:
            print(json.dumps(record, ensure_ascii=False))
    elif verb == 'doctor':
        for check in result['checks']:
            icon = {'PASS': '+', 'FAIL': 'x', 'SKIP': '-'}.get(check['status'], '!')
            print(f"  [{icon}] {check['name']}: {check['status']}", file=sys.stderr)
            if check['hint'] and check['status'] != 'PASS':
                print(f"      -> {check['hint']}", file=sys.stderr)
    elif verb in ('stats', 'purge-plan', 'purge-authorize', 'purge'):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False))


def _stream(path):
    """Write a dump's bytes to stdout, then remove its private temporary directory."""
    path = Path(path)
    try:
        with path.open('rb') as source:
            while chunk := source.read(1 << 20):
                sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)


def _finish_admin(verb, result, machine):
    """Exit 1 for a failed doctor or unfinished maintenance (failed records)."""
    if 'stream' in result:
        _stream(result['stream'])
        return 0
    failed = result.get('status') == 'failed' or bool(result.get('failed'))
    envelope = {'schema_version': 1, 'ok': not failed, 'result': result}
    if failed:
        envelope['error'] = (
            {'code': 'E_HEALTH', 'message': 'Archive health checks failed; inspect the checks.'} if verb == 'doctor'
            else {'code': 'E_PROCESSING', 'message': 'Maintenance did not finish; inspect the failed and stale '
                                                     'records, then run it again.'})
    if machine:
        print(json.dumps(envelope, ensure_ascii=False))
    else:
        _print_admin(verb, result)
        if failed and verb != 'doctor':
            print(envelope['error']['message'], file=sys.stderr)
    return int(failed)


def main(argv=None, *, executable='kelmo'):
    """Run one call, then write its stage times when it asked for them (`--timings` or KELMO_TIMINGS)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    timings.start(reporting='--timings' in argv or timings.enabled_by_environment())
    try:
        return call(argv, executable=executable)
    finally:
        timings.report()


def call(argv, *, executable='kelmo'):
    machine = '--json' in argv
    try:
        parser, commands = build_parser(__version__)
        help_output = io.StringIO()
        try:
            with redirect_stdout(help_output), timings.stage('parse'):
                args = parser.parse_args(argv)
        except SystemExit as error:
            if error.code:
                raise UsageError('Invalid command arguments.') from error
            result = {'version': __version__} if '--version' in argv else {'help': help_output.getvalue()}
            if machine:
                print(json.dumps({'schema_version': 1, 'ok': True, 'result': result}))
            else:
                print(help_output.getvalue(), end='')
            return 0
        machine = args.json
        acknowledgements = []
        args._kelmo_acknowledge = acknowledgements.append
        args.launcher = executable  # how a hook starts its detached flusher
        timings.set_command(args.command)
        if getattr(args, 'timings', False):
            timings.enable()
        if args.command == 'broker':
            from .broker_launcher import run
            timings.disarm()
            child = args.child[1:] if args.child[:1] == ['--'] else args.child
            return run(json.loads(args.command_json), child, fds_env=args.fds_env)
        if args.command == 'mcp':
            timings.disarm()
            from .mcp import serve
            serve(selected_root(args))
            return 0
        if args.command == 'core-run':
            # A core started by kelmod through the installed runtime; descriptor 3 is its channel.
            timings.disarm()
            rest = args.core_args[1:] if args.core_args[:1] == ['--'] else args.core_args
            if rest[:1] == ['archive']:
                from .core.archive_core import main as core_main
            elif rest[:1] == ['state']:
                from .core.state_core import main as core_main
            elif rest[:1] == ['edge']:
                from .core.edge_core import main as core_main
            else:
                raise UsageError('core-run names the core to run: state, archive or edge.')
            return core_main(rest[1:])
        if args.command == 'serve-client':
            # stdout carries protocol frames only; refusals are frames, never an envelope.
            from .server import protocol_streams, serve_client
            timings.disarm()
            kelmod = Path(executable).parent / 'kelmod'
            if executable != 'kelmo' and kelmod.is_file():
                # The installed launcher hands the channel to the daemon: an existing ssh gate line keeps
                # working, and the connection is one small attach process instead of a vault per client.
                return attach_client(selected_root(args), args.profile, args.client_id, executable, kelmod)
            stdin, stdout = protocol_streams()
            return serve_client(selected_root(args), args.profile, args.client_id, stdin, stdout)
        with redirect_stdout(sys.stderr), timings.stage('operation'):
            # The installed launcher names its own path and has kelmod beside it; an in-process call (tests,
            # embedding) stays local.
            if executable != 'kelmo' and routed(args) and (Path(executable).parent / 'kelmod').is_file():
                result = through_daemon(args, argv, executable)
            else:
                result = dispatch(args, commands)
        if args.command == 'admin':
            return _finish_admin(args.admin_action, result, machine)
        if args.command in ('hook', 'executor'):
            acknowledgement = result.pop('_kelmo_ack', None)
            print(json.dumps(result))
            sys.stdout.flush()
            for acknowledgement in ([acknowledgement] if acknowledgement is not None else []) + acknowledgements:
                # The output is already with the client; a failed delivery record only means the
                # next turn delivers again, never a failed hook.
                try:
                    acknowledgement()
                except OSError as error:
                    print('kelmo: delivery record not written: ' + str(error), file=sys.stderr)
            return 0
        operation = result.get('operation') if args.command in {'add', 'promote', 'create', 'queue', 'resolution'} else None
        processing = (args.command in {'add', 'promote', 'create'}
                      or args.command == 'worker' and args.action == 'run')
        def broken(item):
            # Failed on a held lock is queued, not broken: the worker requeues it without a charge.
            return item['state'] == 'failed' and item.get('error_code') != 'E_BUSY'
        failed = processing and ((operation and broken(operation)) or any(
            broken(item) for item in result.get('operations', []) if isinstance(item, dict)))
        review_needed = (args.command == 'resolution' and args.action == 'submit'
                         and operation and operation['state'] == 'needs_review')
        failed = bool(failed or review_needed or result.get('healthy') is False or result.get('failed_attempts'))
        if args.command == 'dream' and result.get('state') == 'failed':
            failed = True
        if args.command=='sessions' and args.action=='run':
            # A job waiting behind another writer or a quota reset spent nothing and is not a failure.
            waits=(None,'E_BUSY','E_CLAIM','E_QUOTA')
            failed=bool(failed or result.get('error_code') not in waits
                        or any(j.get('error_code') not in waits for j in result.get('jobs',[])))
        envelope = {'schema_version': 1, 'ok': not failed, 'result': result}
        if operation:
            envelope['operation'] = operation
        if failed and args.command == 'doctor':
            envelope['error'] = {'code': 'E_HEALTH',
                                 'message': 'Memory health checks failed; inspect the checks and warnings.'}
        elif failed and args.command == 'dream':
            envelope['error'] = {'code': result.get('code', 'E_PROCESSING'),
                                 'message': result.get('reason', 'Dreaming pass failed.')}
        elif result.get('failed_attempts'):
            envelope['error'] = {'code': result['failed_attempts'][0]['error_code'],
                                 'message': 'Resolution attempts failed; inspect failed_attempts and the queue.'}
        elif failed and args.command=='sessions':
            code = (result.get('error_code') if result.get('error_code') not in waits else None) or next(
                job['error_code'] for job in result.get('jobs',[]) if job.get('error_code') not in waits)
            envelope['error'] = {'code': code,
                                 'message': 'Session processing failed; inspect sessions before retrying.'}
        elif review_needed:
            envelope['error'] = {
                'code': operation['error_code'],
                'message': 'Resolution needs review; inspect the operation before reopening the job.',
                'resolution_id': args.job_id,
                'reopen': shlex.join([str(executable), 'resolution', 'reopen', args.job_id, '--vault',
                                      str(selected_root(args).expanduser().resolve())]),
            }
        elif failed:
            envelope['error'] = {'code': operation['error_code'] if operation else 'E_PROCESSING',
                                 'message': 'Processing or validation failed; inspect status and trace.'}
            if envelope['error']['code'] == 'E_BUDGET':
                envelope['error']['message'] = 'Wiki budget exceeded; run kelmo doctor and inspect budget issues before retrying.'
            failed_operations = [operation] if operation else result.get('operations', [])
            # The repair runs where the operation lives: under the same server profile (its writer and
            # restricted archive) when this run used one; a shared client's own `queue retry` reaches its server.
            scope = (['--server-profile', str(args.server_profile)]
                     if getattr(args, 'server_profile', None) is not None else [])
            envelope['error']['retry'] = [
                {'operation_id': item['id'],
                 'command': shlex.join([str(executable), 'queue', 'retry', item['id'], '--vault',
                                        str(selected_root(args).expanduser().resolve()), *scope]),
                 'requires_cause_resolved': True}
                for item in failed_operations if broken(item)]
        if machine:
            print(json.dumps(envelope, ensure_ascii=False))
        elif args.command == 'hub' and args.action == 'import' and not args.file:
            print(result['text'])
        elif args.command == 'completion':
            print(result['script'], end='')
        elif operation:
            print(f"{operation['id']}  {operation['state']}")
            if failed:
                print(envelope['error']['message'], file=sys.stderr)
            elif result.get('next_step'):
                print(result['next_step'], file=sys.stderr)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(failed)
    except Exception as error:  # noqa: BLE001 - The CLI boundary must not print private tracebacks.
        code = error.code if isinstance(error, KelmoError) else 'E_USAGE' if isinstance(error, UsageError) else 'E_INPUT' if isinstance(error, ValueError) else 'E_IO' if isinstance(error, OSError) else 'E_INTERNAL'
        message = str(error) if isinstance(error, (KelmoError, UsageError)) else 'Input or local storage could not be processed.'
        if isinstance(error, sqlite3.Error):
            from .server import _busy
            busy = _busy(error)
            code = 'E_BUSY' if busy else 'E_STATE'
            message = ('Database is busy; retry after the current writer finishes.' if busy else
                       'Database state could not be read; run kelmo doctor before retrying.')
        envelope = {'schema_version': 1, 'ok': False, 'error': {'code': code, 'message': message}}
        if machine:
            print(json.dumps(envelope))
        else:
            print(f'{code}: {message}', file=sys.stderr)
        return error.exit_code if isinstance(error, KelmoError) else 2 if isinstance(error, UsageError) else 1


if __name__ == '__main__':
    raise SystemExit(main())
