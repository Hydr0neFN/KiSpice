# Magnetic field

KiSpice maps the magnetic near field of a board from the currents of a transient simulation. Change a layout and check if the field near the hot loops drops.

**Use it to compare two layouts of one circuit. It is not an EMC test.**

![The tab EMI: the field of a buck converter at 500 kHz, and the change against another layout](images/emi.png)

## How to use it

The levels are in dBuA/m: the size of the magnetic field on a logarithmic scale; 6 dB more is twice the field.

On the page:

1. Run a transient simulation that covers several steady switching periods. The run is long enough when the output no longer changes in the plot; when it is too short, a note says that the circuit is not settled. The **EMI** tab uses the transient run currently shown in the plot (there is no separate run picker). If you run a newer transient later, the badge **older run** appears beside the summary.
2. Open the **EMI** tab and set the side (`Front` or `Back`), height (1 to 50 mm), reference plane (`Automatic`, `None` or a layer), and optional switching frequency or frequencies list.
3. If a bench terminal has no pad yet, pick its pad directly in the **EMI** tab under `Where does ... enter the board?`. Chosen pads appear under `Other pads` so you can change them too. Your choice is saved in `bench.heat.pads` (the same setting as for copper heat).
4. Keep the result as a reference, save the changed board in KiCad, calculate again, and read the change in dB. A negative change means a smaller field. Remove the reference before changing height or side. KiSpice does not save the result and the reference: they are gone when you close it.
5. With a heat map or a magnetic field map turned on, the colours of the voltages on the board are hidden. Turn the map off to see the voltages again.

On the command line:

```sh
kispice emi PROJECT --tran 20u --step 2n --frequency 500k --height 5 --png emi.png
kispice emi PROJECT --tran 20u --line 500k --line 5M --with before.kicad_pcb --csv h.csv
kispice emi PROJECT --tran 20u --pad PSU1+=J1.1 --side back --plane In1.Cu --json
```

