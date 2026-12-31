"""A script body that does not return blocks its own thread, not the whole adapter.

The first shape a user reaches for is a loop of their own -- ``while True: ... time.sleep(5)`` at
module level. While the body ran on the event loop, that single script froze everything: no
heartbeat, so admin showed the instance yellow; no pump, so ``sigKill`` went unanswered and every
stop ended with the controller killing the process; and no message anywhere naming the cause.

No database here on purpose. What is under test is where the body runs and what the host does while
it runs, and neither needs one -- the two steps that would, subscribing a trigger and publishing the
number of running scripts, are stubbed.
"""

from __future__ import annotations

import asyncio
import time

from iobpython.host import ScriptHost
from support import script_object

#: Long enough to outlast the host's patience set below, short enough for a test to wait for.
BODY_SECONDS = 0.6

SLOW = f"""
import time

time.sleep({BODY_SECONDS})


def react(event):
    pass


on("demo.0.trigger", react)
"""


class _Log:
    """Records what the host logs instead of writing it anywhere."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def __getattr__(self, level: str):
        return lambda message, **kw: self.lines.append((level, message))


def _host() -> ScriptHost:
    """A host with nothing behind it: no databases, no connections, just the script machinery."""
    host = ScriptHost("python", instance=0)
    host.log = _Log()
    host._blocked_warn = 0.1
    # The two steps in starting a script that would need a database.
    host._ensure_subscribed = lambda pattern: asyncio.sleep(0)
    host._report = lambda: asyncio.sleep(0)

    return host


class TestABodyThatKeepsRunning:
    async def test_the_start_returns_while_the_body_still_runs(self) -> None:
        host = _host()

        began = time.monotonic()
        await host._start("script.py.slow", SLOW)
        took = time.monotonic() - began

        assert took < BODY_SECONDS, "the host waited for the body instead of leaving it to its thread"
        assert host._scripts == {}, "nothing may be registered before the body has returned"
        assert any(
            level == "warn" and "script.py.slow" in message and "module body" in message
            for level, message in host.log.lines
        ), f"the script that is blocking was not named: {host.log.lines}"

        await host._pending["script.py.slow"]

    async def test_the_event_loop_keeps_running_meanwhile(self) -> None:
        # The point of the whole change: everything else -- the heartbeat, the pumps, the other
        # scripts -- carries on while one script's body does not return.
        host = _host()
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.02)

        ticker = asyncio.create_task(tick())
        try:
            await host._start("script.py.slow", SLOW)
            await host._pending["script.py.slow"]
        finally:
            ticker.cancel()

        assert ticks > 5, f"the event loop stalled while the body ran ({ticks} tick(s))"

    async def test_what_the_body_registered_is_picked_up_when_it_returns(self) -> None:
        # A slow start is not a failed one: a body that takes its time -- reading a file, waiting
        # for a device -- still gets its triggers, just later.
        host = _host()

        await host._start("script.py.slow", SLOW)
        await host._pending["script.py.slow"]

        assert "script.py.slow" in host._scripts
        assert any(
            level == "info" and "finished its module body" in message
            for level, message in host.log.lines
        ), f"the late start was not reported: {host.log.lines}"


FOREVER = """
import time

while True:
    time.sleep(0.05)
    log.info("still here")
"""


class TestStoppingABodyThatKeepsRunning:
    """Disabling such a script used to do nothing at all: it was not registered yet, so there was
    nothing to stop -- and once its body did return, the disabled script came to life."""

    async def test_a_disabled_script_does_not_come_alive_later(self) -> None:
        host = _host()
        await host._start("script.py.slow", SLOW)
        thread = host._starting["script.py.slow"]

        await host._sync("script.py.slow", script_object("script.py.slow", SLOW, enabled=False))
        await asyncio.sleep(BODY_SECONDS + 0.2)

        assert host._scripts == {} and host._pending == {} and host._starting == {}
        assert not thread.handlers

    async def test_a_loop_ends_at_its_next_call(self) -> None:
        host = _host()
        await host._start("script.py.loop", FOREVER)

        await host._stop("script.py.loop")
        await asyncio.sleep(0.2)
        said = len(host.log.lines)
        await asyncio.sleep(0.3)

        assert len(host.log.lines) == said, "the loop is still running"
        assert any(
            level == "warn" and "is stopped while its module body" in message
            for level, message in host.log.lines
        )


class TestLeaving:
    """`sys.exit()` ends the event loop it is raised in, and with it the engine -- unless caught."""

    async def test_a_body_that_exits_does_not_take_the_engine_along(self) -> None:
        host = _host()

        await host._start("script.py.done", "import sys\nsys.exit()")
        await host._start("script.py.unhappy", "import sys\nsys.exit('no device')")

        assert "script.py.done" in host._scripts
        assert host._errors == {"script.py.unhappy": "SystemExit: no device (line 2)"}

    async def test_a_handler_that_exits_ends_only_itself(self) -> None:
        host = _host()
        await host._start("script.py.exit", "import sys\non('x', lambda event: sys.exit(1))")
        script = host._scripts["script.py.exit"]

        await script.invoke(script.handlers[0][2], None)

        assert any("called sys.exit(1)" in message for _, message in host.log.lines)


def test_the_engine_does_not_replace_anything_inside_the_sdk() -> None:
    # The SDK's `Adapter` has private methods and attributes of its own, and a method here that
    # happens to share a name replaces it silently: a `_status` once did, and what broke was the
    # heartbeat, fifteen seconds after the start and with every other test passing.
    from iobroker import Adapter

    hooks = {name for name in vars(Adapter) if name.startswith("on_")}
    replaced = (set(vars(ScriptHost)) & set(vars(Adapter))) - hooks
    assert {name for name in replaced if not name.startswith("__")} == set()

    own = set(vars(ScriptHost("python", instance=0))) - set(vars(Adapter("python", instance=0)))
    assert not own & set(vars(Adapter)), "an attribute hides a method of the SDK"
