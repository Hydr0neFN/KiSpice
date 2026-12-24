# How the page is built

The page is plain JavaScript (ES modules) and CSS in `kispice/web/`. There is no build step and no library. The content policy permits scripts from the server only: no inline script, no `eval`,
no other host. It works in Chrome, Safari and Firefox of the last two years. [DESIGN.md](DESIGN.md) holds the look, [API.md](API.md) the server.

## Files

| File | What it does |
|---|---|
| js/core.js | the shared state `app`, the events, access to the server, numbers, colours, and the controls that all modules use |
| js/main.js | the frame: top bar, meter, banner, tabs, splitters, keys, help |
| js/sheet.js, js/board.js, views.css | the schematic and the PCB |
| js/plot.js, js/charts.js, plot.css | the plot, and small charts for the panels |
| js/power.js, js/tune.js, js/parts.js, js/debug.js, js/checks.js, panels.css | the tabs |

Each module exports `init(root)`. `main.js` calls it once after the first load: `app.info`, `app.state` and `app.op` are set. The module draws into `root` and then follows the events.
Modules use only `core.js` (and `charts.js`). They do not import each other. A module owns the content of its `root` and its CSS file, and nothing else.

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
| job, checks, link, live, online, theme, closed | | see core.js. After `theme`, canvas code draws again (`cssVar()` gives the new colours) |

## Rules

- An item is `{kind: 'net', net}`, `{kind: 'part', ref}` or `{kind: 'pin', ref, num, net}`.
- Pointer over an item: `hover(item)`, and `hover(null)` when it leaves. Click: `pick(item, event)`. Right click on a net: `netMenu(net, x, y)`. The meter and the plot follow.
- Change the bench only with `editBench((bench) => { ... })`, `setPart()`, `setValue()` (for sliders) or `addEntry()`. They reject with `ApiError`: use `.catch(report)`, or `act(button, async () => ...)` for a button.
- A panel draws again after `state`. It must not take the focus away and must not lose what the user types: when an input of the panel has the focus, wait for its `blur`, or change only the parts that differ.
- While the user holds a slider, `state` events wait (`holdState`), but `op` events come. So live readings listen to `op` and change only their own text.
- A value that is not known is `undefined` in `voltageOf()`, a floating net is `null`. `fmtVolts()` and `fmt()` write the correct words. Never show 0 for them.
- Text comes from users and from model files: use `h()` with strings, never `innerHTML`.
- Colours: only the variables of style.css. Canvas code uses `cssVar('--ink')` and `voltColor(volts)`.

## Controls of core.js

`h(tag, props, ...children)`, `icon(name)`, `numberBox({value, unit, title, onChange, empty, min, max})`, `slider(item, {onReset})`, `picker({value, options, onChange, title, placeholder, free})`,
`netOptions({ground})`, `menu(x, y, items)`, `netMenu(net, x, y)`, `dialog({title, body, buttons, wide})`, `toast(level, text, action)`, `act(button, work)`, `report(error)`.
Numbers: `fmt(value, unit, digits, fixed)`, `fmtVolts(volts)`, `editText(value)`, `parseNumber(text)`. The comments in core.js give the details.

CSS classes that exist: `btn` (`primary`, `danger`, `quiet`, `small`, `icon-only`, attribute `aria-pressed`), `seg`, `group` with `header` and `h3`, `row`, `grow`, `fields`, `table` with `num` and `tr.link`, `tr.marked`,
`badge` (`good`, `warn`, `bad`), `note` (`warning`, `error`), `empty`, `hint`, `code`, `ref` (a net or a part in a text), `tick`, `tip`, `log`.

## Tests

`node tests/ui/frame.mjs` (and the other files in `tests/ui/`) start the server on a copy of `examples/sensor-board` and use the page in a headless browser. They fail on any error of the console.
Pictures go to `build/ui/`.
