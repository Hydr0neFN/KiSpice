# S-parameter files (Touchstone)

The makers of ferrite beads, inductors, capacitors and filters give S-parameters for their parts: files with the ending `.s2p`. The simulator of KiCad cannot use them. KiSpice
makes a circuit with the same S-parameters from the file. It has only resistors, capacitors, inductors and linear sources, so it works in each analysis: operating point, transient,
AC and DC sweep.

## Use a file

1. Click the part on the schematic and open **Parts**. Choose **From a file** as the source of the model.
2. Add the file. KiSpice lists the ways to use it. "fits the data" marks the way in which the maker measured the part.
3. Click a way. KiSpice computes the model.

| In the list | Name | For | Pins |
|---|---|---|---|
| A part between the two ports | `series` | a bead, an inductor, a capacitor or a resistor that was measured in the line. The files of Murata have this form | 2 |
| A part from the line to ground | `shunt` | a part that was measured from the line to ground | 2 |
| All ports, and their common ground | `ports` | a filter, an amplifier, a connector or a cable | one for each port, and `GND` |

A file with one port (`.s1p`) is a part on this port, or a port with its ground.

Most files take less than a second. A filter with many resonances can take 10 seconds, and a file with 8 ports about a minute. KiSpice keeps the result in its cache folder, so each
version of KiSpice computes a file only once.

The pin table shows which pin of the part each port has. KiSpice finds the pins by their names (`IN`, `OUT`, `GND`, `RF1`). When the names do not help, it guesses and tells it:
compare the table with the data sheet. `GND` can also be **ground**, the ground of the project, for a part without a ground pin.

A symbol for KiCad, made in the folder of the project:

```
kispice import BLM18AG121SN1.s2p --ref FB        # --name series, shunt or ports chooses the way
```

The symbol comes with a normal SPICE model, so the simulator of KiCad can use the part too. `--ref` gives the letters of its references. For a bead, an inductor or a resistor,
always give them: [the DC resistance](#the-dc-resistance) depends on them. The button **Make a KiCad symbol** on the page takes them from the part.

## The DC resistance

When the file has a value at 0 Hz, the model uses it. When the file starts at 2 kHz or lower, its first value is a good measure. Most files start higher, at 1 MHz for example.
KiSpice suggests a DC resistance only for a model that it successfully fits. For a bead, an inductor or a resistor, a note says when this value is a guess.
Set **DC resistance** in the settings of the part to the value of the data sheet. It decides how much voltage the part loses.

A capacitor blocks DC. Some files of beads and inductors also hold a capacitor in series, for example 48.5 nF in the file of BLM18SP300SN1. A supply would never get through this
model. KiSpice leaves this capacitor out when the letters of the reference are `FB`, `L` or `R`, and tells its value in a note. For other references, a note tells that the model
blocks DC.

## How good the models are

- The test: 634 files with different data, for beads, inductors and capacitors of Murata and one filter of Mini-Circuits. Each file gives a model. In half of them, the impedance is
  within 0.003 % of the file at all frequencies, in 90 % within 0.5 %, and in the worst within 4 %.
- A model that differs by more than 4 % has a note with the number. A model that differs by more than 20 % is refused.
- When the numbers of a file scatter, for example at the lowest impedance of a capacitor, the model follows their trend. A note tells how much they scatter.
- When no good model exists for the whole band, KiSpice tries a smaller one. A note tells up to which frequency the model follows the file.
- The model of a passive part never gives energy, also outside the band of the file. Without this, a transient can grow without end. When the file of such a part has a gain up to
  1.1, KiSpice takes it for an error of the measurement: the model has no gain, and a note tells it.
- `series` and `shunt` are for parts with two terminals. When a file holds more, for example a capacitor from each end to ground, a note tells how much of the signal the model leaves
  out. With more than 20 %, KiSpice refuses these two ways: use `ports`.

## Files that KiSpice refuses

A model from a damaged file can look right and be wrong. So KiSpice refuses a file in these cases. The message has the reason, and often the wrong line or its number.

- a frequency has too few or too many numbers, for example because the end of the file is missing;
- the frequencies do not go up, or their number is not the one that the file gives;
- a value is not a number, is infinite, or gives no S-parameters (a size of `-inf` dB is fine: it is no signal);
- the reference resistance is zero or negative.

When a frequency is in the file more than one time, its first values count, and a note tells it.

## Limits

- 1 to 8 ports, S-, Y-, Z-, H- and G-parameters, version 1 and 2 of the format. No mixed-mode parameters. KiSpice ignores the noise data.
- A file holds one temperature and one bias. The capacitance of a ceramic capacitor and the impedance of a bead fall with the DC voltage or current, and the model does not know it.
- An amplifier has the gain of the file at each signal level. It never saturates, takes no supply current, and has no operating point of its own.
- Below the first and above the last frequency of the file, the model is a smooth continuation. Nobody measured it.
- KiSpice contains no file of a part maker. Get the files from the maker of the part.

The method is vector fitting (Gustavsen and Semlyen, 1999). The code is in `kispice/parts/rational.py` and `kispice/parts/touchstone.py`.
