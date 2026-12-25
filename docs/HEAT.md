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

## Limits

- Still air only. No fan, no housing, no heatsink on the board. For another cooling, type `h` in W/m²K.
- No warm-up of the board. The map is the end of a long operation.
- Tracks do not heat themselves.
- A limit without a typed value is typical for the kind of part, not from the data sheet of your part.
- The temperature does not change every model. The details of a part say why.
