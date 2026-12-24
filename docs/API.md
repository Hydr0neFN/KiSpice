# HTTP API of KiSpice

The page of KiSpice talks to a small server on 127.0.0.1. `kispice open PROJECT --no-browser` prints its address. All samples here come from the
example project `examples/sensor-board`. A text such as `"... 78 more"` marks a list that is cut in this document.

## Access

- `GET /?token=TOKEN` sets the cookie `kispice_PORT` and goes to `/`. A script can send the header `X-KiSpice-Token` instead.
- The server refuses other `Host` and `Origin` headers. `POST` and `PUT` need `Content-Type: application/json`.
- An error is `{"error": "text for the user", "parts": ["U1"]}` with status 400, 401, 403, 404, 409, 413, 415, 422 or 500. `parts` holds the parts that ngspice names.
  `"rerun": true` (422) tells that the run did not save this current: put the expression into `bench.probes` and run again.
- Static files come from `kispice/web/`. The content policy permits scripts from the server only: no inline script, no `eval`, no other host.

## Words

- **Bench**: all settings of the user (supplies, loads, part models, probes, checks). It is one JSON object and one file, `NAME.kispice.json`.
- **Path** of a value: `temperature`, a variable (`K`), `PSU1.volts`, `R1` (the main value of the part) or `U2.GBW`.
- **Expression**: `V(net)`, `V(net1,net2)`, `I(R1)`, `I(U1.4)` (positive = into the pin), `P(R1)`, `I(PSU1)`, numbers, `+ - * / ^`, variables and the functions
  of `/api/info`. A measurement gives one number: `max(V(/OUT))`, `pp(V(/OUT))`, `bw(V(/OUT))`, `at(V(/OUT), 1m)`.
- **Numbers** in requests can be numbers or texts such as `"4.7k"`, `"100n"`, `"1M"` (mega) or `"{2*K}"`.
- **Job**: work in the background. A request that starts one returns the job at once. Follow it with the event `job` or with `GET /api/jobs/ID`.

## Reading

### GET /api/info
What the bench can hold, with the default values.
```json
{"version": "0.1.0", "sources": {"psu": {"volts": 5.0, "limit": 1.0, "rout": 0.01, "ramp": 0.0}, "battery": {"volts": 3.7, "rout": 0.1}, "generator": {"shape": "sine", "offset": 0.0, "amplitude": 1.0, "frequency": 1000.0, "phase": 0.0, "duty": 0.5, "edge": 0.0, "delay": 0.0, "rout": 50.0, "points": [], "file": ""}}, "loads": {"r": {"ohms": 100.0}, "cc": {"amps": 0.1}, "step": {"low": 0.0, "high": 0.1, "delay": 0.001, "width": 0.001, "period": 0.0, "edge": 1e-06}}, "instruments": {"dmm": "Multimeter, 10 Mohm", "scope10": "Oscilloscope with x10 probe, 10 Mohm and 12 pF", "scope1": "Oscilloscope with x1 probe, 1 Mohm and 100 pF"}, "shapes": ["dc", "sine", "square", "triangle", "pwl", "csv"], "analyses": {"op": {}, "tran": {"stop": 0.01, "step": null, "start": 0.0, "max_step": null, "uic": false}, "ac": {"start": 10.0, "stop": 1000000.0, "points": 20, "source": ""}, "dc": {"source": "", "start": 0.0, "stop": 5.0, "step": 0.05}}, "presets": ["fast", "normal", "precise"], "functions": ["abs", "at", "atan", "avg", "bw", "cos", "cross", "db", "deriv", "down", "duty", "exp", "fall", "first", "freq", "im", "integ", "last", "ln", "log10", "mag", "max", "min", "overshoot", "period", "phase", "pm", "pp", "re", "rise", "rms", "settle", "sin", "sqrt", "tan", "tanh", "thd", "unity", "up", "xmax", "... 1 more"], "analysis_title": "Operating point"}
```

