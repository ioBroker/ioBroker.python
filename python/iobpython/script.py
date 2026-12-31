"""One user logic script: its compiled code, the API it sees, and its lifecycle.

The API deliberately reads like the javascript adapter's, because the people who will write these
scripts already know that one::

    @on("hue.0.lamp.level")
    def dim(event):
        if event.state.val > 80:
            set_state("hue.0.lamp.on", True)
        # event also carries id, old_state, name, channel_name, device_name, enum_names, ...

    @schedule("0 22 * * *")
    def night():
        set_state("hue.0.lamp.on", False)

Handlers may be ``def`` or ``async def``. Writes (``set_state``, ``send_to``) return a task, which
is what makes both spellings work: a plain ``def`` handler fires and forgets, an ``async def`` one
can ``await`` the same call. Reads (``get_state``) must be awaited, so a script that reads other
states declares its handler ``async def`` -- that is the whole rule.
"""

from __future__ import annotations

import asyncio
import builtins
import importlib.machinery
import inspect
import linecache
import os
import re
import sys
import time
import traceback
import types
from typing import Any, Awaitable, Callable

from .selectors import SelectorError, build_predicate

__all__ = ["Script", "ScriptStopped", "compile_ids", "compile_pattern", "format_error", "log_tag"]


class ScriptStopped(BaseException):
    """Raised inside a script that was stopped while its body was still running.

    Not an :class:`Exception`, for the reason `KeyboardInterrupt` is not one: a loop around
    ``try: ... except Exception: log.error(...)`` is common in exactly the scripts this is meant to
    end, and must not swallow it.
    """


def log_tag(script_id: str) -> str:
    """The prefix that ties a log line to one script.

    The full object id, not the script's name: two scripts in different folders may be called the
    same thing, and a log line that cannot be attributed to exactly one script is one the log pane
    cannot filter. Bracketed and leading, so the pane can strip it with an anchored match instead of
    searching the text for something that looks like an id -- a message that merely *mentions* a
    script must not be filed under it.
    """
    return f"[{script_id}]"


def format_error(error: BaseException, filename: str) -> tuple[str, str]:
    """What went wrong in a script: the traceback for the log, and one line for a status.

    The frames above the script are the engine's and tell its author nothing, so the traceback
    begins in the script -- unless the script does not appear in it at all, in which case everything
    is worth seeing.

    :param error: the exception
    :param filename: the name the script was compiled under
    """
    frames = error.__traceback__
    while frames is not None and frames.tb_frame.f_code.co_filename != filename:
        frames = frames.tb_next

    if isinstance(error, SyntaxError) and error.filename == filename:
        text = "".join(traceback.format_exception_only(type(error), error))
        return text.rstrip(), f"{type(error).__name__}: {error.msg} (line {error.lineno})"

    text = "".join(traceback.format_exception(type(error), error, frames or error.__traceback__))
    line = None
    while frames is not None:
        if frames.tb_frame.f_code.co_filename == filename:
            line = frames.tb_lineno
        frames = frames.tb_next

    short = "".join(traceback.format_exception_only(type(error), error)).strip().splitlines()[-1]
    return text.rstrip(), f"{short} (line {line})" if line else short


def _takes_the_event(handler: Callable[..., Any]) -> bool:
    """Whether the handler can be called with the one argument it is going to get.

    Checked once, when the handler is registered, so a signature the engine can never satisfy is
    refused where the user is looking -- rather than raising the same TypeError on every state
    change for as long as the script runs.
    """
    try:
        inspect.signature(handler).bind(None)
    except TypeError:
        return False
    except ValueError:
        return True  # signature unreadable; let the call itself decide

    return True


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """Turn an ioBroker id pattern (``*`` is the only wildcard) into a regex.

    Everything else is escaped: an id like ``sonoff.0.DVES_1A2B`` contains no regex metacharacters,
    but ``system.adapter.x.0`` does -- an unescaped dot would match any character and quietly widen
    the subscription.
    """
    return re.compile("^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$")


def compile_ids(pattern: str | re.Pattern[str] | list[str]) -> tuple[set[str], Callable[[str], bool]]:
    """What to subscribe to, and how to recognise a matching id.

    The two are not the same thing. A wildcard id is both -- it says what to ask the database for
    and what to accept. A regular expression says only the second, so the subscription has to widen
    to everything and the regex does the deciding; that costs traffic, which is why an id pattern is
    the better tool whenever it can express the same set.

    :param pattern: an id with ``*``, a list of them, or a compiled regular expression
    :returns: the patterns to subscribe to, and a test for one id
    """
    if isinstance(pattern, re.Pattern):
        return {"*"}, lambda id: bool(pattern.search(id))

    patterns = [pattern] if isinstance(pattern, str) else list(pattern)
    compiled = [compile_pattern(one) for one in patterns]

    if len(compiled) == 1:
        single = compiled[0]
        return set(patterns), lambda id: bool(single.match(id))

    return set(patterns), lambda id: any(one.match(id) for one in compiled)


