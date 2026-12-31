# Python-Skripte

Ein Skript ist gewöhnliches Python. Es muss nichts importiert werden: `on`, `schedule`, `on_stop`,
`set_state`, `get_state`, `send_to`, `log`, `SECRETS`, `script_id`, `script_name` und `adapter`
stehen beim Start bereits zur Verfügung.

```python
@on("hue.0.lamp.level")
def dim(event):
    if event.state.val > 80:
        set_state("hue.0.lamp.on", True)
```

Die API ist bewusst, wie die des javascript-Adapters geschnitten -- wer solche Skripte schreibt,
kennt jene meist schon.

## Sync oder async

Handler dürfen `def` oder `async def` sein.

Schreibende Aufrufe liefern einen Task zurück. Genau das lässt beide Schreibweisen funktionieren:
ein einfacher `def`-Handler feuert und vergisst, ein `async def`-Handler kann denselben Aufruf
abwarten.

Lesende Aufrufe müssen abgewartet werden. Ein Skript, das andere States liest, deklariert seinen
Handler also `async def` -- mehr ist die Regel nicht.

```python
@on("hue.0.lamp.on")
async def report(event):
    level = await get_state("hue.0.lamp.level")
    log.info(f"Lampe ist {event.state.val} bei {level.val}")
```

## Wo ein Skript läuft

Das Zahnrad über dem Editor oder der Stift in der Liste öffnet die Einstellungen des Skripts. Unter
`Ausführung` gibt es drei Möglichkeiten:

|                      | Läuft                                 | Für                                                     |
|----------------------|---------------------------------------|---------------------------------------------------------|
| Gemeinsamer Prozess  | zusammen mit den anderen Skripten     | fast alles: Handler, Zeitpläne, kurze Arbeiten          |
| Eigener Prozess      | allein, im selben Python wie die Engine | lange Berechnungen, blockierende Module, viel Speicher |
| Externes Python      | allein, in einem Python nach Wahl     | ein Programm mit eigenen Paketen und eigener Umgebung   |

**Gemeinsamer Prozess.** Alle diese Skripte laufen als asyncio-Tasks in einem Prozess. Ein
blockierendes Skript hält die anderen auf, genau wie ein `while True` im javascript-Adapter dort alles
aufhält. Hier niemals `time.sleep()` verwenden, sondern `await asyncio.sleep()` in einem
`async def`-Handler. Die Engine benennt den Verursacher: Ein Handler, der die Loop länger blockiert als
`Warnen, wenn ein Skript länger blockiert als` Sekunden, wird mit der gerade verarbeiteten
State-Änderung protokolliert.

**Eigener Prozess.** Das Skript darf rechnen und blockieren, so lange es will, und das System kann
dafür einen anderen Prozessorkern nutzen. Die API ist dieselbe. Die oberste Ebene des Skripts läuft in
einem eigenen Thread. Eine Endlosschleife ist dort also in Ordnung, und ein Wert wird ohne `await`
gelesen:

```python
import time

while True:
    level = get_state("hue.0.lamp.level").result()   # wartet auf den Wert
    set_state("0_userdata.0.score", lange_berechnung(level.val), ack=True)
    time.sleep(60)
```

Mit `on` und `schedule` angemeldete Handler werden aktiv, sobald die oberste Ebene durchgelaufen ist.
Ein Skript hat also entweder eine eigene Schleife oder Handler, nicht beides. `.result()` gehört nur auf
die oberste Ebene, im Handler steht wie überall `await`.

Jeder Prozess braucht eigenen Speicher, etwa 25 MB und mit großen Paketen mehr. Deshalb ist er eine
Möglichkeit und nicht die Regel.

**Externes Python.** Wie oben, aber mit einem selbst gewählten Interpreter: eine Datei oder der Ordner
einer virtuellen Umgebung. So kommt man an `numpy`, `opencv` und alles andere, was die Engine nicht
mitbringt:

```bash
python3 -m venv /home/iobroker/vision
/home/iobroker/vision/bin/pip install numpy opencv-python-headless
```

