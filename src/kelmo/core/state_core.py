"""The state core: the one process that opens the journal, started by kelmod.

    python -m kelmo.core.state_core --vault V [--server-profile P] [--readers 4]

One writer `Service` owns the read-write journal connection; the writer thread runs every write under the
baton. Reader threads each hold a reader `Service` on a read-only connection. A call never keeps a Service of
its own: the origin comes from the frame header and is bound to the call (`Service.requested_by`).

In a vault with a server profile every call that names an enrolled client runs through that client's
`ClientSession` rules (scoped keys, keyless writes refused, origin-filtered status, the fence and the
enrollment read per request). A vault without one has a single origin, `local`, and today's local rules.
"""
import argparse
import contextvars
import inspect
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

from ..errors import KelmoError
from .baton import Baton

# Service methods by access. A read runs on a reader's read-only journal; phase 3 proves each entry.
READS = frozenset({
    'page_index', 'page_facts', 'editor_context', 'graph_query', 'graph_stats', 'graph_read',
    'source_path', 'source_packet', 'queued', 'queue', 'orphan_sources', 'trace', 'failed_operations', 'status',
    'archive_record', 'show', 'doctor', 'list', 'search', 'compat_metadata',
})
WRITES = frozenset({
    'capture', 'create', 'register', 'remove_pages', 'merge_pages', 'move_pages', 'reconcile', 'capture_source', 'propose_archived_note', 'run', 'retry', 'cancel_notes', 'forget',
    'graph_rebuild', 'apply_action',
})
SHARED_ATTRIBUTES = frozenset({'root', 'config', 'bindings', 'context_bindings'})

DEFAULT_READERS = 4
HANDLER_LANE = 32
HOOK_LANE = 4
# Kept back from a hook's deadline so its answer still reaches `kelmod hook` before it stops waiting.
HOOK_REPLY_SECONDS = 0.5
# The pause before another spool pass when the last stopped on a busy journal while a hook asked for one.
SPOOL_PAUSE_SECONDS = 1.0
# A spooled capture answers no caller, so it reads its transcript for longer than a hook's 1.5 s; a hook capture
# that waits for the writer behind it (5 + 1.5 s) still answers inside kelmod's 7 s.
SPOOL_CAPTURE_SECONDS = 5.0
# A spooled capture refused locally as worth retrying (its transcript read ran out of time, or changed while read)
# on this many tries in one core process is set aside as `*.bad`; one the server marked worth retrying stays.
SPOOL_TRIES = 3

_FACADE = contextvars.ContextVar('kelmo_state_facade', default=None)


class Storage:
    """The writer Service, used by whichever thread holds the baton, and the reader Services on reader threads.

    There is no writer thread: a write runs on its caller's thread (a lane or handler thread of the core, a job
    thread) while it holds the baton, so a model call inside one write lets the baton go and the next write runs
    meanwhile. The writer's connection is opened with check_same_thread=False; the baton is what makes that safe."""

    def __init__(self, make_writer, make_reader, readers=DEFAULT_READERS):
        self.writer = make_writer()
        self.baton = Baton(in_transaction=self._in_transaction, rollback=lambda: self.writer.journal._conn.rollback())
        self.writer.journal.guard = self.baton.check
        self._make_reader = make_reader
        self._local = threading.local()
        self._readers = []
        self._readers_lock = threading.Lock()
        self._reader_pool = ThreadPoolExecutor(max_workers=readers, thread_name_prefix='state-reader')

    def _in_transaction(self):
        import sqlite3
        try:
            return self.writer.journal._conn.in_transaction
        except sqlite3.ProgrammingError:  # closed: nothing can be open
            return False

    def _reader(self):
        service = getattr(self._local, 'service', None)
        if service is None:
            service = self._local.service = self._make_reader()
            with self._readers_lock:
                self._readers.append(service)
        return service

    def write(self, function):
        """Runs `function(writer)` on this thread holding the baton."""
        with self.baton.hold():
            return function(self.writer)

    def read(self, function):
        """Runs `function(reader)` on a reader thread, with the caller's context; a baton holder reads its own
        writes on the writer."""
        if self.baton.held():
            return function(self.writer)
        return self._reader_pool.submit(contextvars.copy_context().run, lambda: function(self._reader())).result()

    def counts(self):
        with self._readers_lock:
            return {'writer_services': 1, 'reader_services': len(self._readers)}

    def close(self):
        self._reader_pool.shutdown(wait=True)
        with self._readers_lock:
            readers, self._readers = self._readers, []
        # A reader's connection belongs to its thread, which has ended; closing from here only drops Python refs.
        del readers
        self.write(lambda writer: writer.close())


