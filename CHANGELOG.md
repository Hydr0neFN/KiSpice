# Changelog

The changes of each version of KiSpice, the newest first. A beta is a test version: KiSpice shows it with the number of the final version, for example 0.4.0.
The files are on the page [Releases](https://github.com/Hydr0neFN/KiSpice/releases).

## Unreleased

### Changed

- AC sweeps use 50 points per decade by default (a saved bench keeps its own number); `kispice run --ac` accepts `--points N` (1 to 1000).
- The Monte Carlo hint says that each value is random inside its tolerance and equally likely.
- `run`, `noise`, `loop`, `spectrum` and `emi` accept `--csv -` and write only the CSV to stdout (notes, warnings and `run --measure` rows go to stderr); `--csv -` with `--json`, and `-` for `--junit`, `--png`, `--html` or `report --out`, exit with code 2 before any work.
- `kispice run` prints expression errors as `error: EXPR: MESSAGE` on stderr (also with `--json`), and `kispice op --json` prints error-level warnings on stderr.
- `--json`, `search` arguments, `emi` exit codes and `--csv -` now have help texts, and the power balance note names `--load REF`.

### Repaired

- Part values with spaces between groups of three digits (such as `1 000`, `1 000p`, `4 700 pF`) are read as one number, and lowercase `1g` is read as 1 Gohm.
- Resistors above 0 ohm keep their value down to 1 uohm (shunts below 1 mohm are no longer simulated as 1 mohm); 0 ohm links stay 1 mohm.
- Spectrum peak finding uses the exact main lobe of the window instead of a parabola, so off-bin peaks are accurate.
- The dB spectrum chart clamps values at 120 dB below the largest peak (the CSV and table stay as they are).
- `rise()` and `fall()` take the first complete 10 %-to-90 % pair when a trace starts above 10 %, and `period()`/`freq()` measure a step with ringing around its final value.
- `kispice op` returns exit code 2 when a warning has level `error` (also with `--json`), and prints voltages below 1 pV as `0 V` in tables.
- Two KiSpice processes that export the same project at the same time on Windows no longer fail with "Permission denied".
- Nets fed from an AC source through a transformer and a rectifier no longer warn about missing power or get an automatic supply.
- Old symbol libraries without descriptions recognise common transistors (by pin names and part number), MOSFETs (from the table), `78xx`/`79xx`/`LM340T` fixed regulators (with current limit from `L`/`M`/`S`/none) and `ADJUST`/`VADJ` pins; `LM320` is treated as negative, and `BD67x`/`BD68x` use the Darlington model.
- In **Nets without power**, a number error stays below the **Add** button so correcting the value and clicking **Add** once adds the supply.
- In **Parts**, **Use automatic model** is disabled with a hint when no own model is set, and a part with no model and an issue says "No model. The pins are open.".
- In **First power-on**, long net names wrap instead of being cut off without a sign.
- In **Debug**, readings whose net or supply current moves with a square, triangle, PWL or CSV generator are marked unsure with a hint to set the generator to DC, and the table shows "moves with <id>" instead of a false fault.
- An input without a known voltage no longer makes each supply of the board uncertain in the fault finder: KiSpice pulls it with 100 kΩ, not with a short circuit. Only the nets and supply currents that follow the input do not count, and **First power-on** shows "depends on <net>" for them.
- In **Debug**, the page tells when the time ran out before all faults were calculated.
- The fault finder proposes solder bridges between adjacent SOIC-8 pads (default pad gap 0.7 mm instead of 0.6 mm).
- In **First power-on**, voltages and supply currents use the same tolerances as the fault finder, cached per bench without blocking on a running search.
- In **Debug**, clicking **Find the fault** right after typing a reading starts the search on the first click and ignores double clicks.
- In **Debug**, **Clear the readings** clears the previous result and error, and ignores a search that started before the clear. A search that fails removes the old result.
- In **First power-on**, the difference column is wider so values such as "+120 mV" are no longer cut off.
- In **Debug**, the fault finder lists each reading that is off, unsure or an error, shows which readings a partial fault group does not explain, and says "None of the readings counts." when no reading can be used.
- In **Heat**, the table lists all fitted parts before the first calculation.
- `kispice run --measure EXPR --csv FILE` without `--trace` writes the probes of the bench, as its help says. It wrote the measured number as a constant column.
- On Windows, the CSV files of `noise`, `loop` and `spectrum` have no empty line after each row any more.
- `docs/LTSPICE.md` no longer says that KiSpice has no noise analysis.

## 0.4.0 beta 1 (2026-12-27, test version)

Contains all of 0.3.0 beta 3.

### Added

- **Magnetic field:** the tab **EMI** and `kispice emi` map the magnetic near field on the board, from the currents of a transient simulation. [How to use it, and its limits](docs/EMI.md)
- **Compare two layouts:** the change of the field in dB, against a result that you keep as a reference or against a second board file (`--with`).
- **Hot loops and gaps:** a list with the area and the field of each hot loop, and a list of the tracks that cross a gap in the reference plane.
- **Example:** `examples/buck-converter`, a buck converter with two layouts.

## 0.3.0 beta 3 (2026-12-27, test version)

### Added

- **Average from:** a field that leaves out the start of a run from the power and the efficiency.
- **Run again with all currents:** a button for circuits with more than 150 simulated pins, where most parts were "unknown".

### Repaired

- A converter that starts could show an efficiency above 100 %. A note now says that the circuit is not settled and names the part.
- An answer of KiSpice no longer takes away the text that you type at that moment.
- A finished result shows at once, also while a box or **More values** is open.
- Linux: KiCad can hide the reason of an error after a problem with its lock file. KiSpice shows the reason.

## 0.3.0 beta 2 (2026-12-27, test version)

### Changed

- **Heat:** the table of the parts comes first, important notes stand above it, and rare settings are in closed boxes.
- **Compare:** both temperature maps have a name and one scale.
- **Numbers:** a wrong number or unit is refused, with the reason below the box.
- **Models:** KiSpice finds model files in the folder `kispice-models/` of the project. A missing model says what to do next.
- **Speed:** the heat of a buck converter with a ground plane takes 42 s instead of 65 s.

### Repaired

- A coil or a capacitor counts with the heat in its resistance only, not with the energy that it stores.
- The copper heat of a switching circuit includes GND and other nets with a small rest of current.
- When the power still changes at the end of a run, the result is marked "Not complete".

## 0.3.0 beta 1 (2026-12-26, test version)

### Added

- **Heat:** the temperature of each part, with a map on the board. [How it works, and its limits](docs/HEAT.md)
  It also tells how far the board can go, which part heats which, the change against another board or git revision, and the effect of a heatsink, moving air, a cold plate or a closed box.
- **Temperature limits** as checks, and a report as one HTML file.
- **More analyses:** noise, loop gain, spectrum, and power with efficiency.
- **LTspice 26.2:** KiSpice reads its library, which is now one database file.
- **Report a problem:** **Help > Report a problem** on the page, or `kispice report PROJECT`, makes a cleaned zip file for an issue. KiSpice sends nothing.

### Security

- Windows: a project of another person could name a model file on another computer. When KiSpice or KiCad opened it, Windows could send your user name and a hash of your password to that computer.
  Versions 0.1.0 and 0.2.0 have this fault. KiSpice now refuses such a project and tells you the name. [Details](README.md#safety)

## 0.2.0 (2026-12-25)

### Added

- **S-parameter files** (`.s1p` to `.s8p`, `.ts`) as the model of a bead, an inductor, a capacitor, a filter or a connector. [How to use them](docs/TOUCHSTONE.md)
- **IBIS files** (`.ibs`) as the model of a digital IC. [How to use them](docs/IBIS.md) Parts that use an IBIS file in KiCad run too.
- `kispice import bead.s2p --ref FB` makes a KiCad symbol from an S-parameter file.

### Repaired

- `kispice run` tells the warnings of the parts. Version 0.1.0 printed 0 V without a message when a part had no model.
- A model file that is missing gives a short message with its name.
- When KiCad cannot read the schematic, the message shows the reason.
- An IBIS file without package values gives a message with KiCad 9 too.

## 0.1.0 (2026-12-25)

The first version: measure, give power, tune, use LTspice models, debug the real board, and check limits.