`/home/iobroker/vision` als Interpreter eintragen und `Testen` drücken: Die Engine startet ihn einmal
und sagt, welche Version sie gefunden hat. Nötig ist Python 3.10 oder neuer, für ioBroker muss dort
nichts installiert werden. Umgebungsvariablen und Arbeitsverzeichnis stehen an derselben Stelle. Die
Variablen werden im Klartext gespeichert, Passwörter gehören deshalb in `SECRETS`.

`Path(__file__).parent` ist das Arbeitsverzeichnis. Dort findet ein Programm also die Dateien, die neben
ihm liegen.

Ein Programm, das schon als Datei vorliegt, startet man mit zwei Zeilen:

```python
import runpy
runpy.run_path("/opt/tools/report.py", run_name="__main__")
```

Was es ausgibt, erscheint im Log. Die API des Skripts ist in dieser Datei nicht bekannt.

**Wenn es endet.** Ein Skript im eigenen Prozess, das auf keinen Handler mehr wartet, ist fertig, und
sein Prozess endet. Die Liste zeigt es dann blau, und `Skript neu starten` führt es noch einmal aus. Ein
fehlgeschlagenes ist gelb, der Fehler steht über dem Editor. Von selbst startet es nicht wieder.

## on

Ruft einen Handler auf, sobald sich ein passender State ändert.

```python
@on("hue.0.lamp.level")
def eins(event): ...

@on("hue.0.*")            # * ist der einzige Platzhalter
def viele(event): ...

on("hue.0.lamp.on", handler)   # oder ohne Dekorator
```

Der Handler bekommt ein Event-Objekt.

## Das Event-Objekt

Die Namen sind die des `EventObj` aus dem javascript-Adapter, an Python angepasst.

| Eigenschaft                  | Bedeutung                                          |
|------------------------------|----------------------------------------------------|
| `id`                         | Die ID des States                                  |
| `state`                      | Der neue State; Alias von `new_state`              |
| `old_state`                  | Der State davor, oder `None`                       |
| `obj`                        | Das Objekt hinter der ID, `{}` wenn es keines gibt |
| `common`, `native`           | Kurzform für die beiden Abschnitte des Objekts     |
| `name`                       | Der Name des Objekts, in der Sprache des Hosts     |
| `channel_id`, `channel_name` | Der übergeordnete Kanal, oder `None`               |
| `device_id`, `device_name`   | Dessen Elternobjekt, oder `None`                   |
| `enum_ids`, `enum_names`     | Die Aufzählungen der ID, von den Eltern geerbt     |

Alles außer den beiden States wird beim ersten Zugriff aus dem Objektbaum aufgelöst und gemerkt --
ein Handler, der nur `event.state.val` liest, zahlt für nichts davon.

Ein State selbst trägt `val`, `ack`, `ts`, `lc`, `q`, `from_`, `user`, `expire` und `c`. Entscheidend
ist `ack`: `False` ist ein Befehl an ein Gerät, `True` ein bestätigter Messwert. Die beiden zu
verwechseln - baut Rückkopplungen.

## schedule

Ruft einen Handler nach einem Cron-Ausdruck aus fünf Feldern auf -- Minute, Stunde, Tag, Monat,
Wochentag.

```python
@schedule("0 22 * * *")
def nacht():
    set_state("hue.0.lamp.on", False)
```

Jedes Feld nimmt `*`, eine Zahl, eine Liste `1,3,5`, einen Bereich `9-17`, eine Schrittweite `*/15`
oder einen Bereich mit Schrittweite `9-17/2`. Im Wochentagsfeld bedeuten `0` und `7` beide Sonntag.
Ein Sekundenfeld gibt es nicht.

Der Uhr-Knopf in der Werkzeugleiste öffnet einen Assistenten; steht der Cursor in einem vorhandenen
Ausdruck, öffnet er auf diesem und korrigiert ihn an Ort und Stelle.

## on_stop

Läuft, wenn das Skript gestoppt, deaktiviert oder nach einer Änderung neu geladen wird. Damit wird
zurückgenommen, was das Skript eingerichtet hat.

```python
@on_stop
def cleanup():
    log.info("bis später")
```

## set_state, get_state, send_to

```python
set_state("hue.0.lamp.on", True)            # ein Befehl   (ack=False)
set_state("hue.0.lamp.on", True, ack=True)  # ein Messwert (ack=True)

state = await get_state("hue.0.lamp.level")  # braucht async def
send_to("telegram.0", "send", {"text": "hallo"})
```