class Script:
    """A single logic script, compiled from a ``script.*`` object's ``common.source``."""

    def __init__(self, id: str, source: str, host: Any, *, main: bool = False) -> None:
        """
        :param id: the script's object id
        :param source: its Python source
        :param host: what the script's API is built on: the engine, or its stand-in in a process
        :param main: run it as a program, with ``__name__`` being ``"__main__"``
        """
        self.id = id
        self.name = id.split(".")[-1]
        self.source = source
        #: The name the source is compiled under, and so the one a traceback shows.
        self.filename = f"<{id}>"
        # The whole id: the module is registered under this name, and two folders may each hold a
        # script called the same. Without the dots, which would make `pickle` look for a package.
        self._module = "__main__" if main else id.replace(".", "_")
        self._host = host
        #: Set by :meth:`stop`. A body that is still running in its thread cannot be ended from
        #: outside; it ends itself, at its next call into the API.
        self._stopped = False

        #: Filled while the script body runs, applied by the host afterwards.
        self.patterns: set[str] = set()
        #: What `on()` was given, id by id: a pattern with ``*`` or a compiled regular expression.
        self.sources: list[str | re.Pattern[str]] = []
        #: (id matcher, extra condition or None, handler); the handler gets the event, nothing else
        self.handlers: list[tuple[Callable[[str], bool], Callable[[Any], bool] | None, Callable[..., Any]]] = []
        self.schedules: list[tuple[str, Callable[..., Any]]] = []

        #: Where it runs. Read by the host, which compares it with what the object asks for.
        self.execution: Any = None
        self.running = True
        self.since = time.time()

        self._stop_handlers: list[Callable[..., Any]] = []
        self._tasks: set[asyncio.Task] = set()
        #: The loop this script belongs to, remembered because its body runs in a worker thread
        #: and the API it calls there has to reach the loop from outside it.
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            # Constructed outside a running loop, which only happens in a unit test.
            self._loop = None
        self._namespace: dict[str, Any] = {}
        self._log = _ScriptLog(self)
        self._print = _ScriptPrint(self._log)

    # -- The API a script sees --------------------------------------------

    def _spawn(self, coro: Awaitable[Any], what: str) -> Any:
        """Run ``coro`` in the background and report a failure against this script.

        Returning the handle is what lets the same call be awaited or ignored. In the module body,
        where nothing can be awaited, ``get_state("...").result()`` waits for it instead.

        This is called from both sides of the script's life. A handler runs on the event loop, and
        there the call becomes a task as it always did. The script's module body runs in a worker
        thread (see :meth:`load`), and from there a task cannot be created at all -- the coroutine
        has to be handed to the loop, which is what ``run_coroutine_threadsafe`` does. What comes
        back is then a :class:`concurrent.futures.Future`, which can be waited on the same way.
        """
        try:
            asyncio.get_running_loop()
            on_the_loop = True
        except RuntimeError:
            on_the_loop = False

        if not on_the_loop:
            if self._stopped:
                coro.close()
            self.check_stopped()
            if self._loop is None:
                self.log_error(f"{what} cannot run: this script has no event loop")
                return None

            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            future.add_done_callback(lambda finished: self._report_failure(finished, what))
            return future

        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def done(finished: asyncio.Task) -> None:
            self._tasks.discard(finished)
            self._report_failure(finished, what)

        task.add_done_callback(done)
        return task

    def _report_failure(self, finished: Any, what: str) -> None:
        """Log what a background call ended with, unless it ended cleanly or was cancelled.

        :param finished: the finished task or future
        :param what: the call, named in the error message
        """
        if finished.cancelled():
            return

        error = finished.exception()

        if error is not None:
            self.log_error(f"{what} failed: {error}")

    def _build_namespace(self) -> dict[str, Any]:
        host = self._host

        def on(
            pattern: str | re.Pattern[str] | list[str],
            handler: Callable[..., Any] | None = None,
            **conditions: Any,
        ) -> Any:
            """Run ``handler(event)`` whenever a matching state is written.

            ``pattern`` is an id with ``*``, a list of them, or a compiled regular expression.
            Keyword conditions narrow it further -- ``val_gt=80``, ``ack=True``, ``change="ne"``.
            """

            def register(fn: Callable[..., Any]) -> Callable[..., Any]:
                if not _takes_the_event(fn):
                    self.log_error(
                        f"{getattr(fn, '__name__', fn)!r} cannot be a trigger for {pattern!r}: "
                        f"a handler takes one argument, the event"
                    )
                    return fn

                try:
                    predicate = build_predicate(conditions)
                except SelectorError as exc:
                    # Refused, not ignored. A mistyped condition that is quietly dropped turns into
                    # a trigger that fires far too often, and nothing says why.
                    self.log_error(f"{getattr(fn, '__name__', fn)!r} has an unusable condition: {exc}")
                    return fn

                subscriptions, matches = compile_ids(pattern)
                self.patterns.update(subscriptions)
                self.sources.extend(
                    [pattern] if isinstance(pattern, (str, re.Pattern)) else pattern
                )
                self.handlers.append((matches, predicate, fn))
                return fn

            return register(handler) if handler is not None else register

        def schedule(expression: str, handler: Callable[..., Any] | None = None) -> Any:
            """Run ``handler()`` on a cron schedule (``minute hour day month weekday``)."""

            def register(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.schedules.append((expression, fn))
                return fn

            return register(handler) if handler is not None else register

        def on_stop(handler: Callable[..., Any]) -> Callable[..., Any]:
            """Run ``handler()`` when the script is stopped, disabled or reloaded."""
            self._stop_handlers.append(handler)
            return handler

        def set_state(id: str, val: Any, ack: bool = False) -> asyncio.Task:
            return self._spawn(host.set_foreign_state(id, val, ack=ack), f"set_state({id!r})")

        def get_state(id: str) -> asyncio.Task:
            return self._spawn(host.get_foreign_state(id), f"get_state({id!r})")

        def send_to(instance: str, command: str, message: Any = None) -> asyncio.Task:
            return self._spawn(host.send_to(instance, command, message), f"send_to({instance!r})")

        return {
            "__name__": self._module,
            "on": on,
            "schedule": schedule,
            "on_stop": on_stop,
            "set_state": set_state,
            "get_state": get_state,
            "send_to": send_to,
            "log": self._log,
            "print": self._print,
            # Read-only view on the central credential store, e.g. `SECRETS.CameraPassword.key`
            "SECRETS": host.secrets.view,
            "script_id": self.id,
            "script_name": self.name,
            "adapter": host,
        }

    # -- Logging ----------------------------------------------------------

    def log_error(self, message: str) -> None:
        self._host.log.error(f"{log_tag(self.id)} {message}")

    def status(self) -> dict[str, Any]:
        """What the editor shows about this script."""
        return {"state": "running", "mode": "shared", "since": int(self.since * 1000)}

    def flush(self) -> None:
        """Log what was printed without a newline."""
        self._print.flush()

    # -- Lifecycle --------------------------------------------------------

    def load(self) -> None:
        """Compile and run the script body, which registers its handlers.

        The script id becomes the code object's filename, so a traceback names the script the user
        edits rather than ``<string>``.

        Called in a worker thread, not on the event loop -- see :meth:`ScriptHost._start`. The body
        is user code that is only supposed to register handlers and return, but the first thing a
        user reaches for is often a loop of its own, and on the loop that one script would stop the
        whole adapter. What it registers is read back only after this returns, so the lists it
        fills need no lock; what it *calls* goes through :meth:`_spawn`, which knows both sides.
        """
        # The lines a traceback quotes. Python looks for them in a file, and there is none.
        linecache.cache[self.filename] = (
            len(self.source),
            None,
            self.source.splitlines(keepends=True),
            self.filename,
        )
        code = compile(self.source, self.filename, "exec")
        # A real module, and a registered one: `dataclasses` and `pickle` -- and with it
        # `multiprocessing` -- look a class or a function up by its module's name.
        module = types.ModuleType(self._module)
        self._namespace = module.__dict__
        self._namespace.update(self._build_namespace())
        if self._module == "__main__":
            self._place(module)
        sys.modules[self._module] = module
        exec(code, self._namespace)  # noqa: S102 - running user scripts is the whole point

    def _place(self, module: types.ModuleType) -> None:
        """Give a program its ``__file__``: in the working directory, where the files beside it are.

        There is no such file, the source is in the object. `multiprocessing` would miss it: a worker
        process it starts runs the main program again from there. It leaves that be if the module has
        a spec of this name, which is what ``python directory/`` gives its ``__main__.py``.
        """
        # Allowed in an id, but it would lead out of the directory.
        name = re.sub(r"[/\\:]", "_", self.name)
        module.__file__ = os.path.join(os.getcwd(), f"{name}.py")
        module.__spec__ = importlib.machinery.ModuleSpec("__main__", None, origin=module.__file__)

    async def dispatch(self, event: Any) -> None:
        """Offer a state change to this script's handlers."""
        for matches, predicate, handler in self.handlers:
            # Id first: it is the cheap test, and it rejects most events before a condition has to
            # touch the event's lazy properties -- reading `channel_name` builds it.
            if matches(event.id) and (predicate is None or predicate(event)):
                await self.invoke(handler, event)

    async def invoke(self, handler: Callable[..., Any], *args: Any) -> None:
        """Call a handler, sync or async, without letting it take the host down."""
        try:
            result = handler(*args)
            if asyncio.iscoroutine(result):
                await result
        except SystemExit as exc:
            # Let through it would end the engine, and every other script with it. In a process of
            # its own it may do what it says.
            if getattr(self._host, "owns_process", False):
                raise
            self.log_error(
                f"handler {getattr(handler, '__name__', handler)!r} called sys.exit({exc.code!r}): "
                "that ends this handler, not the script"
            )
        except Exception:  # noqa: BLE001
            text, _ = format_error(sys.exc_info()[1], self.filename)
            self.log_error(f"handler {getattr(handler, '__name__', handler)!r} raised:\n{text}")

    @property
    def has_stop_handlers(self) -> bool:
        """Whether the script asked to be told when it is stopped."""
        return bool(self._stop_handlers)

    def check_stopped(self) -> None:
        """End a body that is still running although its script was stopped.

        Called from the API, in whatever thread the script calls it from. On the event loop it does
        nothing: what runs there -- a stop handler, a handler that was under way -- is entitled to
        finish.
        """
        if not self._stopped:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raise ScriptStopped(f"{self.id} was stopped") from None

    async def run_stop_handlers(self) -> None:
        """Run what the script registered with ``on_stop``."""
        for handler in list(self._stop_handlers):
            await self.invoke(handler)

    async def stop(self) -> None:
        """Run the script's cleanup hooks and drop everything it started."""
        await self.run_stop_handlers()
        # After the stop handlers, which may print too: a line without its newline is otherwise lost.
        self._print.flush()
        self._stopped = True

        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self.handlers.clear()
        self._stop_handlers.clear()
        self.discard()

    def discard(self) -> None:
        """Forget the script's code: its names, its module, the lines kept for a traceback."""
        self._namespace.clear()
        module = sys.modules.get(self._module)
        if module is not None and module.__dict__ is self._namespace:
            del sys.modules[self._module]
        linecache.cache.pop(self.filename, None)


class _ScriptLog:
    """The script's ``log``, tagged with the script id so a log line names its origin."""

    def __init__(self, script: Script) -> None:
        self._script = script

    def _emit(self, level: str, message: Any) -> None:
        self._script.check_stopped()
        getattr(self._script._host.log, level)(f"{log_tag(self._script.id)} {message}")

    def debug(self, message: Any) -> None:
        self._emit("debug", message)

    def info(self, message: Any) -> None:
        self._emit("info", message)

    def warn(self, message: Any) -> None:
        self._emit("warn", message)

    def error(self, message: Any) -> None:
        self._emit("error", message)


class _ScriptPrint:
    """The script's ``print``: a log line of its own, not a bare write to stdout.

    Plain ``print`` reaches the log only because the controller captures the process's stdout, and
    what arrives there has no time, no level, no instance and no script -- the log pane cannot tell
    it apart from the continuation of whatever record came before, so every ``print`` ended up glued
    under the previous line. Routed through the script's log instead, each call becomes a record
    like any ``log.info``, which is also what ``console.log`` does in the javascript adapter.

    The signature stays the builtin's. Output is collected up to the last newline, so
    ``print("a", end="")`` followed by ``print("b")`` is one line ``ab``, as on a terminal; a
    remainder without a newline goes out with ``flush=True`` or when the script stops.
    ``file=sys.stderr`` logs as an error; any other file is written to as usual.
    """

    def __init__(self, log: _ScriptLog) -> None:
        self._log = log
        #: Output without its newline yet, per level.
        self._pending: dict[str, str] = {}

    def __call__(
        self,
        *objects: Any,
        sep: str | None = " ",
        end: str | None = "\n",
        file: Any = None,
        flush: bool = False,
    ) -> None:
        if file is not None and file is not sys.stdout and file is not sys.stderr:
            builtins.print(*objects, sep=sep, end=end, file=file, flush=flush)
            return

        level = "error" if file is not None and file is sys.stderr else "info"
        text = (
            self._pending.pop(level, "")
            + (" " if sep is None else sep).join(str(one) for one in objects)
            + ("\n" if end is None else end)
        )

        complete, newline, rest = text.rpartition("\n")
        if newline:
            # One record even for several lines: a multi-line print is one message, and the pane
            # keeps the lines of a record together.
            self._log._emit(level, complete)
        if rest:
            if flush:
                self._log._emit(level, rest)
            else:
                self._pending[level] = rest

    def flush(self) -> None:
        """Log whatever is still waiting for its newline."""
        for level, text in self._pending.items():
            self._log._emit(level, text)
        self._pending.clear()
