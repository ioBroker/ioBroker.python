"""One script in a process of its own: the engine's side.

Sharing one process is right for most scripts and wrong for a few: one that computes for minutes
holds the others up, one that loads a model holds its memory for good, one that needs a library of
its own version cannot have it. Those say so on their object, and nothing changes for the rest::

    "native": {"execution": {"mode": "process"}}
    "native": {"execution": {"mode": "external",
                             "interpreter": "/home/pi/vision/bin/python",
                             "env": {"OMP_NUM_THREADS": "2"},
                             "cwd": "/home/pi/vision"}}

``process`` is the same script with the same interpreter, only elsewhere. ``external`` brings its
interpreter and its environment variables, and runs as a program does, with ``__name__`` being
``"__main__"``. The API is there in both, because :mod:`iobpython.worker` needs nothing but the
standard library -- see there for the other end of this.

What a process does *not* get is a connection to the databases. The engine keeps the only pair and
does the reading and writing on the script's behalf, which is most of what a second adapter instance
would have cost.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import dataclasses
import inspect
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from iobroker.types import State

from .script import compile_ids, log_tag
from .worker import MINIMUM, decode, encode

__all__ = ["Execution", "ExecutionError", "ProcessScript", "check_interpreter"]

_WORKER = Path(__file__).with_name("worker.py")

#: How long a script may take to clean up after itself before its process is killed.
_STOP_SECONDS = 3.0

#: How long an interpreter may take to say its version.
_CHECK_SECONDS = 15

#: How long a script may take to register its triggers before the engine stops expecting any.
_SETTLE_SECONDS = 30.0

#: Events a script may fall behind by. Beyond that they are dropped, and the log says so: a script
#: that cannot keep up must not grow until the machine has no memory left.
_MAX_BEHIND = 1000

#: Calls of one script the engine works on at a time. A script that asks for more waits, because its
#: pipe is not read meanwhile.
_MAX_CALLS = 200

_LEVELS = frozenset({"debug", "info", "warn", "error"})

_STATE_FIELDS = frozenset(field.name for field in dataclasses.fields(State))


class ExecutionError(ValueError):
    """The script's execution settings cannot be used."""


@dataclasses.dataclass(frozen=True)
class Execution:
    """How a script is run, as its object says."""

    mode: str = "shared"
    interpreter: str = ""
    env: tuple[tuple[str, str], ...] = ()
    cwd: str = ""

    @classmethod
    def of(cls, obj: dict[str, Any] | None) -> Execution:
        """Read ``native.execution`` of a script object.

        Settings that belong to a mode that is not selected are ignored rather than refused, so
        switching back and forth in the editor loses nothing.

        :raises ExecutionError: if a setting cannot be used. Falling back to the shared process
            would run a script where its author took care not to run it.
        """
        settings = ((obj or {}).get("native") or {}).get("execution") or {}
        if not isinstance(settings, dict):
            raise ExecutionError("native.execution is not an object")

        mode = settings.get("mode") or "shared"
        if mode not in ("shared", "process", "external"):
            raise ExecutionError(f"unknown execution mode {mode!r}")
        if mode != "external":
            return cls(mode)

        env = settings.get("env") or {}
        if not isinstance(env, dict):
            raise ExecutionError("the environment variables are not an object")
        for name, value in env.items():
            if not name or "=" in name or "\0" in f"{name}{value}":
                raise ExecutionError(f"{name!r} cannot be an environment variable")

        return cls(
            mode,
            str(settings.get("interpreter") or "").strip(),
            tuple(sorted((name, "" if value is None else str(value)) for name, value in env.items())),
            str(settings.get("cwd") or "").strip(),
        )

    def python(self) -> str:
        """The interpreter to start.

        :raises ExecutionError: if there is none where the settings point
        """
        if not self.interpreter:
            return sys.executable

        path = Path(self.interpreter).expanduser()
        if path.is_dir():
            # The folder of a virtual environment, which is what people have at hand.
            for inside in ("bin/python", "bin/python3", "Scripts/python.exe", "python.exe"):
                if (path / inside).is_file():
                    return str(path / inside)
            raise ExecutionError(f"there is no Python interpreter in {path}")

        found = shutil.which(str(path))
        if not found:
            raise ExecutionError(f"there is no Python interpreter at {self.interpreter!r}")
        return found

    def directory(self) -> str | None:
        """The working directory, None for the engine's own.

        A program started from outside gets the user's home rather than the engine's directory:
        that one belongs to npm, and what a script leaves there is gone after the next update.
        """
        if self.cwd:
            path = Path(self.cwd).expanduser()
            if not path.is_dir():
                raise ExecutionError(f"there is no directory {self.cwd!r}")
            return str(path)
        if self.mode == "external":
            home = Path("~").expanduser()
            if home.is_dir():
                return str(home)
        return None

    def environment(self) -> dict[str, str]:
        """The environment variables of the process."""
        # `IOB_*` is how the controller hands the engine its database connection, password
        # included. The script has no use for it, and neither has whatever it starts.
        env = {name: value for name, value in os.environ.items() if not name.startswith("IOB_")}
        if self.mode == "external":
            # These describe the engine's Python; another one would look for its library there.
            for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
                env.pop(name, None)
            env.update(self.env)
        return env