### GET /api/state
The design, the bench and the models. `rev` counts the changes of the bench. `circuit` is the `rev` of the last change that has an effect on the
simulation: a run with an older `circuit` is out of date. `new` is true until the user changes something. `suggested` is the number of supplies that
`POST /api/supplies` can add. `unpowered` lists supply nets that nothing drives: `{"net", "pins", "volts", "modelled"}`.
```json
{"rev": 1, "circuit": 1, "name": "sensor-board", "file": "/home/me/sensor-board/sensor-board.kicad_sch", "folder": "/home/me/sensor-board", "bench_file": "sensor-board.kispice.json", "kicad": "10.0.8", "ltspice": "/home/me/LTspice/lib", "link": {"status": "off", "text": ""}, "pages": [{"index": 0, "name": "/", "path": "/ae498968-264d-5fd7-9bf9-f3f666c88919", "number": "1", "file": "sensor-board.kicad_sch", "parts": 41}], "board": true, "ground": "GND", "grounds": ["GND"], "bench": {"kispice": 1, "ground": null, "temperature": 27.0, "sources": [{"volts": 12.0, "limit": 1.0, "rout": 0.01, "ramp": 0.0, "id": "PSU1", "type": "psu", "plus": "/VIN", "minus": "", "on": true, "auto": true}], "loads": [], "instruments": [], "parts": {}, "models": [], "vars": [], "analysis": {"type": "op"}, "probes": [], "checks": [], "readings": {}, "options": {"preset": "normal", "fit_dnp": false}}, "new": true, "vars": {}, "tunables": [{"path": "temperature", "label": "Temperature", "raw": 27.0, "value": 27.0, "unit": "degC", "low": -40.0, "high": 125.0, "log": false}, {"path": "PSU1.volts", "label": "PSU1 volts", "raw": 12.0, "value": 12.0, "unit": "V", "low": 0.0, "high": 18.0, "log": false}, "... 3 more"], "parts": [{"ref": "C1", "value": "47uF 25V", "part": "C_Polarized", "lib": "Device", "description": "Polarized capacitor", "footprint": "Capacitor_SMD:CP_Elec_6.3x5.8", "sheet": "/", "kind": "C", "origin": "ideal", "title": "Capacitor 47uF 25V", "notes": [], "issue": "", "states": [], "state": "", "open": false, "limits": {"tolerance": 0.1, "volts": 25.0}, "mapping": null, "two_pin": true, "entry": {}, "rule": false, "pins": [{"num": "1", "name": "", "type": "passive", "net": "+12V"}, {"num": "2", "name": "", "type": "passive", "net": "GND"}], "params": [{"name": "C", "path": "C1.C", "raw": 4.7e-05, "value": 4.7e-05, "unit": "F", "low": 4.7e-06, "high": 0.00047, "log": true, "label": "Capacitor", "set": false}, {"name": "ESR", "path": "C1.ESR", "raw": 0.0, "value": 0.0, "unit": "ohm", "low": 0.0, "high": 1.0, "log": false, "label": "Series resistance", "set": false}]}, {"ref": "C2", "value": "100nF", "part": "C", "lib": "Device", "description": "Unpolarized capacitor", "footprint": "Capacitor_SMD:C_0805_2012Metric", "sheet": "/", "kind": "C", "origin": "ideal", "title": "Capacitor 100nF", "notes": [], "issue": "", "states": [], "state": "", "open": false, "limits": {"tolerance": 0.1}, "mapping": null, "two_pin": true, "entry": {}, "rule": false, "pins": [{"num": "1", "name": "", "type": "passive", "net": "+12V"}, {"num": "2", "name": "", "type": "passive", "net": "GND"}], "params": [{"name": "C", "path": "C2.C", "raw": 1e-07, "value": 1e-07, "unit": "F", "low": 1e-08, "high": 1e-06, "log": true, "label": "Capacitor", "set": false}, {"name": "ESR", "path": "C2.ESR", "raw": 0.0, "value": 0.0, "unit": "ohm", "low": 0.0, "high": 1.0, "log": false, "label": "Series resistance", "set": false}]}, "... 39 more"], "unpowered": [], "suggested": 0, "notes": [], "messages": [], "undo": 0, "redo": 0, "runs": [], "jobs": [], "checks": []}

suggested/unpowered [] 0
```

- `tunables`: the values of the sliders for the temperature, the variables, the sources and the loads. `raw` is the text of the user, `value` the number.
- `parts[].origin`: `ideal` (R, L, C), `generic` (typical numbers of KiSpice), `vendor`/`schematic` (model of the schematic), `file`, `ltspice`, `spice`, `open`, `stub`.
- `parts[].issue`: a problem that the user must solve. `states`/`state`: for switches and jumpers. `params`: the values to tune, `set` is true when the bench holds an own value.
  `first`: the pin where the current of `I(REF)` goes in.
