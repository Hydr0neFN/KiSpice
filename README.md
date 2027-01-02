# KiSpice

![The shadow of a race car drifts in, and the flame of its exhaust lights the name KiSpice in copper](docs/images/kispice.gif)

English | [繁體中文](README.zh-TW.md)

A virtual test bench for KiCad projects. Give power to the schematic that you have, click a net, and read what it does, on the schematic and on the PCB.
You need KiCad 9.0.1 or later. [Install it](#install) as a button in KiCad.

![The example board in KiSpice: voltages on the schematic, a meter that reads V(/OUT), and a plot](docs/images/probe.png)

KiCad has a simulator, but it needs a model on each part and the sources drawn in the schematic. The schematic of a product has neither.
KiSpice reads this schematic as it is. Supplies, signals and probes are on a bench that KiSpice keeps in its own file, and each part gets a model or stays open with a note.
The simulation runs in the ngspice library of your KiCad, on your computer.

To let an AI draw the schematic and lay out the board, see the sister project [KiChow](https://github.com/Hydr0neFN/KiChow).

## What it does

- **Measure.** Point at a net, a pin or a part to read voltage, current or power. Click to plot it. A second lead gives the voltage between two nets.
- **Give power.** Attach a supply with a current limit, a battery, a signal generator or a load to a net. Meters and oscilloscope probes load the circuit as the real ones do.
  A modeled schematic battery on two connected nets powers the circuit; a bench supply across it at a different voltage produces a warning without stopping the run.
- **Tune.** Move a slider and see the result at once. Sweep a value, find the value that gives a result, take it from an E-series, and write it back to the schematic.
  Variables move several values together. Monte Carlo, a sensitivity list and the worst case show what the tolerances do.
- **Analyze** (new in 0.3). Get the spectrum of a signal, the noise and the parts that make most of it, the gain and phase margin of a loop that stays closed, and the power of each part with the efficiency.
- **Use LTspice models.** Search the library of your LTspice installation, also for ICs. KiSpice translates the model for ngspice and connects it to the pins of your part.
- **Use the files of part makers.** SPICE files work as they are, also those for PSpice and HSPICE. [S-parameter files](docs/TOUCHSTONE.md) give models of beads, inductors, capacitors
  and filters. [IBIS files](docs/IBIS.md) give the signals at the pins of digital ICs. KiSpice can make a KiCad symbol from a SPICE model or an S-parameter file.
- **Debug the real board.** The PCB shows the expected voltage on the copper. Type what your multimeter reads, and KiSpice names the faults that fit and the next point to measure.
- **Heat** (new in 0.3). Get the temperature of each part from its power and the copper of the PCB, with a map on the board. It is good for [comparing layouts](docs/HEAT.md#how-good-it-is), not for one exact temperature.
- **Magnetic field** (new in 0.4). Map the magnetic near field from a transient simulation to [compare two layouts](docs/EMI.md) of one circuit. It is not an EMC test.
- **Check.** Set limits for a measurement and test them in the page or in CI. KiSpice warns when a part gets too much voltage, current or power.

![Tune: seven values of C6 in an AC sweep, and the sliders](docs/images/tune.png)

![Debug: two wrong readings on the board, and the answer: R3 is open](docs/images/debug.png)

## Versions

This page describes the latest version, 0.4.2.

| Version | State | What it added |
|---|---|---|
| 0.4 | [latest version](https://github.com/Hydr0neFN/KiSpice/releases/latest) | [magnetic field](docs/EMI.md): the tab **EMI** and `kispice emi`. Since 0.4.1: install, update and remove [without the windows of KiCad](#install) |
| 0.3 | part of 0.4 | [heat](docs/HEAT.md), noise, loop gain, spectrum, power and efficiency, the library of LTspice 26.2, problem reports (`kispice report`) |
| 0.2 | [old](https://github.com/Hydr0neFN/KiSpice/releases/tag/v0.2.0) | [S-parameter files](docs/TOUCHSTONE.md) and [IBIS files](docs/IBIS.md) |
| 0.1 | [old](https://github.com/Hydr0neFN/KiSpice/releases/tag/v0.1.0) | measure, give power, tune, LTspice models, debug, check |

On Windows, open the project of another person only with 0.3 or later: 0.1 and 0.2 can send your user name and a hash of your password to another computer ([why](#safety)).
The [changelog](CHANGELOG.md) lists the changes of each version.

## Install

You need KiCad 9.0.1 or later. LTspice is optional. On Ubuntu 24.04 and Debian 13, logic gates and some models also need `sudo apt install ngspice`.

### As a button in KiCad

1. Close KiCad.
2. **Windows:** download [KiSpice-Setup.exe](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-Setup.exe) and open it. It needs no administrator rights.
   **macOS and Linux:** run this command in a terminal:
   ```
   curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh
   ```
3. Start KiCad and open your schematic or your PCB. The button is in the toolbar at the top. The first time, KiCad needs an internet connection and about a minute to prepare it.

   Setup finds your KiCad, and it updates or repairs a KiSpice that is there already. It also removes what the older version left. It switches on the KiCad API, because the button needs it. Your projects and the other plugins stay as they are.
   Windows can show "Windows protected your PC", because the file has no paid signature: click **More info**, then **Run anyway**.
   In KiCad 10.0.9 on Linux, the button can be missing or do nothing after KiCad opens another editor. Close KiCad completely, start it again and open the editor at once, or run `kispice open` in a terminal.

![The button in the PCB editor of KiCad 10](docs/images/button.png)

A click opens KiSpice in your browser. With the PCB editor open, a part that you select in KiCad is also selected in KiSpice, and KiSpice can select parts and nets in KiCad.

### In a terminal

This way is for scripts and CI, or if you like a terminal more. You need [uv](https://docs.astral.sh/uv/getting-started/installation/), a small program that installs Python tools.

```
uv tool install https://github.com/Hydr0neFN/KiSpice/archive/refs/tags/v0.4.2.zip
kispice doctor                 # test the installation
kispice open PROJECT           # PROJECT is a project folder or a .kicad_pro file
```

If the terminal does not find `kispice`, run `uv tool update-shell` and open a new terminal. `pipx install` with the same address works too. KiSpice uses no other Python package.

### Update

- **Button in KiCad:** do the installation again. It finds your version. Your bench files stay.
- **Terminal:** `kispice update` shows the newest version and the command that installs it.

### Remove

Close KiCad first.

- **Windows:** Settings > Apps > KiSpice > Uninstall.
- **macOS and Linux:** `curl -LsSf https://github.com/Hydr0neFN/KiSpice/releases/latest/download/install.sh | sh -s -- uninstall`
- **In the page of KiSpice**, on each system: open **Help (?)** and click **Remove KiSpice...**.
- **Terminal program:** `kispice uninstall`. On Windows, then run the command that it shows.

This removes the button with its Python environment, the cache, the temporary files and the entries in the settings of KiCad. Your bench files, models and backups stay unless you choose to delete them (models stay while a schematic uses them). Your schematics and the other plugins of KiCad are never touched. The KiCad API switch stays on, because another plugin can need it (**Preferences > Plugins**).

### With the Plugin and Content Manager

You can also install [KiSpice-kicad.zip](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-kicad.zip) with **Install from File...**, and switch on **Preferences > Plugins > Enable KiCad API** yourself. **Uninstall** there leaves the Python environment that KiCad made (about 50 MB) and the cache of KiSpice: remove KiSpice in its page instead.

## First steps

Download [KiSpice-examples.zip](https://github.com/Hydr0neFN/KiSpice/releases/latest/download/KiSpice-examples.zip) and unpack it. Open `sensor-board/sensor-board.kicad_pro` in KiCad, open the schematic and click the button of KiSpice. Or in a terminal: `kispice open sensor-board`.

The example is a small sensor board. Its bench has 12 V at the input and a 100 Hz signal at the sensor connector.

1. Click **Run**. Then click a net to put it into the plot.
2. Press **I** and point at a part to read its current. **V** goes back to voltage.
3. Open **Tune**, switch on **Live** and move R4. The gain of the amplifier changes while you move.
4. Open **Debug** and the PCB. Type 0.2 V for `AMP_OUT` and for `OUT`, and click **Find the fault**.

A second example, `buck-converter`, is a buck converter with two layouts of one circuit. [Compare their magnetic fields](docs/EMI.md#an-example).

In your own project, right-click a net to attach a supply. The key **?** shows all keys.
Leave KiSpice open while you work in KiCad. When you save the schematic, the PCB or a model file, KiSpice reads it again in a few seconds and marks the older results as out of date.

## Models

| Part | Model |
|---|---|
| R, C, L, jumper, switch | ideal, with the value of the schematic; an inductor also has a 1 mΩ resistor in series. `10uF 16V` or `4k7 1%` is fine |
| Fuse, ferrite bead | Generic (shown as typical): fuse uses 50 mΩ in series; ferrite bead uses a typical DC resistance and the specified impedance at 100 MHz, or a 600 Ω guess if absent. |
| Diode, LED, transistor, op-amp, comparator, linear regulator | generic, with typical numbers. For common types the numbers come from [data sheets](docs/PART-DATA.md) |
| A part with simulation fields in the schematic | the model of these fields |
| Any part, when you choose it | a model of your LTspice library, a SPICE, S-parameter or IBIS file, your own SPICE text, or a constant supply current |
| All other ICs | open. KiSpice says so and does not invent a model |

A symbol from Amplifier_Operational uses an op-amp model even when its description says JFET input.
KiSpice warns when a built-in op-amp or comparator has an unconnected supply pin; place and wire the power unit if it is separate.
Parts excluded from simulation are listed separately from DNP parts in Checks and kispice op.

KiSpice can use 5,702 of the 9,967 models in the library of LTspice 26. Nearly all others are compiled or encrypted (LT1013 is one of them): only LTspice can run them, and KiSpice does
not decrypt them. On LTspice 26.2 for Windows, KiSpice reads `LTspiceLib.db` directly and unpacks your own `lib` tree into the local cache on your computer (it never sends or publishes it). Set `KISPICE_LTSPICE` to a `lib` folder or to `LTspiceLib.db` if needed. An LTspice schematic (`.asc`) runs too: [import it in KiCad](docs/LTSPICE.md#an-ltspice-schematic), and KiSpice takes its sources and its analysis.

## How good are the results

- A result is as good as its models. KiSpice shows where each model comes from. A check that depends on a generic model is not a pass: the page says "in range" and "Not proved", and the command line says "UNVERIFIED".
- The same circuits ran in LTspice 26 and in KiSpice: 387 of 390 operating points and 95 of 101 transients are the same within 2 %.
  Of 198 example schematics of LTspice, 176 have the same operating point after the import, and 18 in the simulator of KiCad. [The comparison](docs/LTSPICE.md#compared-with-ltspice) names the
  others.
- KiSpice shows no voltage for a net that floats, and warns when ngspice lost the digits of a voltage. ngspice reports neither.
- The order of two layouts was right in all 220 pairs of measured boards. A single temperature is less certain: the rise was within 25 % in 39 of 53 cases, and the worst was 67 % too high.
  [The comparison](docs/HEAT.md#how-good-it-is) has the details.

## Limits

- Analyses: operating point, transient, AC and DC sweep, noise, loop gain and spectrum. For an S-parameter analysis or your own ngspice commands, use the simulator of KiCad.
- Switching regulators and microcontrollers have no generic model. Put a supply on the output of the regulator, or choose a model. An IBIS file gives the signals of a microcontroller,
  but it does not run its program.
- For the circuit, the copper is ideal: no track resistance, no crosstalk, no fields.
- Each project needs one ground net.

## Safety

A simulation file can start a program in ngspice. KiSpice tests each line before ngspice gets it and refuses what it does not know, so you can open the project of another person.
The page is only for your computer: the server listens on 127.0.0.1 and needs a token. KiSpice sends nothing to the internet.
A project can also name a file on another computer, such as `//server/share/model.lib`. When a program opens it, Windows can send your user name and a hash of your password to that computer. So on Windows, KiSpice opens no such file. It also does not start kicad-cli for a project that has such a name, a file name that KiSpice cannot work out, or a schematic, library table or project file in a form that KiCad does not write. The message tells you which name or file it is. A project that you open from a file server or a network drive can use the files on that server. When you trust a project and need files on a different server, set the environment variable `KISPICE_NETWORK_FILES=1`. This switches the test off for each project that you open.

## Command line

`PROJECT` is a project folder or a `.kicad_pro`, `.kicad_sch` or `.kicad_pcb` file (default: this folder).

```
kispice check PROJECT                                    # test the limits of the bench: exit code for CI, --junit FILE for a report
kispice op PROJECT                                       # print the operating point
kispice run PROJECT --ac 10 10k --measure "bw(V(/OUT))"
kispice run PROJECT --set R4=47k --measure "pp(V(/OUT))"
kispice spectrum PROJECT "V(/OUT)" --tran 50m            # peaks of a signal; --csv FILE writes the whole spectrum
kispice noise PROJECT OUT --source SIG1 --band 10 100k   # noise at a net, and the parts that make most of it
kispice loop PROJECT U2.1 --band 10 10M                  # loop gain with phase and gain margin
kispice power PROJECT                                    # power of each part, and the efficiency
kispice heat PROJECT --power U1=0.8 --png heat.png       # temperature of the parts, and a map of the board (--no-traces, --pad PSU1+=J1.1)
kispice heat PROJECT --air 2 --sink U1=10 --box 0.06     # moving air, a heatsink of 10 K/W, a closed box (--plate 25: a cold plate)
kispice heat PROJECT --shares --html report.html         # where the heat comes from, and a report as one file
kispice heat-reach PROJECT                               # how warm the air may get (--what LOAD1.ohms: how far a value may move)
kispice heat-compare PROJECT --rev HEAD~1                # temperatures before and now (--with OTHER.kicad_pro, --png FILE)
kispice emi PROJECT --tran 20u --with old.kicad_pcb      # magnetic near field and layout change (--png FILE, --csv FILE)
kispice parts PROJECT                                    # parts and their models
kispice deck PROJECT                                     # the circuit for ngspice
kispice search ADP7102                                   # search the LTspice library
kispice import model.lib PROJECT                         # make a KiCad symbol from a model
kispice import bead.s2p PROJECT --ref FB                 # make the symbol of a bead from its S-parameters
```

## Report a problem

Click **?** at the top right of the page and then **Report a problem**, or run `kispice report path/to/project` to make a cleaned zip file.
KiSpice removes your home folder, project folder, user name, host name and token, and sends nothing. Read it before you attach it to an issue.

## Documents

- [LTspice and other SPICE files](docs/LTSPICE.md): what works, how to import a schematic, the comparison with LTspice
- [S-parameter files](docs/TOUCHSTONE.md) and [IBIS files](docs/IBIS.md): how to use them, how good the models are, the limits
- [Temperature](docs/HEAT.md): how to use it, the method, the comparison with measured boards
- [Magnetic field](docs/EMI.md): how to use it, the method, what the map is not
- [Changelog](CHANGELOG.md): the changes of each version
- [How KiSpice works](docs/ARCHITECTURE.md): the modules, a run from start to end, the tests
- [HTTP API](docs/API.md), [the page](docs/PAGE.md), [sources of the part data](docs/PART-DATA.md)

## License

[Apache-2.0](LICENSE), with a [NOTICE](NOTICE). The font Barlow Semi Condensed has the [SIL Open Font License](kispice/web/fonts/OFL.txt). KiSpice contains no model of LTspice or of a part maker.
