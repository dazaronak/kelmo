"""Bounded operator commands for the existing Dreaming runner."""
import fcntl
import json
import plistlib
import sqlite3
import sys
import time
from contextlib import closing, nullcontext
from pathlib import Path

from .config import Config
from .creation import CommandExecutor
from .daemon import validate_config
from .errors import KelmoError, Stopping
from .migration_cli import read_spec
from .service import Service


def _journal(config):
    """The vault's journal, read-only: a status question opens no Service, no store, no broker and no model."""
    connection = sqlite3.connect((config.state / "journal.sqlite3").as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)


def status(root):
    """What Dreaming is configured to do, whether it is paused or deferred, and how its last run ended.

    A few small reads of Dreaming's own tables and nothing of the registry: the state core's scheduler asks
    this on every tick (`Jobs._dream_hold`). What waits for the apply pass is a separate question with its
    own cost, see `waiting_status`.
    """
    config = Config.load(root)
    with _journal(config) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        values = {row["key"]: json.loads(row["value"]) for row in connection.execute(
            "SELECT key,value FROM dream_state")} if "dream_state" in tables else {}
        counts = {row["state"]: row["n"] for row in connection.execute(
            "SELECT state,COUNT(*) AS n FROM dream_findings GROUP BY state")} if "dream_findings" in tables else {}
        recent = connection.execute(
            "SELECT run_id,state,started_at,finished_at FROM dream_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone() if "dream_runs" in tables else None
    answer = {"settings": values.get("settings"), "paused": values.get("paused", not bool(values.get("settings"))),
              "next_attempt": values.get("next_attempt", 0), "deferred_at": values.get("deferred_at", 0),
              "findings": counts,
              "last_run": dict(recent) if recent else None}
    # What each executor command last said of the instructions it gives the model, once it was asked
    # (`creation.instructions_standing`): its name, `same`, `own`, `differs` or `unidentified`, when and why.
    from .alerts import ExecutorWatch
    commands = [{name: entry[name] for name in ("name", "standing", "asked_at", "executor_version", "reason",
                                                 "failures") if entry.get(name) is not None}
                for _command, entry in sorted(ExecutorWatch.for_config(config).entries().items())]
    if commands:
        answer["executors"] = commands
    return answer


def waiting_status(root):
    """What the apply pass would find if it ran now: the first-pass notes of each project, and the ready ones.

    The same readiness `dream apply --ready` counts, over the same stored requests, read from the journal
    and the registry file, so asking costs no pass. A vault whose registry cannot be read still answers the
    count under the captured project names, because the question here is how much work waits, not which
    page it lands on. `ready` is empty while `[editor] batch_apply` is off: no ready pass runs then.
    """
    from .creation import waiting_by_project
    from .wiki import engine
    config = Config.load(root)
    waiting = {}
    with _journal(config) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"operations", "operation_sources"} <= tables:
            try:
                registry = engine.load_registry_view(root)
            except KelmoError:
                registry = None
            waiting = waiting_by_project(connection, registry)
    ready_at = config.batch_ready_sources
    return {"waiting": {project: len(ids) for project, ids in waiting.items()},
            "ready": [project for project, ids in waiting.items()
                      if config.batch_apply and len(ids) >= ready_at],
            "ready_at": ready_at}


