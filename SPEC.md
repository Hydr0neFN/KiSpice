# KiSpice: specification (v0.1)

KiSpice is a virtual test bench for KiCad 9, 10 and 11. It opens a normal KiCad project, gives it power, and lets the user
measure it on the schematic or on the PCB. It uses the kicad-cli and the libngspice that KiCad already installs.

## 1. Goal and answer to the first question

- KiCad already simulates (built-in ngspice). It does not power a normal product schematic, it has no PCB probe, and it
  stops on many LTspice models. KiSpice fills these gaps. It does not replace the KiCad simulator.
- Owner goal: point-to-measure, virtual power, easy tuning of chosen variables, LTspice components (ICs included), PCB point debug.

## 2. Success criteria (each one is a test)

1. **Analytic truth.** RC, RLC, divider and op-amp circuits agree with the closed formula: DC 0.1 %, AC 1 %, transient 1 %.
2. **Connectivity.** For every demo project of KiCad 10, each pin that KiSpice draws has the net that kicad-cli reports, and no wire
   group touches two nets.
3. **Pin currents.** Currents into the pins of each part sum to zero (1 uA or 0.1 %). Supply power equals the sum of part power (1 %).
4. **LTspice.** Text subcircuits of an LTspice installation: count that load, and a sample that agrees with LTspice itself (2 % or 1 mV).
5. **Honest output.** Every part shows its model origin. A check that depends on a generic, stub or open part cannot report PASS
   unless the user accepts that part. Unknown ICs are open, never invented.
6. **Real board.** A real mixed-signal board (local only, not in the repo) opens, no part is lost, each value is parsed or flagged.
7. **Safe files.** Write-back changes only the chosen Value, makes a backup, and refuses when KiCad has the file open or the file changed.
8. **Seeded faults.** On the example board the fault finder has the real fault in its first group in at least 90 % of seeded faults
   that change a reading. If this test fails, the fault finder does not ship.

## 3. Scope

| Area | v0.1 | Later |
|---|---|---|
| A Probe | V, I, P, differential on schematic and PCB; DC values on both views; live selection from the PCB editor | IPC schematic link of KiCad 11 |
| B Power | PSU with current limit and ramp, battery, function generator, PWL and CSV, loads R / CC / step, meter and scope loading | battery chemistry |
| C Tune | sliders on parts, sources, temperature, shared variables; E-series; overlays; sweep; sensitivity ranking; Monte Carlo; write-back | goal seek, optimiser |
| D LTspice | .lib .sub .mod translation; library search in the user's LTspice; .asy to .kicad_sym; .asc read and simulated; report for encrypted files | .asc to .kicad_sch (KiCad does it) |
| E Models | value parser, passives, diode, LED, Zener, BJT, MOSFET, op-amp, comparator, LDO, switches, jumpers; attach a model from the UI | averaged converters |
| F PCB debug | expected voltage per pad and test point, meter reading, pass or fail, bring-up list, fault finder with "measure this next" | |
| G Checks | assertions, exit code, JUnit | |
| H | stress flags (resistor power, capacitor voltage, LED current) | track resistance, scope CSV overlay |

Panel (7 voices): all voted MUST for A, B, C, E. Dissent: five voices would cut the fault finder in v1 (false confidence). It stays, because the
owner asked for PCB debug, but it shows groups that cannot be told apart, it proposes the next measurement, and criterion 8 gates it.
Three voices wanted to avoid own hit testing on the schematic. Measured: 33 KiCad demo projects and one real board, every pin placed,
0 conflicts, so it stays.

## 4. Method

- Python 3.9+, standard library only. Optional: kicad-python for the live link (installed by KiCad for the plugin).
- UI: local web page on 127.0.0.1, random port, token, Host and Origin checks, no external resources.
- Connectivity: `kicad-cli sch export netlist --format kicadxml`. Picture: `kicad-cli sch export svg`. Click targets: .kicad_sch and .kicad_pcb.
- Parts with `Sim.*` fields: element lines come from `kicad-cli sch export netlist --format spice`, node names mapped back.
- Library text is never included raw. KiSpice extracts the needed .subckt and .model blocks, translates them, removes .control blocks
  (ngspice can run shell commands from them) and writes them into one self-contained deck.
- One long-lived worker process per bench loads libngspice with ctypes. The parent kills it on timeout and starts a new one after any failed run.
- All settings go to `<project>.kispice.json` next to the project. The schematic changes only on an explicit write-back.

## 5. Modules (package `kispice`)

| File | Content |
|---|---|
| kicad.py | find KiCad, kicad-cli, libngspice, code models; exports with cache |
| sexpr.py | S-expression reader with source offsets, in-place patch |
| schematic.py | pages, pins, wires, labels, symbol boxes, wire groups with nets |
| board.py | pads, tracks, arcs, vias, zones, outline, footprints with nets |
| design.py | Design, Component, Pin, Net from the XML netlist; ground choice; node names |
| values.py | engineering numbers, part values ("10uF 50V", "4k7"), ratings, tolerance, E-series |
| library.py | read .lib .sub .mod .asy; index of definitions; extraction with dependencies; LTspice installation search |
| translate.py | LTspice and PSpice text to ngspice 45, with a change report |
| asc.py | LTspice .asc to a Design |
| symgen.py | .asy and .subckt to .kicad_sym with Sim fields |
| models.py | generic models, part classification, origin, notes |
| bench.py | bench file: defaults, validation, save |
| deck.py | Design + bench + analysis to a deck, with maps from nets, pins and parts to vectors |
| engine.py, ngworker.py | worker process, results on disk |
| expr.py | trace and measurement expressions |
| analysis.py | op, tran, ac, dc, sweep, sensitivity, Monte Carlo, checks, stress |
| faults.py | expected readings, fault finder, next measurement |
| writeback.py | value changes into .kicad_sch |
| server.py, web/ | HTTP API and UI |
| link.py | selection in the KiCad PCB editor (IPC) |
| __main__.py | command line |

## 6. Conventions

- Net names are KiCad names. Pin names are `REF.NUMBER`, for example `U1.3`.
- Current is positive into the pin. `I(R1)` is the current from pin 1 to pin 2 of a two-pin part. `P(X)` is the power that part X takes.
- Traces: `V(net)`, `V(a,b)`, `I(ref)`, `I(ref.pin)`, `P(ref)`, and expressions with them.
- Origins: `ideal` (R, C, L, short, switch), `kicad` (Sim fields), `file` (model file), `ltspice` (the user's LTspice library), `generic`, `stub`, `open`.
- Units in JSON are SI numbers. Text values such as "4.7k" are accepted on input.

## 7. Tests and CI

- Unit tests without KiCad (Python 3.9 and 3.13, Linux, macOS, Windows). Engine tests with libngspice on Linux.
- Integration tests in the KiCad container. Total CI time 5 minutes or less.
- Local only: KiCad demo projects, the LTspice library, the real board.

## 8. Out of scope

Decryption of encrypted models. Shipping vendor or LTspice model files. Changes to KiCad itself. Cloud services. Signal integrity and field solvers.
