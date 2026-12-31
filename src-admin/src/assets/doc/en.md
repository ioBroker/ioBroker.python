# Python scripts

A script is ordinary Python. Nothing has to be imported: `on`, `schedule`, `on_stop`, `set_state`,
`get_state`, `send_to`, `log`, `SECRETS`, `script_id`, `script_name` and `adapter` are already there
when the script starts.

```python
@on("hue.0.lamp.level")
def dim(event):
    if event.state.val > 80:
        set_state("hue.0.lamp.on", True)
```

The API is deliberately shaped like the `javascript` adapter's, because most people writing these
scripts already know that one.

## Sync or async

Handlers may be `def` or `async def`.

Writes return a task. That is what makes both spellings work: a plain `def` handler fires and
forgets, an `async def` handler can await the same call.

Reads must be awaited. A script that reads other states declares its handler `async def` -- that is
the whole rule.

```python
@on("hue.0.lamp.on")
async def report(event):
    level = await get_state("hue.0.lamp.level")
    log.info(f"lamp is now {event.state.val} at {level.val}")
```

## Where a script runs

The gear above the editor, or the pencil in the list, opens the script's settings. `Execution` has
three choices:

|                 | Runs                                    | For                                                    |
|-----------------|-----------------------------------------|--------------------------------------------------------|
| Shared process  | together with the other scripts         | almost everything: handlers, schedules, short work     |
| Own process     | alone, in the same Python as the engine | long calculations, blocking libraries, a lot of memory |
| External Python | alone, in a Python of your choice       | a program with its own packages and environment        |

**Shared process.** All these scripts run as asyncio tasks in one process. One that blocks stalls its
neighbours, as a `while True` in a `JavaScript` script stalls the `javascript` adapter. Never call
`time.sleep()` here; use `await asyncio.sleep()` in an `async def` handler. The engine reports the
culprit: a handler that holds the loop longer than `Warn when a script blocks longer than` seconds is
logged with the state change it was handling.

**Own process.** The script may calculate and block as long as it likes, and the system can use
another processor core for it. The API is the same. The top level of the script runs in a thread of its
own, so an endless loop is fine there, and a value is read without `await`:

```python
import time

while True:
    level = get_state("hue.0.lamp.level").result()   # waits for the value
    set_state("0_userdata.0.score", heavy_calculation(level.val), ack=True)
    time.sleep(60)
```

Handlers registered with `on` and `schedule` become active when the top level is through, so a script
has either a loop of its own or handlers, not both. `.result()` belongs to the top level only; in a
handler it is `await`, as everywhere else.

Each process costs memory of its own, about 25 MB and more with large packages. That is why it is a
choice and not the rule.

**External Python.** As above, but with an interpreter you name: a file, or the folder of a virtual
environment. That is the way to `numpy`, `opencv` or anything else the engine does not bring along:

```bash
python3 -m venv /home/iobroker/vision
/home/iobroker/vision/bin/pip install numpy opencv-python-headless
```

Enter `/home/iobroker/vision` as the interpreter and press `Test`: the engine starts it once and says
which version it found. Python 3.10 or newer is needed, nothing has to be installed for ioBroker.
Environment variables and the working directory are set there too. The variables are stored as plain
text, so passwords belong into `SECRETS`.

`Path(__file__).parent` is the working directory, so a program finds the files that lie beside it there.

A program that already exists as a file is started with two lines:

```python
import runpy
runpy.run_path("/opt/tools/report.py", run_name="__main__")
```

What it prints appears in the log. The script's API is not known inside that file.

**When it ends.** A script in a process of its own that has no handler left to wait for is done, and
its process ends. The list then shows it in blue, and `Restart script` runs it again. One that fails is
shown in amber with the error above the editor. It is not started again by itself.

## on

Runs a handler whenever a matching state is written.

```python
@on("hue.0.lamp.level")
def one(event): ...

@on("hue.0.*")            # * is the only wildcard
def many(event): ...

on("hue.0.lamp.on", handler)   # or without the decorator
```

The handler receives an event object.

Written, not changed: the handler runs on every writing that reaches it, including one that writes the
same value again. The `javascript` adapter's `on('some.id', cb)` is short for `{ change: 'ne' }` and
fires only on a real change, so a script ported from there runs more often here than it used to.
Compare the two states when that matters:

```python
@on("hue.0.lamp.level")
def only_on_a_real_change(event):
    if event.old_state is None or event.state.val != event.old_state.val:
        log.info(f"changed to {event.state.val}")
```

### Conditions

Keyword arguments narrow a trigger further. All of them have to hold.

