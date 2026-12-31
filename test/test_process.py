"""Scripts in a process of their own: the same API, on the other side of a pipe.

No database. The host below keeps its states in a dict, because what is under test is everything
between a script and the engine -- the engine's own reading and writing is covered in `test_host.py`.
The processes are real.
"""

from __future__ import annotations

import asyncio
import inspect
import multiprocessing
import os
import subprocess
import sys
import time
from typing import Any

import pytest
from iobroker.types import State

from iobpython import process as process_module
from iobpython.event import Event, ObjectTree
from iobpython.process import Execution, ExecutionError, ProcessScript, check_interpreter
from iobpython.script import Script
from iobpython.secrets import Credential, SecretsStore

#: Plenty for an interpreter to come up, even on a busy CI runner.
PATIENCE = 10.0


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def __getattr__(self, level: str):
        return lambda message, **kw: self.lines.append((level, message))

    def has(self, level: str, *parts: str) -> bool:
        return any(one == level and all(p in text for p in parts) for one, text in self.lines)


class _Host:
    """What a script's process needs of the engine."""

    namespace = "python.0"
    instance_id = "system.adapter.python.0"

    def __init__(self) -> None:
        self.log = _Log()
        self.config: dict[str, Any] = {"own": "setting"}
        self.secrets = SecretsStore(self)
        self.states: dict[str, State] = {}
        self.sent: list[tuple[str, str, Any]] = []
        self.changes = 0

    async def changed(self) -> None:
        self.changes += 1

    async def set_foreign_state(self, id: str, val: Any, ack: bool = False) -> None:
        if id == "refused":
            raise PermissionError("not this one")
        self.states[id] = val if isinstance(val, State) else State(val=val, ack=ack)

    async def get_foreign_state(self, id: str) -> State | None:
        return self.states.get(id)

    async def get_foreign_object(self, id: str) -> dict[str, Any]:
        return {"_id": id, "common": {"name": "an object"}}

    async def read_file(self, id: str, name: str) -> bytes:
        return b"\x89PNG\x00\xff"

    async def send_to(self, instance: str, command: str, message: Any = None) -> Any:
        self.sent.append((instance, command, message))
        return {"ok": True}

    def value(self, id: str) -> Any:
        state = self.states.get(id)
        return state.val if state else None


class _Runner:
    def __init__(self) -> None:
        self.host = _Host()
        self.tree = ObjectTree()
        self.scripts: list[ProcessScript] = []

    def start(self, source: str, after=None, **settings: Any) -> ProcessScript:
        settings.setdefault("mode", "process")
        execution = Execution.of({"native": {"execution": settings}})
        script = ProcessScript(
            "script.py.own", inspect.cleandoc(source), execution, self.host, self.host.changed
        )
        self.scripts.append(script)
        script.start(after)
        return script

    async def ready(self, source: str, **settings: Any) -> ProcessScript:
        script = self.start(source, **settings)
        await self.until(lambda: script.registered)
        return script

    async def ended(self, source: str, **settings: Any) -> ProcessScript:
        script = self.start(source, **settings)
        await self.until(lambda: script.state in ("finished", "failed"))
        return script

    async def until(self, condition, patience: float = PATIENCE) -> None:
        deadline = time.monotonic() + patience
        while not condition():
            assert time.monotonic() < deadline, (
                f"still waiting; {[(s.state, s.error) for s in self.scripts]}, log: {self.host.log.lines}"
            )
            await asyncio.sleep(0.01)

    async def fire(self, script: ProcessScript, id: str, val: Any, old: Any = None) -> None:
        previous = None if old is None else State(val=old)
        await script.dispatch(Event(id, State(val=val, ack=True), previous, self.tree))


@pytest.fixture
async def run():
    runner = _Runner()
    yield runner
    ends = [script.stop() for script in runner.scripts]
    waiting = [end for end in ends if end is not None]
    if waiting:
        await asyncio.wait(waiting, timeout=PATIENCE)


