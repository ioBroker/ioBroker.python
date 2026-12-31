"""One script in a process of its own: the child's side.

Started by :mod:`iobpython.process` as a plain file, ``<interpreter> .../iobpython/worker.py``, and
spoken to over a pipe. Two things follow from that and explain most of what is unusual here.

**Only the standard library.** The interpreter may be one the user brought along -- an environment
with torch in it, a Python that belongs to another program -- and nothing of this adapter is
installed there, the SDK included. So this file and every module it imports (`script`, `scheduler`,
`selectors`, `event`, `secrets`) get along without it, and the databases stay with the host: a
script here asks for a state over the pipe instead of opening a pair of connections of its own.

**The main thread belongs to the script.** Its body runs there, because that is what a Python
program expects: signal handlers, `asyncio.run` and a good many libraries insist on the main thread.
The event loop that runs the handlers, the schedules and the calls to the host lives in a second
thread, so a body that never returns -- a legitimate thing to do in a process of one's own -- still
leaves the script answering.
"""

from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

# Running a file puts its directory first on the import path, and this directory holds a
# `secrets.py`. Left there, `import secrets` anywhere below the script -- numpy does it -- would find
# the credential store instead of the standard library. Before every other import for that reason.
if sys.path and os.path.abspath(sys.path[0] or os.curdir) == _HERE:
    del sys.path[0]

#: The oldest Python a script can run on. The interpreter is the user's, not this package's.
MINIMUM = (3, 10)

if sys.version_info < MINIMUM:
    sys.exit("ioBroker scripts need Python 3.10 or newer, this is " + sys.version.split()[0])

import asyncio  # noqa: E402
import atexit  # noqa: E402
import base64  # noqa: E402
import contextlib  # noqa: E402
import json  # noqa: E402
import signal  # noqa: E402
import struct  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
from typing import Any  # noqa: E402

if "iobpython" not in sys.modules:
    # The package without its `__init__`, which imports the host and with it the SDK.
    _package = types.ModuleType("iobpython")
    _package.__path__ = [_HERE]
    sys.modules["iobpython"] = _package

from iobpython.event import Event  # noqa: E402
from iobpython.scheduler import start_schedules  # noqa: E402
from iobpython.script import Script, format_error  # noqa: E402
from iobpython.secrets import SecretsStore  # noqa: E402

__all__ = ["MINIMUM", "TYPE_KEY", "State", "decode", "encode", "main"]

#: Marks a value JSON has no word for. Long enough not to be a key anybody uses.
TYPE_KEY = "__iobpython_type__"

#: How long a stopping script may take before the process ends regardless. Only the way out when the
#: host is gone; while it lives, it is the host that counts.
_LAST_SECONDS = 3.0

#: How long the calls a finished script still has open may keep the process alive.
_DRAIN_SECONDS = 10.0


class State:
    """An ioBroker state as the script sees it: the SDK's class of the same name, without the SDK."""

    def __init__(self, val: Any = None, ack: bool = False, **fields: Any) -> None:
        now = int(time.time() * 1000)
        self.val = val
        self.ack = ack
        self.ts = now
        self.lc = None
        self.q = 0
        self.from_ = ""
        self.user = None
        self.expire = None
        self.c = None
        self.__dict__.update(fields)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, State) and vars(self) == vars(other)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"State({', '.join(f'{key}={value!r}' for key, value in vars(self).items())})"


def _to_json(value: Any) -> Any:
    """What `json` cannot write by itself but both sides understand."""
    if type(value).__name__ == "State":  # ours, or the SDK's: the fields are the same
        return {TYPE_KEY: "state", **vars(value)}
    if isinstance(value, (bytes, bytearray)):
        return {TYPE_KEY: "bytes", "data": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (set, frozenset)):
        return list(value)
    raise TypeError(f"{type(value).__name__} cannot be passed between the script and the engine")


def encode(message: dict[str, Any]) -> bytes:
    """One message, framed: its length in four bytes, then JSON.

    A length rather than a line per message, because a state may hold a picture and a reader that
    looks for the end of a line has to give up at some size.
    """
    body = json.dumps(message, default=_to_json).encode("ascii")
    return struct.pack(">I", len(body)) + body