- `parts[].mapping`: only for model files: `{"pins": names of the model pins, "rows": [[KiCad pin numbers], ...] one row for each instance, "guess": true}`.

### GET /api/op
The operating point. A voltage is `null` for a floating net (no DC path) and for a net that depends on one: show "floating", never 0 V.
```json
{"rev": 2, "ok": true, "error": "", "parts": [], "log": [], "attempt": "", "stress": [], "running": false, "preflight": [], "voltages": {"+5V": 4.9998916056209, "+12V": 11.769111478305675, "/ALARM": 0.019926297605178025, "...": "17 more"}, "currents": {"C1.1": 1.1769111478305674e-11, "C1.2": -1.1769111478305674e-11, "C2.1": 1.1769111478305674e-11, "...": "68 more"}, "powers": {"C1": 1.3851198498878638e-10, "C2": 1.3851198498878638e-10, "C3": 2.499891606795834e-11, "...": "25 more"}, "supplies": {"PSU1": {"volts": 11.999919783222849, "amps": 0.010034719877233148, "watts": 0.12041583357390961}, "SIG1": {"volts": 0.19999999989, "amps": 2.0000002211018933e-12, "watts": 4.0000004400037863e-13}}, "floating": [], "warnings": []}
```

- `preflight`: `[{"level": "error|warning|info", "code", "text", "refs", "nets"}]`. `stress`: `[{"ref", "what", "value", "limit", "unit", "level", "text"}]`.
- `ok` false: `error`, `parts` and `log` tell why. `attempt` is not empty when only a more robust setting solved the circuit.

### GET /api/sheet/N and GET /api/sheet/N/svg
Click targets of a schematic sheet, and its picture. All positions are in mm, and `view` ([x, y, width, height]) is the view box of the picture. A wire is `[x1, y1, x2, y2, net]`. A symbol box is `[x1, y1, x2, y2]`.
```json
{"index": 0, "name": "/", "path": "/ae498968-264d-5fd7-9bf9-f3f666c88919", "view": [0.0, 0.0, "... 2 more"], "symbols": [{"ref": "J1", "unit": 1, "box": [21.59, 36.83, "... 2 more"], "value": "12V IN", "power": false, "dnp": false}, {"ref": "F1", "unit": 1, "box": [36.83, 37.338, "... 2 more"], "value": "1A", "power": false, "dnp": false}, "... 71 more"], "pins": [{"ref": "J1", "num": "1", "name": "Pin_1", "x": 27.94, "y": 38.1, "net": "/VIN", "hidden": false}, {"ref": "J1", "num": "2", "name": "Pin_2", "x": 27.94, "y": 40.64, "net": "GND", "hidden": false}, "... 110 more"], "wires": [[27.94, 38.1, "... 3 more"], [27.94, 40.64, "... 3 more"], "... 103 more"], "labels": [{"kind": "local", "text": "VIN", "x": 30.48, "y": 38.1, "net": "/VIN"}, {"kind": "local", "text": "SENSE_IN", "x": 33.02, "y": 88.9, "net": "/SENSE_IN"}, "... 7 more"], "junctions": [[31.75, 50.8], [48.26, 152.4], "... 23 more"], "texts": [[96.28, 140.34, 98.96, 141.86], "... 205 more"]}
```

