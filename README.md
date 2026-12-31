<img src="admin/python.svg" alt="logo" height="128">

# ioBroker.python

![Number of Installations](http://iobroker.live/badges/python-installed.svg) ![Number of Installations](http://iobroker.live/badges/python-stable.svg) [![NPM version](http://img.shields.io/npm/v/iobroker.python.svg)](https://www.npmjs.com/package/iobroker.python)
[![Downloads](https://img.shields.io/npm/dm/iobroker.python.svg)](https://www.npmjs.com/package/iobroker.python)

[![NPM](https://nodei.co/npm/iobroker.python.png?downloads=true)](https://nodei.co/npm/iobroker.python/)

Write ioBroker logic scripts in Python.

This is what `ioBroker.javascript` is for JavaScript. Scripts are ordinary ioBroker `script`
objects, so the existing script tree and editor keep working; what decides who runs a script is
`common.engine`, exactly as it already does when several `javascript.N` instances share one tree.

> **Status: prototype.** The runtime works and is covered by tests. The admin UI is written but has
> not yet been opened in a running admin — see [The admin UI](#the-admin-ui).

## Requirements

- **js-controller 8.0.2 or newer.** 8.0.0 brought the `common.platform: "Python"` start path; since
  8.0.2 it takes the start file from `main` in package.json, like for every other adapter, and no
  longer from `common.main`, which this adapter does not set any more.
- **The `py-controller` adapter (0.1.2 or newer), on the same host.** This is not optional.
  js-controller only ever *checks* whether a Python environment exists — it never builds one. Without
  py-controller there is no virtual environment, so the instance is never started and the log says
  `Python environment is missing … Install the "py-controller" adapter`.

  It is declared in `common.dependencies` (same host) rather than `globalDependencies` (any host),
  because the environment lives at `<iobroker-data>/py/<adapterName>/` — host-local state, like
  `node_modules`:

  ```json
  "dependencies": [{ "js-controller": ">=8.0.2", "py-controller": ">=0.1.2" }]
  ```

## Why the adapter is itself written in Python

Since js-controller 8 an adapter may declare `common.platform: "Python"`, and the controller starts
it from the virtual environment py-controller maintains. This adapter does exactly that and talks
to the states and objects databases through the [Python SDK](https://github.com/ioBroker/iobroker-python).

That is the whole design argument: **nothing bridges between Node.js and Python at runtime.** Had
the Python scripts been bolted onto the `javascript` adapter instead, that Node process would have had
to spawn Python children, supervise them and tunnel the whole script API over IPC — rebuilding what
js-controller already does natively.

## What a script looks like

The API deliberately reads like the `javascript` adapter's, because the people writing these scripts
already know that one. Nothing is imported; the host injects the names.

```python
@on("hue.0.lamp.level")
def dim(event):
    if event.state.val > 80:
        set_state("hue.0.lamp.on", True)
        log.info(f"{event.name} is at {event.state.val}")

@schedule("0 22 * * *")
def night():
    set_state("hue.0.lamp.on", False)
```

| Name                                       | Meaning                                                                              |
|--------------------------------------------|--------------------------------------------------------------------------------------|
| `on(pattern, handler, **conditions)`       | run on every matching state write; `*` is the only wildcard. Usable as a decorator.  |
| `schedule(cron, handler)`                  | five-field cron: `minute hour day month weekday`.                                    |
| `set_state(id, val, ack=False)`            | write a state.                                                                       |
| `get_state(id)`                            | read a state — **must be awaited**, so the handler must be `async def`.              |
| `send_to(instance, command, message)`      | message another adapter.                                                             |
| `log.info` / `.warn` / `.error` / `.debug` | logging, tagged with the script id so the log pane can filter by script.             |
| `on_stop(handler)`                         | cleanup when the script is stopped, disabled or edited.                              |
| `SECRETS.Name.field`                       | credentials from the central store, e.g. `SECRETS.CameraPassword.key`.               |

### Credentials

The central credential store (`system.credentials.*`, managed in the admin UI) is in the namespace
as `SECRETS`, spelled as in the `javascript` adapter:

```python
send_to("telegram.0", "send", {"text": "hello", "token": SECRETS.TelegramBot.key})
```

The engine decrypts the encrypted fields with the system secret and follows the objects, so editing
a credential reaches the running scripts at once. It is a read-only mapping — `"X" in SECRETS` and
`sorted(SECRETS)` work, writing does not — and it prints its field names rather than its values, so
logging one cannot leak a password. `Allow scripts to read the credentials` in the instance settings
switches it off.

### The event object

A handler receives **one** argument, carrying the same information the `javascript` adapter's `on()`
callback gets — the names are that class's (`EventObj`), adapted to Python:

| Attribute                    | Meaning                                                                                                                              |
|------------------------------|--------------------------------------------------------------------------------------------------------------------------------------|
| `id`                         | the state's id                                                                                                                       |
| `state` / `new_state`        | the new state; `state` is an alias, as in JS                                                                                         |
| `old_state`                  | the state before the change, `None` for the first change after the engine starts                                                     |
| `common`, `native`           | the object behind the id; empty when it has none                                                                                     |
| `name`                       | `common.name`, translated to the system language                                                                                     |
| `channel_id`, `channel_name` | the parent object, when there is one                                                                                                 |
| `device_id`, `device_name`   | the parent's parent                                                                                                                  |
| `enum_ids`, `enum_names`     | the enums the state belongs to, **inherited from its parents** — a state in a channel that is in a room counts as being in that room |

```python
@on("sensor.0.*.motion")
def anywhere(event):
    if event.state.val:
        log.info(f"motion in {event.channel_name} ({', '.join(event.enum_names)})")
```

Everything past the two states is resolved from the object tree only **when it is read**, and then
remembered on the event — the same trick the JS class plays with `Object.defineProperty`. A handler
that reads `event.state.val` and nothing else pays for nothing else.

To answer synchronously, the engine keeps the object tree in memory, loading it once at startup and
following object changes afterward, exactly as the `javascript` adapter does. That is the price of
`event.channel_name` being an attribute rather than something to `await`.

### Trigger conditions

The `javascript` adapter's `on()` takes a pattern object with 49 selectors. They are not 49 ideas:
they are a handful of fields crossed with comparison suffixes, and they exist in that shape largely
because Blockly and the rule editor generate them. Here they are keyword arguments, derived rather
than enumerated:

```python
@on("hue.0.lamp.level", val_gt=80, ack=True)
def bright(event): ...

@on("hue.0.lamp.level", change="ne")
def moved(event): ...

@on("sensor.0.*.motion", enum_name="Living room")
def at_home(event): ...
```

A name reads as `field` or `field_operator`, the operators being `ne`, `gt`, `ge`, `lt`, `le`.
Fields are `val`, `ack`, `ts`, `lc`, `q`, `from`, their `old_` counterparts, `name`, `channel_id`,
`channel_name`, `device_id`, `device_name`, `enum_id`, `enum_name`, and `change`. Equality means
"matches": a list matches any entry, a compiled regex matches by search, and an enum field matches
by membership. Conditions are snake_case, because this is Python: `valGt=80` is refused when the
script loads, with `val_gt` named as the spelling to use. Every unknown name is refused the same
way, rather than becoming a trigger that fires on everything.

The id itself may be a pattern, a list of them, or a compiled regular expression. A regular
expression says what to accept but not what to ask for, so the engine subscribes to everything and
tests each event; an id pattern is the better tool whenever it can express the same set.

None of this is required. Every condition is equally sayable as an `if` in the handler, because the
event carries everything they test -- which is the point of the handler receiving the event.

### One argument, always

A handler takes the event and nothing else, the way an `on()` callback does in the `javascript`
adapter. Everything beyond the bare value is reachable only through it, so a shape that unpacks the
event into positional arguments would be a way of asking for less. One that asks for more than one
argument is refused when the script loads, with a message naming it -- rather than raising the same
TypeError on every state change for as long as the script runs.

### Sync or async — the one rule

Handlers may be `def` or `async def`. Writes return a task, which is what makes both spellings
work: a plain `def` handler fires and forgets, an `async def` one can `await` the same call. Reads
must be awaited. So: **a script that only writes can stay `def`; a script that reads other states
declares that handler `async def`.**

```python
@on("button.0.pressed")
async def report(event):
    level = await get_state("hue.0.lamp.level")
    log.info(f"lamp was at {level.val}")
```

See [`examples/lights.py`](examples/lights.py).

## How a script is assigned to this engine

A `script` object is picked up when all of these hold:

```jsonc
{
  "type": "script",
  "common": {
    "engine": "system.adapter.python.0",  // routes it here
    "engineType": "Python/py",            // refused if it says Javascript/js
    "enabled": true,
    "source": "..."
  }
}
```

Where the script then runs is a second question, answered by `native.execution`, see
[Process model](#process-model). Without it a script shares the process of the others.

Everything else in the tree is left alone, so this adapter and the `javascript` adapter can share
`script.*` without stepping on each other. Editing the source restarts the script; disabling it
stops it; both happen live through the object subscription.

## The admin UI

Two pieces, both declared the way `ioBroker.javascript` declares its own
(`adminUI: { "config": "json", "tab": "html" }`):

- **Instance settings** — `admin/jsonConfig.json`, rendered by admin. Two settings, both of which
  actually do something: how long a script may block before the engine complains, and how many log
  lines the tab keeps.
- **The "Python scripts" tab** — built from `src-admin/` into `admin/tab.html`, deliberately shaped
  like the `javascript` adapter's editor: a folder tree with per-row start/stop, delete and edit, an
  editor with Python syntax highlighting, save/cancel/undo/redo, a state picker and a cron editor
  that insert at the caret, and a live log pane filtered to the selected instance.

  The log pane carries the same controls as the `javascript` adapter's: follow the newest entry,
  move the pane beside the editor instead of below it, hide it, copy it and clear it. All three
  layout switches are remembered in `localStorage`. Hiding leaves a small handle in the bottom
  right corner, because hiding the log must not be a one-way door.

### Folders and the script tree

Folders are real `channel` objects (`script.py.<folder>`), exactly as the `javascript` adapter stores
them — so an **empty folder exists and survives a reload** rather than being inferred from dotted
ids. The tree shows both: folder objects and folders implied by a script's id, so a script never
disappears because its folder object is missing. A folder can only be deleted when it is empty.

The row buttons mirror the `javascript` adapter's — start/stop, delete, edit — with one deliberate
difference. There, the play/pause icon reflects `common.enabled`, which is as much as it can know.
Here the button still toggles `enabled`, but its **colour reports what the engine actually does**:
green when the script really runs, **amber when it is enabled but not running** (a script that failed,
which the `javascript` adapter has no way to show) and blue when a script in a process of its own has
finished its work. The error itself stands above the editor and in the tooltip of the button. The state
comes from the adapter's own `scriptStatus` messagebox command. Instances that are alive are asked every
five seconds and shortly after every start and stop.

A sign in the row marks the scripts that do not share the process. Name, instance and execution of a
script are changed in its settings, behind the pencil of the row or the gear above the editor. The search
above the tree looks at the ids and into the sources.

The tab is a **React app** in `src-admin/`, on the same stack `ioBroker.javascript` uses — React 19,
MUI 9, `@iobroker/gui-components`, Vite — and it builds into `admin/`:

```bash
npm run build         # installs src-admin and builds it into admin/tab.html + admin/assets
npm run start-admin   # vite dev server on :3000, data proxied from a real ioBroker on :8081
```

Two components come straight from `@iobroker/gui-components` and are what make the editor more than
a text box:

- **`DialogSelectID`** — the state picker. It inserts the chosen id **at the caret**, as a quoted
  string, which is what you need inside `@on(...)`.
- **`DialogCron`** — the schedule editor, with the simple/complex/wizard modes. It inserts a whole
  `@schedule("…")` decorator line, trimmed to the five fields the engine's cron parser accepts.

The sidebar and the log pane are on draggable splitters (`@devbookhq/splitter`, the same library the
`javascript` adapter uses), and the sizes are remembered in `localStorage`. Save and Cancel appear
only while there is something to save — their showing up *is* the unsaved-changes signal, so no pair
of dead buttons sits in the toolbar. Dialog buttons follow the ioBroker order taken from
gui-components' own `DialogConfirm`: the action first, **Cancel always rightmost**.

The app extends `GenericApp` with `Connection: AdminConnection`, `bottomButtons: false` (a tab
manages objects, it does not edit this instance's config) and `socket: { autoSubscribeLog: true }` —
that last one is what feeds the log pane, via `registerLogHandler`. Script changes arrive live
through `subscribeObject('script.py.*')`, and an edit made elsewhere is followed *unless* you have
unsaved changes in the editor.

The code editor is Monaco, bundled with the tab rather than fetched, because an ioBroker box is often
offline. It keeps one model per open script, so every tab has its own undo history.

The bundle is one ~5.5 MB chunk (1.5 MB gzipped) because Monaco, React, MUI and gui-components are bundled
rather than shared with admin through **module federation**, which is what the `javascript` adapter
does. A self-contained bundle in an iframe always works; federation is an optimisation that cannot
be verified without a running admin. `moduleFederationShared` from gui-components is the way to add
it later.

> **Not yet opened in a live admin.** What *was* verified: `io-package.json` validates against
> js-controller's schema, the app type-checks under `strict` and builds clean, and the built tab works
> against a running engine behind a simulated socket. The real socket handshake is the part to
> smoke-test first — it is the standard `AdminConnection`, loaded through the same two script tags
> the `javascript` adapter's tab uses, so if it fails it fails the same way that one would.

### Linting your own scripts

A logic script is executed with `on`, `schedule`, `set_state`, `log` and friends already in its
namespace, so a linter reading it as a standalone file reports undefined names. Tell ruff about
them:

```toml
[tool.ruff.lint]
builtins = ["on", "schedule", "on_stop", "set_state", "get_state", "send_to", "log"]
```

## Process model

By default all scripts share one process and run as asyncio tasks. A process per script would cost
memory for each of them, which does not fit the machines ioBroker runs on.

The trade is that a script which blocks stalls its neighbours — exactly as a `while(true)` in a
JavaScript script stalls the `javascript` adapter today, so it is a trade users already live with.
The host at least names the culprit: a dispatch taking longer than two seconds is logged with the
state that triggered it. A compiler error or a raising handler is contained and never takes the host
or the other scripts down.

A script for which that trade is wrong says so in `native.execution`:

```jsonc
{
  "type": "script",
  "common": { /* ... */ },
  "native": {
    "execution": {
      "mode": "external",                     // "shared" (the default), "process" or "external"
      "interpreter": "/home/iobroker/vision", // external: a file, or the folder of a virtual environment
      "cwd": "/home/iobroker/data",           // external: default is the home directory
      "env": { "OMP_NUM_THREADS": "2" }       // external: stored as plain text, so no passwords
    }
  }
}
```

|            | Interpreter        | Environment variables    | For                                              |
|------------|--------------------|--------------------------|--------------------------------------------------|
| `shared`   | the engine's       | the engine's             | almost everything                                |
| `process`  | the engine's       | the engine's             | long calculations, blocking libraries, memory    |
| `external` | the user's choice  | the engine's and `env`   | a program with its own packages and environment  |

How the two modes with a process work:

- **The script's API is the same.** The child holds no database connection: calls go to the engine over
  a pipe and events come back the same way. It gets no database password either, the `IOB_*` variables
  are taken out of its environment. That is not a sandbox: it runs as the same user as ioBroker.
- **The external interpreter needs nothing installed.** The child side
  ([`worker.py`](python/iobpython/worker.py)) uses only the standard library and runs on Python 3.10 or
  newer.
- **An external script has a `__file__`**, `<name>.py` in its working directory, so `Path(__file__).parent`
  finds the files beside the program. The file itself does not exist, the source is in the object. A
  program that is read again from its file has to be one: keep it on the disk and start it with `runpy`,
  for example if its own functions run in `multiprocessing` with `spawn`.
- **The body runs in the main thread, the event loop in a second one.** A body may loop forever and read
  with `get_state("...").result()`. Handlers become active when the body is through.
- **The process ends when nothing is left to wait for**, that is when the body is through and no trigger,
  schedule or stop handler is registered. The script then counts as finished. A script that crashed is
  reported and not started again by itself.
- **Stopping** runs the stop handlers, interrupts the body and, after three seconds, kills the process.
  When the engine itself is stopped there is less time, because js-controller waits only about a second.
  A child whose engine is gone ends by itself.
- **A setting that cannot be honoured is an error.** An unknown mode or a missing interpreter is
  reported, and the script never runs in the shared process instead.

## Development

```bash
pip install -e "./python[dev]"   # the adapter package; pulls the SDK from PyPI
pytest                      # needs a Redis on 127.0.0.1:6379, database 15 is flushed
ruff check .
```

The tests run a real `ScriptHost` against a real database: a script object goes in, a state change
goes in, and the state the script wrote comes out.

### Editing scripts outside the tab

`python/iobpython/scripting.pyi` is the one written description of what a script is given — `on`,
`schedule`, `log`, `SECRETS` and the rest. It is a stub, so any editor that reads stubs offers the
whole API and type-checks it, even though a script imports nothing:

- **PyCharm / IntelliJ IDEA** picks up a `.pyi` that sits in a content root, so opening this
  repository is enough; for scripts kept elsewhere, copy the file next to them or mark its folder as
  a sources root. `SECRETS.CameraPassword.key` then completes like any typed attribute.
- **VS Code with Pylance, or pyright on the command line** takes the file's folder as `stubPath`.

The credential *names* are the one thing a stub cannot know — they belong to the installation, not
to the engine. The tab asks the running engine for them (`getSecrets`, names and field names only)
and offers them after `SECRETS.`; an external editor treats every name as a credential and completes
its fields.

### Where the Python packaging lives

`python/pyproject.toml` is the Python counterpart of `package.json`: it names the package, its
version and its one dependency (the SDK, published on PyPI as `iobroker`), and says which backend
builds it. It sits next to the module rather than in the repository root because that is where
py-controller looks -- it runs `uv pip install .` from `python/` and hashes that file to notice
dependency changes.

The `pyproject.toml` in the root holds **only** tool configuration (pytest, ruff), whose paths are
relative to it, so it stays where those tools are run from.

`npm run test:package` validates package.json and io-package.json against the ioBroker schema. That
matters more here than for an ordinary adapter, because this one declares `common.platform: "Python"`
and a `main` in package.json pointing into `python/` — fields almost nothing else uses, so a mistake in them would
surface only when the controller refuses to start an instance.

**There is no `@iobroker/testing` integration test, and there cannot be one yet.** That harness empties
the data directory before every single test (`clearDBDir`), and a Python adapter's virtual
environment lives inside it at `iobroker-data/py/<adapter>/venv`. Without an environment js-controller
refuses to start the instance, so the harness's mandatory "The adapter starts" test waits for an
`alive` that never arrives. The harness would have to learn about Python adapters first. The runtime
is covered instead by the pytest suite above, which starts a real host against a real database.

## What is missing

Honest list, in the order I would tackle it:

1. **Smoke-test the tab in a running admin.** See the warning above — the connection handshake is
   the one part that could not be exercised here.
2. **`engineType: 'Python/py'` in js-controller.** `ScriptCommon.engineType` in
   `types-dev/objects.d.ts` is a closed union of four JS-ish values, and `ScriptOrChannel` hardwires
   the `script.js.` prefix. Nothing breaks without it — the `javascript` adapter warns
   `Unknown engine type` and skips ours, and this adapter uses `script.py.*` — but the type is
   wrong until Python is in it.
3. **Managed per-script dependencies.** A script that wants `numpy` can have it with `external` and a
   virtual environment, but the user has to create that environment on the command line. Creating it from
   a list of packages in the script's settings would be the next step.
4. **Limits for a script's process.** Its memory is shown on Linux but not limited.
5. **Editor niceties.** Autocomplete, the folder tree, rename, formatting and a search across all scripts
   are in. What is still missing is a diff against the stored version.

## Changelog
<!--
	Placeholder for the next version (at the beginning of the line):
	### **WORK IN PROGRESS**
-->
### **WORK IN PROGRESS**
* (@GermanBluefox) An external script has a `__file__`: `<name>.py` in its working directory, so that `Path(__file__).parent` finds the files beside the program

### 0.0.13 (2026-12-31)
* (@GermanBluefox) A script can run in a process of its own (for long calculations and blocking code) or in an external Python with its own interpreter, packages, working directory and environment variables. The choice is made in the settings of the script; without it everything stays as it was
* (@GermanBluefox) Editor tab: the reason why a script does not run is shown above the editor, for example `NameError: name 'x' is not defined (line 3)`. Scripts with their own process show PID and, on Linux, memory, and are marked in the list
* (@GermanBluefox) Editor tab: the search looks into the sources as well as at the names
* (@GermanBluefox) Editor tab: a stopped instance no longer keeps the status of all scripts from being updated, and formatting no longer waits forever for an engine that does not answer
* (@GermanBluefox) A script whose top level never ends can be stopped, and one disabled meanwhile no longer comes alive later
* (@GermanBluefox) `sys.exit()` in a script no longer ends the whole adapter
* (@GermanBluefox) Error messages of a script quote the line of the script and leave out the engine's own code
* (@GermanBluefox) State subscriptions nobody needs any more are released when a script stops

### 0.0.12 (2026-12-24)
* (@AlanSRU) Editor tab: a name with dots can no longer put a script inside another script, or a script above other scripts, and the folders it implies are created. A folder and a script with the same id, created before this check, are listed apart and no longer share the highlight. Applies to new script, new folder, rename and move (#27)

### 0.0.11 (2026-12-20)
* (@GermanBluefox) Requires Python SDK 0.12.0, which creates the objects of `instanceObjects` on every start, as a JavaScript adapter does. The update to 0.0.10 alone did not create the channel `info` in an existing instance, because js-controller creates these objects only when an instance is added; now every instance gets it. py-controller rebuilds the environment once
* (@AlanSRU) The script editor tab keeps everything that is specific to Python in one config, so another script engine can reuse the tab by replacing one file

### 0.0.10 (2026-12-16)
* (@GermanBluefox) The instance gets the channel `info`, the parent object of `info.connection`, which was missing

### 0.0.9 (2026-12-16)
* (@GermanBluefox) `common.main` is gone from io-package.json: js-controller 8.0.2 takes the start file of a Python adapter from `main` in package.json, like for every other adapter. Requires js-controller 8.0.2
* (@GermanBluefox) The script editor tab is translated into all eleven admin languages; it knew only English, German and Russian

### 0.0.8 (2026-12-14)
* (@GermanBluefox) Requires js-controller 8.0.0, the first release that starts Python adapters, and py-controller 0.1.2. Admin 7.6.20 is declared as well.
* (@GermanBluefox) Brings the changes of 0.0.7, which never reached npm because its release stopped in CI: the central credentials are available in the scripts as `SECRETS` (for example `SECRETS.CameraPassword.key`), with completion in the editor and in the API stub. Requires Python SDK 0.11.0; py-controller rebuilds the environment once.
* (@GermanBluefox) Updated the admin dependencies, among them a DOMPurify fix that comes with the editor
* (@GermanBluefox) The instance settings lay out properly on every screen size, and the Python package settings are translated

### 0.0.7 (2026-09-20)
* (@GermanBluefox) The central credentials (`system.credentials.*`) are available in the scripts as `SECRETS`, the same way the javascript adapter exposes them: `SECRETS.CameraPassword.key`. Editing a credential in the admin UI reaches the running scripts immediately. Can be switched off per instance.
* (@GermanBluefox) The editor offers the stored credentials after `SECRETS.` and that credential's fields after the next dot. The API stub describes `SECRETS` as well, so PyCharm, IntelliJ IDEA and VS Code complete it for scripts edited outside the tab.
* (@GermanBluefox) Requires Python SDK 0.11.0, which brings the decryption of the stored credentials with it instead of leaving it to an optional extra. py-controller rebuilds the environment once.

### 0.0.6 (2026-09-18)
* (@GermanBluefox) Better logging
* (@GermanBluefox) Requires Python SDK 0.10.0, the release that checks user permissions. An existing environment is rebuilt once by py-controller.
* (@GermanBluefox) Repaired the release pipeline, which had not published since 0.0.3: the admin sources are formatted, package.json is left to npm and the release script, io-package.json follows the version again, and the admin config matches its schema

### 0.0.2 (2026-09-06)
* (@GermanBluefox) Added prettier

### 0.0.1 (2026-09-04)
* (@GermanBluefox) Initial release

## Trademark

`admin/python.svg` is the adapter's icon: the official Python logo inside a pair of braces. The
logo itself is the PSF's `python-logo-only.svg` — the same two paths and the same two gradients,
**unaltered**, only moved and scaled. The braces and the plate behind them are drawn around it and
touch nothing about the mark.

The PSF's [trademark policy](https://www.python.org/psf/trademarks/) allows this: *"Non-commercial
uses to promote the Python programming language are allowed, as are all nominative uses"*, and it
names *"use of freely distributable derived logos as icons for files and executables"* explicitly.

Two things follow from that and should not be changed casually. The mark itself must stay as it is —
the policy only expects colours to vary — so its paths are copied verbatim rather than redrawn, and
anything this adapter wants to add goes *around* them. And the permission rests on this adapter
being freely distributed: **any commercial use needs prior written permission from the PSF.**

Python and the Python logo are trademarks of the Python Software Foundation. This adapter is not
affiliated with or endorsed by the PSF.

## License

MIT License (the adapter's own code; see [Trademark](#trademark) for the logo)

Copyright (c) 2026 Denis Haev <dogafox@gmail.com>

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
