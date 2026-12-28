# How the page is built

The page is plain JavaScript (ES modules) and CSS in `kispice/web/`. There is no build step and no library. The content policy permits scripts from the server only: no inline script, no `eval`,
no other host. [API.md](API.md) describes the server.

## Files

| File | What it does |
|---|---|
| css/style.css | the tokens (colours, type) and the controls that all modules use |
| js/core.js | gives the names of the next five files to all modules |
| js/numbers.js | numbers with units, as text and back |
| js/api.js | access to the server |
| js/elements.js | `h()`, icons, messages, dialogs, menus |
| js/state.js | the shared state `app`, the events, changes of the bench, jobs, selection, traces, colours |
| js/controls.js | panels, number boxes, sliders, lists, the menu of a net |
| js/tabs.js | the list of the tabs: their order, names and files |
| js/main.js | the frame: top bar, meter, banner, tabs, splitters, keys, help |
| js/report.js | the problem report dialog: shows the files, saves the zip, links to the issue page |
| js/sheet.js, js/board.js, css/views.css | the schematic and the PCB |
| js/plot.js, js/charts.js, css/plot.css | the plot, and small charts for the panels |
| js/power.js, js/tune.js, js/analyze.js, js/parts.js, js/debug.js, js/heat.js, js/emi.js, js/checks.js, css/panels.css | the tabs |
| js/cooling.js, js/shares.js, js/heat_reach.js, js/heat_compare.js | groups of the tab Heat, drawn by heat.js: cooling, where the heat comes from, how far it can go, comparison |
| js/emi_notes.js | sorts and formats notes for EMI |
| js/heat_notes.js | sorts and formats notes for Heat |

Each tab module exports `init(root)`. `main.js` calls it once after the first load: `app.info`, `app.state` and `app.op` are set. The module draws into `root` and then follows the events.
Tabs may import dedicated note-formatting helpers; those helpers do not export `init(root)`. Otherwise, modules use only `core.js` (and `charts.js`). They do not import each other. A module owns the content of its `root` and its CSS file, and nothing else.

## Events

`on(name, fn)` returns a function that ends it. `emit(name, data)` calls all.

| Event | Data | When |
|---|---|---|
| state | app.state | the bench, the models or the design changed |
| circuit | number | the circuit changed: older runs are out of date (also while a slider moves) |
| op | app.op | there is a new operating point |
| runs | app.runs | there is a new run, one is gone, or another run is on the page (`app.run`) |
| traces | app.traces | the list of traces changed |
| mode | V, dV, I, P | what a click measures. Also when `app.minus` (the net of the black lead) changes |
| select | {item, source} | `app.sel` changed. source: click, link, kicad or empty |
| hover | item or null | `app.hover` changed |
| view, sheet | text, number | `app.view` or `app.sheet` changed |
| sheets | | the schematic changed: ask for `sheetData()` and `sheetUrl()` again |
| board | app.board | the PCB was loaded, or its file changed |
| tab | {name, detail} | `openTab()`: detail is null or {ref}, {id}, {expr} |
| fit | | the key F: show everything |
| kicad-select | {refs, pads, nets} | the user selected something in the PCB editor: move the view to it |
| job, checks, heat, emi, board-focus, link, live, online, theme, closed | | see state.js. After `theme`, canvas code draws again (`cssVar()` gives the new colours) |

## Rules

- An item is `{kind: 'net', net}`, `{kind: 'part', ref}` or `{kind: 'pin', ref, num, net}`.
- Pointer over an item: `hover(item)`, and `hover(null)` when it leaves. Click: `pick(item, event)`. Right click on a net: `netMenu(net, x, y)`. The meter and the plot follow.
- Change the bench only with `editBench((bench) => { ... })`, `setPart()`, `setValue()` (for sliders) or `addEntry()`. They reject with `ApiError`: use `.catch(report)`, or `act(button, async () => ...)` for a button.
- `api.js` sends the server ID from the page with every request other than `GET`. If the event stream reconnects with a different ID, the page shows that KiSpice has ended.
- A panel draws with `panel(root, render)`. `draw()` draws now. `later()` waits while the user types in the panel or holds a mouse button on it: use it after `state`.
  The focus stays on the control with the same name. A button that changes its name needs `data-key`.
- While the user holds a slider, `state` events wait (`holdState`), but `op` events come. So live readings listen to `op` and change only their own text.
- `voltageOf()` gives `undefined` without data, and `null` for a net without a defined voltage. `lostWord(net)` is then "floating" or "unknown", and `lostText(net)` gives the
  reason. `fmtVolts()` and `fmt()` write the correct words. Never show 0 for them.
- Text comes from users and from model files: use `h()` with strings, never `innerHTML`.
- Colours: only the variables of css/style.css. Canvas code uses `cssVar('--ink')` and `voltColor(volts)`.
- In Analyze, Loop gain defaults to a recognized amplifier output; when there is no such default, choose a pin before Measure loop gain is enabled.