### GET /api/board
The PCB in mm (404 when the project has no board). `nets` is a list of names; the other lists hold an index into it, or -1.
`tracks`: `[layer, net, width, x1, y1, x2, y2]`. `arcs`: `[layer, net, width, points]`. `vias`: `[net, x, y, diameter, drill]`. `zones`: `[layer, net, polygon points]`. `edges`: lists of points. `silk`: `[layer, width, points]`.
`pads`: `side` is `F`, `B` or `*`; `rot` in degrees. `zones_cut` is true when large zones were left out.
```json
{"file": "sensor-board.kicad_pcb", "bbox": [0.0, 0.0, "... 2 more"], "layers": ["F.Cu", "B.Cu"], "nets": ["+5V", "/VTH", "... 18 more"], "tracks": [["F.Cu", 0, "... 5 more"], ["F.Cu", 0, "... 5 more"], "... 118 more"], "arcs": [], "vias": [[17, 15.2, "... 3 more"], [17, 21.8, "... 3 more"], "... 24 more"], "pads": [{"ref": "RV1", "num": "1", "net": 0, "x": 15.5, "y": 33.0, "w": 1.44, "h": 1.44, "rot": 0.0, "shape": "circle", "side": "*", "drill": [0.8]}, {"ref": "RV1", "num": "2", "net": 1, "x": 12.96, "y": 33.0, "w": 1.44, "h": 1.44, "rot": 0.0, "shape": "circle", "side": "*", "drill": [0.8]}, "... 86 more"], "zones": [["F.Cu", 2, "... 1 more"], ["F.Cu", 2, "... 1 more"], "... 1 more"], "edges": [[[0.0, 2.5], [0.048, 2.012], "... 7 more"], [[0.0, 37.5], [0.0, 2.5]], "... 6 more"], "silk": [["F.SilkS", 0.12, "... 1 more"], ["F.SilkS", 0.12, "... 1 more"], "... 110 more"], "footprints": [{"ref": "RV1", "x": 15.5, "y": 33.0, "side": "F", "box": [9.82, 32.4, "... 2 more"]}, {"ref": "H4", "x": 56.5, "y": 36.5, "side": "F", "box": [55.9, 35.9, "... 2 more"]}, "... 39 more"], "zones_cut": false}
```

### GET /api/runs
Finished runs, newest last. A sweep and a Monte Carlo study have many `steps`.
```json
[{"id": 5, "kind": "run", "title": "Transient, 50 ms", "analysis": {"type": "tran", "stop": "50m", "step": null, "start": 0.0, "max_step": null, "uic": false}, "circuit": 2, "path": "", "log": false, "live": false, "pinned": false, "created": 1798076424.518206, "stats": [], "attempt": "", "warnings": [], "seconds": 0.232, "steps": [{"label": "", "changes": {}, "ok": true, "error": "", "values": []}]}]
```

### GET /api/trace?run=ID&expr=EXPR&from=X&to=X&n=POINTS
A trace for drawing. The server keeps the minimum and the maximum of each pixel column, so peaks stay visible. `log` tells that the x axis is logarithmic.
```json
{"run": 5, "expr": "V(/OUT)", "axis": "time", "unit": "V", "log": false, "steps": [{"label": "", "error": "", "x": [0.0, 5e-07, 1e-06, 2e-06, "... 824 more"], "y": [2.20002, 2.20002, 2.20002, 2.20002, "... 824 more"]}]}
```

An AC trace has `complex: true`: `y` is in dB over `x`, and `phase` is in degrees over `px`.
```json
{"run": 16, "expr": "V(/OUT)", "axis": "frequency", "unit": "V", "log": true, "steps": [{"label": "", "error": "", "x": [10.0, 11.22018454, 12.58925412, "... 78 more"], "y": [15.1, 15.0955, 15.09, "... 78 more"], "px": [10.0, 11.22018454, 12.58925412, "... 78 more"], "phase": [-4.33715, -4.86498, -5.45664, "... 78 more"]}], "complex": true}
```

### GET /api/measure?run=ID&expr=EXPR&from=X&to=X
Usual measurements of a trace, for all points or between two cursors.
```json
{"run": 5, "expr": "V(/OUT)", "names": ["max", "min", "pp", "avg", "rms", "freq", "duty", "rise", "fall", "overshoot", "settle"], "units": {"max": "V", "min": "V", "pp": "V", "avg": "V", "rms": "V", "freq": "Hz", "duty": "", "rise": "s", "fall": "s", "overshoot": "", "settle": "s"}, "rows": [{"label": "", "error": "", "values": {"max": 2.6739460244719946, "min": 1.7347056877315, "pp": 0.9392403367404947, "avg": 2.206109666343367, "rms": 2.2305584827505456, "freq": 98.09079458082635, "duty": 0.5067114113016314, "rise": null, "fall": 0.0008698796081366032, "overshoot": 0.5695565733570773, "settle": 0.0499819089275684}}]}
```

### GET /api/at?run=ID&x=X&x=X&expr=EXPR&expr=EXPR
The value of each trace at each `x`, between two points when needed, for each step. `null` for a place outside the axis. An AC trace gives dB in `y`, and `phase` in degrees.
```json
[{"expr": "V(/OUT)", "steps": [{"label": "", "error": "", "y": [1.9001, 2.5563]}]}]
```

