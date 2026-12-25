# IBIS files

The makers of digital ICs give IBIS files (`.ibs`) for many chips. A file has the measured data of each pin: the current of the output transistors and of the clamp diodes, the
capacitance, the package, and the voltage during an edge. It shows how the signals look on the board: ringing, overshoot, slow edges, a bus that two chips drive.

A file does not tell what the chip does. KiSpice knows the logic of the usual gates of the 74 family. For another chip, you tell what each output does.

## Use a file

1. Click the IC on the schematic and open **Parts**. Choose **From a file** as the source of the model.
2. Add the file. KiSpice lists the chips in it: a file often has one for each package. The chips with the mark **pins fit** have the pin numbers of the part.
3. Click a chip. A table shows each signal pin with its buffer, its supply and its state.
4. Set the state of the outputs.
5. When outputs follow inputs, set **TD** to the delay in the data sheet.

| State | The pin |
|---|---|
| Off | does not drive. An input is always off |
| Low, High | drives this level |
| Clock | is a clock. The settings of the part have its frequency and its high part |
| Opposite of 5 | is the second pin of a differential pair: it always has the other level |
| Logic | follows other pins, for example `!A` or `A&B` |

Logic uses the numbers or the names of the pins, with `!` not, `&` and, `|` or, `^` one of both, and brackets. `A if !OE` drives only while OE is low, and is off else.
In a BGA, a word can be the number of a connected signal pin and the name of another pin. Then it is the number, and a note tells it.
When an input of a usual gate has no net, the output is off, and a note names the input.

KiSpice finds the pins of the chip by their numbers. When the names fit better, for example because the file is for another package, it uses the names, and a note tells it.
When some pins still do not agree with the file, a note names them. In both cases the table has a list for each pin: compare the table with the data sheet.
Some files count a bus from 1, where KiCad counts it from 0. Then KiSpice does not compare these numbers.
When the file has no `[End]`, a note tells that its last part can be missing.
Many files have only the signal pins, or no ground pin. Then KiSpice uses the supply pins of the part.

Some pins have more than one buffer, for example for 1.8 V, 2.5 V and 3.3 V. KiSpice takes the one that fits the supply on the bench. You can choose another one.

**Corner of the chip** chooses one of the three columns of the file. *Slow* has weak drivers, a large capacitance and a large package, and *Fast* the opposite.
Use *Fast* to look for ringing, and *Slow* to look for slow edges.

## The voltages at which an input switches

An input switches in the middle between `Vinl` and `Vinh` of the file. A gate with a Schmitt trigger (74x14, 74x17, 74x132) has two voltages. When the file does not have them, the part gets
the settings **VT_UP** and **VT_DOWN** and a note: set them to the values of the data sheet.

## The IBIS models of KiCad

KiCad can use an IBIS file for one pin: a symbol with the pins `GND` and `IN/OUT`, and the fields `Sim.Device` = `IBIS`, `Sim.Ibis.Pin` and `Sim.Ibis.Model`. KiSpice takes these parts from
KiCad and runs them as they are. For the chips on your board, use the file as the model of the part. `kispice import` cannot make a symbol from an IBIS file.

## How good the models are

- Against the numbers of the makers: a file tells the loads for its waveforms. KiSpice ran the chips of 22 files with these loads, 726 waveforms in all. The largest difference during an
  edge is below 1.7 % of its height in half of them, and above 28 % in a tenth of them. It is up to 60 % for some open-drain outputs: the capacitance in these files does not fit
  their own waveforms. It is up to 100 % for three files that only show the format: their waveforms have 3 or 4 points and end at other voltages than their own tables give.
- Against KiCad: 12 chips with 33 ohm in series, 10 pF and an input. At the worst moment, the voltages differ by 0.2 % to 3 % of the supply, and by 7 % for the 74AXP1T14, whose
  waveforms have a load of 5 kohm.
- Two more files have only one waveform for each edge. With the loads of the files, KiSpice differs by 3 % and 6 % from the waveforms, and KiCad by 35 % and 44 %.
- A file without waveforms gives only the time of an edge (`[Ramp]`). KiSpice makes a straight edge from it.

## Limits

- TD is the time from the input to the middle of the edge of the output. It is at least half an edge and 0.1 ns. A pulse of 0.6 TD ends about 7 % of TD too early at TD = 5 ns, and
  14 % too early at TD = 20 ns. A pulse of 0.3 TD gives no output at all.
- A DC sweep of a Schmitt trigger switches at VT_UP in both directions. A slow triangle in a transient shows both voltages.
- At the operating point, an oscillator stands still between the two levels. The supply current there is not real.
- The logic of an output has up to 2000 characters.
- KiSpice does not use pre-emphasis (`[Driver Schedule]`), `[External Model]`, submodels other than clamps, and elements between two pins (`[Series Pin Mapping]`). The part has a note when
  its file has one of them. It also does not use `[Package Model]` and AMI models.
- The package is one resistor, one inductor and one capacitor for each pin. The supply pins have only the resistor, because the file does not tell how they share the current.
- KiSpice contains no file of a chip maker. Get the files from the maker of the chip.

The code is in `kispice/parts/ibis.py` (reader), `buffers.py` (one buffer) and `chip.py` (the chip).