class Routed:
    """The Service surface a local call sees: each method runs on the writer or on a reader."""

    def __init__(self, storage):
        self._storage = storage

    def __getattr__(self, name):
        if name in READS:
            return lambda *args, **kwargs: self._storage.read(lambda service: getattr(service, name)(*args, **kwargs))
        if name in WRITES:
            if not hasattr(self._storage.writer, name):
                raise AttributeError(name)
            return lambda *args, **kwargs: self._storage.write(lambda service: getattr(service, name)(*args, **kwargs))
        if name in SHARED_ATTRIBUTES:
            return getattr(self._storage.writer, name)
        raise AttributeError(name)

    def compat(self, tool, arguments):
        from ..mcp import COMPAT_WRITES, compat
        run = self._storage.write if tool in COMPAT_WRITES else self._storage.read
        return run(lambda service: compat(service, tool, arguments))


class _NoOutbox:
    def summary(self):
        return {'pending': 0, 'delivered': 0, 'refused': [], 'skipped': {}}


class SessionClient:
    """`SharedClient`'s surface over the state core itself, for one origin: a tool's call becomes a
    kelmo-client/1 request run under that client's session rules, without a channel or an outbox."""

    def __init__(self, core, origin, root):
        self._core = core
        self._origin = origin
        self.profile = SimpleNamespace(root=root)
        self.outbox = _NoOutbox()

    def deadline(self, _seconds):
        from contextlib import nullcontext
        return nullcontext()

    def _request(self, op, args, key):
        from ..server import PROTOCOL
        frame = {'protocol': PROTOCOL, 'request_id': uuid.uuid4().hex, 'op': op, 'args': args}
        if key is not None:
            frame['idempotency_key'] = key
        reply = self._core.client_request(self._origin, frame)
        if reply.get('ok'):
            return reply.get('result')
        error = KelmoError(reply['error']['code'], reply['error']['message'])
        error.retryable = reply['error']['retryable']
        raise error

    def call(self, op, args=None):
        return self._request(op, args or {}, None)

    def submit(self, op, args, key):
        return self._request(op, args, key)


def _session_service(core, origin, root):
    from ..client import ClientService

    class OriginService(ClientService):
        """A client's Service surface inside the core: no outbox is added, the edge owns that."""

        def status(self):
            return self.client.call('status')

        def doctor(self):
            return self.client.call('doctor')

    return OriginService(SessionClient(core, origin, root))