### POST /api/values {"run": ID, "exprs": [...]}
One number for each expression and step.
```json
[{"expr": "max(V(/OUT))", "unit": "V", "values": [2.6739460244719946], "error": ""}, {"expr": "pp(V(/OUT))", "unit": "V", "values": [0.9392403367404947], "error": ""}]
```

### Others
- `GET /api/csv?run=ID&expr=A&expr=B`: all points as CSV. `GET /api/deck`: the circuit for ngspice. `GET /api/jobs/ID`: a job with `result` and `log`.
- `GET /api/explain?expr=EXPR`: the `unit` of a measurement, the parts that have an effect on it (`refs`), and those that are only typical (`assumes: [{"ref", "why"}]`). A wrong expression gives status 422.

## Changing the bench

- `PUT /api/bench {"rev": REV, "bench": {...}}` replaces the bench and returns the new state. 409: another change came first, so read the state again.
- `POST /api/set {"changes": {"R4": "47k", "PSU1.volts": 9}}` sets values; `null` puts a part back to the value of the schematic. Returns `{"rev", "circuit"}`.
- `POST /api/part {"ref": "U1", "changes": {...}, "everywhere": false}`: `changes` holds `model`, `state`, `params`, `tolerance` and `accept` (`null` deletes). `"accept": true` tells that the user trusts
  the model: checks then pass with it. `everywhere` uses the
  model for all parts with the same value. In `/api/state`, `entry` holds the settings of a part with the settings of such a rule, and `rule` is true when a rule gives one of them. A model is `{"type": "ltspice", "name": "LT1001"}`, `{"type": "file", "path": "...", "name": "..."}`,
  `{"type": "spice", "text": "..."}`, `{"type": "open"}`, `{"type": "short"}` or `{"type": "stub", "amps": 0.02}`; `pins` can hold the pin table (rows of KiCad pin numbers).
- `POST /api/undo`, `POST /api/redo`, `POST /api/supplies` (add the suggested supplies).

A bench with all kinds of entries:
```json
{"kispice": 1, "ground": null, "temperature": 27.0, "sources": [{"volts": 12.0, "limit": 1.0, "rout": 0.01, "ramp": 0.0, "id": "PSU1", "type": "psu", "plus": "/VIN", "minus": "", "on": true, "auto": true}, {"id": "SIG1", "type": "generator", "plus": "/SENSE_IN", "shape": "sine", "offset": 0.2, "amplitude": 0.05, "frequency": 100, "phase": 0.0, "duty": 0.5, "edge": 0.0, "delay": 0.0, "rout": 50.0, "points": [], "file": "", "on": true, "minus": ""}], "loads": [], "instruments": [], "parts": {}, "models": [], "vars": [], "analysis": {"type": "tran", "stop": "50m", "step": null, "start": 0.0, "max_step": null, "uic": false}, "probes": ["V(/SENSE_IN)", "V(/OUT)"], "checks": [{"name": "5 V rail", "expr": "V(+5V)", "min": 4.8, "max": 5.2}, {"name": "Output swing", "expr": "pp(V(/OUT))", "min": 0.8, "max": 1.2}], "readings": {}, "options": {"preset": "normal", "fit_dnp": false}}
```

Other entries: a load `{"id": "LOAD1", "type": "r|cc|step", "plus": NET, "minus": "", "on": true, ...}`, an instrument `{"id": "DMM1", "type": "dmm|scope10|scope1", "plus": NET, "minus": ""}`,
a variable `{"name": "K", "value": 2, "low": 1, "high": 10, "label": "", "unit": ""}`, a reading of the real board `"readings": {"V(+5V)": 4.98}`. An empty `minus` is the ground net.

## Work

Each request returns a job. The samples show `GET /api/jobs/ID` after the end.

### POST /api/op, POST /api/run {"analysis": {...}, "live": true}
Without `analysis` the run uses the analysis of the bench. A live run replaces the live run before it: use it while a slider moves.
```json
{"id": "run4", "kind": "run", "title": "Transient, 50 ms", "status": "done", "done": 30.1, "total": 100.0, "text": "", "parts": [], "started": 1798076424.518145, "seconds": 0.236, "result": {"run": 5, "error": ""}, "log": []}
```