class TestTheApi:
    async def test_a_trigger_writes_a_state(self, run) -> None:
        script = await run.ready(
            """
            @on("demo.0.value")
            def react(event):
                set_state("result.0.value", event.state.val * 2, ack=True)
            """
        )

        await run.fire(script, "demo.0.value", 21)

        await run.until(lambda: run.host.value("result.0.value") == 42)
        assert run.host.states["result.0.value"].ack is True
        assert script.running and script.pid != os.getpid()

    async def test_the_event_carries_what_it_does_in_the_shared_process(self, run) -> None:
        run.tree.load(
            {
                "hue.0": {"type": "device", "common": {"name": "Bridge"}},
                "hue.0.lamp": {"type": "channel", "common": {"name": {"en": "Lamp"}}},
                "hue.0.lamp.level": {"type": "state", "common": {"name": "Level"}, "native": {"x": 1}},
                "enum.rooms.living": {
                    "type": "enum",
                    "common": {"name": "Living room", "members": ["hue.0.lamp"]},
                },
            }
        )
        script = await run.ready(
            """
            @on("hue.0.*", enum_name="Living room", change="ne")
            def react(event):
                set_state("seen", [
                    event.id, event.state.val, event.state.ack, event.old_state.val, event.name,
                    event.channel_id, event.channel_name, event.device_id, event.device_name,
                    event.enum_ids, event.enum_names, event.common["name"], event.native["x"],
                    repr(event),
                ])
            """
        )

        await run.fire(script, "hue.0.lamp.level", 80, old=20)

        await run.until(lambda: run.host.value("seen") is not None)
        assert run.host.value("seen") == [
            "hue.0.lamp.level", 80, True, 20, "Level",
            "hue.0.lamp", "Lamp", "hue.0", "Bridge",
            ["enum.rooms.living"], ["Living room"], "Level", 1,
            "<Event hue.0.lamp.level = 80>",
        ]  # fmt: skip

    async def test_only_matching_ids_cross_the_pipe(self, run) -> None:
        script = await run.ready(
            r"""
            import re

            @on(re.compile(r"\.motion$"))
            def motion(event):
                set_state("result", event.id)
            """
        )
        assert script.patterns == {"*"}

        await run.fire(script, "sensor.0.temperature", 1)
        assert script._behind == 0, "an event no trigger matches was sent"
        await run.fire(script, "sensor.0.motion", 1)

        await run.until(lambda: run.host.value("result") == "sensor.0.motion")

    async def test_reading_and_messaging(self, run) -> None:
        run.host.states["other"] = State(val="hello", from_="system.adapter.x.0")
        script = await run.ready(
            """
            @on("go")
            async def react(event):
                other = await get_state("other")
                missing = await get_state("missing")
                obj = await adapter.get_foreign_object("some.id")
                answer = await send_to("telegram.0", "send", {"text": "hi"})
                data = await adapter.read_file("x", "y")
                await set_state("result", [other.val, other.from_, missing, obj["common"]["name"],
                                           answer["ok"], list(data[:4]), adapter.namespace])
            """
        )

        await run.fire(script, "go", True)

        await run.until(lambda: run.host.value("result") is not None)
        assert run.host.value("result") == [
            "hello", "system.adapter.x.0", None, "an object", True, [0x89, 0x50, 0x4E, 0x47], "python.0",
        ]  # fmt: skip
        assert run.host.sent == [("telegram.0", "send", {"text": "hi"})]

    async def test_a_failing_call_is_reported_against_the_script(self, run) -> None:
        script = await run.ready(
            """
            @on("go")
            async def react(event):
                set_state("refused", 1)
                try:
                    await adapter.on_unload()
                except Exception as error:
                    log.warn(f"said: {error}")
            """
        )

        await run.fire(script, "go", True)

        await run.until(lambda: run.host.log.has("error", "set_state('refused') failed", "not this one"))
        await run.until(lambda: run.host.log.has("warn", "adapter.on_unload is not available"))
        assert all(text.startswith("[script.py.own] ") for _, text in run.host.log.lines)

    async def test_a_big_value_makes_it_through(self, run) -> None:
        # Larger than any pipe or stream buffer, in both directions.
        script = await run.ready(
            """
            @on("go")
            def react(event):
                set_state("result", event.state.val + "!")
            """
        )

        await run.fire(script, "go", "ä" * 1_000_000)

        await run.until(lambda: run.host.value("result") is not None)
        assert run.host.value("result") == "ä" * 1_000_000 + "!"

    async def test_a_schedule_is_kept_by_the_process(self, run) -> None:
        script = await run.ready(
            """
            @schedule("* * * * *")
            def every_minute(): pass

            @schedule("not a cron")
            def never(): pass
            """
        )

        await run.until(lambda: run.host.log.has("info", "0 trigger(s), 1 schedule(s)"))
        assert run.host.log.has("error", "ignoring schedule 'not a cron'")
        assert script.running

    async def test_the_credentials_arrive_and_stay_current(self, run) -> None:
        run.host.secrets._enabled = True
        run.host.secrets._cache = {"Camera": Credential("Camera", {"key": "first"})}
        script = await run.ready(
            """
            import os

            @on("go")
            def react(event):
                set_state("key", SECRETS.Camera.key)
                set_state("environment", "first" in str(dict(os.environ)))
            """
        )
        await run.fire(script, "go", 1)
        await run.until(lambda: run.host.value("key") == "first")
        # Two writes are two calls: the first having arrived says nothing about the second.
        await run.until(lambda: run.host.value("environment") is False)

        run.host.secrets._cache = {"Camera": Credential("Camera", {"key": "second"})}
        script.update_secrets()
        await run.fire(script, "go", 2)

        await run.until(lambda: run.host.value("key") == "second")

    async def test_the_credentials_can_be_withheld(self, run) -> None:
        script = await run.ended("SECRETS.Camera.key")

        assert script.state == "failed"
        assert "not allowed to read" in script.error


