# Temperature

KiSpice works out how hot each part gets, from the power in the simulation and the copper of the PCB. Use the tab **Heat** or `kispice heat`.

![The tab Heat, and the temperature on the PCB](images/heat.png)

**Use it to compare layouts. Do not use it to approve one temperature:** see [How good it is](#how-good-it-is).

## How to use it

1. Give power to the board and click **Work out temperatures**.
2. Read the list. The hottest part is first. The button **Heat** on the PCB shows the map, and the pointer reads it.
3. Look for "unknown". KiSpice does not know the power of a part without a model. Click the part and type its power.
4. Type `RthJB` or `RthJC` and the limit from the data sheet of each hot part. Without them, KiSpice uses typical values of the package and shows a range.

```
kispice heat --power U1=0.8 --png heat.png     # the list, and a picture of both sides
kispice heat --tran 20m --ambient 50 --json
```

The exit code is 0 (cool enough), 1 (too hot, or thermal runaway), 2 (error) or 3 (not complete: a power or a junction temperature is unknown, or the loop did not settle).

## What it calculates

- **Power.** The operating point, or the mean of a transient. A typed power replaces it.
- **Board.** The copper of each layer, the vias and the board material on a grid of 0.5 mm (1 mm for a large board). Both faces lose heat to still air and by radiation. The heat of a part goes in through its pads.
- **Junction.** The board under the part, plus the power times the thermal resistance. A part with an exposed pad or a tab uses `RthJC`, any other known package `RthJB`. When the thermal resistance of a part is not known and the part can be too hot, the result is not complete. A part that stands in free air (TO-220) uses
  `RthJA` and gives no heat to the board. A TO-220 with its tab down also uses `RthJA`, because its footprint has no copper for the tab, but it heats the board through its pins. `RthJA` knows nothing
  of the other parts, so KiSpice adds the heat that they bring to this place.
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
- **Bench terminals.** A bench terminal such as `PSU1+` has no pad on the PCB. If the net has one connector pad, KiSpice uses it automatically. Otherwise KiSpice leaves the net out and lists the terminal with its choices. Pick the pad in the **Copper** group on the tab **Heat**, write it in `bench.heat.pads` (`{"PSU1+": "J1.1"}` or `{"GND": "J1.2"}`), or pass `--pad PSU1+=J1.1` on the command line. A pad for a net on the command line replaces the saved pads of the terminals on that net.
- **Switch.** **Copper currents** runs by default. Turn it off in **Board** on the tab **Heat**, set `traces: false` in `bench.heat`, or pass `--no-traces`.
- **Time.** The example as shipped has no net to solve: its loads are small. With a 10 ohm load on `+5V` and a pad for each terminal on GND (3 solves), an operating point takes 19 s and a transient takes 45 s. Without the GND plane it takes about 1 s. A net with a large plane can take minutes on a slow or busy computer.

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
kispice heat --air 2                            # 2 m/s of moving air
kispice heat --plate 25 --plate-side bottom     # a cold plate of 25 °C
kispice heat --box 0.06 --sink U1=10            # a closed box, and a heatsink of 10 K/W on U1
```

| `bench.heat` | Meaning | Without a value |
|---|---|---|
| `air` | speed of the air along the board, 0.1 to 20 m/s | still air |
| `plate` | temperature of a cold plate in °C | no plate |
| `plate_side` | face on the plate, `bottom` or `top` | `bottom` |
| `plate_h` | heat transfer of the gap to the plate in W/m²K | 1000 (a pad of 1 mm with 1 W/mK), assumed |
| `box` | free outer surface of a closed box in m² | no box |
| `box_u` | heat transfer through the wall of the box in W/m²K | 5.5 (painted sheet steel), assumed |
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

`Q` is the heat that goes into the air of the box: the known power of all parts and the loss of the copper, less the heat that goes into a cold plate. `T_inside` replaces the ambient of the board, the parts and the circuit. KiSpice repeats this up to 6 times until `T_inside` moves by less than 0.5 K, else the result is "not settled". `ambient` stays the air outside the box.

`box_u` is from the [calculation tool of STEGO](https://www.stego-group.com/en-gb/calculation-tool), a maker of thermal parts for enclosures: painted sheet steel 5.5, polyester 3.5 (use this for plastic), stainless steel 3.7, aluminium 12 W/m²K. `box` counts only the faces that are free: not a face on a wall or on the floor.

The method does not know where in the box it is warm (hot air goes to the top), what sun or another source brings, and what a vent or a fan of the box does. The power of a part that KiSpice does not know is not in `Q`.

## Limits

- Moving air, a cold plate, a closed box and a heatsink are simple estimates, see [Cooling](#cooling). For another cooling, type `h` in W/m²K.
- No warm-up of the board. The map is the end of a long operation.
- Copper currents use DC resistance only. See [Copper currents](#copper-currents).
- A limit without a typed value is typical for the kind of part, not from the data sheet of your part.
- The temperature does not change every model. The details of a part say why.
