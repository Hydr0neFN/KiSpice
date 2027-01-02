# HTTP API

The page of KiSpice talks to a small server on 127.0.0.1. `python3 -m kispice open PROJECT --no-browser` prints its address, so a script can use the same
API. All samples come from the example project in `examples/sensor-board`. `"... 78 more"` marks a list that is cut in this document.

| Group | Requests |
|---|---|
| [Read](#read) | `GET` info, state, op, sheet, board, runs, trace, measure, at, csv, deck, explain, runs/ID/balance; `POST` values, runs/ID/spectrum, runs/ID/spectrum/csv |
| [Change the bench](#change-the-bench) | `PUT` bench; `POST` set, part, supplies, undo, redo |
| [Simulate](#simulate) | `POST` op, run, sweep, montecarlo, sensitivity, solve, checks, noise, loop |
| [Debug a board](#debug-a-board) | `GET` debug/bringup; `POST` debug/find |
| [Temperature](#temperature) | `GET`, `POST` heat, heat/reach; `GET` heat/report; `POST` heat/network; `GET`, `POST` heat/compare; `GET` heat/revisions |
| [Magnetic field](#magnetic-field) | `GET`, `POST` emi; `POST` emi/reference; `GET` emi/csv |
| [Jobs and runs](#jobs-and-runs) | `GET`, `DELETE` jobs/ID; `POST`, `DELETE` runs/ID |
| [Model files](#model-files) | `GET` models/search, models/files; `POST` upload, models/symbol |
| [KiCad](#kicad) | `GET`, `POST` writeback; `POST` kicad/select |
| [Report](#report) | `GET` report, report/zip |
| [Events](#events) | `GET` events; `POST` quit |

## Access

- `GET /?token=TOKEN` sets the cookie `kispice_PORT` and goes to `/`. For requests other than `GET`, the page sends its server ID in `X-KiSpice-Instance`. The server rejects a missing or different ID with status 403. A script sends `X-KiSpice-Token` instead of the cookie and does not need the ID.
- The server refuses other `Host` and `Origin` headers. For a `POST` or `PUT` with a JSON body, send `Content-Type: application/json` and `Content-Length` in bytes. Chunked transfer is not supported. Bodyless calls do not need these headers.
- An error is `{"error": "text for the user", "parts": ["U1"]}` with status 400, 401, 403, 404, 409, 413, 415, 422 or 500. `parts` holds the parts that
  ngspice names. `"rerun": true` (422) tells that the run did not save this current: put the expression into `bench.probes` and run again.
- Static files come from `kispice/web/`. The content policy permits scripts from the server only.

## Words

- **Bench**: all settings of the user: supplies, loads, part models, probes, checks. It is one JSON object and one file, `NAME.kispice.json`.
- **Path** of a value: `temperature`, a variable (`K`), `PSU1.volts`, `R1` (the main value of the part) or `U2.GBW`.
- **Expression**: `V(net)`, `V(net1,net2)`, `I(R1)`, `I(U1.4)` (positive: into the pin), `P(R1)`, `I(PSU1)`, numbers, `+ - * / ^`, variables and the
  functions of `/api/info`.
- **Measurement**: an expression that gives one number, for example `max(V(/OUT))`, `bw(V(/OUT))` or `at(V(/OUT), 1m)`.
- **Number** in a request: a number or a text such as `"4.7k"`, `"100n"`, `"1M"` (mega) or `"{2*K}"`.
- **Value that is not defined**: `null`. A voltage is `null` when the net floats or depends on a net that floats. A current or a power is `null` when it
  depends on such a net. Show the word, never 0.
- **Job**: work in the background. A request that starts one returns the job at once.

## Read

### GET /api/info

What a bench can hold, with the default values.

```json
{
  "version": "0.4.2", "root": "/home/me/sensor-board/sensor-board.kicad_sch",
  "sources": {"psu": {"volts": 5.0, "limit": 1.0, "rout": 0.01, "ramp": 0.0}, "...": "2 more"},
  "loads": {"r": {"ohms": 100.0}, "...": "2 more"}, "instruments": {"dmm": "Multimeter, 10 Mohm", "...": "2 more"},
  "shapes": ["dc", "sine", "square", "triangle", "pwl", "csv"],
  "analyses": {"tran": {"stop": 0.01, "step": null, "start": 0.0, "max_step": null, "uic": false, "startup": false}, "...": "3 more"},
  "presets": ["fast", "normal", "precise"], "functions": ["abs", "at", "atan", "avg", "... 37 more"],
  "analysis_title": "Transient, 50 ms"
}
```

### GET /api/state

The design, the bench and the models.

`schematic_batteries` lists the references of fitted, modeled schematic batteries with two distinct connected terminal nets.

```json
{
  "rev": 1, "circuit": 1, "name": "sensor-board", "file": "/home/me/sensor-board/sensor-board.kicad_sch",
  "folder": "/home/me/sensor-board", "bench_file": "sensor-board.kispice.json", "kicad": "10.0.8",
  "ltspice": "/home/me/LTspice/lib", "link": {"status": "off", "text": ""},
  "pages": [
    {
      "index": 0, "name": "/", "path": "/ae498968-264d-5fd7-9bf9-f3f666c88919", "number": "1", "file": "sensor-board.kicad_sch",
      "parts": 41
    }
  ],
  "board": true, "ground": "GND", "grounds": ["GND"], "bench": {"...": "see Changing the bench"}, "new": false, "vars": {},
  "schematic_batteries": [],
  "tunables": [
    {
      "path": "temperature", "label": "Temperature", "raw": 27, "value": 27.0, "unit": "degC", "low": -40.0, "high": 125.0,
      "log": false
    },
    "... 10 more"
  ],
  "parts": [
    {
      "ref": "C1", "value": "47uF 25V", "part": "C_Polarized", "lib": "Device", "description": "Polarized capacitor",
      "footprint": "Capacitor_SMD:CP_Elec_6.3x5.8", "sheet": "/", "kind": "C", "element": "", "origin": "ideal", "title": "Capacitor 47uF 25V",
      "notes": [], "issue": "", "states": [], "state": "", "open": false, "limits": {"tolerance": 0.1, "volts": 25.0},
      "mapping": null, "two_pin": true, "first": "1", "entry": {}, "rule": false,
      "pins": [
        {"num": "1", "name": "", "type": "passive", "net": "+12V"},
        {"num": "2", "name": "", "type": "passive", "net": "GND"}
      ],
      "params": [
        {
          "name": "C", "path": "C1.C", "raw": 4.7e-05, "value": 4.7e-05, "unit": "F", "low": 4.7e-06, "high": 0.00047,
          "log": true, "label": "Capacitor", "set": false
        },
        "... 1 more"
      ]
    },
    "... 40 more"
  ],
  "unpowered": [], "suggested": 0, "notes": [], "messages": [], "undo": 0, "redo": 0, "runs": [], "jobs": [],
  "checks": ["... 5 more"]
}
```

- `rev` counts the changes of the bench. `circuit` is the `rev` of the last change that has an effect on the simulation: a run with an older `circuit` is out
  of date. `new` is true until the user changes something.
- `unpowered` lists supply nets that nothing drives: `{"net", "pins", "volts", "modelled"}`. `suggested` is the number of supplies that
  `POST /api/supplies` can add.
- `tunables`: the values of the sliders for the temperature, the variables, the sources and the loads. `raw` is the text of the user, `value` the number.
- `parts[].origin`: `ideal` (R, L, C), `generic` (typical numbers of KiSpice), `kicad` (model of the schematic), `file`, `ltspice`, `user` (SPICE text of the
  bench), `stub` (supply current only) or `open`.
- `parts[].issue`: a problem that the user must solve. `states` and `state`: switches and jumpers. `first`: the pin where the current of `I(REF)` goes in.
- `parts[].params`: the values to tune. `set` is true when the bench holds an own value.
- `parts[].mapping`, for a model with its own pin names: `{"pins": names of the model pins, "rows": [[KiCad pin numbers], ...], "guess": true}` with one row for each instance.
  `ground` is the name of a model pin that is on the ground of the project when its place in the row is empty.
- `parts[].mapping.chip`, for a chip of an [IBIS file](IBIS.md): the table of its pins, see [below](#chips-of-ibis-files).

### GET /api/op

The operating point.

```json
{
  "rev": 1, "ok": true, "error": "", "parts": [], "log": [], "attempt": "", "stress": [], "running": false, "preflight": [],
  "voltages": {"+5V": 4.9999, "+12V": 11.771, "/ALARM": 0.019926, "...": "17 more"},
  "currents": {"C1.1": 0.0, "C1.2": -0.0, "C2.1": 0.0, "...": "68 more"},
  "powers": {"C1": 0.0, "C2": 0.0, "C3": 0.0, "...": "25 more"},
  "supplies": {"PSU1": {"volts": 12.0, "amps": 0.0096347, "watts": 0.11562}, "...": "1 more"}, "floating": [], "depends": {},
  "warnings": []
}
```

- `floating`: the nets that nothing drives. `depends`: for each other net without a voltage, the floating nets that change it: `{"NET": ["FLOATING NET"]}`.
- `preflight`: problems before a run: `[{"level": "error|warning|info", "code", "text", "refs", "nets"}]`.
- `stress`: parts over a rating: `[{"ref", "what", "value", "limit", "unit", "level", "text"}]`.
- `ok` false: `error`, `parts` and `log` tell why. `attempt` is not empty when only a more robust setting solved the circuit.

### GET /api/sheet/N, GET /api/sheet/N/svg

The click targets of a page of the schematic, and its picture. Positions are in mm. `view` is the view box of the picture: x, y, width, height.
A wire is `[x1, y1, x2, y2, net]`, a symbol box `[x1, y1, x2, y2]`, a text `[x1, y1, x2, y2, text]`.

```json
{
  "index": 0, "name": "/", "path": "/ae498968-264d-5fd7-9bf9-f3f666c88919", "view": [0.0, 0.0, 297.0, 210.01],
  "symbols": [
    {"ref": "J1", "unit": 1, "box": [21.59, 36.83, 24.13, 41.91], "value": "12V IN", "power": false, "dnp": false},
    "... 72 more"
  ],
  "pins": [{"ref": "J1", "num": "1", "name": "Pin_1", "x": 27.94, "y": 38.1, "net": "/VIN", "hidden": false}, "... 111 more"],
  "wires": [[27.94, 38.1, 35.56, 38.1, "/VIN"], "... 104 more"],
  "labels": [{"kind": "local", "text": "VIN", "x": 30.48, "y": 38.1, "net": "/VIN"}, "... 8 more"],
  "junctions": [[31.75, 50.8], "... 24 more"], "texts": [[35.0, 10.35, 36.44, 11.91, "1"], "... 238 more"]
}
```

### GET /api/board

The PCB in mm, or 404 when the project has no board. `nets` is a list of names. The other lists hold an index into it, or -1.

| List | Item |
|---|---|
| `tracks` | `[layer, net, width, x1, y1, x2, y2]` |
| `arcs` | `[layer, net, width, points]`; here and below, `points` is one list: x1, y1, x2, y2, ... |
| `vias` | `[net, x, y, diameter, drill]` |
| `zones` | `[layer, net, points]`; `zones_cut` is true when large zones were left out |
| `silk` | `[layer, width, points]` |
| `edges` | the lines of the outline: a list of `[x, y]` for each line |
| `pads` | `side` is `F`, `B` or `*`, `rot` is in degrees |

```json
{
  "file": "sensor-board.kicad_pcb", "bbox": [0.0, 0.0, 60.0, 40.0], "layers": ["F.Cu", "B.Cu"],
  "nets": ["+5V", "/VTH", "GND", "... 17 more"], "tracks": [["F.Cu", 0, 0.5, 40.0, 10.8, 41.0, 10.8], "... 119 more"],
  "arcs": [], "vias": [[1, 20.0, 30.6, 0.6, 0.3], "... 25 more"],
  "pads": [
    {
      "ref": "RV1", "num": "1", "net": 0, "x": 15.5, "y": 33.0, "w": 1.44, "h": 1.44, "rot": 0.0, "shape": "circle", "side": "*",
      "drill": [0.8]
    },
    "... 87 more"
  ],
  "zones": [["F.Cu", 2, [24.808, 30.32, "... 378 more"]], "... 2 more"],
  "edges": [[[0.0, 2.5], [0.048, 2.012], "... 7 more"], "... 7 more"],
  "silk": [["F.SilkS", 0.12, [8.085, 30.48, "... 2 more"]], "... 111 more"],
  "footprints": [{"ref": "RV1", "x": 15.5, "y": 33.0, "side": "F", "box": [9.82, 32.4, 16.1, 33.6]}, "... 40 more"],
  "zones_cut": false
}
```

### GET /api/runs

The finished runs, newest last. A sweep and a Monte Carlo study have many `steps`. `warnings` tells what can be wrong in the result.

```json
[
  {
    "id": 4, "kind": "run", "title": "Transient, 50 ms",
    "analysis": {"type": "tran", "stop": "50m", "step": null, "start": 0.0, "max_step": null, "uic": false, "startup": false}, "circuit": 1,
    "path": "", "log": false, "live": false, "pinned": false, "created": 1798100000.0, "stats": [], "attempt": "",
    "warnings": [], "seconds": 0.601, "steps": [{"label": "", "changes": {}, "ok": true, "error": "", "values": []}]
  }
]
```

### GET /api/trace?run=ID&expr=EXPR&from=X&to=X&n=POINTS

A trace for drawing. The server keeps the minimum and the maximum of each pixel column, so peaks stay visible. `log` tells that the x axis is logarithmic.

```json
{
  "run": 4, "expr": "V(/OUT)", "axis": "time", "unit": "V", "log": false,
  "steps": [
    {"label": "", "error": "", "x": [0.0, 5e-07, 1e-06, 2e-06, "... 1465 more"], "y": [2.2, 2.2, 2.2, 2.2, "... 1465 more"]}
  ]
}
```

An AC trace has `complex: true`: `y` is in dB over `x`, and `phase` is in degrees over `px`.

```json
{
  "run": 6, "expr": "V(/OUT)", "axis": "frequency", "unit": "V", "log": true,
  "steps": [
    {
      "label": "", "error": "", "x": [10.0, 11.22, 12.589, "... 78 more"], "y": [20.81, 20.806, 20.8, "... 78 more"],
      "px": [10.0, 11.22, 12.589, "... 78 more"], "phase": [-4.3401, -4.8683, -5.4604, "... 78 more"]
    }
  ],
  "complex": true
}
```

### GET /api/measure?run=ID&expr=EXPR&from=X&to=X

The usual measurements of a trace, for all points or between two cursors.

```json
{
  "run": 4, "expr": "V(/OUT)",
  "names": ["max", "min", "pp", "avg", "rms", "freq", "duty", "rise", "fall", "overshoot", "settle"],
  "units": {
    "max": "V", "min": "V", "pp": "V", "avg": "V", "rms": "V", "freq": "Hz", "duty": "", "rise": "s", "fall": "s",
    "overshoot": "", "settle": "s"
  },
  "rows": [
    {
      "label": "", "error": "",
      "values": {
        "max": 2.6739, "min": 1.7347, "pp": 0.93916, "avg": 2.2061, "rms": 2.2306, "freq": 100.0, "duty": 0.49705, "rise": null,
        "fall": 0.0029757, "overshoot": null, "settle": null
      }
    }
  ]
}
```

### GET /api/at?run=ID&x=X&x=X&expr=EXPR&expr=EXPR

The value of each trace at each `x`, for each step. `null` is a place outside the axis. An AC trace gives dB in `y`, and `phase` in degrees.

```json
[{"expr": "V(/OUT)", "steps": [{"label": "", "error": "", "y": [1.9037, 2.5585]}]}]
```

### POST /api/values {"run": ID, "exprs": [...]}

One number for each measurement and step.

```json
[
  {"expr": "max(V(/OUT))", "unit": "V", "values": [2.6739], "error": ""},
  {"expr": "freq(V(/ALARM))", "unit": "Hz", "values": [99.579], "error": ""}
]
```

### POST /api/runs/ID/spectrum, POST /api/runs/ID/spectrum/csv

Computes the single-sided FFT spectrum of a transient trace of run `ID`. Body: `{"expr", "low", "high", "window", "points"}`. `window` is `rect`, `hann` (default), `blackman` or `flattop`. `points` is `0` (automatic, 1024 to 65536) or a power of 2.

Returns `{"unit", "resolution", "top", "notes", "peaks": [{"f", "value"}], "traces": [{"label", "x", "y"}]}` with `y` as magnitude, one entry for each step. `/api/runs/ID/spectrum/csv` takes the same body and returns `text/csv`. CSV magnitudes are linear. A trace without a step label uses its expression as the column name. The server adds an apostrophe if the expression starts with a tab or line break, or its first non-space character is `=`, `+`, `-` or `@`. This keeps the column name as text in a spreadsheet.

### GET /api/runs/ID/balance?from=&to=&loads=R1,R2

Returns the power balance of a finished transient run (or operating point): `{"input", "loads", "losses", "efficiency", "error", "parts": [{"ref", "watts", "load"}], "supplies": [{"id", "watts", "charging"}], "bench_loads": [{"id", "watts"}], "unknown", "notes", "window"}`. `input` counts the supplies of the bench and the sources of the schematic. The loads are the bench loads and the parts in `loads`. Bench meters and probes have their own non-load rows and do not inflate `losses`. Parts without a model are listed in `unknown`. Error is unaccounted power. It can include 1 TΩ solver shunts that give nodes a DC path. `efficiency` is `null` when no load is known or `input` is below 1 uW. `from` and `to` give the window of the average (a number in seconds or an expression with the variables of the bench); without them it is the whole run. A note names the largest signed change when the sum of the magnitudes of the estimated storage powers exceeds 2% of the greater of input and load power (with a 1 µW floor); for losses, use a settled window covering whole cycles. Of a coil with a model of the user, only the energy that it gives back counts. The leak of a capacitor with a model of the user counts as stored. A run that does not hold the currents of all parts gives status 422 with `"rerun": true`: run again with `currents`.

### Others

- `GET /api/csv?run=ID&expr=A&expr=B`: all points as CSV. `GET /api/deck`: the circuit for ngspice.
- `GET /api/explain?expr=EXPR`: the `unit` of a measurement, the parts that have an effect on it (`refs`), and those that are only typical (`assumes`). A wrong
  expression gives status 422.

```json
{
  "expr": "max(V(/OUT))", "unit": "V", "refs": ["C1", "C2", "C5", "C6", "... 13 more"],
  "assumes": [{"ref": "D1", "why": "typical numbers"}, "... 2 more"]
}
```

## Change the bench

- `PUT /api/bench {"rev": REV, "bench": {...}}` replaces the bench and returns the new state. Status 409: the revision is old or the bench file changed on disk and KiSpice has not loaded it. Fix any errors in the file and read the state again before retrying.
- `POST /api/set {"changes": {"R4": "47k", "PSU1.volts": 9}}` sets values. `null` puts a part back to the value of the schematic. Answer: `{"rev", "circuit"}`.
- `POST /api/part {"ref": "U1", "changes": {...}, "everywhere": false}` changes the settings of a part. `changes` holds `model`, `state`, `params`, `tolerance` and
  `accept`; `null` deletes one. `"accept": true` tells that the user trusts the model: checks then pass with it. `everywhere` makes a rule for all parts with the
  same value. In the state, `entry` holds the settings of a part together with such a rule, and `rule` is true when the rule gives one of them.
- `POST /api/supplies` adds the suggested supplies. `POST /api/undo` and `POST /api/redo` step through the changes.

| Model in `changes` | Meaning |
|---|---|
| `{"type": "ltspice", "name": "LT1001"}` | a model of the LTspice library of the user |
| `{"type": "file", "path": "...", "name": "..."}` | a model file. For an IBIS file also `corner`, `states`, `buffers`, `supplies` and `pins`, see [below](#chips-of-ibis-files) |
| `{"type": "spice", "text": "..."}` | a `.model` line, a `.subckt`, or lines in which `{1}` or `{VCC}` is a pin of the part |
| `{"type": "open"}`, `{"type": "short"}` | no part, or a wire |
| `{"type": "stub", "amps": 0.02}` | the supply current only |

`pins` in the first three can hold the pin table: rows of KiCad pin numbers. KiSpice translates all three, see [LTspice and other SPICE files](LTSPICE.md).

The bench of the example:

```json
{
  "kispice": 1, "ground": null, "temperature": 27,
  "sources": [
    {"id": "PSU1", "type": "psu", "plus": "/VIN", "minus": "", "volts": 12, "limit": 0.5, "rout": 0.01, "ramp": 0, "on": true},
    {
      "id": "SIG1", "type": "generator", "plus": "/SENSE_IN", "minus": "", "shape": "sine", "offset": 0.2, "amplitude": 0.05,
      "frequency": 100, "phase": 0, "duty": 0.5, "edge": 0, "delay": 0, "rout": 50, "points": [], "file": "", "on": true
    }
  ],
  "loads": [], "instruments": [], "parts": {}, "models": [], "vars": [],
  "analysis": {"type": "tran", "stop": "50m", "step": null, "start": 0.0, "max_step": null, "uic": false, "startup": false},
  "probes": ["V(/SENSE_IN)", "V(/OUT)", "V(/VTH)", "I(D3)"],
  "checks": [
    {"name": "5 V rail", "expr": "V(+5V)", "min": 4.75, "max": 5.25, "analysis": {"type": "op"}},
    {"name": "Supply current", "expr": "I(PSU1)", "max": "50m", "analysis": {"type": "op"}},
    {"name": "Gain at 100 Hz", "expr": "pp(V(/OUT))/pp(V(/SENSE_IN))", "min": 9, "max": 10},
    {
      "name": "Filter bandwidth", "expr": "bw(V(/OUT))", "min": 140, "max": 180,
      "analysis": {"type": "ac", "start": 10, "stop": "100k", "source": "SIG1"}
    },
    {"name": "Alarm LED current", "expr": "max(I(D3))", "min": "5m", "max": "15m"}
  ],
  "readings": {}, "options": {"preset": "normal", "fit_dnp": false}
}
```

Other entries:

- A battery `{"id": "BAT1", "type": "battery", "plus": NET, "minus": "", "volts": 3.7, "rout": 0.1}` can also set `ramp` in seconds and `limit` in amperes. Both default to zero. With these defaults, the battery has no ramp of its own and no current limit.
- A load `{"id": "LOAD1", "type": "r|cc|step", "plus": NET, "minus": "", "on": true, ...}`. Source and load entries reject keys not defined for their type. Step loads take low and high in amperes and delay, width, period and edge in seconds; omitted supported fields use defaults.
- An instrument `{"id": "DMM1", "type": "dmm|scope10|scope1", "plus": NET, "minus": ""}`.
- A variable `{"name": "K", "value": 2, "low": 1, "high": 10, "label": "", "unit": ""}`. When both variable bounds are set, Low must not exceed High.
- A reading of the real board `"readings": {"V(+5V)": 4.98}`.

An empty `minus` is the ground net. With `options.preset` set to `fast`, check ripple and losses with `precise` or a smaller longest step.

## Simulate

Each `POST` below starts a job. The job samples show `GET /api/jobs/ID` after the end.

### POST /api/op

`POST /api/op` starts an operating-point refresh and ignores run options. Poll the job and read `GET /api/op`; it does not create a saved run.

### POST /api/run {"analysis": {...}, "live": true, "currents": true}

Without `analysis` the run uses the analysis of the bench. A live run replaces the live run before it: use it while a slider moves.
When the parts with a model have more than 150 pins, a run holds only the currents that the probes and the checks need. `currents` measures all of them.

```json
{
  "id": "run3", "kind": "run", "title": "Transient, 50 ms", "status": "done", "done": 70.1, "total": 100.0, "text": "",
  "parts": [], "started": 1798100000.0, "seconds": 0.622, "result": {"run": 4, "error": ""}, "log": []
}
```

### POST /api/sweep {"path", "low", "high", "count", "log", "series": "E12|E24|E96"} or {"path", "values": [...]}

```json
{
  "id": "study7", "kind": "study", "title": "Transient, 50 ms, R4 = 10k to 100k", "status": "done", "done": 3, "total": 3,
  "text": "", "parts": [], "started": 1798100000.0, "seconds": 0.662, "result": {"run": 8, "failed": 0}, "log": []
}
```

### POST /api/montecarlo {"exprs": [...], "count", "seed", "gauss"}

The run in the result holds the value of each step: `steps[].values` in the order of `exprs`.

```json
{
  "id": "study9", "kind": "study", "title": "Monte Carlo, 20 runs, Transient, 50 ms", "status": "done", "done": 20, "total": 20,
  "text": "", "parts": [], "started": 1798100000.0, "seconds": 4.735,
  "result": {
    "run": 10, "failed": 0, "varied": ["C1.C", "C2.C", "C5.C", "C6.C", "... 9 more"], "fixed": [], "seed": 1,
    "stats": [
      {
        "count": 20, "mean": 2.6613, "sigma": 0.044885, "low": 2.5886, "high": 2.7286, "p05": 2.5953, "p95": 2.7195,
        "expr": "max(V(/OUT))", "failed": 0, "problem": "", "unit": "V"
      }
    ]
  },
  "log": []
}
```

### POST /api/sensitivity {"expr"}

The effect of each tolerance on a measurement, largest first.

```json
{
  "id": "study11", "kind": "study", "title": "Sensitivity of max(V(/OUT))", "status": "done", "done": 14, "total": 14,
  "text": "", "parts": [], "started": 1798100000.0, "seconds": 4.294,
  "result": {
    "expr": "max(V(/OUT))", "nominal": 2.6739,
    "rows": [
      {"path": "U2.Vos", "nominal": 0.0, "spread": 0.0045, "relative": false, "effect": 0.053899, "error": ""},
      {"path": "R4.R", "nominal": 100000.0, "spread": 0.01, "relative": true, "effect": 0.024773, "error": ""},
      "... 11 more"
    ],
    "fixed": [], "rss": 0.064828, "linear": 0.11583, "worst": [2.5612, 2.7896], "unit": "V", "analysis": "Transient, 50 ms"
  },
  "log": []
}
```

### POST /api/solve {"path", "expr", "target", "low", "high"}

Finds the value that gives a target, and the nearest standard values. When the result jumps over the target, `found` is false and `jump` holds the two values
on both sides of the jump.

```json
{
  "id": "study12", "kind": "study", "title": "R4 for max(V(/OUT)) = 2", "status": "done", "done": 0.0, "total": 0.0, "text": "",
  "parts": [], "started": 1798100000.0, "seconds": 1.935,
  "result": {
    "path": "R4", "expr": "max(V(/OUT))", "target": 2.0, "value": 72277.0, "result": 2.0, "found": true, "jump": null,
    "range": [0.26742, 4.9647],
    "standard": [
      {"series": "E12", "value": 68000.0, "result": 1.8961},
      {"series": "E24", "value": 75000.0, "result": 2.0662},
      {"series": "E96", "value": 71500.0, "result": 1.9811}
    ],
    "tried": [[1000.0, 0.26742], [2154.4, 0.29548], "... 29 more"], "unit": "V", "analysis": "Transient, 50 ms"
  },
  "log": []
}
```

### POST /api/noise {"output", "source", "start", "stop", "points"}

Starts a job that runs ngspice noise analysis with `output` (a net, pin or pair of nets), `source` (an active bench source or a schematic voltage or current source), and frequency band `start` to `stop` with `points` per decade (default 200).

Result: `{"output", "source", "output_unit", "input_unit", "output_total_unit", "input_total_unit", "frequency", "onoise", "inoise", "onoise_total", "inoise_total", "parts": [{"ref", "rms", "share"}], "silent", "notes"}`. `share` is the part of the noise power, so all shares add up to 1. `silent` lists the parts whose model does not have the noise of the real part.

### POST /api/loop {"pin", "start", "stop", "points"}

Starts a job that measures the loop gain at `pin` (for example `U1.6` or `R1.1`) using Tian's method over `start` to `stop` with `points` per decade (default 40).

Result: `{"pin", "f", "db", "phase", "crossover", "phase_margin", "gain_margin", "unity_crossings", "phase_crossings", "notes"}`.

### POST /api/checks

`POST` starts a `checks` job and returns its job object. Poll `GET /api/jobs/ID`; the completed job has the rows in `result`. `GET /api/checks` returns the current rows as shown below.

### GET /api/checks

These are the rows for the current bench. `status` is `pass`, `fail`, `unverified` (in range, but it depends on typical models), `error` or `new`. A check is `new` when it has no result yet. For electrical checks, `stale` is true when the circuit changed after the check.
For an electrical check, a minimum above the maximum is an error after evaluating the bounds.

A check in `bench.checks` has either `expr` or `heat` (`"*"` or a part reference), never both. Temperature checks accept optional `max` (degC), optional `margin` (K, 0 or more, default 0) and optional `analysis` (`op` or `tran`), and forbid `min`. Their result rows include `"heat"`, `"expr"` (`"T(all parts)"` or `"T(REF)"`), `"unit": "degC"`, `"value"` (worst part temperature) and `"max"` (its limit after `margin`). `stale` becomes true when the circuit, `bench.heat` or the board changes.

```json
[
  {
    "name": "5 V rail", "expr": "V(+5V)", "value": 4.9999, "min": 4.75, "max": 5.25, "unit": "V", "status": "unverified",
    "text": "in range, but it depends on D1, U1 (typical numbers)",
    "assumes": [{"ref": "D1", "why": "typical numbers"}, "... 1 more"], "analysis": "Operating point", "circuit": 1,
    "stale": false
  },
  {
    "name": "Supply current", "expr": "I(PSU1)", "value": 0.0096347, "min": null, "max": 0.05, "unit": "A",
    "status": "unverified", "text": "in range, but it depends on D1, U1 (typical numbers)",
    "assumes": [{"ref": "D1", "why": "typical numbers"}, "... 1 more"], "analysis": "Operating point", "circuit": 1,
    "stale": false
  },
  "... 3 more"
]
```

## Debug a board

### GET /api/debug/bringup

The list for the first power-on: where to put the probe and what to expect. `tolerance` uses the same part tolerances as the fault finder. `unsure` holds the parts without a model that can change the voltage. `moves` lists the generator IDs whose low and high levels move the net or current more than its tolerance. `depends` lists the floating inputs when the net or current follows them: `volts` or `amps` is then no value to compare with. Supply currents follow at the end with `group: "Supply currents"`, `net: ""` and `amps` in place of `volts`.

```json
[
  {
    "expr": "V(/SENSE_IN)", "net": "/SENSE_IN", "group": "Supplies", "pad": "J2.2", "pads": ["J2.2", "R2.1"], "volts": 0.2,
    "tolerance": 0.02, "floating": false, "unsure": [], "moves": [], "depends": [], "reading": null
  },
  "... 17 more",
  {
    "expr": "I(PSU1)", "net": "", "group": "Supply currents", "pad": "", "pads": [], "amps": 0.015,
    "tolerance": 0.002, "floating": false, "unsure": [], "moves": [], "depends": [], "reading": null
  }
]
```

### POST /api/debug/find {"seconds": 60}

Compares `bench.readings` with all single faults. `next` tells where to measure next: `{"expr", "net", "pad", "pads", "gain", "splits": [{"low", "high",
"count", "faults"}]}`. `status` is `empty`, `healthy`, `found` or `unexplained`. When there are readings but none counts (all are `unsure` or `error`), `status` is `empty`, `coverage` is `null` and `text` is `"None of the readings counts."`. Each group has `missed`: the expressions that do not fit the group. `left` counts the faults that did not fit into `seconds`: the next call goes on with them.

The counts below are for the shipped sensor-board example. Other projects can have different totals.

```json
{
  "id": "find14", "kind": "find", "title": "Fault finder", "status": "done", "done": 94, "total": 94, "text": "", "parts": [],
  "started": 1798100000.0, "seconds": 4.099,
  "result": {
    "readings": [
      {"expr": "V(+5V)", "value": 5.0, "expected": 4.9999, "tolerance": 0.15001, "loading": 0.10001, "status": "ok", "text": ""},
      {
        "expr": "V(/AMP_OUT)", "value": 0.2, "expected": 2.2, "tolerance": 0.11281, "loading": 0.090811, "status": "off",
        "text": "200 mV instead of 2.2 V"
      },
      "... 1 more"
    ],
    "searched": 94, "total": 94, "left": 0, "failed": [],
    "groups": [
      {
        "text": "R3 is open", "causes": ["R3 is open, missing or has a bad solder joint", "R4 is shorted"],
        "faults": ["open R3", "short /AMP_OUT Net-(U2A--)"], "refs": ["R3", "R4"], "pads": ["R3.1", "R3.2", "R4.1", "R4.2"],
        "nets": ["GND", "Net-(U2A--)", "/AMP_OUT"], "misses": 0, "missed": [], "score": 0.0, "fits": true,
        "predicted": {"V(+5V)": 4.9999, "V(/AMP_OUT)": 0.20001, "V(/OUT)": 0.20002}
      }
    ],
    "next": [], "coverage": null, "status": "found",
    "text": "The fault is one of these. A DC measurement cannot tell them apart.", "floating": []
  },
  "log": []
}
```

## Temperature

`bench.heat` holds the settings: `ambient` (degC, default: `bench.temperature`), `position` (`upright` or `flat`), `h` (W/m2K for both faces instead of the air), `cell` (`auto` or mm),
`copper` (um), `thickness` (mm), `traces` (`false` turns copper currents off; default on), `pads` (`{"PSU1+": "J1.1"}` for a bench terminal, or `{"GND": "J1.2"}` for a net),
the [cooling](HEAT.md#cooling) `air` (m/s), `plate` (degC), `plate_side` (`bottom` or `top`), `plate_h` (W/m2K), `box` (m2) and `box_u` (W/m2K),
and `parts`: `{REF: {"power", "ja", "jb", "jc", "limit", "tc", "pairs", "sink", "rcs", "jct"}}` in W, K/W, degC, 1/K and pairs of K/W and seconds (`sink`, `rcs`, `jct`: K/W). All are optional. A change of them does
not make older runs out of date.

- `POST /api/heat` starts a job of the kind `heat` for `bench.analysis`. Its result has `state`, `notes`, `unknown`, `blind` and `runs`. `unknown` lists the parts without a known power, `blind` the parts that can be too hot while their thermal resistance is not known. `doubts` of `GET /api/heat` gives the reasons why the numbers can be wrong although the state is `settled`.
- `GET /api/heat` returns the last study, or `{"ready": false}`. `stale` is true when the bench or the board changed after it. `copper` is `null` or `{loss, state, turns, skipped_small, nets, notes, open, pads}`. Each `open` entry is `{net, end, choices}`; each `pads` entry is `{net, end, pad, choices, named}`. With a box, `inside` is the temperature of the air in the box, and `ambient` stays that of the outer air. A part with a heatsink has `sink_power` (W). `shares` of a part says where its rise comes from, largest first: `{ref, kelvin}` for another part, or `{ref: "", what, kelvin}` with `what` = `self`, `copper`, `plate`, `box` or `rest`. Only the 12 hottest parts have it. In the command line, `kispice heat --json` fills `shares` only with `--shares` or `--html`; `heat-reach` and `heat-compare` skip `shares`.
- `GET /api/heat/report` returns the last heat study as one standalone HTML5 file (`text/html; charset=utf-8`, download `NAME-heat.html`), or 404 when there is no result yet. If the result is out of date, the report warns at the top.
- `POST /api/heat/network {"text": "0.5 1m; 2 100m"}` returns `{"pairs": [[0.5, 0.001], [2.0, 0.1]]}`. The text can also be a PLECS XML file.
- `POST /api/heat/reach {"what": "ambient", "margin": 0, "low": null, "high": null}` starts a job of the kind `heat_reach` that searches how far `what` (`"ambient"` or a tunable name such as `LOAD1.ohms` or `RLOAD`) can move without changing the saved bench. A present value outside of `low` to `high` is an error. Without `low` or `high`, the range is the usual one of the value and always includes the present value. Its result is `{"what", "unit", "start", "value", "first_bad", "good", "limits_by": {"ref", "temperature", "limit", "typical"} | null, "trials": [{"value", "state", "worst", "temperature", "limit", "typical"}], "complete", "end", "stopped", "summary", "notes"}`. `end` is `"border"`, `"all_good"` (no limit in the range; `value` is `null` for a number and the highest value tried for the ambient), or `"stopped"`. `summary` is the sentence built by the server.
- `GET /api/heat/reach` returns the last reach study with `"ready": true` and `"stale"`, or `{"ready": false}`.
- `POST /api/heat/compare {"rev": "HEAD~1"}` or `{"project": "path/to/other.kicad_pro"}` (optional `"own_bench": false`) starts a job of the kind `heat_compare`. Only a KiCad project path is accepted.
- `GET /api/heat/compare` returns the last comparison with `ready` and `stale` (`doubts` holds the doubts of both sides): `label_a`, `label_b`, `state_a`, `state_b`, `ambient_a`, `ambient_b`, `hottest_a`, `hottest_b`, `copper_loss_a`, `copper_loss_b`, `copper_state_a`, `copper_state_b`, `unknown`, `blind`, `doubts`, `notes`, `low`, `high`, `map_a`, `map_b` (both using the shared scale `low`..`high`), and `rows` (`{ref, power_a, power_b, high_a, high_b, change, state_a, state_b, only}` sorted by `|change|`, plus `note` when footprint or value changed).
- `GET /api/heat/revisions` returns the last 30 commits that touched the project folder as `[{"hash", "date", "subject"}]`, or `[]` without git.

`state` is `settled`, `too hot`, `runaway` or `not settled`. The `state` of a part is `ok`, `near limit`, `too hot`, `runaway`, `none` (it takes no power) or `no data`. `source` of the power
is `simulation`, `typed`, `unknown` or `none`. `low` and `high` differ when the thermal resistance is a typical range. `how` is `junction` or `board` (no RthJB is known). `top` and `curve`
(times and temperatures) exist for a transient and a part with `pairs`. In `map`, `values` go row by row from the corner `x`, `y` (mm); null is outside the board.

```json
{
  "ready": true, "stale": false, "state": "settled", "ambient": 27.0, "notes": [], "unknown": [], "blind": [], "doubts": [], "runs": 3, "gain": 0.0,
  "window": "at the operating point",
  "parts": [
    {
      "ref": "U1", "power": 1.0, "source": "typed", "peak": null, "top": null, "curve": null, "board": 70.5, "low": 71.8, "high": 78.5, "how": "junction",
      "basis": "typical RthJC, DPAK: TI LM1117, onsemi NCP1117, onsemi MC7800, ST L78", "typical": true, "limit": 125.0, "limit_typical": true, "state": "ok",
      "acts": "the model does not depend on the temperature", "notes": [], "margin": 46.5
    },
    "... 31 more"
  ],
  "map": {"x": 100.0, "y": 100.0, "nx": 60, "ny": 40, "cell": 1.0, "low": 40.4, "high": 74.1, "layers": [{"name": "F.Cu", "values": [null, 43.8, "..."]}]}
}
```

## Magnetic field

The magnetic near-field map compares two layouts of the same circuit from a finished transient run. It is not an EMC test. All `h`, `hz` and `peak` values are peak A/m; a spectrum-analyzer level in dBuA/m is `20 log10(H / sqrt(2) / 1e-6)`.

- `POST /api/emi {"run": 1, "frequency": null, "lines": null, "plane": "auto", "side": "front", "height": 5}` starts a job of the kind `emi` (`"Magnetic field"`). Only `run` is required; the other fields use those defaults. `plane` is `"auto"`, `"none"` or a copper layer name. `side` is `"front"` or `"back"`. `height` is 1 to 50 mm. Returns 400 for wrong types, wrong values or a project without a board file, 404 for an unknown run, and 409 for a run that is not a finished transient or is out of date. When a reference is kept, `height`, `side` and the map area come from the reference (and `lines` too when omitted); another `side` or `height` returns 409.
- `GET /api/emi` returns `{"ready": false}`, or the last answer with `ready`, `stale` (true when the circuit, the board or one of `pads`, `copper` and `thickness` in `bench.heat` changed), `newer_run` (true when a newer finished transient run exists than `run`), `run`, `board` (file name), `reference` (`null` or `{"board", "time", "frequency"}`) and `change` (`null`, the comparison dict `{"lines", "loops", "left", "notes"}`, or `{"refused": "..."}`).
- `POST /api/emi/reference {"keep": true}` keeps the present answer as the reference (404 without an answer). `{"keep": false}` removes it. Returns the same object as `GET /api/emi`.
- `GET /api/emi/csv?line=HARMONIC` returns one map line as CSV (`x_mm,y_mm,h_a_per_m,hz_a_per_m,level_dbua_per_m,freq_hz`), 404 without an answer or harmonic, or 409 when that line was refused. The last column is the selected line frequency in Hz.
- In `gaps`, `current` is the largest pin current of the net at the highest map line that KiSpice solved. It is `null` when all lines were refused.

```json
{
  "ready": true, "stale": false, "newer_run": false, "run": 1, "board": "board.kicad_pcb",
  "frequency": 500000.0, "periods": 10, "drift": 0.002, "side": "front", "height": 5.0, "cap": 300000000.0,
  "plane": {"layer": "In1.Cu", "net": "GND", "share": 0.92, "gap": 0.21},
  "grid": {"nx": 128, "ny": 96, "x0": -5.0, "y0": -5.0, "dx": 0.315, "dy": 0.315},
  "lines": [{"harmonic": 1, "freq": 500000.0, "refused": "", "h": "...", "hz": "...", "peak": 1.25, "at": [12.3, 8.4], "rest": 0.004}],
  "loops": [{"parts": ["C1", "Q1", "D1"], "step": 2.4, "rise": 1.2e-8, "area": 18.5, "peak": 0.95, "at": [12.0, 8.0], "path": "...", "refused": ""}],
  "gaps": [{"kind": "gap", "net": "SW", "layer": "F.Cu", "plane": "In1.Cu", "x": 15.2, "y": 9.1, "length": 3.4, "detour": 8.0, "path": "...", "current": 0.8}],
  "bare": [], "open": [], "pads": [], "notes": [],
  "reference": null, "change": null
}
```

## Jobs and runs

- `GET /api/jobs/ID`: a job with its `result` and `log`. `DELETE /api/jobs/ID` stops it.
- `POST /api/runs/ID {"pinned": true, "title": "before"}` keeps a run when old runs are deleted. `DELETE /api/runs/ID` deletes it.

## Model files

- `GET /api/models/search?q=TEXT`: the parts of the LTspice library of the user. `status` is `text`, `encrypted` or `binary` (only LTspice can run it), or
  `missing`. `problem` tells why KiSpice cannot use the part; it is empty for a usable part. `model` and `params` tell what the symbol of the part uses:
  ADP7102-3.3 is the model ADP7102 with `Vref=3.3`.
- `GET /api/models/files?ref=U1`: files that the user added: `[{"path", "models": [{"name", "kind", "mtype", "pins"}], "error"}]`. `error` tells why KiSpice cannot read a file; it is empty for a
  good one. A file with S-parameters has one model for each way to use it: `name` is `series`, `shunt` or `ports`, `text` tells it in words, and `best` is true for the way that
  [fits the data](TOUCHSTONE.md). An IBIS file has one model for each chip in it, of the `kind` `chip`. With `ref`, `best` is true for the chips that have
  the pin numbers of that part, and they are first.
- `POST /api/upload {"name": "opa.lib", "data": BASE64}`: add a model file to the project. The answer is one entry of that list. KiSpice also keeps a file with an `error`.
- `POST /api/models/symbol {"name": "LT1001"}` or `{"file": PATH, "name": ""}`: make a KiCad symbol. `"ref": "FB1"` gives the letters of its references. For a file with
  S-parameters, they also tell if the part conducts DC. Answer: `{"symbol": "KiSpice:LT1001", "pins", "files", "notes", "new_library"}`.

```json
[
  {
    "name": "LT1001", "kind": "subckt", "mtype": "", "status": "text", "file": "LTC.lib", "symbol": true,
    "pins": ["In+", "In-", "V+", "V-", "OUT"], "description": "Precision Operational Amplifier", "model": "LT1001", "params": "", "problem": ""
  },
  "... 5 more"
]
```

### Chips of IBIS files

The model of a part can have these settings next to `path` and `name` (the chip, `[Component]`). Each one is optional. The keys are pin numbers of the part.

```json
{
  "type": "file", "path": "models/hct1g08.ibs", "name": "74HCT1G08_GW", "corner": "slow",
  "states": {"4": "A&B", "7": "clock"}, "buffers": {"4": "HCT1G08_OUTN_50"}, "supplies": {"4": "+5V"}, "pins": {"8": "5"}
}
```

- `corner`: `typical`, `slow` or `fast`.
- `states`: `off`, `low`, `high`, `clock`, `opposite` (the second pin of a differential pair) or logic, such as `!A` or `A if !OE`.
- `buffers`: the buffer of a pin that has more than one. `supplies`: the net that supplies a pin. `pins`: the pin of the chip for a pin of the part.

The answer in `parts[].mapping.chip`:

```json
{
  "name": "74HCT1G08_GW", "corner": "slow", "corners": ["typical", "slow", "fast"], "fits": true,
  "rows": [
    {
      "pin": "4", "name": "Y", "chip": "4", "signal": "Y", "type": "output", "model": "HCT1G08_OUTN_50", "buffer": "HCT1G08_OUTN_50", "supply": "",
      "state": "A&B", "drives": true, "pair": "", "wrong": ""
    },
    "... 2 more"
  ],
  "supplies": [], "choices": {}, "pins": []
}
```

- `fits`: the numbers of the pins fit the part, and no pin disagrees with the file. `pins`: `[[number, signal], ...]` of the chip, when the user can choose its pins: the numbers do not fit,
  some pins do not agree, or the bench has `pins`. Then `rows` also has the supply pins.
- `rows[].pair`: the other pin of a differential pair. `rows[].wrong`: why KiSpice cannot use a setting of this pin.
- `choices`: for a `model` with more than one buffer, `[[buffer, text], ...]`. `supplies`: the nets that can supply a pin, when there is more than one.
- The parameters of the part are `td` (delay of the logic), `f_4` (frequency) and `d_4` (high part) of a clock on pin 4, and `vt_up` and `vt_down` of a Schmitt trigger.

## KiCad

- `GET /api/writeback`: the values that differ from the schematic, and the lock files. `problem` is not empty when KiSpice cannot write the value.
- `POST /api/writeback {"refs": ["R4"]}` writes the values into the schematic after a backup: `{"changes", "backup", "files"}`.
- `POST /api/kicad/select {"refs": [], "nets": [], "pads": ["U1.3"]}` selects items in the PCB editor (422 without a link).

```json
{
  "changes": [
    {
      "ref": "R4", "kind": "R", "number": 68000.0, "old": "100k", "new": "68k",
      "file": "/home/me/sensor-board/sensor-board.kicad_sch", "uuids": ["23270628-b528-56bc-8543-e076d05d8ef6"], "also": [],
      "problem": ""
    }
  ],
  "locks": []
}
```

## Report

Builds a cleaned problem report. Home, project and other absolute paths, user name, host name and server token are replaced before the answer is returned.

- `GET /api/report?files=0&models=0`: returns `{"files": [{"name": "report.txt", "text": "..."}, ...]}`.
- `GET /api/report/zip?files=0&models=0`: returns the same files as a zip file (`application/zip`).

Query options: `files` (`1`, `true`, `yes` or `on` includes schematic, board and project files, with model text and embedded files removed unless `models` is set) and `models` (includes third-party model text in the report, with a note in `report.txt` and `deck.cir` that the licence of the maker may not permit publishing).

## Remove

- `GET /api/remove` changes nothing and returns what the removal of KiSpice would do: `remove` and `change` (`[{"path", ...}]`), `goes` (`[{"path", "note"}]`, a short form of `remove` for a person), `stays` (`[{"path", "kind", "project", "reason"}]`), `projects` with the files that the user can choose to delete, `notes`, `kicad_running` and `has_plugin`.
- `POST /api/remove {"delete": []}` starts the removal and returns `{"url": "http://127.0.0.1:PORT/TOKEN/"}`, the page that shows its state. Then the server stops. `delete` can hold `"bench"`, `"backups"` and `"models"`: these files of the user go too. While KiCad is open and KiSpice is installed as its plugin, the removal waits, up to 30 minutes, and deletes nothing.

## Events

`POST /api/quit` stops the server and closes the session.

`GET /api/events` is a stream of server-sent events.

| Event | Data | Do |
|---|---|---|
| hello | rev, version, instance | read the state if the page has the same server ID; otherwise show that KiSpice has ended |
| state | rev, circuit | read the state again |
| design | rev | the schematic changed: read the state and the sheets again |
| board | | the PCB changed: read it again |
| op | rev, ok | read the operating point again |
| job | a job without result | show the progress; status `done`, `failed` or `stopped` ends it |
| run | id | read the runs again |
| checks | | read the checks again |
| note | level, text, time | show a message |
| link | status (off, missing, other, on), text | show the state of the KiCad link |
| select | refs, pads, nets | the user selected something in the PCB editor: show it |
| closed | | the server ended |