class TestOutput:
    async def test_everything_a_script_prints_is_logged(self, run) -> None:
        await run.ended(
            """
            import subprocess, sys

            print("printed")
            sys.stdout.write("written\\n")
            subprocess.run([sys.executable, "-c", "print('from a program')"], check=True)
            print("bad", file=sys.stderr)
            sys.stderr.write("one\\ntwo\\n")
            print("no newline", end="")
            """
        )

        log = run.host.log
        await run.until(lambda: log.has("warn", "one\ntwo"))
        for line in ("printed", "written", "from a program", "no newline"):
            assert ("info", f"[script.py.own] {line}") in log.lines, log.lines
        assert ("error", "[script.py.own] bad") in log.lines

    async def test_input_does_not_eat_the_pipe(self, run) -> None:
        script = await run.ended("input()")

        assert script.state == "failed" and "EOFError" in script.error


class TestTheEnd:
    async def test_a_body_that_registers_nothing_finishes(self, run) -> None:
        # A job: compute, write, go. The write on the last line must not be lost with the process.
        script = await run.ended("set_state('result', sum(range(1000)))")

        assert script.state == "finished"
        assert run.host.value("result") == 499500

    async def test_a_body_can_read_without_a_handler(self, run) -> None:
        run.host.states["other"] = State(val=5)

        await run.ended("set_state('result', get_state('other').result().val + 1)")

        assert run.host.value("result") == 6

    async def test_an_error_names_the_line_and_quotes_it(self, run) -> None:
        script = await run.ended("x = 1\ny = x / 0")

        assert script.state == "failed"
        assert script.error == "ZeroDivisionError: division by zero (line 2)"
        assert run.host.log.has("error", 'File "<script.py.own>", line 2', "y = x / 0")
        assert not run.host.log.has("error", "worker.py"), "the engine's own frames are noise"

    async def test_a_syntax_error(self, run) -> None:
        script = await run.ended("def (:")

        assert script.state == "failed" and "SyntaxError" in script.error and "line 1" in script.error

    @pytest.mark.parametrize(
        ("source", "state", "error"),
        [
            ("import sys; sys.exit()", "finished", None),
            ("import sys; sys.exit(3)", "failed", "exit code 3"),
            ("import os; os._exit(4)", "failed", "exit code 4"),
        ],
    )
    async def test_leaving_early(self, run, source: str, state: str, error: str | None) -> None:
        script = await run.ended(source)

        assert (script.state, script.error) == (state, error)

    async def test_a_handler_may_end_the_script(self, run) -> None:
        script = await run.ready("import sys\non('go', lambda event: sys.exit(5))")

        await run.fire(script, "go", 1)

        await run.until(lambda: script.state == "failed")
        assert script.error == "exit code 5"
        assert script.patterns == set()