### POST /api/sweep {"path", "low", "high", "count", "log", "series": "E12|E24|E96"} or {"path", "values": [...]}
```json
{"id": "study8", "kind": "study", "title": "Transient, 50 ms, R4 = 10k to 100k", "status": "done", "done": 3, "total": 3, "text": "", "parts": [], "started": 1798076425.599843, "seconds": 0.29, "result": {"run": 9, "failed": 0}, "log": []}
```

### POST /api/montecarlo {"exprs": [...], "count", "seed", "gauss"}
The run in the result holds the value of each step: `steps[].values` in the order of `exprs`.
```json
{"id": "study11", "kind": "study", "title": "Monte Carlo, 8 runs, Transient, 50 ms", "status": "done", "done": 8, "total": 8, "text": "", "parts": [], "started": 1798076426.415387, "seconds": 0.206, "result": {"run": 12, "failed": 0, "stats": [{"count": 8, "mean": 1.384672840094364, "sigma": 0.024981215881888306, "low": 1.3458767646721308, "high": 1.4113987587247496, "p05": 1.3470565264985757, "p95": 1.4110042209140885, "expr": "max(V(/OUT))", "failed": 0, "problem": "", "unit": "V"}], "varied": ["C1.C", "C2.C", "... 11 more"], "fixed": [], "seed": 1}, "log": []}
```

### POST /api/sensitivity {"expr"}
The effect of each tolerance on a measurement, largest first.
```json
{"id": "study10", "kind": "study", "title": "Sensitivity of max(V(/OUT))", "status": "done", "done": 14, "total": 14, "text": "", "parts": [], "started": 1798076425.945654, "seconds": 0.414, "result": {"expr": "max(V(/OUT))", "nominal": 1.3856289084569449, "rows": [{"path": "U2.Vos", "nominal": 0.0, "spread": 0.0045, "relative": false, "effect": 0.02980318058551923, "error": ""}, {"path": "R4.R", "nominal": 47000.0, "spread": 0.01, "relative": true, "effect": 0.011424841448688383, "error": ""}, "... 11 more"], "fixed": [], "rss": 0.03434685946347053, "linear": 0.05906939851413773, "worst": [1.3269730011154643, 1.4456695997708138], "unit": "V", "analysis": "Transient, 50 ms"}, "log": []}
```

### POST /api/solve {"path", "expr", "target", "low", "high"}
Finds the value that gives a target, and the nearest standard values.
```json
{"id": "study13", "kind": "study", "title": "R4 for max(V(/OUT)) = 2", "status": "done", "done": 0.0, "total": 0.0, "text": "", "parts": [], "started": 1798076426.652874, "seconds": 0.988, "result": {"path": "R4", "expr": "max(V(/OUT))", "target": 2.0, "value": 72275.72513073972, "result": 1.9999999776981774, "found": true, "range": [0.25452279207546596, 4.96466399770305], "standard": [{"series": "E12", "value": 68000.0, "result": 1.896076726711052}, {"series": "E24", "value": 75000.0, "result": 2.0662099236198097}, {"series": "E96", "value": 71500.0, "result": 1.9811467130374583}], "tried": [[470.0, 0.25452279207546596], [1012.5843, 0.2677106112804824], [2181.54675, 0.29612253981534514], "... 28 more"], "unit": "V", "analysis": "Transient, 50 ms"}, "log": []}
```

### POST /api/checks, GET /api/checks
`status` is `pass`, `fail`, `unverified` (in range, but it depends on typical models), `error` or `new`. `stale` is true when the bench changed after the check.
```json
[{"name": "5 V rail", "expr": "V(+5V)", "value": null, "min": 4.8, "max": 5.2, "status": "error", "text": "the expression gives a trace. Use max(), min(), avg(), at() or last() to get one number", "assumes": [], "analysis": "Transient, 50 ms", "circuit": 2, "stale": false}, {"name": "Output swing", "expr": "pp(V(/OUT))", "value": 0.9392403367404947, "min": 0.8, "max": 1.2, "status": "unverified", "text": "in range, but it depends on D1 (typical numbers), U1 (typical numbers), U2 (typical numbers)", "assumes": [{"ref": "D1", "why": "typical numbers"}, {"ref": "U1", "why": "typical numbers"}, {"ref": "U2", "why": "typical numbers"}], "analysis": "Transient, 50 ms", "circuit": 2, "stale": false}]
```

