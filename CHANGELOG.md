# Changelog

The changes of each version of KiSpice, the newest first. A beta is a test version: KiSpice shows it with the number of the final version, for example 0.4.0.
The files are on the page [Releases](https://github.com/Hydr0neFN/KiSpice/releases).

## Unreleased

### Added

- **Remove KiSpice:** the page (**Help (?)**, **Remove KiSpice...**) and the command `kispice uninstall` remove everything of KiSpice in one step: the plugin with its Python environment (about 50 MB), the cache and the entries in the settings of KiCad. Your bench files, backups and models stay, and KiSpice lists them. You can choose to delete them too. Models that a schematic uses always stay.

### Changed

- `kicad-cli` and the KiCad button work in the project folder, so KiCad settings no longer point into the plugin folder.
- Install in a terminal now uses `pipx install git+https://github.com/Hydr0neFN/KiSpice`.
- `kispice run` ends with code 2 when a warning is an error, for example "No power source is connected", as `kispice op` does.
- **Parts:** a click on a row also selects the part in the schematic and on the board, and **Show in KiCad** takes this part.
- **Debug, First power-on:** more space for the expected value in a narrow window. The text colors for good and warning have more contrast.
- The power balance hint explains energy stored or released by coils and capacitors over the averaging window.

### Repaired

- KiSpice uses a UTF-8 C locale when available to open projects with non-ASCII paths on POSIX. It repairs unreadable cached netlists. Export failures name the input file and command. The SPICE fallback warning explains which models are used.
- **Tune** keeps the target you enter when you change the measurement. **Find it** waits for the unit and stops on an invalid target. Enter clears a number error when you restore the last accepted value.
- JFET-input op-amps use op-amp models. KiSpice recognizes wired schematic batteries and warns about conflicting supplies or missing amplifier power pins. Checks lists excluded parts separately, rejects inverted electrical bounds, and shows temperature margins before a run.
- PCB files larger than 64 MiB are refused without advice to resave them.
- **Windows, security:** KiSpice no longer starts a program with a name such as `kicad-cli.bat` from the folder of the project. Before, `kispice` in a downloaded folder could start it when KiCad was not in its usual place.
- **macOS:** the page opens at once also when the name service of the network is slow. Before, this could take 35 s.
- A SPICE block with two pins and a connection to ground inside (LTspice library, SPICE text, model of the schematic) gets the right power and the right current at the second pin. KiSpice took the current of the first pin for both.
- **Plot:** when a new run does not have the net of a trace, for example after a new name for the net, the curve of the earlier run goes away. It was drawn as the new result.
- In a small window with a long reading, **Attach**, **Plot** and **Measure** stay in view. The side panel covered them.
- **Parts:** the pin table of a model with five pins shows all its columns.
- The KiCad mark at the top goes away about 5 seconds after KiCad closes, not 20.
- A screen reader says "Run finished." at the end of a run.
- Analyze disables spectrum CSV export when a spectrum computation fails.
- EMI CSV includes the selected frequency. Spectrum CSV from the page names unstepped traces. Heat reports label the temperature margin. The command line rejects missing output folders for files it writes. The API guide explains job responses and JSON request headers.
- `kispice op` reports overloaded parts, supplies in current limit and solver warnings. `kispice open` tries the same ports first so the browser can remember the theme and starred values.
- The docs now describe the typical fuse and ferrite bead models. The page guide lists the note helpers and current styles. The S9014 rating links to the right data sheet.
- An old KiSpice tab cannot change another project even if it opens on the same port.
- `kispice op` no longer reports an overload when another source pushes current back into a supply.
- `kispice report --show` prints the report even when the folder given with `--out` does not exist.
- Spectrum CSV from the page keeps expression headers that look like formulas as text in spreadsheets.
- Power balance warns when stored energy changes even if coils and capacitors cancel out. The bench rejects unknown source and load settings and inverted Tune bounds. Heat errors name the setting and list allowed keys when a part key is unknown.
- **Loop gain:** KiSpice matches INM and IN_M to the inverting input. If there is no amplifier output to use by default, choose a pin before measuring. **Parts:** From a file explains why an uploaded file offers no model.
- **Parts:** A failed Touchstone fit shows the reason without tuning advice.
- Page edits no longer overwrite a changed bench file that KiSpice could not read. Batteries accept a ramp and a current limit again. Amplifier models keep separate supply pins and can match named pins such as EN.

## 0.4.0 beta 2 (2026-12-27, test version)

Repairs after a test of each function from the view of a user.

### Added

- **CSV for the next program:** `run`, `noise`, `loop`, `spectrum` and `emi` accept `--csv -` and write only the CSV to stdout. Notes, warnings and the results of `--measure` go to stderr. `emi` tells there which frequency the map is.
- **AC sweeps:** 50 points per decade by default, and `kispice run --ac` accepts `--points N` (1 to 1000). A saved bench keeps its own number.
- **Debug, moving nets:** a net or a supply current that moves with a square, triangle, PWL or CSV generator shows "moves with SIG1", not a false fault. Set the generator to DC to compare it.
- **Debug, open inputs:** an input without a known voltage no longer makes each supply of the board uncertain. Only the nets and supply currents that follow the input do not count, and **First power-on** shows "depends on" with the name of the input.
- **Debug, the result:** the page lists each reading that is off, unsure or an error, shows which readings a group of faults does not explain, and tells when the time ran out before all faults were calculated.

### Changed

- `kispice op` ends with code 2 when a warning is an error. With `--json`, these warnings also go to stderr.
- `kispice run` writes errors of an expression to stderr as `error: EXPR: MESSAGE`.
- `--csv -` together with `--json`, and `-` as the file of `--junit`, `--png`, `--html` or `report --out`, end with code 2 before any work.
- **First power-on** uses the same tolerances as the fault finder.

### Repaired

Numbers:

- Part values with a space between groups of three digits, such as `1 000` or `4 700 pF`, are one number. `1g` is 1 Gohm.
- Resistors keep their value down to 1 uohm. A shunt below 1 mohm was simulated as 1 mohm. A link of 0 ohm stays 1 mohm.
- The peaks of a spectrum are accurate also between two points of the FFT. The dB chart ends 120 dB below the largest peak.
- `rise()` and `fall()` find the first complete edge when a trace starts above 10 %. `period()` and `freq()` measure the ringing of a step around its final value.
- `kispice op` shows voltages below 1 pV as `0 V`.

Parts and supplies:

- Symbols of old libraries without a description: KiSpice recognises common transistors, MOSFETs, the regulators `78xx`, `79xx` and `LM340T`, and adjust pins. `LM320` is a negative regulator. `BD67x` and `BD68x` are Darlington transistors.
- A net behind a transformer and a rectifier gets no warning about missing power and no automatic supply.
- The fault finder looks for solder bridges between the pads of an SOIC-8.

Command line and files:

- `kispice run --measure EXPR --csv FILE` without `--trace` writes the probes of the bench, as its help says. It wrote the measured number as a constant column. Without probes, `--csv` ends with an error.
- On Windows, the CSV files of `noise`, `loop` and `spectrum` have no empty line after each row.
- On Windows, two KiSpice processes can export the same project at the same time. One failed with "Permission denied".
- `--json`, `--csv -`, the arguments of `search` and the exit codes of `emi` have a help text. The note about the power balance names `--load REF`.

Page:

- **Nets without power:** after a wrong number, one click on **Add** adds the supply.
- **Parts:** **Use automatic model** is off when the part has no model of your own. A part without a model says "No model. The pins are open.".
- **Debug:** **Find the fault** starts with the first click after you type a reading. **Clear the readings** also removes the old result and stops an older search from showing.
- **First power-on:** long names and differences such as "+120 mV" are no longer cut off.
- **Heat:** the table shows all parts before the first calculation.
- **Monte Carlo:** the hint says that each value inside the tolerance is equally likely.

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