class TestStopping:
    async def test_the_stop_handlers_run(self, run) -> None:
        script = await run.ready(
            """
            @on_stop
            async def bye():
                await set_state("bye", True)
            """
        )

        await asyncio.wait_for(script.stop(), PATIENCE)

        assert script.state == "stopped"
        assert run.host.value("bye") is True

    async def test_a_body_that_never_returns_is_interrupted(self, run) -> None:
        # The shape that is wrong in the shared process and right in one's own.
        script = run.start(
            """
            import time
            try:
                while True:
                    set_state("alive", True)
                    time.sleep(60)
            finally:
                set_state("cleaned up", True).result()
            """
        )
        await run.until(lambda: run.host.value("alive"))
        assert script.running

        began = time.monotonic()
        await asyncio.wait_for(script.stop(), PATIENCE)

        assert time.monotonic() - began < process_module._STOP_SECONDS, "it was killed instead"
        assert run.host.value("cleaned up") is True
        assert script.state == "stopped"

    async def test_a_script_that_will_not_stop_is_killed(self, run, monkeypatch) -> None:
        monkeypatch.setattr(process_module, "_STOP_SECONDS", 0.3)
        script = await run.ready(
            """
            import time

            @on("go")
            def busy(event):
                set_state("busy", True)
                time.sleep(60)
            """
        )
        await run.fire(script, "go", 1)
        await run.until(lambda: script._behind == 1)
        await asyncio.sleep(0.2)

        await asyncio.wait_for(script.stop(), PATIENCE)

        assert script.state == "stopped"
        assert run.host.log.has("warn", "did not stop within")

    async def test_the_next_process_waits_for_the_previous_one(self, run) -> None:
        first = await run.ready(
            """
            import time

            @on_stop
            def slow():
                time.sleep(0.5)
                log.info("first gone")
            """
        )
        run.start("log.info('second here')", after=first.stop())

        await run.until(lambda: run.host.log.has("info", "second here"))
        order = [text for _, text in run.host.log.lines if "first gone" in text or "second here" in text]
        assert "first gone" in order[0]

    async def test_stopping_before_it_is_up(self, run) -> None:
        script = run.start("log.info('ran')\non_stop(lambda: None)")

        await asyncio.wait_for(script.stop(), PATIENCE)

        assert not script.running

    def test_a_script_does_not_outlive_the_engine(self) -> None:
        # The controller kills an engine that takes too long, and nobody is left to stop its scripts.
        from iobpython.worker import encode

        child = subprocess.Popen(
            [sys.executable, str(process_module._WORKER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        child.stdin.write(
            encode(
                {
                    "id": "script.py.orphan",
                    "source": "import time\nwhile True: time.sleep(60)",
                    "main": False,
                    "secrets": None,
                    "namespace": "python.0",
                    "instance_id": "system.adapter.python.0",
                    "config": {},
                }
            )
        )
        child.stdin.flush()
        assert child.stdout.read(4), "it never came up"

        child.stdin.close()

        try:
            child.wait(PATIENCE)
        finally:
            child.kill()
            child.stdout.close()


class TestIsolation:
    async def test_a_blocked_script_does_not_hold_the_engine_up(self, run, monkeypatch) -> None:
        monkeypatch.setattr(process_module, "_MAX_BEHIND", 20)
        script = await run.ready(
            """
            import time

            @on("go")
            def slow(event):
                if event.state.val == 0:
                    time.sleep(0.5)
                set_state("last", event.state.val)
            """
        )

        began = time.monotonic()
        for value in range(100):
            await run.fire(script, "go", value)

        assert time.monotonic() - began < 0.4, "the engine waited for the script"
        assert run.host.log.has("warn", "20 state changes behind")
        await run.until(lambda: run.host.log.has("warn", "80 state change(s) were dropped"))
        await run.until(lambda: run.host.value("last") == 19)

    async def test_names_are_found_where_pickle_and_dataclasses_look(self, run) -> None:
        script = await run.ended(
            """
            from __future__ import annotations
            import pickle
            from dataclasses import dataclass

            @dataclass
            class Point:
                x: int

            def double(value):
                return value * 2

            set_state("result", [pickle.loads(pickle.dumps(double))(4), pickle.loads(pickle.dumps(Point(3))).x])
            """
        )

        assert script.state == "finished", script.error
        assert run.host.value("result") == [8, 3]


class TestExternal:
    async def test_it_runs_as_a_program_with_its_environment(self, run, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("IOB_STATES_PASS", "database password")
        script = await run.ended(
            """
            import os

            if __name__ == "__main__":
                set_state("result", [os.environ["MINE"], os.environ.get("IOB_STATES_PASS"), os.getcwd()])
            """,
            mode="external",
            interpreter=sys.executable,
            env={"MINE": "yes"},
            cwd=str(tmp_path),
        )

        assert script.state == "finished", script.error
        mine, password, directory = run.host.value("result")
        assert mine == "yes"
        assert password is None, "the engine's database password reached the script"
        assert os.path.samefile(directory, tmp_path)

    async def test_an_interpreter_without_the_sdk_is_enough(self, run, tmp_path) -> None:
        # A bare virtual environment, named by its folder. The standard library's `secrets` is the
        # check that this package's directory is not on the import path.
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "own")], check=True)

        script = await run.ready(
            """
            import importlib.util, secrets, sys

            @on("go")
            async def react(event):
                await set_state("result", [importlib.util.find_spec("iobroker") is None,
                                           hasattr(secrets, "token_hex"), sys.prefix])
            """,
            mode="external",
            interpreter=str(tmp_path / "own"),
        )
        await run.fire(script, "go", 1)

        await run.until(lambda: run.host.value("result") is not None)
        no_sdk, standard, prefix = run.host.value("result")
        assert no_sdk and standard
        assert os.path.samefile(prefix, tmp_path / "own")

    async def test_it_finds_the_files_beside_it(self, run, tmp_path) -> None:
        (tmp_path / "page.html").write_text("hello", encoding="utf-8")

        script = await run.ended(
            """
            from pathlib import Path

            here = Path(__file__)
            set_state("result", [here.name, here.is_absolute(), (here.parent / "page.html").read_text()])
            """,
            mode="external",
            cwd=str(tmp_path),
        )

        assert script.state == "finished", script.error
        assert run.host.value("result") == ["own.py", True, "hello"]

    def test_its_name_does_not_lead_out_of_the_directory(self, tmp_path, monkeypatch) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])

        Script("script.py.C:/up\\down", "", _Host(), main=True).load()

        assert sys.modules["__main__"].__file__ == os.path.join(os.getcwd(), "C__up_down.py")

    @pytest.mark.parametrize("method", ["spawn", "forkserver"])
    async def test_a_library_may_start_worker_processes(self, run, tmp_path, method) -> None:
        # Both ways of starting one read the main program again from `__file__`, and there is no
        # such file.
        if method not in multiprocessing.get_all_start_methods():
            pytest.skip(f"no {method} on this system")

        script = await run.ended(
            f"""
            import math, multiprocessing
            from concurrent.futures import ProcessPoolExecutor

            if __name__ == "__main__":
                with ProcessPoolExecutor(1, multiprocessing.get_context("{method}")) as pool:
                    set_state("result", pool.submit(math.factorial, 5).result())
            """,
            mode="external",
            cwd=str(tmp_path),
        )

        assert script.state == "finished", script.error
        assert run.host.value("result") == 120

    async def test_a_missing_interpreter_is_said_plainly(self, run) -> None:
        script = await run.ended("pass", mode="external", interpreter="/no/such/python")

        assert script.error == "there is no Python interpreter at '/no/such/python'"