class StateCore:
    def __init__(self, root, *, profile_path=None, profile=None, readers=DEFAULT_READERS, worker_config=None,
                 schedule=False, archive_link=None):
        """`profile_path` names the server profile, reread on every call; `profile` is an already loaded one
        (tests), read once."""
        from ..config import Config
        from ..server import KeysInFlight, ServerProfile, open_archive
        from ..service import Service
        self.root = Path(root).expanduser().resolve()
        self._spool = None
        self._spool_lock = threading.Lock()
        self._spool_again = False
        self._spool_tries = {}  # spool file name -> local refusals worth retrying it met in this core process
        # The channel's draining event (CoreLink sets it when admin.stop arrives, before it asks the core to stop).
        self._draining = None
        self._acks = {}
        self._acks_lock = threading.Lock()
        self.profile_path = Path(profile_path) if profile_path is not None else None
        if profile is None and self.profile_path is not None:
            profile = ServerProfile.load(self.profile_path)
        self.profile = profile
        self.keys_in_flight = KeysInFlight()
        self._sessions = {}
        self._sessions_lock = threading.Lock()
        if self.profile is None and archive_link is None:
            def make_writer():
                return Service(self.root, shared_journal=True)

            def make_reader():
                return Service(self.root, read_only=True)
        elif self.profile is None:
            # A local vault whose archive is the supervised archive core.
            from .archive_core import proxy
            config = Config.load(self.root)
            bindings = config.local_bindings()
            self.archive = proxy(archive_link, bindings)

            def make_writer():
                service = Service(self.root, archive_api=self.archive, bindings=bindings, shared_journal=True)
                self.archive.legacy_receipt_verifier = service._legacy_receipt_allowed
                return service

            def make_reader():
                return Service(self.root, archive_api=self.archive, bindings=bindings, read_only=True)
        else:
            profile = self.profile
            config = Config.load(self.root)
            if config.vault_id != profile.bindings.authority_id:
                raise KelmoError('E_ORIGIN', 'The server profile belongs to another vault authority.')
            if archive_link is not None:
                from .archive_core import proxy
                self.archive = proxy(archive_link, profile.bindings, fenced=profile.fenced)
            else:
                self.archive = open_archive(config, profile.bindings, profile.archive_process,
                                            fenced=profile.fenced)

            def make_writer():
                service = Service(self.root, archive_api=self.archive, bindings=profile.bindings, background=True,
                                  context_bindings=profile.contexts, shared_journal=True)
                self.archive.legacy_receipt_verifier = service._legacy_receipt_allowed
                return service

            def make_reader():
                return Service(self.root, archive_api=self.archive, bindings=profile.bindings, background=True,
                               context_bindings=profile.contexts, read_only=True)
        self.storage = Storage(make_writer, make_reader, readers)
        from .baton import install
        from .jobs import Jobs
        install(self.storage.baton)
        self.jobs = Jobs(self, worker_config=worker_config)
        from .. import daemon as executors
        from .instance import state_dir
        groups = state_dir(self.root) / 'executors' / 'state'
        groups.mkdir(mode=0o700, parents=True, exist_ok=True)
        executors.executor_groups = groups
        if schedule:
            self.jobs.start()
        self._tools = None

    # --- origins and sessions --------------------------------------------------------------------------

    def _enrolled(self, origin):
        """The client session for an origin of a vault with a server profile; None for a local origin."""
        from ..server import ClientSession, ServerProfile
        if self.profile is None:
            if origin is not None and origin.client_id != 'local':
                raise KelmoError('E_ORIGIN', 'This vault has no server profile; only local calls are served.')
            return None
        if origin is None:
            return None
        try:
            current = ServerProfile.load(self.profile_path) if self.profile_path is not None else self.profile
            current.bindings.origin(origin.client_id)
        except ValueError as error:
            with self._sessions_lock:
                self._sessions.pop(origin.client_id, None)
            raise KelmoError('E_ORIGIN', 'The calling client is not enrolled.') from error
        if current is not self.profile:
            self.profile.bindings.narrow(origin.client_id, current.bindings)
        with self._sessions_lock:
            session = self._sessions.get(origin.client_id)
            if session is None:
                session = ClientSession(self.root, self.profile, origin.client_id, service=self.storage.writer,
                                        profile_path=self.profile_path, keys_in_flight=self.keys_in_flight)
                self._sessions[origin.client_id] = session
            return session

    def _operator(self, origin):
        """True for the machine's own operator: a caller on the daemon's control socket (owner only), which
        arrives with no origin or with the daemon's own (`local`). On a vault with a server profile that origin
        is no enrolled client, so the operator surfaces (the CLI, jobs, scheduler status) ask this instead of
        `_enrolled`; hooks, tools and client requests there still need an enrolled client. A remote client
        reaches the daemon under the id its channel was enrolled with and may call `state.client_request` only.
        A profile that enrolls a client named `local` serves that name as a client, not as the operator."""
        if origin is None:
            return True
        if self.profile is None or origin.client_id != 'local':
            return self._enrolled(origin) is None
        from ..server import ServerProfile
        current = ServerProfile.load(self.profile_path) if self.profile_path is not None else self.profile
        try:
            current.bindings.origin('local')
        except ValueError:
            return True
        return False

    def client_request(self, origin, frame):
        """One kelmo-client/1 request, as a client sends it, under the calling client's session rules. A
        write runs on the writer thread, a read on a reader; the reply is the kelmo-client/1 reply."""
        from ..mcp import COMPAT_WRITES
        from ..server import OPERATIONS, PROTOCOL, validate_request
        from .operations import JOURNAL_WRITING_READS
        session = self._enrolled(origin)
        if session is None:
            raise KelmoError('E_ORIGIN', 'Client requests need an enrolled client of the server profile.')
        try:
            op, args, _ = validate_request(frame)
        except KelmoError:
            return session.handle(frame)  # answers the refusal in the protocol's shape
        mutating = OPERATIONS[op][0] or op in JOURNAL_WRITING_READS
        if op == 'compat':
            mutating = args.get('tool') in COMPAT_WRITES

        def run(service):
            with session.using(service):
                return session.handle(frame)
        reply = self.storage.write(run) if mutating else self.storage.read(run)
        return dict(reply, protocol=PROTOCOL)

    # --- handlers --------------------------------------------------------------------------------------

    def handle_client_request(self, context, body):
        if not isinstance(body, dict) or not isinstance(body.get('request'), dict):
            raise KelmoError('E_PROTOCOL', 'state.client_request carries {request}.')
        return self.client_request(context.origin, body['request'])

    def operation_handler(self, op):
        """`state.<op>`: one client operation with its arguments as the body and the key in the header."""
        from ..server import PROTOCOL

        def handle(context, body):
            frame = {'protocol': PROTOCOL, 'request_id': context.request_id[:64], 'op': op,
                     'args': body if body is not None else {}}
            if context.key is not None:
                frame['idempotency_key'] = context.key
            reply = self.client_request(context.origin, frame)
            if reply.get('ok'):
                return reply.get('result')
            error = KelmoError(reply['error']['code'], reply['error']['message'])
            error.retryable = reply['error']['retryable']
            raise error
        return handle

    def tools(self):
        if self._tools is None:
            from .. import mcp
            self._tools = mcp.server(self.root, service=_FACADE.get, registry={})
        return self._tools

    def facade(self, origin):
        session = self._enrolled(origin)
        if session is None:
            return Routed(self.storage)
        return _session_service(self, origin, self.root)

    def handle_tool(self, context, body):
        if not isinstance(body, dict) or not isinstance(body.get('tool'), str):
            raise KelmoError('E_PROTOCOL', 'state.tool carries {tool, arguments}.')
        arguments = body.get('arguments') or {}
        if not isinstance(arguments, dict):
            raise KelmoError('E_PROTOCOL', 'Tool arguments must be an object.')
        function = self.tools().get(body['tool'])
        if function is None:
            raise KelmoError('E_INPUT', 'Unknown tool.')
        try:
            inspect.signature(function).bind(**arguments)
        except TypeError as error:
            raise KelmoError('E_INPUT', f'Tool arguments do not match {body["tool"]}: {error}') from error
        token = _FACADE.set(self.facade(context.origin))
        try:
            return json.loads(json.dumps(function(**arguments), default=str))
        finally:
            _FACADE.reset(token)

    def handle_cli(self, context, body):
        """One installed-CLI call, run on the writer Service. Only a local caller may send it."""
        from ..cli import run_borrowed
        if not self._operator(context.origin):
            raise KelmoError('E_FORBIDDEN', 'CLI calls are served to local callers only.')
        argv = body.get('argv') if isinstance(body, dict) else None
        if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
            raise KelmoError('E_PROTOCOL', 'state.cli carries {argv: [strings]}.')
        sources = body.get('sources') or {}
        stdin = body.get('stdin')
        if (not isinstance(sources, dict) or (stdin is not None and not isinstance(stdin, str))
                or not all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)
                           for pair in sources.values())):
            raise KelmoError('E_PROTOCOL', 'state.cli sources are {name: [content, filename]}, stdin a string.')
        # A command that changes nothing (`status`, `search`, `show` ...) reads through the reader Services, so it
        # is answered while a job holds the baton. Any other runs on this handler thread holding the baton: a
        # `--wait` that reaches a model call lets go of the baton for it, and everyone else is served meanwhile.
        storage = self.storage
        argv, origin = self._as_client(argv)

        @contextmanager
        def lease(reads_only):
            if reads_only:
                yield Routed(storage)
            else:
                with storage.baton.hold(), (nullcontext() if origin is None
                                            else storage.writer.requested_by(origin)):
                    yield storage.writer
        fenced = self.jobs._fenced()
        result = run_borrowed(None, argv, {name: tuple(pair) for name, pair in sources.items()}, stdin,
                              fenced=fenced, lease=lease)
        return json.loads(json.dumps(result, default=str))

    def _as_client(self, argv):
        """argv without `--as-client CLIENT`, and the origin it names: the operator applies a capturing command
        as an enrolled requester client. The client must still be enrolled in the profile on disk; the origin
        comes from the writer's own bindings, the only object its capture accepts."""
        joined = [index for index, word in enumerate(argv) if word.startswith('--as-client=')]
        if joined:
            index = joined[0]
            client, argv = argv[index].split('=', 1)[1], argv[:index] + argv[index + 1:]
        elif '--as-client' in argv:
            index = argv.index('--as-client')
            if index + 1 >= len(argv):
                raise KelmoError('E_INPUT', '--as-client needs an enrolled client ID.')
            client, argv = argv[index + 1], argv[:index] + argv[index + 2:]
        else:
            return argv, None
        if self.profile is None:
            raise KelmoError('E_INPUT', '--as-client applies only on a server host; this vault has no server profile.')
        from ..server import ServerProfile
        try:
            current = ServerProfile.load(self.profile_path) if self.profile_path is not None else self.profile
            current.bindings.origin(client)
        except ValueError as error:
            raise KelmoError('E_ORIGIN', f'Client {client} is not enrolled in the server profile.') from error
        bindings = self.storage.writer.bindings
        try:
            if current is not self.profile:
                bindings.narrow(client, current.bindings)
            origin = bindings.origin(client)
            bindings.require_requester(origin)
        except ValueError as error:
            raise KelmoError('E_ORIGIN', f'Client {client} has no requester authority.') from error
        return argv, origin

    def handle_hook(self, context, body):
        """One native lifecycle event of a session on this machine (`kelmod hook`), served on the core's own
        Services: context hooks on a reader, capture on the writer under the baton."""
        if self._enrolled(context.origin) is not None:
            raise KelmoError('E_FORBIDDEN', 'Hooks are served to local callers only.')
        # Measured from the call: a wait for the baton leaves a capture less time to try a busy journal again.
        result = self.serve_hook(body, deadline=time.monotonic() + context.remaining() - HOOK_REPLY_SECONDS)
        # A hook served means the daemon answers again: captures `kelmod hook` spooled since the start, when no
        # daemon answered in time, are taken now instead of at the next start.
        self._spool_waiting()
        return result

    def serve_hook(self, body, deadline=None, *, capture_budget=None):
        """`deadline` (monotonic): when the hook's caller stops waiting. `capture_budget`: seconds a session capture
        may read its transcript (a hook's own 1.5 s without it)."""
        from ..integration import hook
        from ..session_control import capture_hook
        if not isinstance(body, dict) or not isinstance(body.get('action'), str):
            raise KelmoError('E_PROTOCOL', 'state.hook carries {action, payload, context}.')
        action = body['action']
        payload = body.get('payload') if body.get('payload') is not None else {}
        frame = body.get('context') or {}
        if not isinstance(payload, dict) or not isinstance(frame, dict):
            raise KelmoError('E_INPUT', 'Hook payload and context must be JSON objects.')
        provider = frame.get('provider') if isinstance(frame.get('provider'), str) else None
        if isinstance(frame.get('cwd'), str) and not payload.get('cwd'):
            payload['cwd'] = frame['cwd']
        if action.startswith('session-'):
            # A session end waits for another writer only until its deadline (`capture_hook`); Stop and
            # PreCompact wait as before.
            with self.storage.baton.hold(until=deadline if action == 'session-end' else None):
                options = {} if capture_budget is None else {'time_budget': capture_budget}
                result = capture_hook(self.root, provider, action, payload,
                                      internal_job=frame.get('internal_job') is True,
                                      journal=self.storage.writer.journal, deadline=deadline, **options)
        elif action in ('start', 'prompt'):
            if provider:
                payload['kelmo_provider'] = provider
            acknowledgements = []
            result = self.storage.read(lambda reader: hook(reader, action, payload,
                                                           acknowledge=acknowledgements.append))
            if acknowledgements:
                # Recorded once `kelmod hook` has printed the context (state.ack): a lost reply delivers again.
                result = dict(result, _kelmo_ack=self._hold_acks(acknowledgements))
        else:
            result = self.storage.write(lambda writer: hook(writer, action, payload))
        return json.loads(json.dumps(result, default=str))

    ACK_SECONDS = 60.0

    def _hold_acks(self, acknowledgements):
        import uuid
        now = time.monotonic()
        with self._acks_lock:
            for token in [t for t, (at, _) in self._acks.items() if now - at > self.ACK_SECONDS]:
                del self._acks[token]
            token = uuid.uuid4().hex
            self._acks[token] = (now, acknowledgements)
        return token

    def handle_ack(self, context, body):
        if self._enrolled(context.origin) is not None:
            raise KelmoError('E_FORBIDDEN', 'Hooks are served to local callers only.')
        token = body.get('token') if isinstance(body, dict) else None
        with self._acks_lock:
            held = self._acks.pop(token, None) if isinstance(token, str) else None
        for acknowledgement in (held[1] if held else ()):
            try:
                acknowledgement()
            except OSError:
                pass
        return {'acknowledged': held is not None}

    def ingest_spool(self):
        """Runs every capture `kelmod hook` spooled while no daemon answered (`.state/hook-spool/`), oldest
        first, removing each once it ran. Context hooks and files that are not hook frames are renamed `*.bad`.
        Each capture reads its transcript within SPOOL_CAPTURE_SECONDS. A refusal worth retrying skips that capture
        for this pass and the pass goes on: one the server marked so stays for later passes; a local one is renamed
        `*.bad` on its SPOOL_TRIES-th try in this core. A refusal for good renames it `*.bad`. A busy journal or a
        failure that is not a refusal stops the pass, and the captures stay for the next pass (the next start, or
        the next hook served)."""
        from . import spool
        from .instance import state_dir
        if self._told_to_stop():
            # Listing may remove stale temporary files: a core told to stop leaves the spool as it is.
            return {'ingested': 0, 'stopped': 'stopping'}
        names = spool.entries(state_dir(self.root) / 'hook-spool')
        ingested = 0
        for path in names:
            if self._told_to_stop():
                return {'ingested': ingested, 'stopped': 'stopping'}
            try:
                body = json.loads(path.read_text(encoding='utf-8'))
                if (not isinstance(body, dict) or not isinstance(body.get('action'), str)
                        or body['action'] in ('start', 'prompt')):
                    raise ValueError('not a capture frame')
            except (OSError, ValueError, UnicodeDecodeError):
                spool.reject(path)
                continue
            try:
                self.serve_hook(body, capture_budget=SPOOL_CAPTURE_SECONDS)
            except KelmoError as error:
                if self._told_to_stop():
                    # The stop caused it (the archive no longer answers): the capture stays for the next pass.
                    return {'ingested': ingested, 'stopped': 'stopping'}
                if error.code == 'E_BUSY':
                    return {'ingested': ingested, 'stopped': error.code}  # every capture would meet the same
                # A refusal worth retrying keeps the file for a later pass without holding back the captures behind
                # it. One the server marked so stays, as the edge core keeps it. A local one (a transcript read that
                # ran out even the spool's budget, or one that changed while read) holds the writer on every try, so
                # it is set aside after a few; a refusal for good would repeat on every pass and is set aside now.
                from ..server import RETRYABLE
                marked = getattr(error, 'retryable', None)
                if marked is True:
                    continue
                tries = self._spool_tries[path.name] = self._spool_tries.get(path.name, 0) + 1
                if marked is False or error.code not in RETRYABLE or tries >= SPOOL_TRIES:
                    self._spool_tries.pop(path.name, None)
                    spool.reject(path)
                continue
            except Exception as error:  # noqa: BLE001 - kept in the spool for the next pass; the core serves on
                print(f'kelmo state core: a spooled hook failed ({type(error).__name__}); kept for the next pass',
                      file=sys.stderr)
                return {'ingested': ingested, 'stopped': type(error).__name__}
            path.unlink(missing_ok=True)
            self._spool_tries.pop(path.name, None)
            ingested += 1
        return {'ingested': ingested}

    def handle_job_run(self, context, body):
        """Runs one job now (`kelmo worker run`, `kelmo dream apply`); E_BUSY while one of its kind runs."""
        if not self._operator(context.origin):
            raise KelmoError('E_FORBIDDEN', 'Jobs are started by local callers only.')
        if not isinstance(body, dict) or not isinstance(body.get('job'), str):
            raise KelmoError('E_PROTOCOL', 'state.job_run carries {job, options}.')
        if self.jobs._fenced():
            # As shared background work in 0.1: a fenced server performs none, whoever asks.
            raise KelmoError('E_FENCED', 'This server profile is fenced; background writes wait for the cutover.')
        result = self.jobs.run(body['job'], body.get('options') or {})
        return json.loads(json.dumps(result, default=str))

    def handle_scheduler_status(self, context, body):
        if not self._operator(context.origin):
            raise KelmoError('E_FORBIDDEN', 'Scheduler status is served to local callers only.')
        return self.jobs.status()

    def handle_embedding_health(self, context, body):
        """`{ok, reason}` of the configured embedding provider, asked of the archive this core uses: the only
        process that reaches a provider the daemon started."""
        if not self._operator(context.origin):
            raise KelmoError('E_FORBIDDEN', 'Embedding health is served to local callers only.')
        health = getattr(getattr(self, 'archive', None), 'embedding_health', None)
        if not callable(health):
            return {'ok': False, 'reason': 'embedding_unavailable'}
        answer = health()
        return {'ok': answer.get('ok') is True, 'reason': answer.get('reason')}

    def handlers(self):
        from ..server import OPERATIONS
        table = {'state.client_request': (self.handle_client_request, 'handler'),
                 'state.tool': (self.handle_tool, 'handler'),
                 'state.cli': (self.handle_cli, 'handler'),
                 'state.hook': (self.handle_hook, 'hook'),
                 'state.ack': (self.handle_ack, 'hook'),
                 'state.job_run': (self.handle_job_run, 'admin')}
        table['state.scheduler_status'] = (self.handle_scheduler_status, 'admin')
        table['state.embedding_health'] = (self.handle_embedding_health, 'admin')
        from .operations import JOURNAL_WRITING_READS
        for op, (mutating, _spec) in OPERATIONS.items():
            mutating = True if op in JOURNAL_WRITING_READS else mutating
            lane = 'handler' if mutating is None else ('write' if mutating else 'read')
            table['state.' + op] = (self.operation_handler(op), lane)
        return table

    def status(self):
        return dict(self.storage.counts(), keys_in_flight=len(self.keys_in_flight),
                    sessions=len(self._sessions), profile=self.profile is not None, jobs=self.jobs.status())

    def trim(self):
        """Over the soft budget: drop what is kept only to be fast (registry views, generation snapshots), collect,
        and hand freed heap back to the system where the C library allows it."""
        import gc
        from ..store.graph import parser
        from ..wiki import engine, pages
        engine.drop_views()
        pages.drop_cached_snapshots()
        parser.drop_parsed()
        gc.collect()
        if sys.platform.startswith('linux'):
            try:
                import ctypes
                ctypes.CDLL('libc.so.6').malloc_trim(0)
            except (OSError, AttributeError):
                pass

    def recycle(self):
        """admin.recycle: the background work running now; none means the core may be restarted, and no job starts
        until it is (`Jobs.quiesce`)."""
        spool = self._spool  # read once: a pass that ends clears it
        if spool is not None and spool.is_alive():
            return ['hook-spool']
        return self.jobs.quiesce()

    def begin_stop(self):
        """The core is told to stop: model calls end now, and every job ends at its next step."""
        from .. import stopping
        # Under the spool lock, so no pass is started between start_spool's look at the flag and its start.
        with self._spool_lock:
            stopping.request()
        self.jobs.request_stop()

    def wait_stopped(self):
        """Waits for the jobs and the spooled-capture pass to end; kelmod kills the core at its drain deadline."""
        self.jobs.stop()
        spool = self._spool  # read once: a pass that ends clears it
        if spool is not None:
            spool.join()

    def _told_to_stop(self):
        """The core's stop flag, or the channel already draining: admin.stop marks the channel before the drain
        thread asks the core to stop, and no spool pass starts or goes on in between."""
        from .. import stopping
        return stopping.requested() or (self._draining is not None and self._draining.is_set())

    def start_spool(self):
        """Applies the captures spooled while no daemon ran, beside serving. One pass at a time, none once the
        core is stopping."""
        with self._spool_lock:
            if self._told_to_stop():
                return
            if self._spool is not None and self._spool.is_alive():
                # The running pass listed the spool already: it lists it again before it ends.
                self._spool_again = True
                return
            self._spool_again = False
            thread = threading.Thread(target=self._spool_passes, name='hook-spool', daemon=True)
            thread.start()
            self._spool = thread

    def _spool_passes(self):
        """Passes over the spool until no hook asked for one while the last ran. A pass that stopped early on a
        busy journal or a failure, with a hook asking meanwhile, is followed by another after SPOOL_PAUSE_SECONDS,
        once per hook served; the core stopping ends them."""
        while True:
            try:
                result = self.ingest_spool()
            except Exception as error:  # noqa: BLE001 - the captures stay for the next pass; the core serves on
                print(f'kelmo state core: a spool pass failed ({type(error).__name__}); captures kept',
                      file=sys.stderr)
                result = {'stopped': type(error).__name__}
            with self._spool_lock:
                if not self._spool_again or self._told_to_stop():
                    self._spool_again = False
                    # Done under the lock: a hook served from here on starts a new pass rather than asking this
                    # one, which no longer looks.
                    if self._spool is threading.current_thread():
                        self._spool = None
                    return
                self._spool_again = False
            if 'stopped' in result:
                stop = time.monotonic() + SPOOL_PAUSE_SECONDS
                while time.monotonic() < stop and not self._told_to_stop():
                    time.sleep(0.05)

    def _spool_waiting(self):
        """After a hook was served: starts a pass when captures wait. Nothing here may fail the hook's answer,
        which `kelmod hook` would spool and send again."""
        from . import spool
        from .instance import state_dir
        if self._told_to_stop():
            return  # listing may remove stale temporary files: a core told to stop leaves the spool as it is
        try:
            waiting = spool.entries(state_dir(self.root) / 'hook-spool')
        except OSError:
            return  # the next start, or a later hook, tries the spool again
        if not waiting:
            return
        try:
            self.start_spool()
        except RuntimeError as error:  # no thread could be started; the next hook served tries again
            print(f'kelmo state core: no spool pass started ({error})', file=sys.stderr)

    def close(self):
        from .baton import install
        self.wait_stopped()
        with self._sessions_lock:
            self._sessions.clear()
        self.storage.close()
        install(None)