def decode(body: bytes, state: Any = State) -> dict[str, Any]:
    """The message in a frame. `state` is what to build a state with; the host passes the SDK's."""

    def revive(value: dict[str, Any]) -> Any:
        kind = value.pop(TYPE_KEY, None)
        if kind == "state":
            return state(**value)
        if kind == "bytes":
            return base64.b64decode(value["data"])
        return value

    return json.loads(body, object_hook=revive)


class _Channel:
    """The pipe to the host, moved out of the script's way.

    It arrives as stdin and stdout, the two descriptors every platform passes on without ado. The
    script is entitled to both of those: a stray `print` in a library, or a program it starts, must
    not write into the protocol. So the pipe is moved to descriptors of its own, stdin becomes empty,
    and stdout becomes a second pipe whose lines are logged.
    """

    def __init__(self) -> None:
        self._in = os.dup(0)
        self._out = os.dup(1)
        self._lock = threading.Lock()
        self._buffer = b""

        if sys.platform == "win32":
            import msvcrt

            msvcrt.setmode(self._in, os.O_BINARY)
            msvcrt.setmode(self._out, os.O_BINARY)

        nothing = os.open(os.devnull, os.O_RDONLY)
        os.dup2(nothing, 0)
        os.close(nothing)

        self._stdout, write_end = os.pipe()
        os.dup2(write_end, 1)
        os.close(write_end)

        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace", line_buffering=True)

        self._pump = threading.Thread(target=self._pump_stdout, name="iob-stdout", daemon=True)
        self._pump.start()

    def _pump_stdout(self) -> None:
        """Log what reaches stdout past the script's own `print`: libraries, started programs."""
        rest = b""
        while True:
            chunk = os.read(self._stdout, 65536)
            *lines, rest = (rest + chunk).split(b"\n")
            if not chunk and rest:
                lines.append(rest)
            for line in lines:
                text = line.decode("utf-8", "replace").rstrip("\r")
                if text:
                    self.send({"t": "log", "level": "info", "message": text})
            if not chunk:
                return

    def close_stdout(self) -> None:
        """Hand on what is still buffered, at the very end."""
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        with contextlib.suppress(OSError):
            os.dup2(2, 1)  # the last writer of the pipe goes, so the pump sees its end
        self._pump.join(timeout=1.0)

    def send(self, message: dict[str, Any]) -> None:
        """Write one message. From any thread; a host that is gone raises `OSError`."""
        frame = memoryview(encode(message))
        with self._lock:
            while frame:
                frame = frame[os.write(self._out, frame) :]

    def receive(self) -> dict[str, Any] | None:
        """The next message, or None once the host has closed its end."""
        header = self._exactly(4)
        body = self._exactly(struct.unpack(">I", header)[0]) if header else None
        return decode(body) if body is not None else None

    def _exactly(self, size: int) -> bytes | None:
        # `os.read` instead of a file object: a buffered reader holds a lock while it waits, and an
        # interpreter shutting down around a thread that holds one aborts.
        chunks = [self._buffer]
        have = len(self._buffer)
        while have < size:
            try:
                chunk = os.read(self._in, max(65536, size - have))
            except OSError:
                chunk = b""
            if not chunk:
                return None
            chunks.append(chunk)
            have += len(chunk)
        data = b"".join(chunks)
        self._buffer = data[size:]
        return data[:size]


class _Log:
    """The host's log, as `Script` expects to find it."""

    def __init__(self, engine: _Engine) -> None:
        self._engine = engine

    def _emit(self, level: str, message: Any) -> None:
        self._engine.tell({"t": "log", "level": level, "message": str(message)})

    def debug(self, message: Any) -> None:
        self._emit("debug", message)

    def info(self, message: Any) -> None:
        self._emit("info", message)

    def warn(self, message: Any) -> None:
        self._emit("warn", message)

    def error(self, message: Any) -> None:
        self._emit("error", message)