def check_interpreter(settings: Any) -> dict[str, str]:
    """Whether a script could be run with these settings, for the editor to say before they are saved.

    Starts the interpreter for a moment, so it is called in a thread.

    Being allowed to send a message is less than being allowed to write a script, and this must not
    turn the one into the other. So the settings are checked, but of them only the path is used: with
    variables of the sender's choice (``PYTHONPATH``, ``LD_PRELOAD``) an interpreter runs code of the
    sender's choice. ``-I`` keeps it from importing out of the directory it starts in.

    :returns: ``path`` and ``version``, or ``error``
    """
    try:
        execution = Execution.of({"native": {"execution": settings}})
        path = execution.python()
        execution.directory()
        if not re.search("python|pypy", Path(path).name, re.IGNORECASE):
            return {"error": f"{path} is not named like a Python interpreter, so it is not tried"}
        result = subprocess.run(
            [path, "-I", "-c", "import sys; print(*sys.version_info[:3], sep='.')"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_CHECK_SECONDS,
            check=False,
            env=Execution(mode="external").environment(),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}

    version = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        said = (result.stderr or result.stdout).strip().splitlines()
        return {"error": said[-1] if said else f"{path} is not a Python interpreter"}
    if tuple(map(int, version.split("."))) < MINIMUM:
        return {"error": f"Python {version} is too old, {'.'.join(map(str, MINIMUM))} is the oldest that works"}
    return {"path": path, "version": version}


def _state(**fields: Any) -> State:
    """The SDK's state, from what a script sent."""
    return State(**{name: value for name, value in fields.items() if name in _STATE_FIELDS})


def _reason(code: int) -> str:
    """An exit code in words."""
    if code >= 0:
        return f"exit code {code}"
    try:
        name = signal.Signals(-code).name
    except ValueError:
        name = f"signal {-code}"
    if name == "SIGKILL":
        return "SIGKILL, which is what the system does when the memory runs out"
    return name


class ProcessScript:
    """A script that runs elsewhere. To the host it looks like a :class:`~iobpython.script.Script`."""

    def __init__(
        self,
        id: str,
        source: str,
        execution: Execution,
        host: Any,
        changed: Callable[[], Any],
    ) -> None:
        """
        :param id: the script's object id
        :param source: its Python source
        :param execution: how to run it
        :param host: the engine
        :param changed: called, and awaited, whenever :attr:`state` or :attr:`patterns` changed
        """
        self.id = id
        self.source = source
        self.execution = execution
        self.patterns: set[str] = set()
        #: ``starting``, ``running``, ``finished``, ``failed`` or ``stopped``.
        self.state = "starting"
        self.error: str | None = None
        self.pid: int | None = None
        self.python: str | None = None
        #: Whether the body has returned, so that :attr:`patterns` says what the script watches.
        self.registered = False
        self.since = time.time()

        self._host = host
        self._changed = changed
        self._matchers: list[Callable[[str], bool]] = []
        self._process: asyncio.subprocess.Process | None = None
        self._calls: set[asyncio.Task] = set()
        self._behind = 0
        self._dropped = 0
        self._stop_asked = False
        self._life: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self.state == "running"

    @property
    def settling(self) -> bool:
        """Whether the script may be about to say what it watches.

        Only for so long: a body that has not returned after a while is one that does not mean to.
        """
        return (
            self.state in ("starting", "running")
            and not self.registered
            and time.time() - self.since < _SETTLE_SECONDS
        )

    # -- Life --------------------------------------------------------------

    def start(self, after: asyncio.Task | None = None) -> None:
        """Start the process, in the background: an interpreter takes a moment to come up.

        :param after: the end of the script's previous process, waited for first. Two copies side by
            side would argue about whatever the script holds open.
        """
        self._life = asyncio.create_task(self._live(after))

    async def _live(self, after: asyncio.Task | None) -> None:
        try:
            if after is not None:
                await asyncio.wait({after})
            if self._stop_asked:
                self.state = "stopped"
                return
            code = await self._run()
        except ExecutionError as exc:
            await self._settle("failed", str(exc))
            return
        except OSError as exc:
            await self._settle("failed", f"cannot start {self.execution.interpreter or 'Python'}: {exc}")
            return

        if self._stop_asked:
            await self._settle("stopped")
        elif code == 0:
            await self._settle("finished")
        else:
            await self._settle("failed", self.error or _reason(code))

    async def _settle(self, state: str, error: str | None = None) -> None:
        """The process is gone, or never was. Say how it ended."""
        self.state = state
        self.error = error
        self.since = time.time()
        self.patterns = set()
        self._matchers = []
        if state == "failed":
            self._log("error", f"is not running any more: {error}")
        elif state == "finished":
            self._log("info", "finished")
        await self._changed()

    async def _run(self) -> int:
        """Start the process and stay with it until it has ended. Its exit code."""
        options: dict[str, Any] = {}
        if os.name == "posix":
            # A group of its own, so that killing the script takes its worker processes along.
            options["start_new_session"] = True
        elif sys.platform == "win32":
            options["creationflags"] = 0x08000000  # CREATE_NO_WINDOW

        self._process = process = await asyncio.create_subprocess_exec(
            self.execution.python(),
            str(_WORKER),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.execution.directory(),
            env=self.execution.environment(),
            **options,
        )
        self._send(
            {
                "id": self.id,
                "source": self.source,
                "main": self.execution.mode == "external",
                "secrets": self._host.secrets.snapshot(),
                "namespace": self._host.namespace,
                "instance_id": self._host.instance_id,
                "config": dict(self._host.config or {}),
            }
        )
        if self._stop_asked:
            self._send({"t": "stop"})

        readers = [
            asyncio.create_task(self._read(process.stdout)),
            asyncio.create_task(self._read_stderr(process.stderr)),
        ]
        try:
            code = await process.wait()
            # Whatever it wrote last is still in the pipes. Not waited for without a limit: a
            # program the script started and left behind holds them open as long as it lives.
            await asyncio.wait(readers, timeout=1.0)
        finally:
            for reader in readers:
                reader.cancel()
            if process.returncode is None:
                self._kill()
            process.stdin.close()
        return code

    def stop(self) -> asyncio.Task | None:
        """Ask the script to clean up and leave, and see to it that it does.

        Returns at once. The task it returns is done when the process has ended.
        """
        if self._stop_asked or self._life is None:
            return self._life
        self._stop_asked = True
        self._send({"t": "stop"})
        return asyncio.create_task(self._see_out())

    async def _see_out(self) -> None:
        assert self._life is not None
        _, late = await asyncio.wait({self._life}, timeout=_STOP_SECONDS)
        if late:
            if self._process is not None:
                self._log("warn", f"did not stop within {_STOP_SECONDS:g}s and is killed")
            self._kill()
            await asyncio.wait({self._life}, timeout=_STOP_SECONDS)
        for call in self._calls:
            call.cancel()

    def _kill(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()

    # -- Towards the script ------------------------------------------------

    def _send(self, message: dict[str, Any] | bytes) -> None:
        # Never drained: that would make the engine wait for the script, which is what the process
        # is there to avoid. `_MAX_BEHIND` is what bounds the buffer.
        process = self._process
        if process is None or process.stdin is None or process.stdin.is_closing():
            return
        process.stdin.write(message if isinstance(message, bytes) else encode(message))

    async def dispatch(self, event: Any) -> None:
        """Pass a state change on, if the script has a trigger for that id."""
        if not any(matches(event.id) for matches in self._matchers):
            return

        if self._behind >= _MAX_BEHIND:
            if not self._dropped:
                self._log("warn", f"is {self._behind} state changes behind; dropping them until it catches up")
            self._dropped += 1
            return

        self._behind += 1
        self._send(
            {
                "t": "event",
                "id": event.id,
                "state": event.state,
                "old": event.old_state,
                "resolved": event.resolve(),
            }
        )

    def update_secrets(self) -> None:
        """Hand the script the credentials again, because one of them changed."""
        self._send({"t": "secrets", "secrets": self._host.secrets.snapshot()})

    # -- From the script ---------------------------------------------------

    async def _read(self, stream: asyncio.StreamReader) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                size = struct.unpack(">I", await stream.readexactly(4))[0]
                body = await stream.readexactly(size)
                try:
                    await self._handle(decode(body, _state))
                except Exception as exc:  # noqa: BLE001 - one bad message; the next one may be fine
                    self._log("error", f"sent a message the engine cannot use: {exc!r}")

    async def _handle(self, message: dict[str, Any]) -> None:
        kind = message["t"]
        if kind == "log":
            self._log(message["level"], message["message"])
        elif kind == "call":
            task = asyncio.create_task(self._serve(message))
            self._calls.add(task)
            task.add_done_callback(self._calls.discard)
            if len(self._calls) >= _MAX_CALLS:
                await asyncio.wait(self._calls, return_when=asyncio.FIRST_COMPLETED)
        elif kind == "done":
            self._behind -= 1
            if self._dropped and self._behind < _MAX_BEHIND // 2:
                self._log("warn", f"has caught up; {self._dropped} state change(s) were dropped")
                self._dropped = 0
        elif kind == "hello":
            self.state = "running"
            self.since = time.time()
            self.pid = message["pid"]
            self.python = message["python"]
            self._log("info", f"started in its own process (PID {self.pid}, Python {self.python})")
            await self._changed()
        elif kind == "ready":
            self._matchers = [self._matcher(one) for one in message["ids"]]
            self.patterns = set(message["patterns"])
            self.registered = True
            if message["stays"]:
                self._log(
                    "info",
                    f"registered {message['triggers']} trigger(s), {message['schedules']} schedule(s)",
                )
            await self._changed()
        elif kind == "failed":
            self.error = message["message"]
            if message.get("traceback"):
                self._log("error", f"ended with an error:\n{message['traceback']}")

    @staticmethod
    def _matcher(one: Any) -> Callable[[str], bool]:
        if isinstance(one, dict):
            try:
                return compile_ids(re.compile(one["re"], one["flags"]))[1]
            except re.error:
                # Another Python version, another `re`. The script tests every event itself anyway.
                return lambda id: True
        return compile_ids(one)[1]

    async def _serve(self, call: dict[str, Any]) -> None:
        """Do what the script asked the engine to do, and send back the result."""
        name = call["method"]
        answer: dict[str, Any] = {"t": "result", "id": call["id"]}
        try:
            method = None if name.startswith("_") else getattr(self._host, name, None)
            if not inspect.iscoroutinefunction(method) or name.startswith("on_"):
                raise AttributeError(f"adapter.{name} is not available to a script in its own process")
            result = await method(*call["args"], **call["kwargs"])
            self._send(encode({**answer, "value": result}))
        except Exception as exc:  # noqa: BLE001 - the script's mistake, reported to the script
            self._send({**answer, "error": str(exc) or type(exc).__name__})

    async def _read_stderr(self, stream: asyncio.StreamReader) -> None:
        """Log what the script, a library or a crashing interpreter wrote to stderr.

        A traceback arrives in many small writes, so what comes in quick succession is collected
        into one record. Not an error by itself: `logging` and every progress bar write here too.
        """
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text = ""
        chunk = await stream.read(65536)
        while chunk:
            text += decoder.decode(chunk)
            if len(text) < 65536:
                with contextlib.suppress(asyncio.TimeoutError):
                    chunk = await asyncio.wait_for(stream.read(65536), timeout=0.05)
                    continue
            complete, _, text = text.rpartition("\n")
            self._log_stderr(complete)
            chunk = await stream.read(65536)
        self._log_stderr(text + decoder.decode(b"", final=True))

    def _log_stderr(self, text: str) -> None:
        # Of a progress bar, which redraws its line after a carriage return, only the last state.
        lines = [line.rstrip().rpartition("\r")[2] for line in text.split("\n")]
        if any(lines):
            self._log("warn", "\n".join(lines).strip("\n"))

    def _log(self, level: str, message: str) -> None:
        tag = log_tag(self.id)
        if level not in _LEVELS:
            level = "info"
        getattr(self._host.log, level)(message if message.startswith(tag) else f"{tag} {message}")

    # -- Status ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """What the editor shows about this script."""
        return {
            "state": self.state,
            "mode": self.execution.mode,
            "since": int(self.since * 1000),
            "error": self.error,
            "pid": self.pid if self.running else None,
            "python": self.python,
            "memory": self.memory(),
        }

    def memory(self) -> int | None:
        """The memory the process occupies, in bytes, where the system tells."""
        if self.pid is None or not self.running:
            return None
        try:
            pages = int(Path(f"/proc/{self.pid}/statm").read_text().split()[1])
            return pages * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, AttributeError, IndexError):
            return None