```python
@on("hue.0.lamp.level", val_gt=80)              # only above 80
def bright(event): ...

@on("hue.0.lamp.on", ack=False)                 # only commands, not confirmations
def commanded(event): ...

@on("hue.0.lamp.level", change="ne")            # only when the value really changed
def moved(event): ...

@on("sensor.0.*.motion", enum_name="Living room")
def at_home(event): ...

@on("hue.0.lamp.level", val_gt=80, ack=True)    # both have to hold
def confirmed_and_bright(event): ...
```

A name is `field` or `field_operator`. The operators are `ne`, `gt`, `ge`, `lt`, `le`; without one
it means equality.

| Field                                                            | Tests                                                                      |
|------------------------------------------------------------------|----------------------------------------------------------------------------|
| `val`, `ack`, `ts`, `lc`, `q`, `from`                            | the new state                                                              |
| `old_val`, `old_ack`, `old_ts`, `old_lc`, `old_q`, `old_from`    | the previous state                                                         |
| `name`, `channel_id`, `channel_name`, `device_id`, `device_name` | where the state sits                                                       |
| `enum_id`, `enum_name`                                           | the enums it belongs to; matches if it is in one                           |
| `change`                                                         | `eq`, `ne`, `gt`, `ge`, `lt`, `le`, `any` -- the new value against the old |

Equality means "matches": a list matches any of its entries, and a compiled regular expression
matches by search.

```python
@on("hue.0.lamp.on", val=["on", "ON", 1])
def switched_on(event): ...

@on("alarm.0.text", val=re.compile("^fire"))
def fire(event): ...
```

None of this is required -- every condition is equally sayable as an `if` in the handler, because
the event carries everything they test. Use whichever reads better.

Names are snake_case, because this is Python. The `javascript` adapter's `valGt` is refused when
the script loads, with `val_gt` named as what to write instead; so is any other name that matches no
field. A condition that was quietly dropped would leave a trigger firing on everything with nothing
to explain why.

### The id

A string with `*`, a list of them, or a compiled regular expression:

```python
@on(["hue.0.lamp.on", "hue.0.lamp.level"])
def either(event): ...

@on(re.compile(r"\.motion$"))
def any_motion(event): ...
```

A regular expression says which ids to *accept* but not which to *ask for*, so the engine has to
subscribe to everything and test each event. Prefer an id pattern whenever one can express the same
set.

## The event object

Its names are the `javascript` adapter's `EventObj`, adapted to Python.

| Property                     | Meaning                                                 |
|------------------------------|---------------------------------------------------------|
| `id`                         | The state's id                                          |
| `state`                      | The new state; alias of `new_state`                     |
| `old_state`                  | The state before this change, or `None`                 |
| `obj`                        | The object behind the id, `{}` when it has none         |
| `common`, `native`           | Shorthand for the object's two sections                 |
| `name`                       | The object's name, in the host's language               |
| `channel_id`, `channel_name` | The parent channel, or `None`                           |
| `device_id`, `device_name`   | The parent's parent, or `None`                          |
| `enum_ids`, `enum_names`     | The enums the id belongs to, inherited from its parents |

Everything past the two states is resolved from the object tree on first access and remembered, so a
handler that only reads `event.state.val` pays for nothing else.

`old_state` is `None` for the first change the engine sees after starting -- there is nothing it
could have remembered yet. `state` is `None` when the state was deleted.

A state itself is an object, not a bare value:

| Attribute | Meaning                                                                                  |
|-----------|------------------------------------------------------------------------------------------|
| `val`     | The value                                                                                |
| `ack`     | `False` is a command towards a device, `True` a confirmed reading                        |
| `ts`      | When it was written, milliseconds since the epoch                                        |
| `lc`      | Last change -- only moves forward when `val` actually changed                            |
| `q`       | Quality, `0` is good                                                                     |
| `from_`   | Who wrote it, e.g. `system.adapter.hue.0`; the underscore is because `from` is a keyword |
| `user`    | The user it was written as                                                               |
| `c`       | Free-text comment                                                                        |

`ack` is the one that matters. Confusing the two builds feedback loops.

## schedule

Runs a handler on a cron schedule of five fields -- minute, hour, day of month, month, day of week.

```python
@schedule("0 22 * * *")
def night():
    set_state("hue.0.lamp.on", False)
```

Each field takes `*`, a number, a list `1,3,5`, a range `9-17`, a step `*/15`, or a range with a
step `9-17/2`. In the day-of-week field both `0` and `7` mean Sunday. There is no seconds field.

The clock button in the toolbar opens a wizard; with the cursor in an existing expression, it opens
on that one and corrects it in place.

## on_stop

Runs when the script is stopped, disabled, or reloaded after an edit. Use it to undo whatever the
script set up.

```python
@on_stop
def cleanup():
    log.info("going away")
```

## set_state, get_state, send_to

```python
set_state("hue.0.lamp.on", True)            # a command   (ack=False)
set_state("hue.0.lamp.on", True, ack=True)  # a reading   (ack=True)

state = await get_state("hue.0.lamp.level")  # needs async def
send_to("telegram.0", "send", {"text": "hello"})
```