def prepare_schedule(root, args):
    from .install.setup import write
    config = Config.load(root)
    current = status(root)
    if not current["settings"]:
        raise KelmoError("E_CONFIG", "Configure Dreaming before preparing its schedule.")
    executable = Path(args.executable).expanduser()
    directory = Path(args.directory).expanduser()
    if not executable.is_absolute() or not directory.is_absolute() or args.interval < 60:
        raise KelmoError("E_INPUT", "Use absolute schedule paths and an interval of at least 60 seconds.")
    argv = [str(executable), "--vault", str(config.root), "dream", "run", "--json"]
    if args.server_profile:
        if not args.client_id:
            raise KelmoError("E_ORIGIN", "A shared schedule needs an enrolled --client-id.")
        argv += ["--server-profile", str(args.server_profile), "--client-id", args.client_id]
    if any(any(character in item for character in ("\n", "\r", "\0")) for item in argv):
        raise KelmoError("E_INPUT", "Schedule arguments cannot contain control characters.")
    if args.platform == "darwin":
        files = {"org.kelmo.dream.plist": plistlib.dumps({
            "Label": "org.kelmo.dream", "ProgramArguments": argv,
            "StartInterval": args.interval, "RunAtLoad": False,
            "StandardOutPath": str(config.state / "dreaming.log"),
            "StandardErrorPath": str(config.state / "dreaming-errors.log")})}
    elif args.platform == "linux":
        command = " ".join('"' + item.replace("\\", "\\\\").replace('"', '\\"')
                           .replace("%", "%%").replace("$", "$$") + '"' for item in argv)
        files = {"kelmo-dream.service": (
            "[Unit]\nDescription=Bounded Kelmo Dreaming\n[Service]\nType=oneshot\nExecStart="
            + command + "\n").encode(),
            "kelmo-dream.timer": (
                "[Unit]\nDescription=Periodic Kelmo Dreaming\n[Timer]\n"
                f"OnBootSec={args.interval}s\nOnUnitActiveSec={args.interval}s\n"
                "Persistent=false\n[Install]\nWantedBy=timers.target\n").encode()}
    else:
        raise KelmoError("E_INPUT", "Schedule platform must be linux or darwin.")
    results = [write(directory / name, data) for name, data in files.items()] if args.apply else []
    return {"applied": args.apply, "files": [str(directory / name) for name in files],
            "backups": [row["backup"] for row in results if row["backup"]],
            "interval_seconds": args.interval, "paused": current["paused"],
            "scheduler_started": False}


UNCONFIGURED = "Configure Dreaming before running it."


def dispatch(root, args):
    """A `kelmo dream` call the CLI runs itself. A `run` here is a pass outside the daemon (a `--server-profile`
    timer), told to the owner as the daemon's are: whatever ends it, from its service and lock to the pass."""
    if args.action != "run":
        return _dispatch(root, args)
    try:
        return _dispatch(root, args)  # what the pass ends with is told under the Dreaming lock
    except _ToldUnderLock as told:
        raise told.error from None
    except Exception as error:
        if not (isinstance(error, KelmoError) and error.code == "E_CONFIG" and str(error) == UNCONFIGURED):
            # Before the lock: no run of this call set the start mark, so a pass that holds the lock keeps its own.
            tell_dream_watch(_alert_config(root), failure_outcome(error), run_ended=False)
        raise