Alle drei liefern einen Task. Abwarten oder ignorieren -- ein Fehler wird in beiden Fällen dem
Skript zugeschrieben und protokolliert.

## log

`log.debug`, `log.info`, `log.warn` und `log.error`. Jede Zeile trägt den Namen des Skripts und
erscheint im Log-Bereich unter dem Editor, nach Schweregrad eingefärbt.

```python
log.info(f"{event.id} ist jetzt {event.state.val}")
```

`log.debug` erreicht das Log nur, wenn der Log-Level der Instanz es zulässt.

`print(...)` schreibt ebenfalls ins Log, wie `log.info`: jeder Aufruf wird eine eigene Zeile mit
Zeit, Instanz und Skriptname. `print(..., file=sys.stderr)` wird als Fehler protokolliert.

## SECRETS

Die Zugangsdaten aus dem zentralen Speicher -- Admin, "Basiseinstellungen" -> "Zugangsdaten" --
stehen zur Verfügung, ohne dass ein Passwort im Skript steht:

```python
@on("doorbell.0.ring")
def melden(event):
    send_to("telegram.0", "send", {"text": "Es hat geklingelt",
                                   "token": SECRETS.TelegramBot.key})
```

`SECRETS.CameraPassword.key` ist derselbe Ausdruck wie im javascript-Adapter -- ein Zugangsdatum
liest sich in beiden Engines gleich. Der Name ist die Objekt-ID ohne `system.credentials.`, die
Felder sind die, mit denen es angelegt wurde: `key` für einen API-Schlüssel, `login` und `password`
für ein Konto.

Zusätzlich ist es ein Mapping, was das JavaScript-Pendant nicht ist: `SECRETS["Kamera Passwort"]`
erreicht auch einen Namen mit Leerzeichen, `"CameraPassword" in SECRETS` fragt, ob es ihn gibt, und
`sorted(SECRETS)` listet den Bestand. Ein unbekannter Name führt zu einem Fehler, der sagt, welche
es gibt -- statt zu einem `None`, das erst drei Zeilen später auffällt.

Änderungen in der Admin-Oberfläche wirken sofort -- ohne Neustart und ohne das Skript neu zu laden.
Geschrieben werden kann nichts: `SECRETS.X = ...` wird abgewiesen, ein Feld zu ändern ebenso.

Ausgegeben werden nur die Feldnamen, nie die Werte -- ein versehentliches `log.info(SECRETS.X)`
schreibt also kein Passwort ins Log. Das Feld selbst liefert den Klartext, wie es muss.

Der Editor kennt sie: nach `SECRETS.` werden die vorhandenen Zugangsdaten angeboten, nach dem
nächsten Punkt deren Felder.

Je Instanz lässt sich das Ganze mit "Skripte dürfen die Zugangsdaten lesen" abschalten. Ein Skript,
das dann eines liest, bekommt einen Fehler, und das Log sagt es einmal.

## Editor

|                    |                                                                                   |
|--------------------|-----------------------------------------------------------------------------------|
| `Strg`/`Cmd` + `S` | Speichern                                                                         |
| `Tab`              | Vier Leerzeichen                                                                  |
| `{}`               | Objekt-ID auswählen; steht der Cursor auf einer, öffnet er darauf und ersetzt sie |
| Uhr                | Cron-Assistent, ebenso auf dem Ausdruck unter dem Cursor                          |
| Zauberstab         | Skript formatieren, oder `Shift` + `Alt` + `F`                                    |

Formatiert wird mit `ruff format` im Python der Engine, Black-kompatibel: das Ergebnis hat die Form,
die der meiste Python-Code hat. Ein Skript, das sich nicht parsen lässt, bleibt unangetastet, und die
Meldung sagt, wo es nicht mehr aufgeht.

Der Reiter öffnet wieder dort, wo er verlassen wurde: dasselbe Skript, dieselben offenen Ordner,
beide Bereiche an ihrer Scroll-Position.

Die Suche über der Liste schaut in die Namen und in den Quelltext. Eine Objekt-ID findet damit jedes
Skript, das sie verwendet.