## Controls of core.js

`h(tag, props, ...children)`, `icon(name)`, `panel(root, render)`, `runStudy(state, draw, path, body)`, `numberBox({value, unit, title, onChange, empty, min, max})`, `slider(item, {onReset})`, `picker({value, options, onChange, title, placeholder, free})`,
`netOptions({ground})`, `menu(x, y, items)`, `netMenu(net, x, y)`, `dialog({title, body, buttons, wide})`, `toast(level, text, action)`, `act(button, work)`, `report(error)`, `degrees(text)` for a text of the server (`degC` becomes `°C`).
Numbers: `fmt(value, unit, digits, fixed)`, `fmtVolts(volts)`, `editText(value)`, `parseNumber(text)`. The comments in these files give the details.
A `numberBox` unit may be a getter; Tune validates Target in the current measurement unit before starting Find it.
Enter clears a number error when the field returns to its last accepted value.

CSS classes that exist: `btn` (`primary`, `danger`, `quiet`, `small`, `icon-only`, attribute `aria-pressed`), `seg`, `group` with `header` and `h3`, `row`, `grow`, `fields`, `table` with `num` and `tr.link`, `tr.marked`,
`badge` (`good`, `warn`, `bad`), `note` (`warning`, `error`), `empty`, `hint`, `code`, `ref` (a net or a part in a text), `tick`, `tip`, `log`.

## Tests

`node tests/ui/frame.mjs` (and the other files in `tests/ui/`) start the server on a copy of `examples/sensor-board` and use the page in a headless browser. They fail on any error of the console.
Pictures go to `build/ui/`.

## Look

Subject: a test bench for one KiCad project. Reader: a person who draws boards in KiCad and has a multimeter and an oscilloscope on the desk.
Job of the page: put a probe on a net, read what it does, change a value, see the change.

Idea: the circuit is the interface. The page is only the meter in the hand of the user. Strong colour belongs to the circuit (voltages, traces). The page around it is quiet.

### Colour

| Name | Light | Dark | Role |
|---|---|---|---|
| Mask | #E6EBE9 | #101D20 | page background (the green-black of a solder mask, almost neutral) |
| Panel | #F8FAF9 | #182A2E | panels, bars, inputs |
| Raised | #FFFFFF | #20363B | menus, dialogs, rows under the pointer |
| Line | #C5D1CD | #2F484E | borders, grid |
| Ink | #13262A | #E4ECE9 | text |
| Ink 2 | #4A6165 | #9BB1B0 | secondary text |
| Marker | #FFDD33 | #FFDD33 | the highlighter pen: everything that the user marked: the probe mode, the selected net and part, the slider in the hand. Always a fill or a halo with dark ink on it, never a text colour, never a plain button |

Status: good #1E7F55 / #55C08F, warning #A85F00 / #F0A04B, bad #C0272D / #FF7B72.
Voltage scale (square root of the voltage over the largest voltage): violet (negative), grey (0 V), blue, teal, orange, red (highest). A floating net is magenta and dashed.
Traces: ten colours with a light and a dark version. No trace is yellow, because yellow means "marked".

### Type

- Barlow Semi Condensed (OFL, in web/fonts) 400, 500, 600 for all text and numbers. Numbers use tabular figures. It has the narrow, open forms of instrument panels, so tables fit in 360 px.
- The monospace font of the system for code only: expressions, net names, SPICE text.
- Base sizes: 14 px body text, 13 px tables and hints, 15 px panel titles, and 27 px for the numeric meter. Individual panels and the empty meter can override these sizes.

### Layout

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

### Signature

The meter and the marker. The meter is one large number above the circuit. It always reads the thing under the pointer, as a multimeter does, and keeps the last selected thing.
The marker is the yellow halo that a person draws with a highlighter on a printed schematic: a selected net is marked in yellow on every sheet, on the board, in the tables and in the plot legend.

### Dials

Density 8, variance 3, motion 2 (only state changes, 120 ms, opacity and transform; none with prefers-reduced-motion).

### Rules

- The page needs a window of 1100 x 700 or more. The views get the space: the side panel is 300 to 620 px, the plot 140 px to 65 % of the height, both with a splitter. Below 1180 px the project name goes away first.
- Sentence case. No capitals with tracking. No icon without a label or a title. No card in a card: a panel has rows and lines.
- A control says what happens: "Add supply", "Find the fault", "Write to the schematic".
- A value that is not known shows "floating" or "no data", never 0.
- An error says what is wrong and what to do next, next to the control that caused it.
- Keyboard: every control can be reached, visible focus ring (2 px, ink colour, 2 px offset).
- Colour literals only in the token block of style.css. Canvas code reads them with cssVar().
- Gaps are small, mostly 4 to 8 px. This is a tool, not a page to read: the circuit, the plot and a table must fit on one screen. A linter for web pages reports this scale as too tight.