class _Adapter:
    """What stands behind the script's API here: the host's methods, called over the pipe.

    Any of its public coroutine methods works, `await adapter.get_foreign_object(id)` for example, as
    long as JSON can carry the arguments. What cannot work is handing the host a callback or reaching
    into it, and it says so rather than pretending.
    """

    #: `sys.exit()` in a handler may end the process: no other script lives in it.
    owns_process = True

    def __init__(self, engine: _Engine, about: dict[str, Any]) -> None:
        self._engine = engine
        self.log = _Log(engine)
        self.secrets = SecretsStore(self)
        self.namespace = about["namespace"]
        self.instance_id = about["instance_id"]
        self.config = about["config"]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> Any:
            return self._engine.call(name, args, kwargs)

        call.__name__ = name
        return call


class _Engine:
    """Runs one script: the loop in a thread of its own, the body in the main thread."""

    def __init__(self, channel: _Channel, about: dict[str, Any]) -> None:
        self._channel = channel
        self._about = about
        self.adapter = _Adapter(self, about)
        self.adapter.secrets.restore(about["secrets"])
        self.loop = asyncio.new_event_loop()
        self.script: Script | None = None

        self._calls: dict[int, asyncio.Future] = {}
        self._next_call = 0
        self._events: asyncio.Queue | None = None
        self._keep: list[asyncio.Task] = []
        self._body_running = False
        self._stopping = False
        self._finished = threading.Event()

    # -- Towards the host --------------------------------------------------

    def tell(self, message: dict[str, Any]) -> None:
        """Send a message nobody waits for. A host that is gone is not the script's problem."""
        with contextlib.suppress(OSError):
            self._channel.send(message)

    async def call(self, method: str, args: Any, kwargs: Any) -> Any:
        """Call a method of the host and wait for what it returns."""
        self._next_call += 1
        id = self._next_call
        future = self._calls[id] = self.loop.create_future()
        try:
            self._channel.send({"t": "call", "id": id, "method": method, "args": args, "kwargs": kwargs})
            return await future
        finally:
            self._calls.pop(id, None)

    # -- From the host -----------------------------------------------------

    def _read(self) -> None:
        """The reader thread: hand every message to the loop, and notice when the host is gone."""
        while True:
            message = self._channel.receive()
            if message is None:
                self._orphaned()
                return
            self.loop.call_soon_threadsafe(self._handle, message)

    def _orphaned(self) -> None:
        """The host closed the pipe or died. Clean up, but not for long: nobody is watching."""
        timer = threading.Timer(_LAST_SECONDS, os._exit, args=(1,))
        timer.daemon = True
        timer.start()
        self.loop.call_soon_threadsafe(self._begin_stop)

    def _handle(self, message: dict[str, Any]) -> None:
        kind = message["t"]
        if kind == "event":
            assert self._events is not None
            self._events.put_nowait(message)
        elif kind == "result":
            future = self._calls.get(message["id"])
            if future is not None and not future.done():
                if "error" in message:
                    future.set_exception(RuntimeError(message["error"]))
                else:
                    future.set_result(message.get("value"))
        elif kind == "secrets":
            self.adapter.secrets.restore(message["secrets"])
        elif kind == "stop":
            self._begin_stop()

    async def _consume(self) -> None:
        """Run the handlers, one event after the other, exactly as the shared engine does."""
        assert self._events is not None and self.script is not None
        while True:
            message = await self._events.get()
            event = Event(message["id"], message["state"], message["old"], None)
            # Resolved by the host, which has the object tree. `Event` computes each of these on
            # first access and stores it under its own name, so what is stored already is what it
            # answers with.
            vars(event).update(message["resolved"])
            try:
                await self.script.dispatch(event)
            finally:
                self.tell({"t": "done"})

    # -- Stopping ----------------------------------------------------------

    def _begin_stop(self) -> None:
        if not self._stopping:
            self._stopping = True
            self._keep.append(self.loop.create_task(self._stop()))

    async def _stop(self) -> None:
        for task in self._keep[:-1]:
            task.cancel()
        if self.script is not None:
            await self.script.run_stop_handlers()
        self._finished.set()
        # A body that is still at work gets what Ctrl-C would give it, so its `finally` runs. The
        # signal has to reach the main thread to end a `sleep` there.
        if self._body_running:
            if hasattr(signal, "pthread_kill"):
                signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            else:
                signal.raise_signal(signal.SIGINT)

    def _on_interrupt(self, _number: int, _frame: Any) -> None:
        # Runs in the main thread, so the body cannot have returned between the test and the raise.
        if self._body_running:
            raise KeyboardInterrupt

    # -- Life --------------------------------------------------------------

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        except SystemExit as exc:
            # `sys.exit()` in a handler. It ends this script, which is all it can mean here.
            self._leave(exc.code)

    def _leave(self, code: Any) -> None:
        if isinstance(code, str):
            self.adapter.log.error(code)
            code = 1
        self._channel.close_stdout()
        os._exit(code if isinstance(code, int) else 0)

    def on_loop(self, coro: Any, timeout: float | None = None) -> Any:
        """Run something on the loop from the main thread and wait for it."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _create_script(self) -> None:
        self._events = asyncio.Queue()
        self.script = Script(
            self._about["id"], self._about["source"], self.adapter, main=self._about["main"]
        )

    async def _register(self) -> bool:
        """Start what the body asked for. Whether there is anything left to wait for."""
        script = self.script
        assert script is not None
        crons = start_schedules(script)
        self._keep.extend(crons)
        self._keep.append(self.loop.create_task(self._consume()))
        stays = bool(script.handlers or crons or script.has_stop_handlers)
        self.tell(
            {
                "t": "ready",
                "patterns": sorted(script.patterns),
                "ids": [
                    {"re": one.pattern, "flags": one.flags} if hasattr(one, "pattern") else one
                    for one in script.sources
                ],
                "triggers": len(script.handlers),
                "schedules": len(crons),
                "stays": stays,
            }
        )
        return stays

    async def _drain(self) -> None:
        """Let the calls the script made without waiting for them reach the host and come back."""
        await asyncio.sleep(0)
        if self._calls:
            await asyncio.wait(list(self._calls.values()), timeout=_DRAIN_SECONDS)

    def _at_exit(self) -> None:
        # Registered before the script ran, so it comes after everything the script registered.
        if not self._stopping:
            with contextlib.suppress(Exception):
                self.on_loop(self._drain(), _DRAIN_SECONDS + 1)
        if self.script is not None:
            self.script.flush()
        self._channel.close_stdout()

    def run(self) -> int:
        """The script's whole life. The exit code of the process."""
        signal.signal(signal.SIGINT, self._on_interrupt)
        threading.Thread(target=self._run_loop, name="iob-loop", daemon=True).start()
        self.on_loop(self._create_script())
        threading.Thread(target=self._read, name="iob-reader", daemon=True).start()
        atexit.register(self._at_exit)
        assert self.script is not None

        self.tell({"t": "hello", "pid": os.getpid(), "python": sys.version.split()[0]})
        sys.argv = [self._about["id"]]

        try:
            self._body_running = True
            try:
                self.script.load()
            finally:
                self._body_running = False
        except KeyboardInterrupt:
            if self._stopping:
                return 0
            raise
        except SystemExit as exc:
            if self._stopping or exc.code is None or exc.code == 0:
                return 0
            self.tell({"t": "failed", "message": f"exit code {exc.code}"})
            if isinstance(exc.code, int):
                return exc.code
            self.adapter.log.error(exc.code)
            return 1
        except BaseException as exc:  # noqa: BLE001 - whatever ended the script, name it
            if self._stopping:
                return 0
            text, short = format_error(exc, self.script.filename)
            self.tell({"t": "failed", "message": short, "traceback": text})
            return 1

        if self.on_loop(self._register()):
            self._finished.wait()
        return 0


def main() -> None:
    channel = _Channel()
    about = channel.receive()
    if about is None:
        return
    sys.exit(_Engine(channel, about).run())


if __name__ == "__main__":
    main()