The source has an example for this: see [An example](#an-example).

`--step STEP` sets the largest time step of the transient analysis (for example `2n`). `--with` reuses the currents from the one simulation on `OTHER.kicad_pcb` with a shared grid covering both boards, and prints the change from `OTHER` to the project board. Lines that could not be compared are printed under `Not compared:` with the reason. The command also prints the pad chosen for each bench terminal, one line each, with the hint `--pad END=PAD`. `--png` draws the maps side by side on a 40 dB scale below the largest value of all lines. `--csv` writes the last map that was not refused. The folders of `--png` and `--csv` must already exist before the simulation starts.

Exit code: `0` done, `2` error, `3` not complete (a line was refused or could not be compared, or a bench terminal has no pad).

## An example

`examples/buck-converter` is a buck converter for 12 V at the input, with a switching frequency of 500 kHz. It has two layouts of one circuit:

- `buck-converter.kicad_pcb`: the input capacitor C1 is beside the switch Q1 and the diode D1.
- `buck-converter-wide.kicad_pcb`: C1 is at the opposite edge of the board.

The bench is ready: the supply, the drive of the gate, the load and the pads. This command compares the two:

```sh
kispice emi examples/buck-converter --tran 400u --with examples/buck-converter/buck-converter-wide.kicad_pcb
```

| 5 mm above the front | C1 beside the switch | C1 at the opposite edge | Change |
|---|---|---|---|
| Largest field at 500 kHz | 134.9 dBuA/m | 141.2 dBuA/m | -6.4 dB |
| Largest field at 4.5 MHz | 115.2 dBuA/m | 122.3 dBuA/m | -7.2 dB |
| Largest field at 30 MHz | 100.1 dBuA/m | 107.0 dBuA/m | -6.9 dB |
| Area of the loop C1 - D1 - Q1 | 92 mm^2 | 270 mm^2 | |

A run of 200 us is too short: the output is not settled, and a note says so. A note also tells that the edges have only 1 time step. With `--step 2n`, the values in the table change by less than 0.2 dB. This board was never built, so the example shows how to use the map, not how exact it is.

## What the numbers mean

- JSON values (`h`, `hz`, `peak`) are **peak** magnetic field strength in A/m.
- Displayed and CSV levels in dBuA/m are **RMS** values as a spectrum analyzer shows them: `20 log10(H / sqrt(2) / 1e-6)`.
- A comparison value is `20 log10(now / before)` in dB, clipped to `+-40 dB` and rounded to 2 decimals. Points where both maps are more than 40 dB below the larger of the two peaks are `null`.
- A negative change means the field is smaller in the new layout; a positive change means it is larger.
- Hot loops report the current step, rise time, loop area (mm^2) and largest field at the knee frequency `min(1 / (pi * rise), cap)`. The area of a hot loop is the sum of its lobes, looked at from above.
- Gap crossings list tracks that cross a gap in their reference plane (up to 10 shown in text output), with the net current at the highest solved line.
- KiSpice takes the switching frequency from the currents. When the bench has a generator within 10 % of it and the edges of the currents follow this generator, KiSpice uses the exact frequency of the generator. When the currents repeat more than 0.1 % away from this frequency, a note gives both frequencies: the edges move from period to period, or the circuit is not settled. A converter with its own frequency beside the generator keeps its frequency, and a note names both. A given `--frequency` that is less than 2 % away from the frequency of the currents moves to it, and a note says so. Any other given frequency stays.
- A requested frequency that is not a multiple of the switching frequency (more than 1 % away) is moved to the nearest harmonic and gets the note `"<asked> is not a multiple of <f0>. The map shows <shown>."`.
- If the two boards do not share the same outline or position (more than 2 mm difference on any side), KiSpice compares on the union grid and adds the note `"The two boards do not have the same outline or place. Compare the largest values: the change map compares the same place on both boards."`.
- If the two boards are far apart on the sheet, one map of both can need a larger height than each board alone. KiSpice then refuses the map and names the smallest height.
- If the simulated circuit changed after the reference was kept (a value, a model or a net of the schematic, or a source, a load or the temperature of the bench), KiSpice adds the note `"The circuit, or a name in it, changed after the reference was kept. So the change can have another cause than the layout."`. A new name of a net or a part also gives this note.

## Method in short steps

1. Read pin and bench currents from the last steady switching periods of the transient (at least 3 periods when `--frequency` is omitted, up to 10). A run of a circuit with more than 150 simulated pins holds only the currents of its traces, so the **EMI** tab simulates this circuit again with the currents of all parts.
2. Extract exact piecewise-linear phasors at the chosen harmonics (by default the fundamental and up to two target lines near 5 MHz and 30 MHz below the board-size frequency cap `c / (10 * diag)`). When a multiple of the fundamental, up to the 8th, has the largest current of the board, it is a line too: this occurs with a second, slower converter and with two phases.
3. Check KCL on every net; adjust only tiny residuals and refuse lines whose residual exceeds 2 % of the largest current.
4. Distribute each harmonic and hot-loop step current through the copper of tracks, vias and zones by DC resistance.
5. Evaluate the magnetic near field on a 2D grid above the viewer copper using Biot-Savart and a thin conductive sheet FFT solver for the reference plane.
6. Find places where routed tracks cross gaps in the reference plane and list them alongside the map.

## How good it is

| Case | Result |
|---|---|
| Track over a solid plane with a known current, against the exact formula, 0.2 mm and 1.5 mm above the plane | less than 0.01 dB, down to 20 dB below the peak (checks the field calculation step only) |
| Measured board, 50 to 160 MHz: a 3 mm track over a plane, probe 10 mm above it [1] | peak 1.0 dB too high; 0.7 to 2.6 dB off on the slopes; the null at 11.0 mm (measured: 10.0 mm on one side, 10.8 mm on the other) |
| The same board at 0.5 GHz and 1 GHz, above the frequency limit of KiSpice for this board (168 MHz) [1] | peak 1.4 dB and 2.7 dB too high; up to 3.3 dB and 8.3 dB off next to the null |
| Measured 1 mm track on a 0.5 mm board, scanned between 2 and 8 GHz, also above the limit [2] | peak at 0.90 mm from the middle (measured: 0.9 to 1.0 mm); about 3 dB too high at 2 mm |

Below the frequency limit, KiSpice agrees with this one measured board within about 1 dB at the peak and 3 dB on the slopes. No measured scan of a
switching converter was found with its board files, so this case is not checked.

1. Dimitrijevic et al., *International Journal of Microwave and Wireless Technologies* 12, 878 (2020), [doi:10.1017/S1759078720000690](https://doi.org/10.1017/S1759078720000690), Fig. 4a and Fig. 5
2. Luo, He, Wang, *Sensors* 25, 3874 (2025), [doi:10.3390/s25133874](https://doi.org/10.3390/s25133874), Fig. 10

## What the map is not

- The circuit must be settled when the map runs. KiSpice compares the periods of the map and as many periods before them. When the fundamental current of a pin changes by more than 5 % of the largest one, it adds a note with both values: make the run longer. After a load step, the map shows the last periods of the run. When the converter pauses first, a note gives the fundamental current before and after the pause.
- A converter in burst mode or with pulse skipping also has lines at the repeat rate of the bursts. The map shows only the last time with switching, and a note gives the start and the end of the last pause. A pause is a time of more than one period in which the current moves by less than 5 % of its swing while it switches. So switching with a much smaller load can look like a pause too. A pause in the first half of the run does not count: a converter that starts can stop for some time.
- A line or a hot loop is refused when a net that carries more than 5 % of its current has no complete copper path. The reason names the net.
- A second converter switching at another frequency is not in the map and gets the note `"The current of <pin> repeats at <f1>, not at a multiple of <f0>; the map does not show it correctly."`.
- With a heat map or a magnetic field map shown on the board, the colours of the voltages are hidden.
- No EMC test and no regulatory chart: use it only to compare two layouts with the same circuit, frequency and height.
- Magnetic near field of the simulated currents only: no E field, no far field, no cable, no common-mode current and no enclosure.
- No field of the parts themselves (inductor leakage, package leads or core).
- The circuit has no track inductance, so there is no ringing of the board and high harmonics can be too small or too large.
- Currents split by resistance only: this is wrong where inductance decides (parallel paths or wide copper at high frequencies).
- A hot loop can be missing when an inductor of 50 nH or more is in series with a switch: KiSpice can take that inductor for the main inductor of the converter.
- The reference plane counts as solid and endless. Gaps and board edges are listed, not solved.
- An ideal bench supply takes high-frequency current that a real cable does not.
