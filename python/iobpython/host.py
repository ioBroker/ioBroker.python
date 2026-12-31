"""The adapter: a host that runs the Python logic scripts assigned to this instance.

Scripts are ordinary ioBroker ``script`` objects -- the same object type the javascript adapter
uses -- routed by ``common.engine``. An instance runs exactly the scripts whose ``engine`` names it,
which is how several engines already share one script tree, and it means the existing script
editor can manage Python scripts without knowing anything about Python.

Unless told otherwise, scripts share this one process and run as asyncio tasks. That is deliberate:
a process per script costs tens of megabytes each, which does not fit the machines ioBroker runs on.
The trade is that a script which blocks stalls its neighbours -- exactly as a ``while(true)`` in a
JavaScript script stalls the javascript adapter today, so it is a trade users already live with. The
watchdog below at least names the culprit, and the script that has a reason to can have a process of
its own: see :mod:`iobpython.process`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from iobroker import Adapter

from .check import check_source
from .event import Event, ObjectTree
from .formatting import format_source
from .process import Execution, ExecutionError, ProcessScript, check_interpreter
from .scheduler import start_schedules
from .script import Script, compile_pattern, format_error, log_tag
from .secrets import SecretsStore, is_secret_id

__all__ = ["ScriptHost"]

#: What `common.engineType` must say for a script to be ours. Mirrors the existing
#: 'Javascript/js' / 'TypeScript/ts' spelling.
ENGINE_TYPE = "Python/py"

#: A single handler blocking the loop for longer than this is reported. Overridden by
#: ``native.blockedWarnSeconds`` from the instance configuration.
_BLOCKED_WARN_SECONDS = 2.0

#: How often the loop says it is alive, and how often the watchdog thread checks that it did.
_TICK_SECONDS = 1.0

#: How long the engine waits for its scripts' processes when it is stopped itself. The controller
#: kills it after a second; a script that needs longer cleans up without it, see `worker.py`.
_UNLOAD_SECONDS = 0.6


class ScriptHost(Adapter):
    """Runs every enabled Python script whose ``common.engine`` points at this instance."""

    def __init__(self, name: str = "python", instance: int | None = None) -> None:
        super().__init__(name, instance=instance)
        self._scripts: dict[str, Script | ProcessScript] = {}
        #: Scripts whose body has not returned yet, by id.
        self._starting: dict[str, Script] = {}
        #: Why a script that should be running is not, by id. One line each, for the editor.
        self._errors: dict[str, str] = {}
        #: Processes on their way out. The same script's next one waits for it.
        self._leaving: dict[str, asyncio.Task] = {}
        self._crons: dict[str, list[asyncio.Task]] = {}
        self._subscribed: set[str] = set()
        # Last value seen per id, so a handler can be given the previous state -- the
        # counterpart of `oldState` in the javascript adapter. Kept here rather than in the SDK
        # because that is where ioBroker keeps it too: adapter-core reports a change, the script
        # engine is what remembers what came before. Bounded by the ids actually delivered.
        self._previous: dict[str, Any] = {}
        # The object tree an Event resolves names, channels and enums against. Held in the
        # process for the same reason the JS engine holds it: those properties have to answer
        # while a handler runs, and an await per attribute would make scripts read nothing like
        # their JavaScript counterparts. The cost is one full read at startup.
        self._tree = ObjectTree()
        #: The central credential store, handed to the scripts as `SECRETS`.
        self.secrets = SecretsStore(self)
        self._blocked_warn = _BLOCKED_WARN_SECONDS
        #: What waits for the bodies in `_starting` to return, by id. Held so the task is not
        #: collected while it waits, and so stopping such a script does not leave it behind.
        self._pending: dict[str, asyncio.Task] = {}
        #: When the loop last said it was alive, read by the watchdog thread.
        self._tick = 0.0
        self._ticker: asyncio.Task | None = None
        self._watchdog: threading.Thread | None = None
        self._watchdog_stop = threading.Event()

    # -- Lifecycle --------------------------------------------------------

    async def on_ready(self) -> None:
        try:
            self._blocked_warn = float(self.config.get("blockedWarnSeconds") or _BLOCKED_WARN_SECONDS)
        except (TypeError, ValueError):
            self.log.warn(
                f"blockedWarnSeconds is not a number ({self.config.get('blockedWarnSeconds')!r}); "
                f"using {_BLOCKED_WARN_SECONDS}s"
            )
            self._blocked_warn = _BLOCKED_WARN_SECONDS

        self._start_watchdog()

        system = await self.get_foreign_object("system.config")
        self._tree.language = ((system or {}).get("common") or {}).get("language") or "en"
        self._tree.load(await self.get_object_list())
        self.log.info(f"{len(self._tree.objects)} object(s) cached, {len(self._tree.enum_ids)} enum(s)")

        # Everything, not just scripts: an Event resolves names, channels and enums from the
        # cache, so it has to follow every object, exactly as the JS engine does.
        await self.subscribe_foreign_objects("*")

        # After the subscription above, so a credential edited in between is not missed: the
        # change arrives as an object event and updates what was just read.
        await self.secrets.load(self.config.get("enableSecrets") is not False)

        for obj in await self.get_object_view("system", "script"):
            await self._sync(obj["_id"], obj)

        await self._report()
        self.log.info(f"{len(self._running())} script(s) running")

    async def on_unload(self) -> None:
        self.secrets.clear()
        self._watchdog_stop.set()
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None

        for id in {*self._scripts, *self._starting}:
            await self._stop(id)
        if self._leaving:
            await asyncio.wait(self._leaving.values(), timeout=_UNLOAD_SECONDS)

    # -- Watchdog ---------------------------------------------------------

    def _start_watchdog(self) -> None:
        """Watch the event loop from a thread, and say so when it stops running.

        Deliberately not a coroutine. The case worth reporting is the one where nothing on the loop
        runs any more -- a handler that blocks, a script body that never returns -- and a watchdog
        living on that loop would be as stuck as everything else, which is exactly why this used to
        go unreported: the instance went yellow in admin, every stop ended in the controller killing
        the process, and no line anywhere said why.

        The loop's only part is to write a timestamp once a second. The thread reads it and compares
        it against its own clock.
        """
        self._tick = time.monotonic()
        self._ticker = asyncio.create_task(self._tick_loop())
        self._watchdog = threading.Thread(target=self._watch_loop, name="loop-watchdog", daemon=True)
        self._watchdog.start()

    async def _tick_loop(self) -> None:
        """Tell the watchdog the loop is alive, once a second."""
        while not self._watchdog_stop.is_set():
            self._tick = time.monotonic()
            await asyncio.sleep(_TICK_SECONDS)

    def _watch_loop(self) -> None:
        """Report a loop that has stopped ticking, and report when it comes back.

        Runs in its own thread. Logging from here reaches stdout, which the controller captures --
        the route that does not need the loop.
        """
        reported = False

        while not self._watchdog_stop.wait(_TICK_SECONDS):
            blocked = time.monotonic() - self._tick

            if blocked > self._blocked_warn:
                if not reported:
                    self.log.warn(
                        f"the event loop has been blocked for {blocked:.1f}s -- no script reacts, "
                        "no status is reported and the controller cannot stop this instance while "
                        "it lasts; a handler or a script body is not returning"
                    )
                    reported = True
            elif reported:
                self.log.info(f"the event loop is running again after {blocked:.1f}s")
                reported = False

    async def on_object_change(self, id: str, obj: dict[str, Any] | None) -> None:
        self._tree.apply(id, obj)

        # Credentials, so that editing one in the admin UI reaches the running scripts at once.
        if is_secret_id(id):
            if obj:
                await self.secrets.update(id, obj)
            else:
                self.secrets.remove(id)
            for script in self._scripts.values():
                if isinstance(script, ProcessScript):
                    script.update_secrets()
            return

        if not id.startswith("script."):
            return
        await self._sync(id, obj)
        await self._report()

    async def on_state_change(self, id: str, state: Any) -> None:
        started = time.monotonic()

        previous = self._previous.get(id)
        if state is None:
            self._previous.pop(id, None)  # deleted: there is nothing to compare against next time
        else:
            self._previous[id] = state

        event = Event(id, state, previous, self._tree)

        for script in list(self._scripts.values()):
            await script.dispatch(event)

        blocked = time.monotonic() - started
        if blocked > self._blocked_warn:
            # Without this the symptom is "the other scripts went quiet", with no hint where.
            self.log.warn(f"handling {id} blocked the host for {blocked:.1f}s")

    async def on_message(self, msg: Any) -> None:
        if msg.command == "listScripts":
            await self.reply(msg, self._running())
        elif msg.command == "scriptStatus":
            # The same question, answered in full: what each script is doing, and if it is not
            # running, why not.
            await self.reply(msg, self._script_status())
        elif msg.command == "reloadScript":
            id = (msg.message or {}).get("id") if isinstance(msg.message, dict) else msg.message
            obj = await self.get_foreign_object(id) if id else None
            if obj:
                await self._stop(id)
                await self._sync(id, obj)
                await self._report()
                await self.reply(msg, {"reloaded": id})
            else:
                await self.reply(msg, {"error": f"no such script: {id}"})
        elif msg.command == "checkScript":
            # The editor asks before saving, so the check runs against what is on screen rather
            # than against the stored object.
            message = msg.message if isinstance(msg.message, dict) else {}
            await self.reply(msg, await self._check(message.get("source") or ""))
        elif msg.command == "formatScript":
            # Likewise unsaved text: the button formats what the user is looking at, and the
            # result goes back to the editor, not to the object.
            message = msg.message if isinstance(msg.message, dict) else {}
            await self.reply(msg, await self._format(message.get("source") or ""))
        elif msg.command == "checkInterpreter":
            # Asked from the script's settings, before they are saved: the path is one on this
            # machine, which the browser knows nothing about.
            await self.reply(msg, await asyncio.to_thread(check_interpreter, msg.message))
        elif msg.command == "getSecrets":
            # Which credentials exist and what their fields are called, so an editor can offer the
            # available expressions. The decrypted values never leave this process.
            await self.reply(
                msg,
                {
                    "enabled": self.config.get("enableSecrets") is not False,
                    "secrets": self.secrets.structure(),
                },
            )

    async def _check(self, source: str) -> dict[str, Any]:
        """Compile and lint a script off the event loop.

        `check_source` spawns ruff and waits for it. Doing that inline would block every other
        script for as long as it takes -- the very thing the watchdog exists to complain about --
        so it goes to a thread and the loop keeps running.
        """
        return await asyncio.to_thread(check_source, source)

    async def _format(self, source: str) -> dict[str, Any]:
        """Reformat a script off the event loop, for the same reason the check runs there."""
        return await asyncio.to_thread(format_source, source)

    # -- Script management ------------------------------------------------

    def _ours(self, obj: dict[str, Any] | None) -> bool:
        """Whether this instance is supposed to be running that script."""
        if not obj or obj.get("type") != "script":
            return False
        common = obj.get("common") or {}
        if common.get("engine") != self.instance_id or not common.get("enabled"):
            return False

        engine_type = common.get("engineType")
        if engine_type and engine_type != ENGINE_TYPE:
            # Running JavaScript source through compile() would fail with a SyntaxError that
            # tells the user nothing about the real mistake.
            self.log.warn(
                f"{log_tag(obj.get('_id'))} assigned to this Python engine but its engineType is "
                f"{engine_type!r}; expected {ENGINE_TYPE!r} -- ignoring it"
            )
            return False

        return True

    async def _sync(self, id: str, obj: dict[str, Any] | None) -> None:
        """Bring one script's running state in line with its object."""
        wanted = self._ours(obj)
        source = ((obj or {}).get("common") or {}).get("source") or ""
        execution = None
        if wanted:
            try:
                execution = Execution.of(obj)
            except ExecutionError as exc:
                self._fail(id, str(exc))
                wanted = False
        else:
            self._errors.pop(id, None)

        current = self._scripts.get(id) or self._starting.get(id)

        # A changed source means restart: there is no way to patch a running script sensibly. The
        # same goes for where it runs.
        if current is not None and (
            not wanted or current.source != source or current.execution != execution
        ):
            await self._stop(id)
            current = None

        if wanted and current is None:
            await self._start(id, source, execution)

        await self._release_subscriptions()

    async def _start(self, id: str, source: str, execution: Execution | None = None) -> None:
        self._errors.pop(id, None)

        if execution is not None and execution.mode != "shared":
            process = ProcessScript(id, source, execution, self, self._process_changed)
            self._scripts[id] = process
            process.start(after=self._leaving.get(id))
            return

        script = Script(id, source, self)
        script.execution = execution
        self._starting[id] = script

        # The body runs in a worker thread rather than on the loop. It is user code, and the shape
        # a user reaches for first is a loop of its own -- `while True: ... time.sleep(5)`. On the
        # loop that single script freezes the whole adapter: no heartbeat, so admin shows the
        # instance yellow; no pump, so `sigKill` is never answered and every stop ends with the
        # controller killing the process. In a thread it costs that script and nothing else.
        loading = asyncio.create_task(asyncio.to_thread(self._load, script))

        done, _ = await asyncio.wait({loading}, timeout=self._blocked_warn)
        if not done:
            self.log.warn(
                f"{log_tag(id)} is still running its module body after {self._blocked_warn:g}s -- "
                "a script body registers its handlers and returns; work that runs for as long as "
                "the script does belongs in a handler, in schedule(), or in a process of its own "
                "(script settings, \"Execution\")"
            )
            # Finish this start whenever the body returns, if it ever does. Everything else -- the
            # other scripts, the status reporting, stopping this instance -- carries on meanwhile.
            self._pending[id] = asyncio.create_task(self._finish_start(id, script, loading))
            return

        await self._finish_start(id, script, loading)

    @staticmethod
    def _load(script: Script) -> BaseException | None:
        """Run a script's body, and return what it raised instead of raising it.

        Returned, because one of the things a body may raise is `SystemExit`, and asyncio does not
        keep that one to the task it happened in: it ends the loop, and with it every other script.
        """
        try:
            script.load()
        except SystemExit as exc:
            # `sys.exit()` at the end of a script is how some people write "that is all".
            return None if exc.code in (None, 0) else exc
        except BaseException as exc:  # noqa: BLE001
            return exc
        return None

    async def _finish_start(self, id: str, script: Script, loading: asyncio.Task) -> None:
        """Register what the script body asked for: its triggers, its schedules, its subscriptions.

        :param id: the script's object id
        :param script: the script whose body has run, or is still running
        :param loading: the body, in its thread
        """
        late = not loading.done()
        # Shielded: when the script is stopped meanwhile this wait is cancelled, and the thread
        # behind it cannot be.
        error = await asyncio.shield(loading)

        self._pending.pop(id, None)
        if self._starting.get(id) is script:
            del self._starting[id]

        if error is not None:
            text, short = format_error(error, script.filename)
            script.discard()
            self._fail(id, short, f"could not be started:\n{text}")
            return

        if late:
            self.log.info(f"{log_tag(id)} finished its module body")

        for pattern in sorted(script.patterns):
            await self._ensure_subscribed(pattern)

        crons = start_schedules(script)
        self._crons[id] = crons

        self._scripts[id] = script
        self.log.info(
            f"{log_tag(id)} started "
            f"({len(script.handlers)} trigger(s), {len(crons)} schedule(s))"
        )
        if late:
            await self._report()

    def _fail(self, id: str, short: str, message: str | None = None) -> None:
        """A script that should be running is not: say why, in the log and to the editor."""
        self._errors[id] = short
        self.log.error(f"{log_tag(id)} {message or f'could not be started: {short}'}")

    async def _stop(self, id: str) -> None:
        for task in self._crons.pop(id, []):
            task.cancel()

        pending = self._pending.pop(id, None)
        if pending is not None:
            pending.cancel()

        script = self._scripts.pop(id, None)
        starting = self._starting.pop(id, None)
        if script is None and starting is None:
            return

        if isinstance(script, ProcessScript):
            leaving = script.stop()
            if leaving is not None:
                self._leaving[id] = leaving
                leaving.add_done_callback(lambda task: self._gone(id, task))
            return

        if starting is not None:
            self.log.warn(
                f"{log_tag(id)} is stopped while its module body is still running; a thread cannot "
                "be ended from outside, so it ends with its next call to a function of the engine"
            )
        await (script or starting).stop()
        self.log.info(f"{log_tag(id)} stopped")

    def _gone(self, id: str, task: asyncio.Task) -> None:
        """A script's process has ended after being told to."""
        if self._leaving.get(id) is task:
            del self._leaving[id]
        self.log.info(f"{log_tag(id)} stopped")

    async def _process_changed(self) -> None:
        """A script in its own process has come up, registered its triggers, or ended."""
        for script in list(self._scripts.values()):
            for pattern in sorted(script.patterns):
                await self._ensure_subscribed(pattern)
        await self._release_subscriptions()
        await self._report()

    async def _ensure_subscribed(self, pattern: str) -> None:
        if pattern in self._subscribed:
            return
        await self.subscribe_foreign_states(pattern)
        self._subscribed.add(pattern)

    async def _release_subscriptions(self) -> None:
        """Stop asking for the states no script watches any more.

        Not while a script is still coming up. What it is going to ask for is unknown until then,
        and after an edit that is mostly what it asked for before: dropping the subscription in
        between would also drop the previous values, and with them every `old_state`.
        """
        if self._starting or any(
            isinstance(script, ProcessScript) and script.settling for script in self._scripts.values()
        ):
            return

        wanted = {pattern for script in self._scripts.values() for pattern in script.patterns}
        unused = self._subscribed - wanted
        if not unused:
            return

        for pattern in unused:
            self._subscribed.discard(pattern)
            await self.unsubscribe_foreign_states(pattern)

        # A value nobody keeps up to date must not turn up later as the previous one.
        matchers = [compile_pattern(pattern) for pattern in self._subscribed]
        for id in list(self._previous):
            if not any(matcher.match(id) for matcher in matchers):
                del self._previous[id]

    # -- Status ------------------------------------------------------------

    def _running(self) -> list[str]:
        """The ids of the scripts that are running."""
        return sorted(id for id, script in self._scripts.items() if script.running)

    def _script_status(self) -> dict[str, dict[str, Any]]:
        """What every script of this instance is doing.

        ``state`` is ``running``, ``starting``, ``finished`` or ``failed``; a script that is not
        listed has not been asked to run.
        """
        status: dict[str, dict[str, Any]] = {
            id: {"state": "failed", "error": error} for id, error in self._errors.items()
        }
        for id in self._starting:
            status[id] = {"state": "starting", "mode": "shared"}
        for id, script in self._scripts.items():
            status[id] = script.status()
        return status

    async def _report(self) -> None:
        await self.set_state("scriptsRunning", len(self._running()), ack=True)
        await self.set_state("info.connection", True, ack=True)