class TestSettings:
    def test_a_script_without_settings_is_shared(self) -> None:
        assert Execution.of({"native": {}}).mode == "shared"
        assert Execution.of(None).mode == "shared"

    def test_what_belongs_to_another_mode_is_ignored(self) -> None:
        settings = {"mode": "process", "interpreter": "/x", "env": {"A": "1"}}

        assert Execution.of({"native": {"execution": settings}}) == Execution("process")

    @pytest.mark.parametrize(
        "settings",
        [
            {"mode": "proces"},
            {"mode": "external", "env": ["A=1"]},
            {"mode": "external", "env": {"A=B": "1"}},
            {"mode": "external", "env": {"": "1"}},
            "external",
        ],
    )
    def test_settings_that_make_no_sense_are_refused(self, settings) -> None:
        # Refused rather than run in the shared process, which the author chose not to use.
        with pytest.raises(ExecutionError):
            Execution.of({"native": {"execution": settings}})

    def test_an_interpreter_can_be_tried(self, tmp_path) -> None:
        good = check_interpreter({"mode": "external", "interpreter": sys.executable})
        assert good["version"] == ".".join(map(str, sys.version_info[:3]))

        assert "no Python interpreter in" in check_interpreter(
            {"mode": "external", "interpreter": str(tmp_path)}
        )["error"]
        assert "no directory" in check_interpreter({"mode": "external", "cwd": "/no/such/place"})["error"]
        assert check_interpreter({"mode": "external", "env": {"A=B": ""}})["error"]

    def test_trying_an_interpreter_runs_nothing_the_sender_chose(self, tmp_path) -> None:
        # Whoever may only send messages must not get code run this way.
        left = tmp_path / "it-ran"
        (tmp_path / "sitecustomize.py").write_text(f"open({str(left)!r}, 'w').close()\n")
        settings = {
            "mode": "external",
            "interpreter": sys.executable,
            "cwd": str(tmp_path),
            "env": {"PYTHONPATH": str(tmp_path)},
        }
        assert "version" in check_interpreter(settings)
        assert not left.exists()

        other = tmp_path / ("cleanup.bat" if os.name == "nt" else "cleanup.sh")
        other.write_text("exit 0\n")
        other.chmod(0o755)
        assert "not named like" in check_interpreter({"mode": "external", "interpreter": str(other)})["error"]
