# Changelog

The changes of each version of KiSpice, the newest first. A beta is a test version: KiSpice shows it with the number of the final version, for example 0.4.0.
The files are on the page [Releases](https://github.com/Hydr0neFN/KiSpice/releases).

## 0.4.2 (2027-01-02)

### Added

- An update with `KiSpice-Setup.exe`, `install.sh` or `kispice install` also removes what the older version left: its program files, its cache and its temporary folders. Your projects, bench files,
  models and settings stay. KiSpice makes the cache again when it needs it.

## 0.4.1 (2027-01-02)

### Added

- `KiSpice-Setup.exe` (Windows) and `install.sh` (macOS, Linux) put the button in KiCad. You do not need the Plugin and Content Manager, and you do not change a setting yourself. They find a KiSpice
  that is there, test it, and update or repair it. They close a page of KiSpice that is still open, they ask before they replace a newer version, and they take over a KiSpice from the Plugin and Content Manager.
- Windows lists KiSpice in Settings > Apps, where you remove it.
- `kispice install` does the same in a terminal.

### Changed

- The other plugins of KiCad, their entries and your settings stay as they are, also those that come after KiSpice. Tests on Windows and Linux compare them.
- `kispice doctor` names the command for `uv`, and says where to get KiCad.

## 0.4.0 (2027-01-01)

The first final version since 0.2.0. It contains all of 0.3 and of the test versions of 0.4 below, and:

### Added

- `kispice update` shows the newest version and the command that installs it. It changes nothing.
- `kispice remove` does the same as `kispice uninstall`.
- The release has the example boards as a zip file, so you do not need Git.

### Changed

- The README starts with the button in KiCad, and says how to update and how to remove each kind of installation. In a terminal, `uv` installs KiSpice.
- On macOS and Linux, `kispice uninstall` also removes the program itself when `uv` or `pipx` installed it. Before, this was a second command.

### Repaired

- The noise analysis counts each device one time and lists BSIM MOSFETs.
- `kispice power`: `--load LOAD1` no longer says that a load of the bench does not count. It always counts.
- **Power:** no efficiency above 100 %. When the loads got more power than the supplies gave in the window, a note says to start the window later.
- **Noise:** a note says when most of the input noise comes from frequencies that the circuit does not pass.
- `kispice op` marks the net of a pin that is not connected. When the ground net of the bench does not exist, the warning names the ground that KiSpice uses.
- A board without an area and an empty line of a model no longer stop the heat analysis and the safety test.

## 0.4.0 beta 3 (2026-12-28, test version)

### Added

- **Remove KiSpice:** the page (**Help (?)**, **Remove KiSpice...**) and the command `kispice uninstall` remove everything of KiSpice in one step: the plugin with its Python environment (about 50 MB), the cache and the entries in the settings of KiCad. Your bench files, backups and models stay, and KiSpice lists them. You can choose to delete them too. Models that a schematic uses always stay.
- **Longest time step:** `kispice run` and `kispice spectrum` accept `--step T` with `--tran`, for example `--step 1u`.
- **Plot:** a button beside **CSV** saves the picture as PNG, with the name and the color of each trace.
- `freq()`, `period()` and `duty()` accept a start and an end time, as `avg()` does.
- `kispice heat-compare --with` and the comparison in the page accept a single `.kicad_pcb` file of the same circuit.
- **Zener diodes:** Checks compares the power with the published rating, or with an estimate of the package that is labelled as such.

### Changed

- `kicad-cli` and the KiCad button work in the project folder, so KiCad settings no longer point into the plugin folder.
- Install in a terminal now uses `pipx install git+https://github.com/Hydr0neFN/KiSpice`.
- `kispice run` ends with code 2 when a warning is an error, for example "No power source is connected", as `kispice op` does.
- **Parts:** a click on a row also selects the part in the schematic and on the board, and **Show in KiCad** takes this part.
- **Debug, First power-on:** more space for the expected value in a narrow window. The text colors for good and warning have more contrast.
- The power balance hint explains energy stored or released by coils and capacitors over the averaging window.
- `--tran STOP` of `run`, `power`, `spectrum` and `deck` keeps the other transient settings of the bench, such as the longest step. A saved start time after the new STOP is left out. `kispice spectrum` without an analysis uses the saved transient of the bench.
- **Ambiguous values:** a resistor `1E3` or `4E7` and a capacitor `104K` can mean two values. KiSpice says why, shows both values of the resistor, and asks for a clear value. `1e3`, `100E`, `4R7` and `10kF` work as before.
- **Noise:** 200 points per decade by default, and the total also fits a sharp resonance.
- **Spectrum:** the command line uses 64 steps per period of a sine source. A note tells when the strongest peak has fewer than 32 steps per period. A start time after the end time is refused. The table says **Amplitude (peak)**.
- `kispice run` prints the warnings of the circuit and of ngspice, and tells when it needed other solver settings.
- `kispice power` refuses `--from` and `--to` without `--tran`, and says when it uses the operating point of a transient bench.
- **Tune:** Goal seek takes the value of the E series whose result is nearest to the target. It notes when the curve reaches the target more than once.
- The generic models of diodes, transistors, op-amps and comparators say when the match is only a family, or when the value is empty and the symbol gives the model.

### Repaired

- KiSpice uses a UTF-8 C locale when available to open projects with non-ASCII paths on POSIX. It repairs unreadable cached netlists. Export failures name the input file and command. The SPICE fallback warning explains which models are used.
- **Tune** keeps the target you enter when you change the measurement. **Find it** waits for the unit, stops on an invalid target and gives the reason when it cannot read the measurement. Enter clears a number error when you restore the last accepted value.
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
- `kispice op` reports overloaded parts, supplies in current limit at the DC operating point and solver warnings. `kispice open` tries the same ports first so the browser can remember the theme and starred values.
- The docs now describe the typical fuse and ferrite bead models. The page guide lists the note helpers and current styles. The S9014 rating links to the right data sheet.
- An old KiSpice tab cannot change another project even if it opens on the same port.
- `kispice op` no longer reports an overload when another source pushes current back into a supply.
- `kispice report --show` prints the report even when the folder given with `--out` does not exist.
- Spectrum CSV from the page keeps expression headers that look like formulas as text in spreadsheets.
- Power balance warns when stored energy changes even if coils and capacitors cancel out. The bench rejects unknown source and load settings and inverted Tune bounds. Heat errors name the setting and list allowed keys when a part key is unknown.
- **Loop gain:** KiSpice matches INM and IN_M to the inverting input. If there is no amplifier output to use by default, choose a pin before measuring. **Parts:** From a file explains why an uploaded file offers no model.
- **Parts:** A failed Touchstone fit shows the reason without tuning advice.
- Page edits no longer overwrite a changed bench file that KiSpice could not read. A deleted bench file is written again. Batteries accept a ramp and a current limit again. Amplifier models keep separate supply pins and can match named pins such as EN, also in a dual op-amp.
- **CSV signals (generator):** KiSpice reads units from the header, such as `(ms)` or `[mV]`, the `Start` and `Increment` columns of an oscilloscope, semicolons and tabs, both also with a decimal comma. It counts skipped rows, and names the line of a time that goes back or of a value that is not a number. The delay works for CSV and PWL, and the operating point uses the value at 0 s.
- **Measurements:** `at()` on an AC trace interpolates magnitude and phase. Rise time, fall time, overshoot and settling time refuse a trace that does not change. `bw()` notes a sweep that is too coarse and explains a high-pass trace.
- **Power balance:** each meter and probe has its own row, so its input resistance no longer looks like an error.
- **Noise:** the share of each part is right when the circuit has a sharp resonance. With KiCad 9, the table of the parts was empty there.
- **Noise:** a circuit with a diode no longer shows a false part of many volts or a share far above 100 %, and the noise of its sidewall no longer counts twice.
- **Noise:** the table also lists MOSFETs with a BSIM3 or BSIM4 model. Before, only the total contained their noise.
- **Loop gain:** crossings of -180 degrees below -120 dB no longer give a gain margin. Notes explain more than one crossing of 0 dB, a negative gain margin of a stable loop, and why a pin without a model cannot take the probe.
- **Debug:** old rows of the first power-on go away when the operating point fails, and the result of a fault search is marked after a change of the bench.
- **EMI:** a harmonic without a measurable current says so. `--csv` and `--png` print the reason when every line is refused, also with `--json`. A wrong number names its option. A frequency no longer shows as `1e+03 kHz`.
- **Heat:** an RthJA of 0 or less is refused, and a study says when the board temperature sets a limit of the result. `kispice heat` prints the notes of the parts.
- **Regulators:** `TPS7A02`, `TPS7A20` and `LD1117S33` use their own dropout, quiescent current and current limit, and an unknown voltage code is reported. `LM317L`, `LM317M` and `TL317` use their own estimated current limit.
- **Parts:** the BAT85 has the correct forward voltage. A diode or transistor symbol of KiCad without its own model uses the typical model of its value. Built-in 555 oscillators with a constant supply get a hint to ramp the supply.
- **Old projects:** `Spice_Netlist_Enabled=N` leaves a part out, a missing `Spice_Lib_File` is named, and a short `Spice_Node_Sequence` that uses a pin twice gives a warning. A KiCad 5 project explains how to convert it. A `dnp` field with a value no longer removes a part.
- **Design variants of KiCad 10:** a note says that KiSpice simulates only the default variant.
- **Model files:** an encrypted PSpice file with a long header is recognized. A name that is not readable as UTF-8 is refused with the way to convert the file. An `.include` file with only parameters is loaded. A missing one gives a note, and the model is refused only when it needs a definition of it. A `.subckt` that is there twice with different content gives a warning.
- **Write to the schematic:** a tuned value keeps the ohm sign, the rating and the tolerance. KiSpice tells which other sheets share the value and refuses two different values for one of them. It refuses sub-sheets of a project in the KiCad 6 format.
- **Values:** full-width digits, prefixes and decimal points work. A value such as `-10k` gives a note that KiSpice ignored the minus sign. `--set` refuses ratings such as `0.1uF/50V` in place of a calculation with them.
- **Tune:** Goal seek no longer reports a low target as found when it is out of reach, and dims the old result when the target is invalid. A sweep of the E series can go down. The worst case of the sensitivity includes the nominal value.
- **Page:** when the connection to KiSpice drops, Run and Stop are off until it is back. Run stops at an invalid analysis setting and shows it. A double-click on a sheet opens that sheet also when two sheets use one file. The labels in the schematic show the shape of a generator and both currents of a pulsed load. The marks **current limit** and **absorbs power** are also right for negative supplies.
- **LTspice:** the notes name an ignored option, and missing standard files give one note.
- A failed export to CSV keeps the file that was there. Tables in a terminal line up with Chinese text. Resistors with a reference that is not ASCII use the limit for resistors.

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