WRITER_LOCK_SECONDS = 30.0


def _writer_lock(root):
    """Holds `<state>/state-core.lock` for the life of the process. kelmod's instance lock ends with kelmod; a
    state core of a crashed daemon may still be finishing a write, and a new daemon's state core waits here
    until it has gone instead of writing beside it."""
    import fcntl
    from .instance import state_dir
    path = state_dir(root) / 'state-core.lock'
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    limit = time.monotonic() + WRITER_LOCK_SECONDS
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return descriptor
        except BlockingIOError:
            if time.monotonic() >= limit:
                os.close(descriptor)
                raise SystemExit(f'kelmo state core: another state core still holds {path}')
            time.sleep(0.1)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='kelmo-state-core')
    parser.add_argument('--vault', required=True, type=Path)
    parser.add_argument('--server-profile', type=Path)
    parser.add_argument('--readers', type=int, default=DEFAULT_READERS)
    parser.add_argument('--worker-config', type=Path, help='Executor configuration of the worker job')
    parser.add_argument('--schedule', action='store_true', help='Run the worker and Dreaming on their schedule')
    parser.add_argument('--archive-core', action='store_true', help='The archive is the supervised archive core')
    args = parser.parse_args(argv)
    writer_lock = _writer_lock(args.vault)  # noqa: F841 - held until the process ends
    from .. import stopping
    from .corelink import CoreLink
    # The channel exists before the core: the archive proxy calls through it while the core starts. A stop that
    # comes meanwhile still reaches every model call and job the core starts afterwards.
    link = CoreLink.from_descriptor(handlers={}, lanes={'handler': HANDLER_LANE, 'hook': HOOK_LANE,
                                                        'read': args.readers, 'write': 8, 'admin': 4},
                                    begin_stop=stopping.request)
    serving = threading.Thread(target=link.serve, name='corelink', daemon=True) if args.archive_core else None
    if serving is not None:
        link.hold_hello = True
        serving.start()
    core = StateCore(args.vault, profile_path=args.server_profile, readers=args.readers,
                     worker_config=args.worker_config, schedule=args.schedule,
                     archive_link=link if args.archive_core else None)
    link.handlers, link.trim, link.status = core.handlers(), core.trim, core.status
    link.recycle, link.begin_stop, link.wait_stopped = core.recycle, core.begin_stop, core.wait_stopped
    core._draining = link._draining
    link.operations = sorted(link.handlers)
    if stopping.requested():
        core.begin_stop()  # the stop came while the core was starting
    # Captures spooled while no daemon ran are applied beside serving, not before it.
    core.start_spool()
    try:
        if serving is None:
            link.serve()
        else:
            link.say_hello()
            serving.join()
    finally:
        core.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
