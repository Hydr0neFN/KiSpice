# How KiSpice works

KiSpice reads a normal KiCad project, adds the bench of the user (supplies, loads, probes) and simulates both with the ngspice library that KiCad installs.
It needs Python 3.9 or later and no other package. The user interface is a web page that a small server on 127.0.0.1 delivers.

```mermaid
flowchart TD
  sch[".kicad_sch, .kicad_pcb"] -->|kicad-cli, own readers| project["Project: design, sheets, board"]
  lib["LTspice library, model files"] -->|translate| models
  project --> models["A model for each part"]
  bench["NAME.kispice.json: the bench"] --> deck
  models --> deck["Deck for ngspice"]
  deck -->|safety.py| worker["Worker process with libngspice"]
  worker --> result["Result with KiCad names"]
  result --> studies["Checks, studies, fault finder"]
  result --> session["Session"]
  studies --> session
  session --> server["Server, HTTP API"] --> page["Page"]
```

## Packages

| Package | Module | Content |
|---|---|---|
| `kispice` | `__main__.py` | the command line |
| | `log.py` | the last log lines, error codes and recent ngspice output |
| | `project.py` | one project with its design, board, models and bench |
| | `bench.py` | the bench file: defaults, tests, changes |
| | `values.py`, `expr.py` | numbers with units, part values, E-series; expressions and measurements |
| | `safety.py` | the gate for each line, command and file that ngspice gets |
| | `api.py`, `terminal.py` | what the features share: reading a request; arguments, tables and exit codes of the commands |
| | `remove.py` | remove KiSpice from the computer; one file that also runs alone, without the package |
| | `install.py` | put the button in KiCad, update and repair it: `kispice install`, KiSpice-Setup.exe and `installer/install.sh` |
| | `session.py`, `report.py`, `server.py`, `web/` | an open project with its jobs and results; the problem report; the [HTTP API](API.md); the [page](PAGE.md) |
| `kispice.features` | `studies.py`, `faults.py`, `heat.py`, `heat_reach.py`, `heat_compare.py`, `heat_report.py`, `report.py` | one module for each feature: its part of the HTTP API, its commands and what it keeps for a session |
| | `spectrum.py`, `noise.py`, `loop.py`, `balance.py` | spectrum, noise, loop gain and power balance routes and commands |
| | `emi.py` | magnetic near-field routes, session state and command |
| `kispice.kicad` | `cli.py` | find KiCad, run kicad-cli, keep its exports |
| | `network.py` | refuse a project that leads kicad-cli to a file on another computer (Windows) |
| | `sexpr.py`, `design.py`, `schematic.py`, `board.py` | the KiCad files: parts and nets, click targets, copper |
| | `spicefile.py` | the parts with `Sim.*` fields, from the SPICE netlist of KiCad |
| | `writeback.py`, `link.py`, `revision.py` | write values into the schematic; talk to the PCB editor; export a project folder from a git revision |
| `kispice.ltspice` | `library.py`, `database.py`, `translate.py` | find and read LTspice models (and unpack `LTspiceLib.db`); [translate them to ngspice](LTSPICE.md) |
| | `schematic.py` | read an LTspice schematic (`.asc`) |
| | `symgen.py` | make a KiCad symbol from a model |
| `kispice.parts` | `choose.py` | choose a model for each part |
| | `model.py`, `discrete.py`, `ics.py` | the generic models: passives, diodes, transistors, amplifiers, regulators |
| | `partdb.py` | typical data of common parts, see [the sources](PART-DATA.md) |
| | `attach.py` | connect a model file to the pins of a part |
| | `touchstone.py`, `rational.py` | read [S-parameter files](TOUCHSTONE.md); vector fitting: make a circuit from the numbers |
| | `ibis.py`, `buffers.py`, `chip.py` | read [IBIS files](IBIS.md); the circuit of one buffer; the circuit of a chip with its package, supplies and logic |
| | `imported.py` | the parts and texts of an LTspice schematic that KiCad imported |
| `kispice.ngspice` | `deck.py` | write the circuit for ngspice |
| | `engine.py`, `worker.py` | start the worker processes and read their results |
| `kispice.sim` | `analysis.py` | run an analysis, and test its result |
| | `studies.py` | sweep, sensitivity, Monte Carlo, goal seek |
| | `spectrum.py` | FFT spectrum of a transient trace |
| | `noise.py` | noise analysis and per-part RMS shares |
| | `loop.py` | Tian loop gain and stability margins |
| | `balance.py` | power balance, losses and efficiency |
| | `checks.py` | problems before a run, limits after it, parts under stress |
| | `faults.py` | the list for the first power-on, and the fault finder |
| | `heat.py`, `heat_reach.py` | the [temperature](HEAT.md) of each part: power, way of the heat, the loop between circuit and heat; highest ambient and furthest tunable value |
| | `cooling.py` | [cooling](HEAT.md#cooling) of the heat study: heatsink, moving air, cold plate, closed box |
| | `heat_shares.py` | who heats whom: break the rise of the hottest parts into per-part and copper-loss shares |
| | `heat_checks.py` | temperature limits as checks of the bench, with derating margin |
| | `heat_compare.py` | compare the temperatures of two boards |
| | `emi.py` | magnetic field map of the board from simulated currents |
| | `emi_compare.py` | compare two magnetic field maps and convert A/m to dBuA/m |
| `kispice.emi` | `field.py`, `sheet.py`, `area.py`, `spectrum.py`, `loops.py` | Biot-Savart near field, thin conductive sheet FFT solver, FFT field map, exact piecewise-linear phasors, hot switching loops |
| `kispice.layout` | `gaps.py`, `currents.py`, `planes.py` | places where a track crosses a gap in its reference plane; signed currents and closed 3D segments for the magnetic field; copper reference plane coverage and board outline area |
| `kispice.thermal` | `raster.py`, `grid.py` | the copper of the board as a grid of thermal links |
| | `copper.py` | currents, voltage drop, resistance and Joule loss in the copper of a net |
| | `plane.py` | the filled copper of a net on one layer as nodes and links |
| | `graph.py` | the solver for a network of conductances with any shape |
| | `solve.py` | the solver for the temperature of each cell |
| | `data.py` | typical thermal resistances of the packages |
| | `picture.py` | the map as a PNG file |

The folder `plugin/` holds the button for KiCad: `open_kispice.py` asks KiCad for the open project and starts KiSpice. `python3 plugin/build.py` makes the package for
the Plugin and Content Manager.

The folder `installer/` holds what puts the button in KiCad without that window: `windows/kispice.nsi` with `windows/build.py` (KiSpice-Setup.exe) and `install.sh` (macOS, Linux).
Both only start `kispice/install.py` and `kispice/remove.py`. `.github/workflows/windows-setup.yml` builds KiSpice-Setup.exe and tests it with `scripts/windows_setup_check.ps1` on a clean
Windows with KiCad. A release carries the file that this workflow made and tested.

## Layers

A module imports only from its own layer and the layers above it in this table, and never in a circle. `tests/test_layers.py` reads this table and fails when a module breaks the rule or is not in it.

| Layer | Modules |
|---|---|
| numbers and text | `kispice`, `values`, `safety`, `expr`, `log`, `emi`, `emi.*`, `remove` |
| files | `install`, `kicad`, `kicad.cli`, `kicad.sexpr`, `kicad.design`, `kicad.schematic`, `kicad.board`, `kicad.link`, `kicad.network`, `kicad.revision`, `ltspice`, `ltspice.database`, `ltspice.library`, `ltspice.schematic` |
| models | `ltspice.translate`, `kicad.spicefile`, `parts`, `parts.*` |
| engines | `bench`, `ngspice`, `ngspice.*`, `thermal`, `thermal.*`, `layout`, `layout.*`, `layout.planes` |
| project | `project` |
| work on a project | `sim`, `sim.*`, `sim.heat_reach`, `sim.emi`, `sim.emi_compare`, `kicad.writeback`, `ltspice.symgen` |
| open project | `session`, `report` |
| features | `api`, `terminal`, `features`, `features.*`, `features.heat_reach`, `features.heat_report`, `features.emi` |
| server | `server` |
| command line | `__main__` |

### A new feature

1. The work on a project goes into `sim/`, without the server or the session.
2. One module in `features/` gives it its requests (`ROUTES`), its commands (`add_commands`) and, when it keeps results, a class for `session.part()`.
3. Put the name of the module into `FEATURES` in `features/__init__.py`. The server and the command line read this list.
4. For a tab on the page, add a line to `web/js/tabs.js` and write `web/js/NAME.js` with `init(root)`. [The page](PAGE.md) has the rules.

## Names and signs

- Net names are KiCad names. A pin is `REF.NUMBER`, for example `U1.3`.
- A current is positive into the pin. `I(R1)` flows from pin 1 to pin 2. `P(X)` is the power that the part X takes.
- Values are SI numbers. In a text, `M` is mega and `m` is milli: `"4.7k"`, `"100n"`, `"1M"`.
- Each model has an origin: `ideal` (R, L, C), `generic` (typical numbers of KiSpice), `kicad` (fields of the schematic), `file`, `ltspice`, `user` (SPICE text
  of the bench), `stub` (supply current only) or `open` (no model).

## A run

1. `choose.py` takes the model of the bench, the model of the schematic, or a generic model. An unknown IC stays open. KiSpice never invents one.
2. `deck.py` writes the circuit. Each net gets 1 Tohm to ground, and in a transient 0.1 pF (1 fF in a schematic of LTspice). A 0 V source at a pin measures its current.
3. `safety.py` tests each line. ngspice gets only the lines that passed.
4. A worker process runs the circuit. When it hangs or ends, only this process is lost.
5. When ngspice stops, the run starts again with more robust settings: `LADDER` and `TRAN_LADDER` in `analysis.py`. A result that needs more capacitance
   inside the models has a warning.

If the schematic SPICE export fails, no models from KiCad's SPICE export are loaded and KiSpice uses its own models where available.

The operating-point command prints part stress and solver diagnostics on stderr. With `--json` it records them in `stress`, `attempt` and `log`. A supply that takes current from the circuit is not in output current limit.

## When a file changes

An open project looks at its files once a second (`Session.check_files()`): the schematic, the PCB, the bench, and each other file that the circuit comes from (`Project.other_files()`),
such as model files, tables of a signal and `.asc` files. A change counts when two looks find the same file, so KiSpice does not read a file that another program still writes.
It reads the circuit again, names the file, and the older results are out of date. A missing file counts too, because it can come later.

## When a result is wrong

ngspice can give a number for a value that it does not know. KiSpice looks for these cases:

| Case | Test | Answer |
|---|---|---|
| A net floats | a second operating point with 1 pA into each net, and the small-signal response to this current when a net seems to float | no voltage, the word "floating", and the reason |
| ngspice lost the digits of a net | the 0 V sources must have 0 V (`misfit()`) | another run with a different pivot rule, or a warning |
| No operating point was found, only the end of a start-up | the currents of the capacitors must be 0 (`settled()`) | an error, or a warning for a transient |
| The model is only typical | the origin of each part that has an effect | the check says "unverified", not "pass" |

## Safety

A project of a stranger must not start a program. ngspice can do that from a circuit (`.control`, some models), so `safety.py` holds a list of the forms that
KiSpice knows, and refuses all others. On macOS and Linux the worker process also cannot start another process (except as root on Linux).
The server listens on 127.0.0.1 only, needs a token, and refuses other host names and pages.
By default, open tries ports 17431–17440 in order before using a free port, so a project reopened on the same origin can keep its theme and starred values.

On Windows, a file name such as `//server/share/a.lib` sends the login of the user to that server. `safety.refuse_network()` tests each name before KiSpice opens it. `kicad/network.py` tests, before the first run of kicad-cli,
each name that kicad-cli opens: the sheets, the model files and the files that they include, the drawing sheet and the symbol library tables. KiCad has many ways to write a name (variables, fields, escapes) and reads
text that it would never write, so the module permits only the usual forms of a name, and `read_tree()` only a file with the tokens that KiCad writes. All other forms are refused. The computer of a project that the user opened is permitted
(`safety.trust()`): never call that function with a name from a project. The test does not see a link in the project folder that leads to another computer. `KISPICE_NETWORK_FILES=1` switches it off.

PCB files larger than 64 MiB are refused before parsing; the advice to open and resave a board is for parse failures, not a file-size refusal.

## Files that KiSpice writes

| File | When |
|---|---|
| `NAME.kispice.json` | the bench, with each change |
| `kispice-models/` | model files that you add |
| `kispice.kicad_sym`, `sym-lib-table` | when you make a symbol |
| `NAME.kicad_sch` | only with "Write to the schematic": the text of the changed values, after a copy to `kispice-backups/` |
| the cache folder of the system | exports of KiCad, results, and `projects.json`: the projects that you opened, so that the removal can name your files. `kispice doctor` shows the place |

An unreadable cached XML netlist is regenerated once without deleting other exports.
On POSIX KiSpice uses an installed UTF-8 C locale for the KiCad child if its inherited locale is invalid or not UTF-8.

`remove.py` removes KiSpice again. A new place where KiSpice writes a file must also go into `remove.py`; `tests/remove_check.py` compares the computer before the install and after the removal.

## Tests

```
python3 tests/run.py     # each file in its own process; the tests with a simulation need KiCad
for f in tests/ui/*.mjs; do node $f; done   # the page in a real browser, needs puppeteer-core and Chrome
```

`tests/from_report.py REPORT.zip NAME` unpacks a cleaned problem report into `tests/reports/NAME/`. `tests/test_reports.py` runs each folder there (the operating point when project files are present, or the deck in ngspice).

## Limits

- KiSpice does not decrypt models, and does not ship models of LTspice or of a part maker.
- The circuit has no tracks: no resistance, no crosstalk, no fields.
- In a model file with sections (`.lib tt` ... `.endl`), the first section counts.