class _ToldUnderLock(Exception):
    """A pass that raised under the Dreaming lock, already told to the owner; `dispatch` re-raises its error."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


def _alert_config(root):
    try:
        return Config.load(root)
    except Exception:  # noqa: BLE001 - tell_dream_watch then reports the delivery as failed
        return None


def _dispatch(root, args):
    configured = None
    if args.action == "configure":
        for name in ("max_sources", "max_pages", "budget_tokens"):
            if getattr(args, name) <= 0:
                raise KelmoError("E_INPUT", "Dreaming ceilings must be positive integers.")
        path = Path(args.executor_config).expanduser().absolute()
        if not validate_config(read_spec(path))["argv"]:
            raise KelmoError("E_CONFIG", "Dreaming requires a configured executor command.")
        configured = {"executor_config": str(path), "max_sources": args.max_sources,
                      "max_pages": args.max_pages, "budget_tokens": args.budget_tokens}
    if args.server_profile:
        from .server import ServerProfile, shared_service
        profile = ServerProfile.load(args.server_profile)
        if profile.bindings.authority_id != Config.load(root).vault_id:
            raise KelmoError("E_AUTHORITY", "The server profile belongs to another vault.")
    elif args.client_id:
        raise KelmoError("E_INPUT", "--client-id requires --server-profile.")
    if args.action == "status":
        return {**status(root), **waiting_status(root)}
    if args.action == "schedule":
        return prepare_schedule(root, args)
    if args.action == "configure" and not args.apply:
        return {"applied": False, "settings": configured, "paused": status(root)["paused"],
                "provider_called": False, "scheduler_started": False}
    if args.server_profile:
        if args.action in ("run", "apply") and not args.client_id:
            raise KelmoError("E_ORIGIN", "Shared Dreaming runs need an enrolled --client-id.")
        service = shared_service(root, profile, args.client_id)
        contexts = profile.contexts
    else:
        service, contexts = Service(root), None
    with service:
        dream = service.dreaming
        settings = dream._state("settings")
        if args.action == "configure":
            settings = configured
            paused = dream._state("paused", True)
            if args.apply:
                service.archive_api.assert_writer()
                dream._set_state("settings", settings)
                dream._set_state("paused", paused)
            return {"applied": args.apply, "settings": settings, "paused": paused,
                    "provider_called": False, "scheduler_started": False}
        if args.action in ("pause", "resume"):
            if args.action == "resume" and not settings:
                raise KelmoError("E_CONFIG", "Configure Dreaming before resuming it.")
            service.archive_api.assert_writer()
            (dream.pause if args.action == "pause" else dream.resume)()
            return {"paused": args.action == "pause"}
        if args.action == "findings":
            return {"findings": dream.findings(args.state)}
        if not settings:
            raise KelmoError("E_CONFIG", UNCONFIGURED)
        with service.config.internal(".state/dreaming.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"state": "busy"}
            if args.action != "run":
                return run_dream(service, args.action, contexts=contexts, ready=getattr(args, "ready", False))
            # Told before the lock goes, answer or failure: a daemon pass that takes it next is told after this.
            _dream_watch_starting(service.config)
            try:
                result = run_dream(service, args.action, contexts=contexts, ready=getattr(args, "ready", False))
            except KeyboardInterrupt:
                _dream_watch_ended(service.config)  # stopped at the terminal on purpose: nothing died
                raise
            except Exception as error:
                tell_dream_watch(service.config, failure_outcome(error))
                raise _ToldUnderLock(error) from error
            tell_dream_watch(service.config, result)
            return result


def _dream_watch_starting(config):
    from .alerts import DreamWatch
    try:
        DreamWatch.for_config(config).starting()
    except Exception as failure:  # noqa: BLE001 - Alerting must not turn a run into a failure.
        print(json.dumps({"alert_delivery": "failed", "error": type(failure).__name__}), file=sys.stderr,
              flush=True)


def _dream_watch_ended(config):
    from .alerts import DreamWatch
    try:
        DreamWatch.for_config(config).ended()
    except Exception as failure:  # noqa: BLE001 - Alerting must not turn a run into a failure.
        print(json.dumps({"alert_delivery": "failed", "error": type(failure).__name__}), file=sys.stderr,
              flush=True)


def failure_outcome(error):
    """A Dreaming run that raised, as the failed answer the owner hears of."""
    return {"state": "failed", "code": getattr(error, "code", None) or type(error).__name__,
            "reason": str(error) or type(error).__name__}


def tell_dream_watch(config, result, run_ended=True):
    """What the owner hears of a findings pass (`alerts.DreamWatch`), from the daemon's runs and the CLI's own.
    `blocked` (an executor on another build's instructions) is told by `ExecutorWatch`; `deferred` and `paused`
    are holds, not failures. Alerting never changes the run's answer or its tries."""
    from .alerts import DreamWatch
    state = result.get("state") if isinstance(result, dict) else None
    try:
        watch = DreamWatch.for_config(config)
        if state == "finished":
            watch.ran()
        elif state == "idle":
            watch.idle(result.get("waiting", 0), since=result.get("waiting_since"))
        elif state == "failed":
            watch.failed(result.get("code") or "E_FAILED", result.get("reason") or "no reason given")
        # The start mark goes last: a process killed before the outcome is recorded leaves it for the next run.
        if run_ended:
            watch.ended()
    except KeyboardInterrupt:
        # Stopped at the terminal on purpose while the outcome was told: nothing died, as for a Ctrl-C in the run.
        if run_ended:
            _dream_watch_ended(config)
        raise
    except Exception as failure:  # noqa: BLE001 - Alerting must not turn a run into a failure.
        print(json.dumps({"alert_delivery": "failed", "error": type(failure).__name__}), file=sys.stderr,
              flush=True)


def deferred_until(state, now):
    """The reset time a usage limit set, while it still holds a pass at `now`, else 0. A clock read below the moment
    the deferral was recorded (`deferred_at`) cannot tell how much of the wait is over, so it holds nothing: a pass
    that meets a limit still in force is deferred again by the executor's own answer."""
    reset, since = state.get("next_attempt", 0), state.get("deferred_at")
    if not isinstance(reset, (int, float)) or isinstance(reset, bool) or reset <= now:
        return 0
    if isinstance(since, (int, float)) and not isinstance(since, bool) and now < since:
        return 0
    return reset


def run_dream(service, action, *, contexts=None, clock=time.time, on_start=None, should_stop=None, step=None,
              ready=False, boundary=None):
    """One Dreaming `run` (waiting notes, then the findings pass) or `apply` (the waiting notes only).
    The caller makes sure no other Dreaming run is in progress.

    In the state core `step` is the job step, entered once per unit of work (the settings, each note, the
    findings pass), and `should_stop` ends the run between units and cuts a model call in flight: the run then
    raises Stopping, holds nothing and charges no note.

    `ready` belongs to `apply` alone: the owner's "run the editor now" over ready projects only (see
    `apply_pending`). `run` keeps draining everything, because the night pass is what publishes small
    projects. `boundary` is the apply pass's capture boundary, read by a caller before its first step waits;
    a caller with a `step` must give it (TypeError otherwise, before any step)."""
    if step is not None and boundary is None:
        raise TypeError('A pass that enters a caller step needs its boundary: read capture_boundary '
                        'before the first step, which may wait for the journal.')
    caller_step = step
    step = step or nullcontext
    with step():
        # Built inside the step: its first use creates the Dreaming tables on the shared journal connection.
        dream = service.dreaming
        settings = dream._state("settings")
        if not settings:
            return {"state": "unconfigured"}
        if dream._state("paused", True):
            return {"state": "paused"}
        reset = deferred_until({"next_attempt": dream._state("next_attempt", 0),
                                "deferred_at": dream._state("deferred_at")}, clock())
        if reset:
            return {"state": "deferred", "reset_at": reset}
        service.archive_api.assert_writer()
    if on_start is not None:
        on_start()
    config = validate_config(read_spec(settings["executor_config"]))
    executor = CommandExecutor(config["argv"], config["timeout_seconds"], should_stop, config["batch_note_seconds"])
    # Waiting notes go first, so the findings pass reads the pages they changed; `apply` alone
    # is the owner's "run the editor now".
    from .creation import apply_pending
    applied = apply_pending(service, executor, should_stop=should_stop, step=caller_step,
                            ready=ready and action == "apply", boundary=boundary)
    if action == "apply":
        return {"state": "finished", "apply": applied}
    if should_stop is not None and should_stop():
        raise Stopping()
    # The findings pass asks the same executor. One that gives the model another build's instructions stopped
    # the apply pass above, or was never asked because no note waited: either way it is not consulted here.
    # The answer is `blocked`, which is not a day's run done: the daemon tries the run again (`core.jobs`).
    # The check itself tells the owner, once a day.
    from .creation import DREAM_TASKS, require_same_instructions
    from .errors import VaultFailure
    try:
        require_same_instructions(executor, service.config, DREAM_TASKS, "the findings pass")
    except VaultFailure as error:
        print("kelmo: the findings pass did not run: " + str(error), file=sys.stderr)
        return {"state": "blocked", "apply": applied,
                "blocked": {"error_code": error.code, "reason": str(error)}}
    with step():
        result = dream.run(executor, origin=service.origin, contexts=contexts,
                           **{name: settings[name] for name in ("max_sources", "max_pages", "budget_tokens")})
        service.archive_api.assert_writer()
        deferred = result["state"] == "deferred"
        dream._set_state("next_attempt", result.get("reset_at", 0) if deferred else 0)
        dream._set_state("deferred_at", clock() if deferred else 0)
    return dict(result, apply=applied)
