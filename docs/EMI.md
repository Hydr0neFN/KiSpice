# Magnetic field

KiSpice maps the magnetic near field of a board from the currents of a transient simulation. Change a layout and check if the field near the hot loops drops.

**Use it to compare two layouts of one circuit. It is not an EMC test.**

## How to use it

On the page:

1. Run a transient simulation that covers several steady switching periods.
2. Open the magnetic field view and pick the run, side (`front` or `back`), height (1 to 50 mm) and reference plane (`auto`, `none` or a layer).
3. If a bench terminal has no pad, pick its pad in `bench.heat.pads` (the same setting as for copper heat).
4. Keep the result as a reference, save the changed board, run the map again, and read the difference in dB. Remove the reference before changing height or side.

On the command line:

```sh
kispice emi --tran 20u --frequency 500k --height 5 --png emi.png
kispice emi --tran 20u --line 500k --line 5M --with before.kicad_pcb --csv h.csv
kispice emi --tran 20u --pad PSU1+=J1.1 --side back --plane In1.Cu --json
```

`--with` reuses the currents from the one simulation on `OTHER.kicad_pcb` with a shared grid covering both boards, and prints the change from `OTHER` to the project board. `--png` draws the maps side by side on a 40 dB scale below the largest value of all lines. `--csv` writes the last map that was not refused.

Exit code: `0` done, `2` error, `3` not complete (a line was refused, or a bench terminal has no pad).

## What the numbers mean

- JSON values (`h`, `hz`, `peak`) are **peak** magnetic field strength in A/m.
- Displayed and CSV levels in dBuA/m are **RMS** values as a spectrum analyzer shows them: `20 log10(H / sqrt(2) / 1e-6)`.
- A comparison value is `20 log10(now / before)` in dB, clipped to `+-40 dB` and rounded to 2 decimals. Points where both maps are more than 40 dB below the larger of the two peaks are `null`.
- A negative change means the field is smaller in the new layout; a positive change means it is larger.
- Hot loops report the current step, rise time, loop area (mm^2) and largest field at the knee frequency `min(1 / (pi * rise), cap)`.
- Gap crossings list tracks that cross a gap in their reference plane (up to 10 shown in text output), with the net current at the highest solved line.

## Method in short steps

1. Read pin and bench currents from the last steady switching periods of the transient (at least 3 periods when `--frequency` is omitted, up to 10).
2. Extract exact piecewise-linear phasors at the chosen harmonics (by default the fundamental and up to two target lines near 5 MHz and 30 MHz below the board-size frequency cap `c / (10 * diag)`).
3. Check KCL on every net; adjust only tiny residuals and refuse lines whose residual exceeds 2 % of the largest current.
4. Distribute each harmonic and hot-loop step current through the copper of tracks, vias and zones by DC resistance.
5. Evaluate the magnetic near field on a 2D grid above the viewer copper using Biot-Savart and a thin conductive sheet FFT solver for the reference plane.
6. Find places where routed tracks cross gaps in the reference plane and list them alongside the map.

## How good it is

| Case | Result |
|---|---|
| Track over a solid plane, against the exact formula, 0.2 mm and 1.5 mm above the plane | less than 0.01 dB, down to 20 dB below the peak |
| Measured board, 50 to 160 MHz: a 3 mm track over a plane, probe 10 mm above it [1] | peak 1.0 dB too high; 0.7 to 2.6 dB off on the slopes; the null at 11.0 mm (measured: 10.0 mm on one side, 10.8 mm on the other) |
| The same board at 0.5 GHz and 1 GHz, above the frequency limit of KiSpice for this board (168 MHz) [1] | peak 1.4 dB and 2.7 dB too high; up to 3.3 dB and 8.3 dB off next to the null |
| Measured 1 mm track on a 0.5 mm board, scanned between 2 and 8 GHz, also above the limit [2] | peak at 0.90 mm from the middle (measured: 0.9 to 1.0 mm); about 3 dB too high at 2 mm |

Below the frequency limit, KiSpice agrees with this one measured board within about 1 dB at the peak and 3 dB on the slopes. No measured scan of a
switching converter was found with its board files, so this case is not checked.

1. Dimitrijevic et al., *International Journal of Microwave and Wireless Technologies* 12, 878 (2020), [doi:10.1017/S1759078720000690](https://doi.org/10.1017/S1759078720000690), Fig. 4a and Fig. 5
2. Luo, He, Wang, *Sensors* 25, 3874 (2025), [doi:10.3390/s25133874](https://doi.org/10.3390/s25133874), Fig. 10

## What the map is not

- No EMC test and no regulatory chart: use it only to compare two layouts with the same circuit, frequency and height.
- Magnetic near field of the simulated currents only: no E field, no far field, no cable, no common-mode current and no enclosure.
- No field of the parts themselves (inductor leakage, package leads or core).
- The circuit has no track inductance, so there is no ringing of the board and high harmonics can be too small or too large.
- Currents split by resistance only: this is wrong where inductance decides (parallel paths or wide copper at high frequencies).
- A hot loop can be missing when an inductor of 50 nH or more is in series with a switch: KiSpice can take that inductor for the main inductor of the converter.
- The reference plane counts as solid and endless. Gaps and board edges are listed, not solved.
- An ideal bench supply takes high-frequency current that a real cable does not.
