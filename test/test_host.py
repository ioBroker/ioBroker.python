"""The script host end to end: a script object in the database becomes running logic."""

from __future__ import annotations

from support import (
    drive_state,
    put_instance,
    put_script,
    script_object,
    wait_for_state,
    wait_until,
)

DOUBLER = """
@on("trigger.0.value")
def react(event):
    set_state("result.0.doubled", event.state.val * 2, ack=True)
"""

ASYNC_READER = """
@on("trigger.0.go")
async def react(event):
    other = await get_state("trigger.0.value")
    set_state("result.0.echo", other.val, ack=True)
"""


class TestRunningScripts:
    async def test_a_script_reacts_to_a_state_change(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.doubler", DOUBLER))

        await start_host()
        await drive_state(db, "trigger.0.value", 21)

        result = await wait_for_state(db, "result.0.doubled")
        assert result is not None, "the script never reacted"
        assert result["val"] == 42
        assert result["ack"] is True
        # The write came from the host, so the rest of the system can see who did it.
        assert result["from"] == "system.adapter.python.0"

    async def test_a_script_added_while_running_is_picked_up(self, db, start_host) -> None:
        host = await start_host()
        assert host._scripts == {}

        await put_script(db, script_object("script.py.late", DOUBLER))

        assert await wait_until(lambda: _has(host, "script.py.late")), "script was not picked up"
        await drive_state(db, "trigger.0.value", 5)
        result = await wait_for_state(db, "result.0.doubled")
        assert result is not None and result["val"] == 10

    async def test_an_async_handler_may_read_other_states(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.reader", ASYNC_READER))
        await start_host()
        await drive_state(db, "trigger.0.value", "hello")

        await drive_state(db, "trigger.0.go", True)

        result = await wait_for_state(db, "result.0.echo")
        assert result is not None and result["val"] == "hello"


EVENT = """
@on("trigger.0.value")
def react(event):
    set_state("result.0.event", f"{event.id}={event.state.val}", ack=True)
"""

EVENT_PREVIOUS = """
@on("trigger.0.value")
def react(event):
    old = event.old_state
    set_state("result.0.previous", "none" if old is None else old.val, ack=True)
"""

CONDITIONAL = """
@on("trigger.0.value", val_gt=80)
def only_when_high(event):
    set_state("result.0.high", event.state.val, ack=True)

@on("trigger.0.value")
def always(event):
    set_state("result.0.any", event.state.val, ack=True)
"""

WRONG_SIGNATURE = """
@on("trigger.0.value")
def wants_two(id, state):
    set_state("result.0.wrong", "fired", ack=True)

@on("trigger.0.value")
def wants_the_event(event):
    set_state("result.0.right", "fired", ack=True)
"""


class TestEventObject:
    """A handler takes one event object, the way an `on()` callback does in the javascript
    adapter. `test_event.py` covers the object itself; these check it reaches a real script."""

    async def test_a_handler_receives_the_event(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.ev", EVENT))
        await start_host()

        await drive_state(db, "trigger.0.value", 7)

        result = await wait_for_state(db, "result.0.event")
        assert result is not None and result["val"] == "trigger.0.value=7"


class TestPreviousState:
    """`old_state` on the event -- the counterpart of `oldState` in the javascript adapter."""

    async def test_the_first_change_has_no_previous_value(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.prev", EVENT_PREVIOUS))
        await start_host()

        await drive_state(db, "trigger.0.value", 1)

        result = await wait_for_state(db, "result.0.previous")
        assert result is not None and result["val"] == "none"

    async def test_the_second_change_sees_the_first(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.prev", EVENT_PREVIOUS))
        await start_host()
        await drive_state(db, "trigger.0.value", 1)
        assert await wait_until(lambda: _has_value(db, "result.0.previous", "none"))

        await drive_state(db, "trigger.0.value", 2)

        assert await wait_until(lambda: _has_value(db, "result.0.previous", 1)), (
            "the handler did not receive the previous value"
        )

    async def test_a_condition_gates_the_trigger(self, db, start_host) -> None:
        # The keyword conditions on `on()`; `test_selectors.py` covers what each one decides, this
        # checks that the decision reaches a script the host is running.
        await put_script(db, script_object("script.py.cond", CONDITIONAL))
        await start_host()

        await drive_state(db, "trigger.0.value", 10)

        # The unconditional handler is the marker: once it has written, the conditional one would
        # have written too if its condition had let it through.
        assert await wait_for_state(db, "result.0.any") is not None
        assert await db.get("io.result.0.high") is None, "a condition that does not hold must not fire"

        await drive_state(db, "trigger.0.value", 90)

        result = await wait_for_state(db, "result.0.high")
        assert result is not None and result["val"] == 90

    async def test_a_handler_with_the_wrong_signature_is_refused(self, db, start_host) -> None:
        # One argument is the whole contract. A handler asking for more is turned down when the
        # script loads -- not left to raise the same TypeError on every state change forever.
        await put_script(db, script_object("script.py.wrong", WRONG_SIGNATURE))
        await start_host()

        await drive_state(db, "trigger.0.value", 1)

        # The refused handler is registered first, so by the time the good one has written, the
        # bad one would have written too if it had been dispatched at all.
        assert await wait_for_state(db, "result.0.right") is not None, "the rest of the script must still run"
        assert await db.get("io.result.0.wrong") is None, "a handler that cannot take the event must not be called"


class TestRouting:
    async def test_a_script_for_another_engine_is_ignored(self, db, start_host) -> None:
        # This is what lets a Python engine and the javascript adapter share one script tree.
        await put_script(
            db,
            script_object("script.py.foreign", DOUBLER, engine="system.adapter.javascript.0"),
        )

        host = await start_host()

        assert host._scripts == {}

    async def test_a_disabled_script_is_not_run(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.off", DOUBLER, enabled=False))

        host = await start_host()

        assert host._scripts == {}

    async def test_a_javascript_script_assigned_here_is_refused(self, db, start_host) -> None:
        # Compiling JavaScript as Python would fail with a SyntaxError that explains nothing.
        obj = script_object("script.py.wrong", "console.log('hi');")
        obj["common"]["engineType"] = "Javascript/js"
        await put_script(db, obj)

        host = await start_host()

        assert host._scripts == {}


class TestLifecycle:
    async def test_disabling_a_script_stops_it(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.toggle", DOUBLER))
        host = await start_host()
        assert await wait_until(lambda: _has(host, "script.py.toggle"))

        await put_script(db, script_object("script.py.toggle", DOUBLER, enabled=False))

        assert await wait_until(lambda: _lacks(host, "script.py.toggle")), "script kept running"

    async def test_editing_the_source_reloads_the_script(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.edit", DOUBLER))
        host = await start_host()
        assert await wait_until(lambda: _has(host, "script.py.edit"))

        tripled = DOUBLER.replace("state.val * 2", "state.val * 3").replace("doubled", "tripled")
        await put_script(db, script_object("script.py.edit", tripled))
        assert await wait_until(
            lambda: _source_contains(host, "script.py.edit", "* 3")
        ), "the edit was not applied"

        await drive_state(db, "trigger.0.value", 5)
        result = await wait_for_state(db, "result.0.tripled")
        assert result is not None and result["val"] == 15

    async def test_a_broken_script_does_not_take_the_host_down(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.broken", "this is not python"))
        await put_script(db, script_object("script.py.healthy", DOUBLER))

        host = await start_host()

        assert "script.py.broken" not in host._scripts
        assert await wait_until(lambda: _has(host, "script.py.healthy"))
        await drive_state(db, "trigger.0.value", 4)
        assert (await wait_for_state(db, "result.0.doubled"))["val"] == 8

    async def test_a_raising_handler_does_not_stop_the_others(self, db, start_host) -> None:
        await put_script(
            db,
            script_object(
                "script.py.raiser",
                '@on("trigger.0.value")\ndef boom(event):\n    raise RuntimeError("nope")\n',
            ),
        )
        await put_script(db, script_object("script.py.doubler", DOUBLER))

        await start_host()
        await drive_state(db, "trigger.0.value", 7)

        result = await wait_for_state(db, "result.0.doubled")
        assert result is not None and result["val"] == 14


class TestConfiguration:
    """The instance settings page is only worth having if the settings do something."""

    async def test_the_blocked_warning_threshold_is_taken_from_the_config(
        self, db, start_host
    ) -> None:
        await put_instance(db, {"blockedWarnSeconds": 5})

        host = await start_host()

        assert host._blocked_warn == 5.0

    async def test_a_nonsense_threshold_falls_back(self, db, start_host) -> None:
        await put_instance(db, {"blockedWarnSeconds": "soon"})

        host = await start_host()

        assert host._blocked_warn == 2.0

    async def test_the_default_applies_without_a_config(self, db, start_host) -> None:
        host = await start_host()

        assert host._blocked_warn == 2.0


class TestReporting:
    async def test_the_number_of_running_scripts_is_published(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.one", DOUBLER))
        await start_host()

        running = await wait_for_state(db, "python.0.scriptsRunning")

        assert running is not None and running["val"] == 1


class TestExecution:
    """Where a script runs. The process itself is covered in `test_process.py`; these check that the
    engine starts, stops and reports one like any other script."""

    async def test_a_script_reacts_from_its_own_process(self, db, start_host) -> None:
        await put_script(db, in_process("script.py.own", DOUBLER))
        host = await start_host()
        assert await wait_until(lambda: _is(host, "script.py.own", "running", registered=True))

        await drive_state(db, "trigger.0.value", 21)

        result = await wait_for_state(db, "result.0.doubled")
        assert result is not None and result["val"] == 42
        assert result["from"] == "system.adapter.python.0"
        assert await wait_until(lambda: _has_value(db, "python.0.scriptsRunning", 1))

    async def test_changing_where_it_runs_restarts_it(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.move", DOUBLER))
        host = await start_host()
        assert host._script_status()["script.py.move"]["mode"] == "shared"

        await put_script(db, in_process("script.py.move", DOUBLER))
        assert await wait_until(lambda: _runs_in(host, "script.py.move", "process"))
        assert await wait_until(lambda: _is(host, "script.py.move", "running", registered=True))
        await drive_state(db, "trigger.0.value", 4)
        assert (await wait_for_state(db, "result.0.doubled"))["val"] == 8

        await put_script(db, in_process("script.py.move", DOUBLER, enabled=False))
        assert await wait_until(lambda: _lacks(host, "script.py.move"))
        assert await wait_until(lambda: _nothing_left(host)), "the process was left behind"

    async def test_a_finished_job_is_not_run_again_by_an_unrelated_write(self, db, start_host) -> None:
        obj = in_process("script.py.job", 'log.info("job ran")')
        await put_script(db, obj)
        host = await start_host()
        assert await wait_until(lambda: _is(host, "script.py.job", "finished"))
        since = host._script_status()["script.py.job"]["since"]

        await put_script(db, {**obj, "acl": {"object": 1636}})
        await put_script(db, script_object("script.py.marker", DOUBLER))
        assert await wait_until(lambda: _has(host, "script.py.marker"))

        assert host._script_status()["script.py.job"]["since"] == since
        assert host._running() == ["script.py.marker"]

    async def test_the_status_says_why_a_script_is_not_running(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.broken", "x = 1\ny = nope"))
        obj = in_process("script.py.lost", DOUBLER)
        obj["native"]["execution"] = {"mode": "external", "interpreter": "/no/such/python"}
        await put_script(db, obj)
        obj = in_process("script.py.odd", DOUBLER)
        obj["native"]["execution"] = {"mode": "elsewhere"}
        await put_script(db, obj)

        host = await start_host()
        assert await wait_until(lambda: _is(host, "script.py.lost", "failed"))

        status = host._script_status()
        assert status["script.py.broken"]["error"] == "NameError: name 'nope' is not defined (line 2)"
        assert "no Python interpreter" in status["script.py.lost"]["error"]
        assert "unknown execution mode" in status["script.py.odd"]["error"]

        await put_script(db, script_object("script.py.broken", "x = 1", enabled=False))
        assert await wait_until(lambda: _forgotten(host, "script.py.broken"))


class TestSubscriptions:
    async def test_a_pattern_goes_with_the_last_script_that_used_it(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.one", DOUBLER))
        await put_script(db, script_object("script.py.two", DOUBLER))
        host = await start_host()
        await drive_state(db, "trigger.0.value", 1)
        assert await wait_for_state(db, "result.0.doubled") is not None

        await put_script(db, script_object("script.py.one", DOUBLER, enabled=False))
        assert await wait_until(lambda: _lacks(host, "script.py.one"))
        assert host._subscribed == {"trigger.0.value"}, "the other script still needs it"

        await put_script(db, script_object("script.py.two", DOUBLER, enabled=False))
        assert await wait_until(lambda: _watches_nothing(host))
        assert host._previous == {}, "a value nobody follows must not become an old_state"

    async def test_an_edit_keeps_the_previous_value(self, db, start_host) -> None:
        await put_script(db, script_object("script.py.prev", EVENT_PREVIOUS))
        host = await start_host()
        await drive_state(db, "trigger.0.value", 1)
        assert await wait_until(lambda: _has_value(db, "result.0.previous", "none"))

        await put_script(db, script_object("script.py.prev", EVENT_PREVIOUS + "# edited\n"))
        assert await wait_until(lambda: _source_contains(host, "script.py.prev", "# edited"))
        await drive_state(db, "trigger.0.value", 2)

        assert await wait_until(lambda: _has_value(db, "result.0.previous", 1))


def in_process(id: str, source: str, **options) -> dict:
    obj = script_object(id, source, **options)
    obj["native"] = {"execution": {"mode": "process"}}
    return obj


async def _is(host, id: str, state: str, registered: bool = False) -> bool:
    status = host._script_status().get(id) or {}
    return status.get("state") == state and (
        not registered or getattr(host._scripts[id], "registered", True)
    )


async def _runs_in(host, id: str, mode: str) -> bool:
    return (host._script_status().get(id) or {}).get("mode") == mode


async def _nothing_left(host) -> bool:
    return not host._leaving


async def _forgotten(host, id: str) -> bool:
    return id not in host._script_status()


async def _watches_nothing(host) -> bool:
    return not host._subscribed


async def _has_value(client, id: str, expected) -> bool:
    state = await wait_for_state(client, id, timeout=0.1)
    return state is not None and state["val"] == expected


async def _has(host, id: str) -> bool:
    return id in host._scripts


async def _lacks(host, id: str) -> bool:
    return id not in host._scripts


async def _source_contains(host, id: str, needle: str) -> bool:
    script = host._scripts.get(id)
    return script is not None and needle in script.source
