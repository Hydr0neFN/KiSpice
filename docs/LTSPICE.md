# LTspice and other SPICE files

The simulator of KiCad (ngspice) reads many LTspice models, but not all. At some lines it stops. At others it gives a wrong number without a message.
KiSpice translates each model for ngspice before it uses the model. It never leaves out a line in silence: when an important line has no translation, the part gets no model, and KiSpice
names the line.

## What you can use

| Source | What works |
|---|---|
| The library of your LTspice | The parts with a plain text model, by the name of their LTspice symbol. `ADP7102-3.3`, for example, is the model `ADP7102` with `Vref=3.3`. |
| A file of a part maker | SPICE, PSpice, HSPICE and IsSpice. The text counts, not the extension of the file. |
| Your own text | **SPICE text** in the settings of a part: a `.model` line, a whole `.subckt`, or lines such as `R1 {1} {VCC} 10k`, where `{1}` and `{VCC}` are pins of the part. The text can `.include` a file of the project folder. |
| An LTspice schematic (`.asc`) | The import of KiCad, see [below](#an-ltspice-schematic). |

In an amplifier model, KiSpice recognizes INP as the non-inverting input and INM or IN_M as the inverting input. If a model has a pin without a known amplifier role or repeats a role, KiSpice matches by pin name instead.

From a file keeps an uploaded model file but lists the reason instead of offering a model when the file is encrypted or contains no SPICE model definitions.

KiSpice finds LTspice in its usual folders on macOS, Windows and Linux (Wine). For another place, set the variable `KISPICE_LTSPICE` to a `lib` folder, to `LTspiceLib.db`, or to a folder that contains it. `kispice doctor` shows the folder (and for a database, the file, the unpacked folder, and how many files were read or skipped).
KiSpice contains no LTspice model: without LTspice, use the files of the part makers.

### Where KiSpice looks

1. `KISPICE_LTSPICE` (a `lib` folder, a folder with `lib/sub`, a path to `LTspiceLib.db`, or a folder that contains `LTspiceLib.db`).
2. The `lib` folders of older LTspice releases on macOS, Windows and Linux (Wine).
3. `LTspiceLib.db` on Windows (LTspice 26.2 and later, user copy first):
   - `%LOCALAPPDATA%\LTspice\LTspiceLib.db`
   - `%LOCALAPPDATA%\Programs\ADI\LTspice\LTspiceLib.db`
   - `%ProgramFiles%\ADI\LTspice\LTspiceLib.db`

### LTspice 26.2 database (`LTspiceLib.db`)

LTspice 26.2 for Windows stores its library inside one SQLite file (`LTspiceLib.db`) instead of a `lib` folder.
When KiSpice finds `LTspiceLib.db`, it opens the file read-only with a 3 s busy timeout (falling back to `immutable=1` only when the error is not "locked" and no non-empty `-journal` or `-wal` file sits next to it; otherwise it reports that LTspice is writing its library) and unpacks only the `lib` tree (`cmp`, `sub`, `sym`; not `examples` or `reference`) into a folder inside KiSpice's local cache on the same computer (`kispice doctor` shows the cache path).
KiSpice never sends or publishes that copy.

- `Session.state()` reports the path of `LTspiceLib.db` without unpacking. KiSpice unpacks at the first search, model lookup or index. A project that already uses an LTspice model needs the library at once: KiSpice then unpacks while it opens the project, before the page shows.
- Each time KiSpice uses a cached folder, it touches its marker file. Cleanup deletes only `ltspice-lib-*` folders whose marker has not been touched for 14 days and `ltspice-lib.tmp-*` folders older than 1 day, and never deletes a folder returned by the current process. If a held folder disappears, KiSpice unpacks it again without a restart.
- It writes to a temporary folder first and renames it at the end, so a stopped run leaves no half library and two processes can use different databases at the same time.
- For rows with the same parent and name, KiSpice picks the row with the highest `min_ltspice` (it does not check `min_ltspice` against the installed LTspice version). Deleted rows (`Remove = 1`) are skipped.
- Unsafe names (including invalid Windows characters and the marker name), OS errors per row, bad lengths, overflow or damaged values, corrupt zlib data, unknown compression, and files above 64 MB (1 GB total) are skipped and counted or reported without crashing. SQL checks `length(bin)` and `length(value)` before reading and limits rows to 200,000 files and 50,000 folders. Cycles in `parent_id` do not hang.
- If a database yields 0 usable files (for example because of an unknown compression), KiSpice treats it as failed with a reason and tries the next database or copy.
- Reading `LTspiceLib.db` requires Python's `sqlite3` module (loaded only when needed). An unknown schema or missing `sqlite3` is reported by `kispice doctor`.

### The library of LTspice 26

| Model | Parts | In KiSpice |
|---|---|---|
| Diodes, transistors and others with a `.model` line | 2,565 | all |
| Subcircuit, plain text | 3,222 | 3,137 |
| Subcircuit, compiled | 3,336 | none |
| Subcircuit, encrypted | 844 | none |

Only LTspice can run the compiled and the encrypted models. KiSpice does not decrypt them. The search in the page and `kispice search LT1013` show the state of a part
before you choose it.

### PSpice, HSPICE and IsSpice

- PSpice: `PARAMS:`, `OPTIONAL:`, `VALUE`, `TABLE`, `POLY` and `LAPLACE` sources, the switches, and the digital parts (`U`) with their delays.
- HSPICE: values in quotes, `vol=` and `cur=` sources, `.macro`. In a file with sections (`.lib tt` ... `.endl`), the first section counts.
- IsSpice: braces for the brackets of a function.
- In [KiCad-Spice-Library](https://github.com/kicad-spice-library/KiCad-Spice-Library), 43,626 of the 45,942 subcircuits (95 %) have a translation.

## An LTspice schematic

1. In KiCad, make a new project and open its schematic.
2. Open **File > Import > Non-KiCad Schematic...**, choose the `.asc` file, and save the schematic.
3. Copy the `.asc` file into the folder of the project. KiCad does not keep all of its values, and KiSpice reads the others from this file. Copy the `.asc` files of its sheets too.
4. Open the project in KiSpice and click **Run**. The sources, the `.param` lines and the analysis come from the schematic.

For each part, KiSpice makes the line that LTspice writes into its netlist, and translates it. In the simulator of KiCad, most of these schematics do not run, because KiCad writes no
model name for a part with a subcircuit. The test: 200 examples of LTspice that use text models, imported with KiCad 10.0.8, which could read 198 of them.

| Operating point of 198 schematics | KiCad | KiSpice |
|---|---|---|
| The same as in LTspice | 18 | 176 |
| Different, or with a part that has no model | 8 | 21 |
| No result | 172 | 0 |

One of the 198 has no operating point in LTspice, so the column of KiSpice counts 197.

- Of the 21, 12 contain a part without a model, for example a compiled one. KiSpice names each of these parts.
- The 9 others: `Clapp`, `Hartly`, `colpits2` and LT6000 differ by 5 mV or less, ADP1762-1.5 and ADP1763-1.5 by 0.11 V, and AD8336 by 3.8 V at its output. In `NE555`, only leakage currents
  set the voltage of the net that differs. In `Electrometer`, LTspice shows both outputs of a flip-flop low.
- 178 of the schematics have a transient, an AC or a DC analysis of their own. In 163, all curves are within 2 % of the range of the curve in LTspice, in 5 more within 10 %, and 10 differ.
  In 6 of these 10, KiSpice names a part without a model. The others are `NE555` (leakage currents and short peaks inside the chip), `LTC6752-2` (random numbers), `relax` (the time step
  decides) and `Linkwitz` (op-amps with open supply pins: in LTspice they amplify, in KiSpice they do not).

What KiCad 10.0.8 loses, and what KiSpice does:

| In LTspice | After the import | In KiSpice |
|---|---|---|
| A part with a symbol of the type `BLOCK` (858 of the 6,705 symbols, for example LT6100) | An empty sheet | A part again, when KiSpice finds the symbol file. The KiCad files do not change, so the netlist and the PCB still have no such part. |
| `Rser` of a source, and more values of R, C, L and V | Lost | Read from the `.asc` file |
| The values that a symbol gives to its sheet | Lost | Read from the `.asc` file |
| Words after the numbers of `.tran`, for example `startup` | Lost after four numbers | Read from the `.asc` file |
| `$G_` labels in a lower sheet | Local labels, so the nets are not connected | A note: replace them by global labels |
| `.step` | A text | KiSpice runs one value at a time. It starts with the first value, and you sweep the variable for the others. |

When you change a value in KiCad, KiSpice uses the value of KiCad.

## Compared with LTspice

The same circuit ran in LTspice 26.0.2 and in KiSpice (KiCad 10.0.8, ngspice 45.2). Each part got supplies, input signals and loads. The parts are random samples of the text models. Only
the parts that run in LTspice and have a translation count.

| Test | Parts | Same result |
|---|---|---|
| Operating point, one model of each file | 390 | 387 |
| Operating point, parts by the name of their symbol | 245 | 245 |
| Transient, op-amps and regulators | 101 | 95 |
| AC from 10 Hz to 10 MHz, op-amps | 89 | 86 at the signal pins |
| Operating point, models of KiCad-Spice-Library | 368 | 364 |

"Same" is a difference of less than 2 % (or 1 mV) at each pin. A transient is compared at 40 times, and may be early or late by 1 % of the run. For KiCad-Spice-Library, "same" is less than 0.2 %.

- Operating point: the model of AD8237 has more than one solution. AD8561 (`SAMPLEHOLD`) and an LED of Würth (`IKF`) are cases of [the next section](#differences-that-stay). AD8336 does
  not count, because LTspice shows 0 V at all of its pins, also at the supplies.
- Transient: LT1461-2.5 and RH101A also change in LTspice when its time step changes. MAX4166 and MAX4168 differ by 1.01 mV. AD8233 stops. LT6657-1.25 differs by 2.6 V: it runs only
  with more capacitance inside its model, and KiSpice shows a warning.
- AC: AD8067 differs by 2.3 %, LT6411 in the crosstalk to an input with 100 kΩ, and AD8233 has two stable states.
- KiCad-Spice-Library: for 5 of the 364 models, LTspice first stops at voltages that are no solution. With its option `noopiter`, it gives the result of KiSpice. LT1359, OPA170 and MAX909
  end at other voltages, and LMX321 stops.
- The translation matters. Without it, in the ngspice mode that KiCad uses, 306 of 388 models give the operating point of LTspice, 71 stop, and 11 give another voltage without a message.

## Differences that stay

KiSpice shows each difference in the notes of the part ("Approximate translation: ...").

| Case | KiSpice |
|---|---|
| `SAMPLEHOLD` at the operating point | follows its input. LTspice shows the start value. |
| Digital parts of PSpice | An output is 0 V or the value of the parameter `vcc`. An input switches at half of it. The checks of the timing are left out. |
| A pulse that is shorter than the delay of a gate | It does not come out, as in LTspice. ngspice before version 40 (Debian 12) lets it through. |
| Noise of an amplifier (`en`, `in`), `white()` | The noise analysis does not count them, so it shows too little noise for such a part. In a transient, `white()` gives random numbers. |
| `rand()`, `random()` | a constant value. For tolerances, use Monte Carlo. |
| Diode at a high current (`IKF`) | ngspice has its own formula, with up to 0.48·N·Vt more voltage. |
| BSIM3 before version 3.3 | runs as version 3.3. |
| A circuit with two stable states | LTspice and KiSpice can find different ones. |
| Short peaks at the edges of a signal | Their height depends on the time step, also in LTspice. For a smaller step, set the maximum step of the transient. |
| An operating point that needs more than 20 s | KiSpice stops. In the tests, only one circuit was near this limit (LT1367). |

## What has no translation

- Inductors with the magnetic core of LTspice (`Hc`, `Bs`, `Br`): 12 transformers of Würth.
- A subcircuit with a computed name: 48 power modules of Wolfspeed.
- A parameter that has no value in the file: 6 MOSFETs of Wolfspeed, for example C3M0060065K. LTspice stops too.
- `.machine` (4 parts) and `.timedomain` (2 parts).
- `idt()` with a reset, and in PSpice `FREQ` and `CHEBYSHEV` sources, `SCHEDULE()`, `CORE` models and IGBTs with the letter `Z`.
- A model that needs a value from you, for example the filter `2ndOrderLowpass`. The message names the parameter.
- Verilog-A files. [S-parameters](TOUCHSTONE.md) and [IBIS files](IBIS.md) have their own documents.
