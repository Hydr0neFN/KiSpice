# Page design of KiSpice

Subject: a test bench for one KiCad project. Reader: a person who draws boards in KiCad and has a multimeter and an oscilloscope on the desk.
Job of the page: put a probe on a net, read what it does, change a value, see the change.

Idea: the circuit is the interface. The page is only the meter in the hand of the user. Strong colour belongs to the circuit (voltages, traces). The page around it is quiet.

## Colour

| Name | Light | Dark | Role |
|---|---|---|---|
| Mask | #E6EBE9 | #101D20 | page background (the green-black of a solder mask, almost neutral) |
| Panel | #F8FAF9 | #182A2E | panels, bars, inputs |
| Raised | #FFFFFF | #20363B | menus, dialogs, rows under the pointer |
| Line | #C5D1CD | #2B4349 | borders, grid |
| Ink | #13262A | #E4ECE9 | text |
| Ink 2 | #4A6165 | #9BB1B0 | secondary text |
| Marker | #FFDD33 | #FFDD33 | the highlighter pen: everything that the user marked: the probe mode, the selected net and part, the slider in the hand. Always a fill or a halo with dark ink on it, never a text colour, never a plain button |

Status: good #1E7F55 / #55C08F, warning #A85F00 / #F0A04B, bad #C0272D / #FF7B72.
Voltage scale (square root of the voltage over the largest voltage): violet (negative), grey (0 V), blue, teal, orange, red (highest). A floating net is magenta and dashed.
Traces: ten colours with a light and a dark version. No trace is yellow, because yellow means "marked".

## Type

- Barlow Semi Condensed (OFL, in web/fonts) 400, 500, 600 for all text and numbers. Numbers use tabular figures. It has the narrow, open forms of instrument panels, so tables fit in 360 px.
- The monospace font of the system for code only: expressions, net names, SPICE text.
- Sizes: 13 px text, 12 px tables and hints, 15 px panel titles, 26 px meter.

## Layout

One screen, no page scroll. The views get the space.

```
+------------------------------------------------------------------------------------------+
| KiSpice  board name  sheet v | Schematic PCB Both | Transient v 50m | Run Live | u r | o t ? |
+-------------------------------------------------------------------+----------------------+
| V  dV  I  P    1.1400 V   V(/AMP_OUT)  3 pins, U2 drives it       | Power Tune Parts ... |
|-------------------------------------------------------------------|                      |
|                                                                   |  the tab             |
|                  schematic or PCB                                 |                      |
|                                                                   |                      |
+-------------------------------------------------------------------+                      |
| plot: legend, panes, cursors, measurements (from the first trace) |                      |
+-------------------------------------------------------------------+----------------------+
```

## Signature

The meter and the marker. The meter is one large number above the circuit. It always reads the thing under the pointer, as a multimeter does, and keeps the last selected thing.
The marker is the yellow halo that a person draws with a highlighter on a printed schematic: a selected net is marked in yellow on every sheet, on the board, in the tables and in the plot legend.

## Dials

Density 8, variance 3, motion 2 (only state changes, 120 ms, opacity and transform; none with prefers-reduced-motion).

## Rules

- The page needs a window of 1100 x 700 or more. The views get the space: the side panel is 300 to 620 px, the plot 140 px to 65 % of the height, both with a splitter. Below 1180 px the project name goes away first.
- Sentence case. No capitals with tracking. No icon without a label or a title. No card in a card: a panel has rows and lines.
- A control says what happens: "Add supply", "Find the fault", "Write to the schematic".
- A value that is not known shows "floating" or "no data", never 0.
- An error says what is wrong and what to do next, next to the control that caused it.
- Keyboard: every control can be reached, visible focus ring (2 px, ink colour, 2 px offset).
- Colour literals only in the token block of style.css. Canvas code reads them with cssVar().
- Gaps are small, mostly 4 to 8 px. This is a tool, not a page to read: the circuit, the plot and a table must fit on one screen. A linter for web pages reports this scale as too tight.