All three return a task. Await it or ignore it and let it run -- a failure is logged against the
script either way.

## log

`log.debug`, `log.info`, `log.warn` and `log.error`. Every line is tagged with the script's name and
appears in the log pane below the editor, coloured by severity.

```python
log.info(f"{event.id} is now {event.state.val}")
```

`log.debug` only reaches the log when the instance's log level allows it.

`print(...)` goes to the log as well, like `log.info`: each call becomes a line of its own with the
time, the instance and the script's name. `print(..., file=sys.stderr)` is logged as an error.

## SECRETS

The credentials from the central store -- admin, "Basic settings" -> "Credentials" -- are available
without a password ever standing in a script:

```python
@on("doorbell.0.ring")
def notify(event):
    send_to("telegram.0", "send", {"text": "someone is at the door",
                                   "token": SECRETS.TelegramBot.key})
```

`SECRETS.CameraPassword.key` is the expression the `javascript` adapter uses, so a credential reads
identically in both engines. The name is the object id without `system.credentials.`, and the fields
are the ones it was created with: `key` for an API key, `login` and `password` for an account.

It is a mapping as well, which the JavaScript one is not: `SECRETS["Camera Password"]` reaches a
name with a space in it, `"CameraPassword" in SECRETS` asks whether it exists, and `sorted(SECRETS)`
lists what is stored. A name that does not exist raises and says which ones do, rather than handing
out a `None` that fails three lines later.

Editing a credential in the admin UI takes effect at once -- no restart and no reload of the script.
Nothing can be written back: `SECRETS.X = ...` is refused, and so is changing a field.

Printing one shows its field names, not its values, so a stray `log.info(SECRETS.X)` cannot put a
password into the log. Reading the field itself gives the plain text, as it must.

The editor knows them: typing `SECRETS.` offers the credentials this installation has, and the next
dot offers that credential's fields.

The whole thing can be switched off per instance with "Allow scripts to read the credentials". A
script that reads one anyway gets an error saying so, and the log says it once.

## Coming from JavaScript

| javascript adapter                  | here                                      |
|-------------------------------------|-------------------------------------------|
| `obj.state`, `obj.newState`         | `event.state`, `event.new_state`          |
| `obj.oldState`                      | `event.old_state`                         |
| `obj.channelName`, `obj.deviceName` | `event.channel_name`, `event.device_name` |
| `obj.enumNames`                     | `event.enum_names`                        |
| `getState(id)`                      | `await get_state(id)`                     |
| `setState(id, v, ack)`              | `set_state(id, v, ack)`                   |
| `sendTo(...)`                       | `send_to(...)`                            |
| `schedule('0 22 * * *', fn)`        | `@schedule("0 22 * * *")`                 |
| `onStop(fn)`                        | `@on_stop`                                |

The pattern object's selectors are keyword arguments here, in python spelling: `valGt: 80` is
`val_gt=80`, `oldVal` is `old_val`, `channelName` is `channel_name`. Same fields, same operators.

Not here yet: `setTimeout` and `setInterval`, `logic: 'or'` (write two triggers, or an `if`), and
the `change: 'ne'` default -- `change="ne"` exists, it is simply not applied unless asked for.

## Common mistakes

**`state.oldVal` does not exist.** It does not exist in the `javascript` adapter either -- there,
`oldVal` is a *pattern selector* (`on({id: '...', oldVal: 5}, ...)`) deciding when to fire, not a
property of a state. The previous value is `event.old_state.val`:

```python
if event.old_state is not None:
    log.info(f"was {event.old_state.val}")
```

**Forgetting `await` on `get_state`.** Without it, you hold an unfinished task instead of a value.
Declare the handler `async def` and await the call.

**Importing the API.** `on`, `log`, `set_state` and the rest are already there; an `import` line for
them fails.

**`time.sleep()`.** It stops every other script in the shared process. Use `await asyncio.sleep()` in an
`async def` handler, or give the script a process of its own.

## Editor

|                    |                                                                                |
|--------------------|--------------------------------------------------------------------------------|
| `Ctrl`/`Cmd` + `S` | Save                                                                           |
| `Tab`              | Four spaces                                                                    |
| `{}`               | Pick an object id; with the cursor on one, it opens on that id and replaces it |
| Clock              | Cron wizard, likewise on the expression under the cursor                       |
| Wand               | Format the script, or `Shift` + `Alt` + `F`                                    |

Formatting is done by `ruff format` in the engine's own Python, which is Black-compatible: the
result is the shape most Python code has. A script that does not parse is left alone and the error
says where it stops making sense.

The tab reopens where it was left: the same script, the same open folders, both panes scrolled where
they were.

The search above the list looks at the names and into the sources, so an object id finds every script
that uses it.