### GET /api/debug/bringup
The list for the first power-on: where to put the probe and what to expect.
```json
[{"expr": "V(/SENSE_IN)", "net": "/SENSE_IN", "group": "Supplies", "pad": "J2.2", "pads": ["J2.2", "R2.1"], "volts": 0.19999999989, "tolerance": 0.02, "floating": false, "unsure": [], "reading": null}, {"expr": "V(/VIN)", "net": "/VIN", "group": "Supplies", "pad": "J1.1", "pads": ["J1.1", "F1.1"], "volts": 11.999919783222849, "tolerance": 0.11999919783222848, "floating": false, "unsure": [], "reading": null}, "... 16 more"]
```

### POST /api/debug/find {"seconds": 60}
Compares `bench.readings` with all single faults. `next` tells where to measure next: `{"expr", "net", "pad", "pads", "gain", "splits": [{"low", "high", "count", "faults"}]}`.
`status` is `empty`, `healthy`, `found` or `unexplained`.
```json
{"id": "find14", "kind": "find", "title": "Fault finder", "status": "done", "done": 88, "total": 88, "text": "", "parts": [], "started": 1798076427.676745, "seconds": 1.379, "result": {"readings": [{"expr": "V(+5V)", "value": 5.0, "expected": 4.9998916056104035, "tolerance": 0.1500203124871395, "loading": 0.10002139643103547, "status": "ok", "text": ""}, {"expr": "V(/AMP_OUT)", "value": 0.2, "expected": 1.1400390626742951, "tolerance": 0.06506797741239921, "loading": 0.04506797741239921, "status": "off", "text": "200 mV instead of 1.14 V"}, "... 1 more"], "searched": 88, "total": 88, "failed": [], "groups": [{"text": "R3 is open", "causes": ["R3 is open, missing or has a bad solder joint", "R4 is shorted"], "faults": ["open R3", "short /AMP_OUT Net-(U2A--)"], "refs": ["R3", "R4"], "pads": ["R3.1", "R3.2", "... 2 more"], "nets": ["GND", "Net-(U2A--)", "... 1 more"], "misses": 0, "score": 0.0, "fits": true, "predicted": {"V(+5V)": 4.999892005502779, "V(/AMP_OUT)": 0.2000116685770938, "V(/OUT)": 0.20002323999571367}}], "next": [], "coverage": null, "status": "found", "text": "The fault is one of these. A DC measurement cannot tell them apart.", "floating": []}, "log": []}
```

### Stop a job
`DELETE /api/jobs/ID`.

## Model files

- `GET /api/models/search?q=TEXT`: the LTspice library of the user. `status` is `text` (usable), `encrypted` or `binary` (only LTspice can run it).
```json
[{"name": "LT1001", "kind": "subckt", "mtype": "", "status": "text", "file": "LTC.lib", "symbol": true, "pins": ["1", "2", "... 3 more"], "description": "Precision Operational Amplifier"}]
```

- `GET /api/models/files`: files that the user added: `[{"file", "path", "models": [{"name", "kind", "mtype", "pins"}]}]`.
- `POST /api/upload {"name": "opa.lib", "data": BASE64}`: add a model file to the project. The answer is one entry of that list.
- `POST /api/models/symbol {"name": "LT1001"}` or `{"file": PATH, "name": ""}`: make a KiCad symbol. Answer: `{"symbol": "KiSpice:LT1001", "pins", "files", "notes", "new_library"}`.

## KiCad

- `GET /api/writeback`: values that differ from the schematic, and lock files. `problem` is not empty when KiSpice cannot write the value.
```json
{"changes": [{"ref": "R4", "kind": "R", "number": 47000.0, "old": "100k", "new": "47k", "file": "/home/me/sensor-board/sensor-board.kicad_sch", "uuids": ["23270628-b528-56bc-8543-e076d05d8ef6"], "also": [], "problem": ""}], "locks": []}
```

- `POST /api/writeback {"refs": ["R4"]}` writes the values into the schematic after a backup: `{"changes", "backup", "files"}`.
- `POST /api/kicad/select {"refs": [], "nets": [], "pads": ["U1.3"]}` selects items in the PCB editor (422 without a link).

## Runs

`POST /api/runs/ID {"pinned": true, "title": "before"}`, `DELETE /api/runs/ID`. Pinned runs stay when old runs are deleted.

## Events

`GET /api/events` is a server-sent event stream.

| Event | Data | Do |
|---|---|---|
| hello | rev, version | read the state |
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
