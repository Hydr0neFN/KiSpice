# Temperature

KiSpice works out how hot each part gets, from the power in the simulation and the copper of the PCB. Use the tab **Heat** or `kispice heat`.

![The tab Heat, and the temperature on the PCB](images/heat.png)

**Use it to compare layouts. Do not use it to approve one temperature** (a 50 K rise can be 30–100 K in reality): see [How good it is](#how-good-it-is).

## How to use it

1. Give power to the board and click **Work out temperatures**.
2. Read the list. The hottest part is first. The button **Heat** on the PCB shows the map, and the pointer reads it.
3. Look for "unknown". KiSpice does not know the power of a part without a model. Click the part and type its power.
4. Type `RthJB` (junction to board) or `RthJC` (junction to case) and the limit from the data sheet of each hot part. Without them, KiSpice uses typical values of the package and shows a range.

```
kispice heat PROJECT --power U1=0.8 --png heat.png     # the list, and a picture of both sides
kispice heat PROJECT --tran 20m --ambient 50 --json
```

The exit code is 0 (cool enough), 1 (too hot, or thermal runaway), 2 (error) or 3 (not complete: a power or a junction temperature is unknown, the loop did not settle, or the transient was too short).

## What it calculates

- **Power.** The operating point, or the mean of a transient. A typed power replaces it. A capacitor or an inductor gives only the heat in its resistance (`ESR` or `DCR`), not the energy that it stores. When its model has more parasitic values, for example a model from LTspice with a parallel resistance, KiSpice uses the mean of its whole power. That mean is correct only in a run that settled.
- **Run time.** A transient must be long enough to settle. When the power of an important part still changes by more than 10 % between the first and the last periods of the mean, KiSpice says so and the result is not complete. A run with less than 4 periods of the generator is too short for this check, so its result is also not complete. When the generators have different frequencies, KiSpice does not make this check. Generators with the shape `dc`, `pwl` or `csv` do not count, because they have no period. KiSpice does not check a circuit without a periodic generator at all, for example a converter that oscillates on its own. Make this run long enough yourself.
- **Board.** The copper of each layer, the vias and the board material on a grid of 0.5 mm (1 mm for a large board). Both faces lose heat to the air and by radiation. The air is still, without another [cooling](#cooling). The heat of a part goes in through its pads.
- **Junction.** The board under the part, plus the power times the thermal resistance. A part with an exposed pad or a tab uses `RthJC`, any other known package `RthJB`. When the thermal resistance of a part is not known and the part can be too hot, the result is not complete. A part that stands in free air (TO-220) uses
  `RthJA` and gives no heat to the board. A TO-220 with its tab down also uses `RthJA`, because its footprint has no copper for the tab, but it heats the board through its pins. `RthJA` knows nothing
  of the other parts, so KiSpice adds the heat that they bring to this place. When the board under that part is hotter than the `RthJA` estimate, KiSpice keeps the board temperature and adds a note to the part.
- **Loop.** A warm part takes another power. At an operating point, KiSpice repeats the circuit and the heat until both agree, or says that the part runs away. A transient runs again until the temperatures stay, at most 5 times.
- **Pulses.** With the thermal network of a part ("5 1m; 10 100m": pairs of K/W and seconds, or a PLECS XML file), a transient shows the temperature of the junction over the time.

The typical values and their sources are in `kispice/thermal/data.py`.

## How good it is

The method was compared with 53 measured values from three sources: the data sheet of the TI LM1117, the TI report SLVAE85, and a paper about D2PAK transistors. They are 6 sets, each with one part on 5 to 16 layouts.
The limits were set before the first run, **and the method did not reach them**.

| Test | Limit | Result |
|---|---|---|
| Rise of the junction for each watt | all within 25 % | 39 of 53. Within 40 %: 48 of 53. Worst: 49 % too low and 67 % too high |
| Gain from one layout to another | all within 10 % | 35 of 53 |
| Which of two layouts is cooler (measured gap above 10 %) | none was set | right in 220 of 220 pairs |

So a rise of 50 K can be 30 K or 100 K in reality. The largest errors:

- A TO-252 on the boards of SLVAE85 is 38 to 49 % too low on 4 of 5 layouts. The cause is not known.
- The small board of the paper is 33 to 53 % too high.
- A part on almost no copper is up to 67 % too high. The model has no loss from the body and the leads.
- A part of 3 mm or less depends on the grid: up to 15 % between 0.5 mm and 0.25 mm.

The comparison used a prototype of the solver. The solver of KiSpice gives the same temperatures within 1 % on three test boards, and `tests/test_thermal_grid.py` compares it with three of the measured boards.

## Copper currents

KiSpice calculates the Joule loss, the voltage drop and the current density in the copper of each net that carries 50 mA or more. It adds the loss to the thermal grid. The PCB shows the 20 tracks and the 20 vias with the most loss of each net. It also shows the track and the via with the highest current density, and the via with the highest current.

- **Method.** KiSpice builds a DC resistance network for each net from its tracks, vias and filled zones. It takes RMS current modes from the operating point or the transient. It solves the network, adds the loss to the board heat map, and updates copper resistance with temperature for up to 4 turns.
- **Bench terminals.** A bench terminal such as `PSU1+` has no pad on the PCB. If the net has one connector pad, KiSpice uses it automatically. If it has more, `PSU1-` goes to the connector of `PSU1+`. Otherwise KiSpice leaves the net out and lists the terminal with its choices. Pick the pad in the **Copper** group on the tab **Heat**, write it in `bench.heat.pads` (`{"PSU1+": "J1.1"}` or `{"GND": "J1.2"}`), or pass `--pad PSU1+=J1.1` on the command line. A pad for a net on the command line replaces the saved pads of the terminals on that net.
- **Switch.** **Copper currents** runs by default. Turn it off in **Board** on the tab **Heat**, set `traces: false` in `bench.heat`, or pass `--no-traces`.
- **Time.** The example as shipped has no net to solve: its loads are small. With a 10 ohm load on `+5V` (3 solves), an operating point takes 19 s and a transient takes 45 s. Without the GND plane it takes about 1 s. A net with a large plane can take minutes on a slow or busy computer.

### Limits of copper currents

- It models DC resistance only. It has no skin effect.
- It gives one potential to each pad and each via.
- A filled zone has an error of 2.9 % at 1.2 mm zone width.
- The circuit does not see the copper resistance.
- Junctions of wide tracks and steps in the width: -21 to +18 %, in rare layouts up to +29 %.
- A thin track that turns back from the end of a wide one and stops close to it: up to 51 % high.
- A thin track that starts at or just past the edge of a wide one: 13 to 33 % low.
- A short 45 degree stub to a pad beside a wide track: up to 35 % low, with a note.
- A short thin tee on a very wide track, or a thin bridge between two close wide ends: up to 59 % high.
- Thermal spokes: 9 to 28 % low.
- A hairpin whose legs overlap reads near 0, with a note.
- An overlap below 0.05 mm can be missed.
- A net with a large plane can take minutes on a slow or busy computer.

## Cooling

Without these settings the board stands in still air. Set them in **Cooling** on the tab **Heat**, in `bench.heat`, or on the command line. Each of them gives an **estimate**, and the result says in notes what it assumed.

```
kispice heat PROJECT --air 2                            # 2 m/s of moving air
kispice heat PROJECT --plate 25 --plate-side bottom     # a cold plate of 25 °C
kispice heat PROJECT --box 0.06 --sink U1=10            # a closed box, and a heatsink of 10 K/W on U1
```

| `bench.heat` | Meaning | Without a value |
|---|---|---|
| `air` | speed of the air along the board, 0.1 to 20 m/s | still air |
| `plate` | temperature of a cold plate in °C | no plate |
| `plate_side` | face on the plate, `bottom` or `top` | `bottom` |
| `plate_h` | heat transfer of the gap to the plate in W/m²K | 1000 (a pad of 1 mm with 1 W/mK), assumed |
| `box` | free outer surface of a closed box in m² | no box |
| `box_u` | heat transfer through the wall of the box in W/m²K | 5.5 (painted sheet steel), assumed |
| `parts.REF.ja` | junction-to-ambient thermal resistance override in K/W | model value, if available |
| `parts.REF.jb` | junction-to-board thermal resistance override in K/W | model value, if available |
| `parts.REF.jc` | junction-to-case thermal resistance override in K/W | model value, if available |
| `parts.REF.limit` | temperature limit override in °C | typical limit for the part type |
| `parts.REF.sink` | heatsink to the air in K/W | no heatsink |
| `parts.REF.rcs` | case to heatsink in K/W | 0.5, assumed |
| `parts.REF.jct` | junction to the top of the case in K/W | see below |

### Heatsink

The heatsink is a second way for the heat of a part, beside the board (`RthJB` and the copper) or `RthJA`:

```
R_heatsink = RthJC + rcs + sink
P_heatsink = (Tj - Tair) / R_heatsink
P_board    = P - P_heatsink
```

KiSpice repeats the board until `P_heatsink` moves by less than 0.1 %. The result shows `P_heatsink` of each such part.

`RthJC` must be the resistance to the face **under the heatsink**. Data sheets give `RthJC` to the face that carries the chip. For a package with an exposed pad or a soldered tab (QFN, DPAK, D2PAK, SOT-223, a TO-220 lying on the board) that face is on the board, and the way to the top through the plastic is many times larger. Such a part needs `jct` from its data sheet; without it the heatsink has no effect. A TO-220 or TO-247 that stands in free air takes `jct`, the typed `RthJC`, or the typical `RthJC`. Another package without a pad or a tab (SOT-23, SOIC) takes `jct` or a typed `RthJC`, but not when that typed `RthJC` is already the way of the part into the board.

A heatsink `K/W` belongs to one air flow. KiSpice does not change it for `air`, and it does not change `RthJA`: type the values for your air speed.

### Moving air

The air flows along a flat plate as long as the longer side of the board (this gives the lower `h`). Air at 50 °C: k = 0.0278 W/mK, ν = 1.79e-5 m²/s, Pr = 0.70.

```
Re = v L / ν
Nu = 0.664 Re^0.5 Pr^(1/3)                  laminar, Re up to 5e5
Nu = (0.037 Re^0.8 - 871) Pr^(1/3)          above
h_forced = Nu k / L
h = (h_free^3 + h_forced^3)^(1/3) + radiation
```

2 m/s along 100 mm gives Re = 11173, Nu = 62.3 and `h_forced` = 17.3 W/m²K. The formulas are the usual mean values of a flat plate (for example Incropera and DeWitt, *Fundamentals of Heat and Mass Transfer*, chapter 7). A board is not a flat plate: real boards with parts differ by a factor, and tall parts shade others. A typed `h` wins over the air speed.

### Cold plate

The face on the plate has no air. It loses `plate_h × (T - plate)` on all of its area. KiSpice says it, because solder joints and parts on that side stop the contact. So a real board on a plate is warmer, often much. The plate can be colder than the ambient.

### Closed box

```
T_inside = ambient + Q / (box_u × box)
```

`Q` is the heat that goes into the air of the box: the known power of all parts and the loss of the copper, less the heat that goes into a cold plate. `T_inside` replaces the ambient of the board, the parts and the circuit. KiSpice repeats this up to 12 times until `T_inside` stays within 0.5 K, else the result is "not settled". When the air gets hotter than 250 °C, the result is "too hot": its numbers are for the hottest air that KiSpice could calculate, so the parts get hotter than they say, and no check passes. `ambient` stays the air outside the box.

`box_u` is from the [calculation tool of STEGO](https://www.stego-group.com/en-gb/calculation-tool), a maker of thermal parts for enclosures: painted sheet steel 5.5, polyester 3.5 (use this for plastic), stainless steel 3.7, aluminium 12 W/m²K. `box` counts only the faces that are free: not a face on a wall or on the floor.

The method does not know where in the box it is warm (hot air goes to the top), what sun or another source brings, and what a vent or a fan of the box does. The power of a part that KiSpice does not know is not in `Q`.

## Who heats whom

For the 12 hottest parts that have a temperature on the board, KiSpice breaks each part's temperature rise into its own share, the shares of the other parts, and the share of the copper loss (5 largest shares plus a row for the rest). Pass `--shares` to `kispice heat`, or open a part in the tab **Heat** to see **Where the heat comes from**.

- **Method.** After the study settles, KiSpice freezes the cooling coefficient `h` of every cell at the end state so the thermal network is linear and symmetric. One solve per hot part gives the contribution of every other part and of the copper loss. For a part on the board, its own share includes `RthJB` (or `RthJC`) times its power. For a part that uses `RthJA`, its own share is `RthJA` times its power and the remaining rows are the heat brought by the other parts and copper.
- **Time limit.** If computing shares takes more than 25 % of the study time, KiSpice stops and keeps the hottest parts done so far, with a note.
- **Skipped.** No shares are computed when the state is `runaway` or `not settled`, or when the air in the box goes above 250 °C.
- **What it means.** At the end state, with the present cooling `h`, these shares add up to the temperature rise of the part.
- **With [cooling](#cooling).** The air in a closed box and a cold plate get a share of their own. A cold plate that is colder than the ambient has a negative share, and so has the air of a box that such a plate cools; the page then shows no percentages. A part with a heatsink counts only with the heat that goes into the board. When its heatsink also takes heat out of the board, its share for the other parts is negative.
- **What it does not mean.** Switching off or removing a part changes the circuit currents, the copper loss, and the cooling `h` of the air (free convection and radiation depend on temperature). The new temperature of the board will not simply drop by that share.

## Temperature checks

Add a temperature limit in the tab **Checks** (**Add a temperature limit**) or in `bench.checks`. Each check takes either `expr` or `heat` (`"*"` for all parts that take power, or one reference), optional `max` (degC) and optional `margin` (K, 0 or more, default 0):

```json
{"name": "Temperatures", "heat": "*", "margin": 20}
{"name": "Q1", "heat": "Q1", "max": 110, "margin": 0, "analysis": {"type": "tran", "stop": "20m"}}
```

For each part in scope, the limit is the lower of `max` and the limit of the part (`heat.parts[REF].limit`, else the typical limit), minus `margin`. Before the first run, Checks shows the configured cap or Part limit and the margin; after a result it shows the effective limit with the margin already subtracted. A typed `max` that is equal to or below the typical limit removes the typical-limit doubt. `kispice check` and **Run all** run one heat study per distinct analysis (operating point or transient only). AC and DC analyses give an error row.

- `fail`: a part in scope is above its limit, or the study ended in thermal runaway.
- `error`: the study raised an error, the reference is unknown, or no part in scope has a temperature.
- `unverified`: the study did not settle, the copper got so hot that its loss is not known, or a part in scope has unknown power, no thermal resistance, a typical thermal resistance, a typical limit, an assumed number of its [cooling](#cooling), or power that depends on a typical model. A part with only the temperature of the board under it is `unverified` when its junction can be above the limit of the check.
- `pass`: all inputs in scope are typed or from a maker model. The result is still an estimate only (see accuracy in [How good it is](#how-good-it-is)).

The live judge after each run does not start a heat study. Temperature rows keep their last result and become stale when the circuit, the heat settings or the board changes.

In the stress list, resistor power ratings follow the IEC 60115-8 thick film chip derating curve from the bench temperature: 100 % up to 70 degC ambient, falling linearly to 0 at 155 degC.

## How far can it go

Use **How far can it go** on the tab **Heat** or `kispice heat-reach` to answer two questions: how warm the air may be, and how far a bench or part value (for example `LOAD1.ohms` or `RLOAD`) may move before any part reaches its limit minus an optional margin.

```
kispice heat-reach PROJECT                               # highest ambient in -55 to 200 degC
kispice heat-reach PROJECT --what LOAD1.ohms --margin 5  # furthest load resistance with 5 K margin
kispice heat-reach PROJECT --what RLOAD --low 10 --high 10k --json   # the value of now must be in the range
```

Each trial runs one complete heat study on a snapshot copy of the bench taken at the start of the search; the saved bench never changes. A trial is good when every part with a known temperature is at or below its limit minus the margin and the state is not `too hot`, `runaway`, `not settled` or `error` (a trial that raises counts as not good with state `error`, its text goes into the notes, and the answer is not complete; when the bench as it is now raises, the search ends with that error). For ambient temperature, KiSpice steps from the bench ambient by the smallest clearance, then brackets and bisects to within 1 K (at most 10 trials). For another number, it probes one step (10 %) up and down to pick the likely direction first, marches in each direction with a doubling step to the first change or to the bound itself (a real trial, compared with a relative tolerance rather than an absolute epsilon), then bisects to within 1 % (at most 16 trials). When the present bench is already not good, it searches in the good direction and says so.

The answer has one of three ends (`end` field): `border` (a limit was found), `all_good` (no limit in the range: a number stayed good in both directions, or the ambient stayed good up to its highest value, 200 °C or `--high`), or `stopped` (the trial budget was used up; `stopped` is true and the answer gives the furthest good value reached with "Stopped" in the sentence and notes). When any part is `unknown` or `blind`, a trial failed, or a good trial did not settle, the sentence starts with `Not complete:` and the notes give the reason.

The exit code is 0 when the present bench is good and the result is complete with no typical limit, 1 when the present bench is not good, 2 on error, and 3 when any part is `unknown` or `blind`, a trial failed, a good trial did not settle, or any trial's worst part uses a typical limit (also when nothing limits).

What the method does not know: it assumes that moving further in one direction always gets worse, so a circuit with several operating regions can fail inside the range. It inherits all limits of the heat study below, including typical package resistances and typical limits.

## Compare two boards

Comparing two layouts is more exact than reading one absolute temperature, because most model errors—such as convection, radiation, package thermal resistance and grid error—are the same in both runs and cancel in the difference. This is a reason to trust the direction and relative change, not a promise of an exact delta.

```
kispice heat-compare PROJECT --with OTHER.kicad_pro
kispice heat-compare PROJECT --rev HEAD~1 --png compare.png
```

By default, both boards use the bench of `PROJECT`, so that only the board differs. The options of `kispice heat` for power and cooling (`--power`, `--air`, `--sink`, ...) work here too, for both boards. Pass `--own-bench` to let the other board use its own bench file: then the options change only `PROJECT`. `--with` accepts another KiCad project (folder, `.kicad_pro`, `.kicad_sch`), or a second `.kicad_pcb` of the same circuit. `--rev` exports the project folder from that git revision into a temporary folder using safe git plumbing commands only.

The exit code is the same as `heat` for `PROJECT`: 0 (cool enough), 1 (too hot, or thermal runaway), 2 (error) or 3 (not complete). It is also 3 when the study of the older board has a doubt, for example a circuit that did not settle.

The table lists each part with its temperature before and now, and the signed change (`+` hotter, `-` colder), sorted by the size of the change. Parts that exist on only one board are marked. A part with the same reference but a different footprint or value gets a note. The PNG output and the **Compare** group at the end of the **Heat** tab show both top-layer maps with one shared colour scale.

### Limits of comparing two boards

- Errors that differ between the two boards do not cancel: for example, a changed package, a different grid resolution or a part moved onto very little copper.
- A file that the git revision does not have is missing in the older board too. A note names each file.
- A file outside the project folder has no older version here: both boards use the present file, and a note names it.
- A part whose library file is missing in the older board gets a note with the file and the part.
- A file name that this computer cannot store is skipped, with a note.
- Symbolic links and submodules in a git revision are skipped.
- KiSpice only reads from git. It starts no program that the settings of the repository name, and it downloads nothing.

## Report

Click **Save report** in the **Heat** tab, run `kispice heat --html report.html`, or call `GET /api/heat/report`. For `--html`, the output folder must already exist. KiSpice writes one HTML5 file with inline CSS and data-URI PNG maps. It has no scripts, no computer paths and no user name, and it loads nothing from the network (its one link goes to this page on GitHub), so it opens and prints offline without KiSpice.

The report contains the title and state, a summary, and the top and bottom copper maps with the 10 hottest part references. It shows the table of parts, including Margin (K). Parts without power are in one line at the end of that table. **Where the heat comes from** gives the shares of the hottest parts. The report also shows the copper current table and **What this is based on** (assumptions, cooling, per-part power, thermal resistance, limit, any extra `bench.heat` keys, and the notes). The settings are those of the study, also when the bench changed after it.

## Limits

- Moving air, a cold plate, a closed box and a heatsink are simple estimates, see [Cooling](#cooling). For another cooling, type `h` in W/m²K.
- No warm-up of the board. The map is the end of a long operation.
- Copper currents use DC resistance only. See [Copper currents](#copper-currents).
- A limit without a typed value is typical for the kind of part, not from the data sheet of your part.
- The temperature does not change every model. The details of a part say why.
