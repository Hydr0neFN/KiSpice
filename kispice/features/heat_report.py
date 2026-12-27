"""Standalone HTML heat report: one file that opens without KiSpice or a network."""

from __future__ import annotations

import base64
import html
import json
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import __version__
from ..sim.cooling import BOX_U, PLATE_H
from ..thermal.picture import COLOURS, png
from ..values import with_unit

KNOWN_HEAT_KEYS = ("ambient", "h", "position", "copper", "thickness", "cell", "traces", "pads", "parts", "air", "plate", "plate_side", "plate_h", "box", "box_u")
KNOWN_PART_KEYS = ("power", "ja", "jb", "jc", "limit")
_PART_NAMES = {"tc": ("temperature coefficient", "1/K"), "sink": ("heatsink to air", "K/W"), "rcs": ("case to heatsink", "K/W"), "jct": ("junction to top", "K/W")}
_SHARE_NAMES = {"self": "Self", "copper": "Copper", "plate": "Cold plate", "box": "Air in the box", "rest": "Rest"}

_STATE_TEXT = {
    "ok": ("ok", "state-ok", ""),
    "near limit": ("near limit", "state-near", "[!]"),
    "too hot": ("too hot", "state-hot", "[X]"),
    "runaway": ("runaway", "state-runaway", "[!!]"),
    "no data": ("no data", "state-nodata", "[?]"),
    "none": ("none", "state-none", "[-]"),
}

_CSS = """\
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 20px 16px 32px;
  background: #ffffff;
  color: #13262a;
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", "Noto Sans TC", sans-serif;
}
main { max-width: 1100px; margin: 0 auto; }
h1 { margin: 0 0 6px; font-size: 24px; line-height: 1.2; }
h3 { margin: 14px 0 4px; font-size: 14px; }
h2 { margin: 22px 0 8px; padding-bottom: 4px; border-bottom: 2px solid #13262a; font-size: 16px; }
p { margin: 4px 0 8px; }
.meta { color: #3f5559; font-size: 13px; margin: 0 0 8px; }
.estimate { margin: 8px 0 0; padding: 8px 10px; border-left: 4px solid #3f5559; background: #f4f6f6; font-size: 13px; }
.stale {
  margin: 0 0 14px;
  padding: 10px 12px;
  border: 2px solid #8a4b00;
  border-left-width: 6px;
  background: #fff6e6;
  color: #4d2900;
  font-weight: 600;
}
.overall {
  display: inline-block;
  padding: 2px 8px;
  margin-left: 8px;
  border: 1px solid #13262a;
  font-size: 13px;
  font-weight: 600;
  vertical-align: middle;
}
.overall-ok { background: #e8f3ef; border-color: #0f6246; color: #0a4230; }
.overall-warn { background: #fff4e0; border-color: #8a4b00; color: #5c3200; border-style: dashed; }
.overall-bad { background: #fceaea; border-color: #9e1b1f; color: #6e0f12; border-width: 2px; }
.summary-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 8px;
  margin-top: 8px;
}
.metric { border: 1px solid #b8c4c0; padding: 8px 10px; background: #fafbfb; }
.metric-label { font-size: 12px; color: #3f5559; }
.metric-value { font-size: 15px; font-weight: 600; margin-top: 2px; font-variant-numeric: tabular-nums; }
.maps { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; margin-top: 8px; }
.map-panel { border: 1px solid #b8c4c0; padding: 8px; background: #ffffff; }
.map-title { font-size: 13px; font-weight: 600; margin: 0 0 6px; }
.map-svg { display: block; width: 100%; height: auto; max-height: 440px; background: #f4f6f6; }
.map-svg image { image-rendering: pixelated; }
.map-label { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-weight: 700; }
.legend { display: flex; align-items: center; gap: 8px; margin-top: 10px; font-size: 12px; font-variant-numeric: tabular-nums; }
.legend svg { flex: 1; max-width: 340px; height: 14px; border: 1px solid #13262a; }
table {
  width: 100%;
  border-collapse: collapse;
  margin-top: 6px;
  font-size: 13px;
  break-inside: auto;
}
thead { display: table-header-group; }
tr { break-inside: avoid; }
th, td {
  padding: 5px 7px;
  border: 1px solid #c8d2ce;
  text-align: left;
  vertical-align: top;
}
th { background: #edf1f0; font-weight: 600; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
td.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.wrap { word-break: break-word; overflow-wrap: anywhere; }
.state {
  display: inline-block;
  padding: 1px 6px;
  border: 1px solid #6b7d80;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
}
.state-ok { background: #e8f3ef; border-color: #0f6246; color: #0a4230; }
.state-near { background: #fff4e0; border-color: #8a4b00; color: #5c3200; border-style: dashed; }
.state-hot { background: #fceaea; border-color: #9e1b1f; color: #6e0f12; border-left-width: 4px; }
.state-runaway { background: #f8dada; border-color: #6e0f12; color: #4d080a; border-width: 2px; }
.state-nodata { background: #f0f2f2; border-color: #556669; color: #2f3f42; border-style: dotted; }
.state-none { background: #ffffff; border-color: #b8c4c0; color: #4e6063; }
.origin {
  display: inline-block;
  padding: 1px 5px;
  border: 1px solid #8a9a9d;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;
}
.origin-typed { background: #e8f0f8; border-color: #1d4e89; color: #12345c; }
.origin-typical { background: #fff4e0; border-color: #8a4b00; color: #5c3200; border-style: dashed; }
.origin-default { background: #f0f2f2; border-color: #556669; color: #2f3f42; }
.origin-simulated { background: #e8f3ef; border-color: #0f6246; color: #0a4230; }
.shares { display: flex; height: 8px; min-width: 120px; margin-bottom: 3px; border: 1px solid #556669; background: #ffffff; }
.shares span { display: block; border-right: 1px solid #ffffff; background: #7d9094; }
.shares .share-self { background: #b3441e; }
.shares .share-copper { background: #c98a2b; }
.share-key { display: inline-block; margin-right: 10px; }
.share-key i { display: inline-block; width: 10px; height: 8px; vertical-align: middle; margin-right: 3px; border: 1px solid #556669; }
.share-key .share-self { background: #b3441e; }
.share-key .share-copper { background: #c98a2b; }
.share-key .share-part { background: #7d9094; }
.silent { font-size: 12px; color: #3f5559; margin-top: 6px; }
.notes { margin: 6px 0 0; padding-left: 18px; }
.notes li { margin: 2px 0; }
.empty { color: #3f5559; font-style: italic; margin: 6px 0; }
@media print {
  body { padding: 0; font-size: 11px; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  main { max-width: none; }
  * { box-shadow: none !important; text-shadow: none !important; }
  h2 { margin-top: 14px; break-after: avoid; }
  .map-panel, .metric, .stale, .estimate { break-inside: avoid; }
  .map-svg { max-height: 260px; }
  th, td { padding: 3px 5px; }
}
"""

def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fmt_when(when: Any) -> str:
    """Return date, time and offset. %Z is a text in the language of Windows, so it is not used."""
    if when is None or when == "":
        when = datetime.now().astimezone()
    elif _is_num(when):
        when = datetime.fromtimestamp(float(when)).astimezone()
    if not isinstance(when, datetime):
        return str(when)
    zone = when.strftime("%z")
    return when.strftime("%Y-%m-%d %H:%M") + (" (UTC%s:%s)" % (zone[:3], zone[3:5]) if zone else "")


def _fmt_power(value: Any) -> str:
    if not _is_num(value):
        return "unknown"
    v = float(value)
    return with_unit(v if abs(v) >= 1e-9 else 0.0, "W")


def _fmt_flow(value: Any, unit: str) -> str:
    if not _is_num(value):
        return "-"
    v = float(value)
    return with_unit(v if abs(v) >= 1e-9 else 0.0, unit)


def _fmt_temp(value: Any, unit: str = "") -> str:
    if not _is_num(value):
        return "-"
    return ("%.1f %s" % (float(value), unit)).strip()


def _fmt_other(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _analysis_text(bench: Mapping[str, Any]) -> str:
    analysis = bench.get("analysis")
    if not isinstance(analysis, Mapping):
        return "unknown"
    kind = str(analysis.get("type") or "op")
    if kind == "op":
        return "Operating point"
    if kind == "tran":
        stop = analysis.get("stop")
        return "Transient, %s" % stop if stop not in (None, "") else "Transient"
    if kind == "ac":
        return "AC, %s to %s" % (analysis.get("start", "?"), analysis.get("stop", "?"))
    if kind == "dc":
        return "DC sweep, %s from %s to %s" % (analysis.get("source", "?"), analysis.get("start", "?"), analysis.get("stop", "?"))
    return kind


def _overall_state(answer: Mapping[str, Any]) -> Tuple[str, str]:
    raw = str(answer.get("state") or "unknown")
    unknown = list(answer.get("unknown") or [])
    blind = list(answer.get("blind") or [])
    if raw == "settled":
        if unknown or blind or answer.get("doubts"):
            return "Not complete", "overall-warn"
        return "Settled", "overall-ok"
    if raw == "too hot":
        return "Too hot", "overall-bad"
    if raw == "runaway":
        return "Thermal runaway", "overall-bad"
    if raw == "not settled":
        return "Not settled", "overall-warn"
    return raw.capitalize(), "overall-warn"


def _part_temp_text(part: Mapping[str, Any]) -> str:
    low, high, top = part.get("low"), part.get("high"), part.get("top")
    if not _is_num(low) and not _is_num(high):
        base = "no data"
    elif _is_num(low) and _is_num(high) and float(high) - float(low) >= 0.1:
        base = "%.1f to %.1f" % (float(low), float(high))
    else:
        val = high if _is_num(high) else low
        base = "%.1f" % float(val)
    if _is_num(top):
        base += ", peak %.1f" % float(top)
    if part.get("how") == "board" and base != "no data":
        base += " (board)"
    return base


def _hot_rank(part: Mapping[str, Any]) -> float:
    for key in ("top", "high", "board"):
        if _is_num(part.get(key)):
            return float(part[key])
    return -1e9


def _hottest_part(parts: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    active = [p for p in parts if p.get("source") != "none"]
    if not active:
        return None
    runaway = [p for p in active if p.get("state") == "runaway"]
    if runaway:
        return runaway[0]
    with_temp = [p for p in active if any(_is_num(p.get(k)) for k in ("top", "high", "board"))]
    return max(with_temp, key=_hot_rank) if with_temp else active[0]


def _state_badge(state: Any) -> str:
    key = str(state or "no data")
    label, cls, mark = _STATE_TEXT.get(key, (key, "state-nodata", "[?]"))
    return '<span class="state %s">%s</span>' % (cls, _esc((mark + " " + label).strip()))


def _origin_badge(origin: str) -> str:
    cls = {
        "typed": "origin-typed",
        "typical": "origin-typical",
        "default": "origin-default",
        "board file": "origin-default",
        "assumed": "origin-typical",
        "simulated": "origin-simulated",
    }.get(origin, "origin-default")
    return '<span class="origin %s">%s</span>' % (cls, _esc(origin))


def _legend_svg(low: float, high: float) -> str:
    stops = []
    last = len(COLOURS) - 1
    for i, (r, g, b) in enumerate(COLOURS):
        pct = 100.0 * i / last if last else 0.0
        stops.append('<stop offset="%.1f%%" stop-color="rgb(%d,%d,%d)"/>' % (pct, r, g, b))
    return (
        '<div class="legend">'
        '<span>%s</span>'
        '<svg viewBox="0 0 200 14" preserveAspectRatio="none" role="img" aria-label="Temperature colour scale">'
        '<defs><linearGradient id="temp-scale" x1="0%%" y1="0%%" x2="100%%" y2="0%%">%s</linearGradient></defs>'
        '<rect x="0" y="0" width="200" height="14" fill="url(#temp-scale)"/>'
        '</svg>'
        '<span>%s</span>'
        '</div>'
    ) % (_esc(_fmt_temp(low, "°C")), "".join(stops), _esc(_fmt_temp(high, "°C")))


def _label_place(text: str, x: float, y: float, size: float, dot: float, edge: Tuple[float, float, float, float],
                 taken: List[Tuple[float, float, float, float]]) -> Tuple[float, float, str]:
    """Return x, y and the anchor of a label near its dot. It takes the place that covers the least of the labels before it."""
    wide, gap = 0.62 * size * len(text), 1.6 * dot
    best: Optional[Tuple[float, Tuple[float, float, float, float], Tuple[float, float, str]]] = None
    for step in (-gap, size, -gap - size, 2 * size, -gap - 2 * size, 3 * size):
        for anchor, left in (("start", x + gap), ("end", x - gap - wide)):
            box = (left, y + step - 0.8 * size, left + wide, y + step + 0.2 * size)
            bad = sum(max(0.0, min(box[2], t[2]) - max(box[0], t[0])) * max(0.0, min(box[3], t[3]) - max(box[1], t[1])) for t in taken)
            bad += 10 * size * (max(0.0, edge[0] - box[0]) + max(0.0, box[2] - edge[2]) + max(0.0, edge[1] - box[1]) + max(0.0, box[3] - edge[3]))
            if best is None or bad < best[0] - 1e-9:
                best = bad, box, (x + gap if anchor == "start" else x - gap, y + step, anchor)
    assert best is not None
    taken.append(best[1])
    return best[2]


def _map_section(answer: Mapping[str, Any], board: Any) -> str:
    m = answer.get("map")
    if not isinstance(m, Mapping):
        return '<h2>Temperature map</h2><p class="empty">No board file: no temperature map.</p>'
    layers = m.get("layers") or []
    nx = int(m.get("nx") or 0)
    ny = int(m.get("ny") or 0)
    cell = float(m.get("cell") or 1.0)
    x0 = float(m.get("x") or 0.0)
    y0 = float(m.get("y") or 0.0)
    low = float(m.get("low") or 0.0)
    high = low if m.get("high") is None else float(m["high"])
    if not layers or nx <= 0 or ny <= 0:
        return '<h2>Temperature map</h2><p class="empty">No temperature map data.</p>'

    shown: List[Tuple[Mapping[str, Any], str]]
    if len(layers) > 1:
        shown = [(layers[0], "top"), (layers[-1], "bottom, seen from top")]
    else:
        shown = [(layers[0], "only copper layer")]

    zoom = max(1, round(600 / max(nx, ny)))
    w_mm = nx * cell
    h_mm = ny * cell
    font_size = max(1.6, min(4.2, min(w_mm, h_mm) * 0.055))
    dot_r = max(0.35, font_size * 0.16)
    stroke_w = font_size * 0.28

    fp_by_ref: Dict[str, Mapping[str, Any]] = {}
    if board is not None:
        for fp in getattr(board, "footprints", ()) or ():
            if isinstance(fp, Mapping) and fp.get("ref"):
                fp_by_ref[str(fp["ref"])] = fp

    parts = [p for p in (answer.get("parts") or []) if p.get("source") != "none" and any(_is_num(p.get(k)) for k in ("top", "high", "board"))]
    parts.sort(key=lambda p: (-_hot_rank(p), str(p.get("ref") or "")))
    top_refs = [str(p["ref"]) for p in parts[:10]]

    panels: List[str] = []
    for idx, (layer, side_note) in enumerate(shown):
        values = layer.get("values") or []
        raw_png = png([values], nx, ny, low, high, zoom)
        b64 = base64.b64encode(raw_png).decode("ascii")
        name = str(layer.get("name") or ("layer %d" % (idx + 1)))

        labels: List[str] = []
        taken: List[Tuple[float, float, float, float]] = []
        for ref in top_refs:
            fp = fp_by_ref.get(ref)
            if fp is None:
                continue
            fp_side = str(fp.get("side") or "F")
            if len(shown) > 1:
                if idx == 0 and fp_side == "B":
                    continue
                if idx == 1 and fp_side != "B":
                    continue
            fx = float(fp.get("x", 0.0))
            fy = float(fp.get("y", 0.0))
            tx, ty, anchor = _label_place(ref, fx, fy, font_size, dot_r, (x0, y0, x0 + w_mm, y0 + h_mm), taken)
            labels.append(
                '<circle cx="%.3f" cy="%.3f" r="%.3f" fill="#111111" stroke="#ffffff" stroke-width="%.3f"/>'
                '<text class="map-label" x="%.3f" y="%.3f" font-size="%.3f" text-anchor="%s" '
                'fill="#111111" stroke="#ffffff" stroke-width="%.3f" stroke-linejoin="round" '
                'paint-order="stroke">%s</text>'
                % (fx, fy, dot_r, dot_r * 0.45, tx, ty, font_size, anchor, stroke_w, _esc(ref))
            )

        panels.append(
            '<figure class="map-panel" style="margin:0">'
            '<figcaption class="map-title">%s (%s)</figcaption>'
            '<svg class="map-svg" viewBox="%.3f %.3f %.3f %.3f" role="img" aria-label="%s temperature map">'
            '<image x="%.3f" y="%.3f" width="%.3f" height="%.3f" preserveAspectRatio="none" href="data:image/png;base64,%s"/>'
            '%s'
            '</svg>'
            '</figure>'
            % (_esc(name), _esc(side_note), x0, y0, w_mm, h_mm, _esc(name), x0, y0, w_mm, h_mm, b64, "".join(labels))
        )

    note = "" if board is not None else '<p class="empty">No board file: part positions are not shown on the map.</p>'
    return (
        '<h2>Temperature map</h2>'
        '<div class="maps">%s</div>'
        '%s'
        '%s'
    ) % ("".join(panels), _legend_svg(low, high), note)


def _summary_section(answer: Mapping[str, Any], bench: Mapping[str, Any]) -> str:
    parts = list(answer.get("parts") or [])
    active = [p for p in parts if p.get("source") != "none"]
    hot = _hottest_part(parts)
    if hot is None:
        hot_text = "none"
    elif hot.get("state") == "runaway":
        hot_text = "%s (runaway)" % hot.get("ref", "?")
    elif _is_num(hot.get("top")) and (not _is_num(hot.get("high")) or float(hot["top"]) > float(hot["high"])):
        hot_text = "%s, peak %s" % (hot.get("ref", "?"), _fmt_temp(hot["top"], "°C"))
    elif _is_num(hot.get("high")):
        hot_text = "%s, %s" % (hot.get("ref", "?"), _fmt_temp(hot["high"], "°C"))
    elif _is_num(hot.get("board")):
        hot_text = "%s, %s board" % (hot.get("ref", "?"), _fmt_temp(hot["board"], "°C"))
    else:
        hot_text = "%s (no data)" % hot.get("ref", "?")

    above = sum(1 for p in active if p.get("state") in ("too hot", "runaway"))
    near = sum(1 for p in active if p.get("state") == "near limit")
    unknown = list(answer.get("unknown") or [])
    blind = list(answer.get("blind") or [])
    window = str(answer.get("window") or "").strip()
    analysis_desc = _analysis_text(bench)
    if window:
        analysis_desc = "%s (%s)" % (analysis_desc, window)

    unknown_text = "%d" % len(unknown) if not unknown else "%d: %s" % (len(unknown), ", ".join(str(x) for x in unknown))
    blind_text = "%d" % len(blind) if not blind else "%d: %s" % (len(blind), ", ".join(str(x) for x in blind))

    cards = [
        ("Ambient", _fmt_temp(answer.get("ambient"), "°C")),
        ("Analysis and window", analysis_desc),
        ("Hottest part", hot_text),
        ("Above / near limit", "%d above, %d near" % (above, near)),
        *([("Air in the box (estimate)", _fmt_temp(answer["inside"], "°C"))] if _is_num(answer.get("inside")) else []),
        ("Unknown power", unknown_text),
        ("Blind (no thermal resistance)", blind_text),
    ]
    body = "".join(
        '<div class="metric"><div class="metric-label">%s</div><div class="metric-value">%s</div></div>'
        % (_esc(label), _esc(value))
        for label, value in cards
    )
    return '<h2>Summary</h2><div class="summary-grid">%s</div>' % body


def _parts_section(answer: Mapping[str, Any], project: Any) -> str:
    parts = list(answer.get("parts") or [])
    active = [p for p in parts if p.get("source") != "none"]
    silent = [str(p.get("ref") or "") for p in parts if p.get("source") == "none"]
    comps = getattr(getattr(project, "design", None), "components", {}) or {}

    if not active:
        body = '<p class="empty">No parts with power in this result.</p>'
    else:
        rows = []
        for p in active:
            ref = str(p.get("ref") or "")
            comp = comps.get(ref)
            value = str(getattr(comp, "value", "") or "") if comp is not None else ""
            limit = p.get("limit")
            limit_text = _fmt_temp(limit) + (" typical" if _is_num(limit) and p.get("limit_typical") else "")
            margin = p.get("margin")
            dist_text = _fmt_temp(margin) if _is_num(margin) else "-"
            rows.append(
                '<tr>'
                '<td class="mono">%s</td>'
                '<td class="wrap">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td>%s</td>'
                '</tr>'
                % (
                    _esc(ref),
                    _esc(value or "-"),
                    _esc("unknown" if p.get("source") == "unknown" or p.get("power") is None else _fmt_power(p.get("power"))),
                    _esc(_fmt_temp(p.get("board"))),
                    _esc(_part_temp_text(p)),
                    _esc(limit_text),
                    _esc(dist_text),
                    _state_badge(p.get("state")),
                )
            )
        body = (
            '<table>'
            '<thead><tr>'
            '<th>Ref</th><th>Value</th><th class="num">Power</th><th class="num">Board (°C)</th>'
            '<th class="num">Part (°C)</th><th class="num">Limit (°C)</th><th class="num">Distance (K)</th><th>State</th>'
            '</tr></thead>'
            '<tbody>%s</tbody>'
            '</table>'
        ) % "".join(rows)

    silent_line = (
        '<p class="silent">Parts without power (%d): %s</p>' % (len(silent), _esc(", ".join(silent)))
        if silent else ""
    )
    return '<h2>Parts</h2>%s%s' % (body, silent_line)


def _copper_section(answer: Mapping[str, Any]) -> str:
    copper = answer.get("copper")
    if copper is None:
        return '<h2>Copper</h2><p class="empty">Copper currents were not calculated.</p>'
    state = str(copper.get("state") or "settled")
    extra = "" if state == "settled" else " (%s)" % state
    head = '<p>Total copper loss: <strong>%s</strong>%s</p>' % (_esc(_fmt_flow(copper.get("loss"), "W")), _esc(extra))
    nets = list(copper.get("nets") or [])
    if nets:
        rows = []
        for n in nets:
            density = n.get("density")
            dens_text = "%.1f" % float(density) if _is_num(density) else "-"
            via_text = _fmt_flow(n.get("via_current"), "A") if n.get("vias") else "-"
            rows.append(
                '<tr>'
                '<td class="mono wrap">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '<td class="num">%s</td>'
                '</tr>'
                % (
                    _esc(n.get("net", "")),
                    _esc(_fmt_flow(n.get("loss"), "W")),
                    _esc(_fmt_flow(n.get("drop"), "V")),
                    _esc(dens_text),
                    _esc(via_text),
                )
            )
        tbl = (
            '<table>'
            '<thead><tr>'
            '<th>Net</th><th class="num">Loss</th><th class="num">Drop</th><th class="num">Hottest A/mm²</th><th class="num">Via A</th>'
            '</tr></thead>'
            '<tbody>%s</tbody>'
            '</table>'
        ) % "".join(rows)
    else:
        tbl = '<p class="empty">No solved nets.</p>'

    open_rows = list(copper.get("open") or [])
    open_html = ""
    if open_rows:
        items = "".join(
            '<li><span class="mono">%s</span> (%s): %s</li>'
            % (_esc(e.get("end", "")), _esc(e.get("net", "")), _esc(", ".join(str(c) for c in (e.get("choices") or [])) or "no pads"))
            for e in open_rows
        )
        open_html = '<p>Bench terminals without a chosen pad:</p><ul class="notes">%s</ul>' % items
    return '<h2>Copper</h2>%s%s%s' % (head, tbl, open_html)


def _fmt_kelvin(value: float) -> str:
    return "<0.01 K" if 0 < abs(value) < 0.005 else (("%.1f K" if abs(value) >= 0.1 else "%.2f K") % value).replace("-", "−")


def _shares_section(answer: Mapping[str, Any]) -> str:
    """Show who heats the hottest parts. The bar repeats the text, so that nobody needs the colours."""
    head = "<h2>Where the heat comes from</h2>"
    rows = []
    for p in answer.get("parts") or []:
        shares = [s for s in (p.get("shares") or []) if isinstance(s, Mapping) and _is_num(s.get("kelvin"))]
        total = sum(float(s["kelvin"]) for s in shares)
        signed = any(float(s["kelvin"]) < 0 for s in shares)  # a cold plate takes heat away. Then a percentage of the rise says nothing
        if total <= 0 and not signed:
            continue
        bar, texts = [], []
        for s in shares:
            what = str(s.get("what") or "")
            part = 0.0 if signed else 100.0 * float(s["kelvin"]) / total
            name = str(s.get("ref") or "") or _SHARE_NAMES.get(what) or what.capitalize() or "Other"
            bar.append('<span class="share-%s" style="width:%.1f%%"></span>' % (what if what in _SHARE_NAMES else "part", part))
            texts.append("%s %s" % (name, _fmt_kelvin(float(s["kelvin"]))) + ("" if signed else " (%s)" % ("<1%" if 0 < part < 0.5 else "%.0f%%" % part)))
        rows.append('<tr><td class="mono">%s</td><td class="num">%s</td><td class="wrap">%s%s</td></tr>'
                    % (_esc(p.get("ref") or ""), _esc(_fmt_kelvin(total)), "" if signed else '<div class="shares" aria-hidden="true">%s</div>' % "".join(bar), _esc(", ".join(texts))))
    if not rows:
        state = str(answer.get("state") or "")
        return head + '<p class="empty">No shares%s.</p>' % (": the result is %s" % _esc(state) if state in ("runaway", "not settled") else " in this result")
    return head + (
        '<table><thead><tr><th>Ref</th><th class="num">Rise</th><th>Shares of the rise</th></tr></thead><tbody>%s</tbody></table>'
        '<p class="silent"><span class="share-key"><i class="share-self"></i>self</span><span class="share-key"><i class="share-copper"></i>copper</span><span class="share-key"><i class="share-part"></i>other parts</span></p>'
        '<p class="silent">The hottest parts on the board, with the cooling of this result. A part that is switched off changes the rest, so its share is not what the temperature would drop.</p>'
    ) % "".join(rows)


def _cooling_rows(hcfg: Mapping[str, Any]) -> List[str]:
    """Return a row for each cooling setting in use. The assumed values are those of sim/cooling.py."""
    given = lambda key: hcfg.get(key) not in (None, "")  # noqa: E731
    rows = []
    if given("air"):
        rows.append(_basis_row("air speed", "%s m/s%s" % (_fmt_other(hcfg["air"]), " (not used, the typed h wins)" if given("h") else ""), "typed"))
    if given("plate"):
        rows.append(_basis_row("cold plate", "%s °C on the %s face" % (_fmt_other(hcfg["plate"]), hcfg.get("plate_side") or "bottom"), "typed"))
        rows.append(_basis_row("gap to the cold plate", "%s W/m²K" % (_fmt_other(hcfg["plate_h"]) if given("plate_h") else "%g" % PLATE_H), "typed" if given("plate_h") else "assumed"))
    if given("box"):
        rows.append(_basis_row("sealed box", "%s m² outside" % _fmt_other(hcfg["box"]), "typed"))
        rows.append(_basis_row("wall of the box", "%s W/m²K" % (_fmt_other(hcfg["box_u"]) if given("box_u") else "%g" % BOX_U), "typed" if given("box_u") else "assumed"))
    for key, needs in (("plate_side", "plate"), ("plate_h", "plate"), ("box_u", "box")):
        if given(key) and not given(needs):
            rows.append(_basis_row(key, "%s (not used, no %s)" % (_fmt_other(hcfg[key]), "cold plate" if needs == "plate" else "box"), "typed"))
    return rows


def _part_other(key: str, value: Any) -> str:
    name, unit = _PART_NAMES.get(key, (key, ""))
    return ("%s: %s %s" % (name, _fmt_other(value), unit)).strip()


def _basis_row(setting: str, value: str, origin: str) -> str:
    return '<tr><td class="wrap">%s</td><td class="wrap">%s</td><td>%s</td></tr>' % (_esc(setting), _esc(value), _origin_badge(origin))


def _basis_cell(value: str, origin: str) -> str:
    return '<td class="wrap">%s %s</td>' % (_esc(value), _origin_badge(origin))


def _part_basis(ref: str, power: str, way: str, limit: str, typed: Any, sink_power: Any = None) -> str:
    """Return one row. "Other" holds each typed key that has no column, so that nothing is hidden."""
    typed = typed if isinstance(typed, Mapping) else {}
    items = [_part_other(key, typed[key]) for key in sorted(typed) if key not in KNOWN_PART_KEYS and typed[key] not in (None, "", [])]
    if _is_num(sink_power):
        items.append("the heatsink takes %s" % _fmt_power(sink_power))
    other = "; ".join(items)
    return '<tr><td class="mono wrap">%s</td>%s%s%s<td class="wrap">%s</td></tr>' % (_esc(ref), power, way, limit, _esc(other))


def _board_stack_info(board: Any) -> Tuple[Optional[float], Optional[float], bool]:
    if board is None:
        return None, None, False
    st = getattr(board, "stackup", None) or {}
    layers = getattr(board, "stack", None) or getattr(board, "layers", None) or []
    nl = len(layers)
    copper = list(st.get("copper") or [])
    gaps = list(st.get("gaps") or [])
    if nl and len(copper) == nl and len(gaps) == max(0, nl - 1) and st.get("read"):
        cu_um = float(copper[0]) * 1000.0
        thick_mm = float(sum(copper) + sum(gaps))
        return cu_um, thick_mm, True
    return 35.0, 1.6, False


def _basis_section(answer: Mapping[str, Any], bench: Mapping[str, Any], board: Any) -> str:
    hcfg = bench.get("heat") if isinstance(bench.get("heat"), Mapping) else {}
    parts_cfg = hcfg.get("parts") if isinstance(hcfg.get("parts"), Mapping) else {}
    m = answer.get("map") if isinstance(answer.get("map"), Mapping) else None
    rows: List[str] = []

    if hcfg.get("ambient") not in (None, ""):
        rows.append(_basis_row("ambient", "%s °C" % _fmt_other(hcfg["ambient"]), "typed"))
    else:
        rows.append(_basis_row("ambient", "%s °C (from bench temperature)" % _fmt_temp(answer.get("ambient")), "default"))

    if hcfg.get("h") not in (None, ""):
        rows.append(_basis_row("h", "%s W/m²K" % _fmt_other(hcfg["h"]), "typed"))
    else:
        rows.append(_basis_row("h", "still air (free convection and radiation)" if hcfg.get("air") in (None, "") else "moving air, free convection and radiation", "default"))
    rows += _cooling_rows(hcfg)

    if hcfg.get("position") not in (None, ""):
        rows.append(_basis_row("position", str(hcfg["position"]), "typed"))
    else:
        rows.append(_basis_row("position", "upright", "default"))

    cu_um, thick_mm, has_stack = _board_stack_info(board)
    if hcfg.get("copper") not in (None, ""):
        rows.append(_basis_row("copper thickness", "%s µm" % _fmt_other(hcfg["copper"]), "typed"))
    elif board is None:
        rows.append(_basis_row("copper thickness", "not used (no board file)", "default"))
    elif has_stack and cu_um is not None:
        rows.append(_basis_row("copper thickness", "%.3g µm" % cu_um, "board file"))
    else:
        rows.append(_basis_row("copper thickness", "35 µm (no stackup in board file)", "typical"))

    if hcfg.get("thickness") not in (None, ""):
        rows.append(_basis_row("board thickness", "%s mm" % _fmt_other(hcfg["thickness"]), "typed"))
    elif board is None:
        rows.append(_basis_row("board thickness", "not used (no board file)", "default"))
    elif has_stack and thick_mm is not None:
        rows.append(_basis_row("board thickness", "%.2f mm" % thick_mm, "board file"))
    else:
        rows.append(_basis_row("board thickness", "1.60 mm (no stackup in board file)", "typical"))

    if hcfg.get("cell") not in (None, "", "auto"):
        rows.append(_basis_row("cell", "%s mm" % _fmt_other(hcfg["cell"]), "typed"))
    elif m is not None and _is_num(m.get("cell")):
        rows.append(_basis_row("cell", "%.2f mm (automatic)" % float(m["cell"]), "default"))
    else:
        rows.append(_basis_row("cell", "auto", "default"))

    if "traces" in hcfg and hcfg["traces"] is not None:
        rows.append(_basis_row("copper currents", "on" if hcfg["traces"] else "off", "typed"))
    if isinstance(hcfg.get("pads"), Mapping) and hcfg["pads"]:
        pad_text = ", ".join("%s=%s" % (k, v) for k, v in sorted(hcfg["pads"].items()))
        rows.append(_basis_row("copper pads", pad_text, "typed"))

    for key in sorted(hcfg):
        if key not in KNOWN_HEAT_KEYS:
            rows.append(_basis_row(key, _fmt_other(hcfg[key]), "typed"))

    part_rows: List[str] = []
    shown = set()
    for p in answer.get("parts") or []:
        if p.get("source") == "none":
            continue
        ref = str(p.get("ref") or "")
        shown.add(ref)
        if p.get("source") == "unknown" or p.get("power") is None:
            power = _basis_cell("unknown", "default")
        else:
            power = _basis_cell(_fmt_power(p.get("power")), "typed" if p.get("source") == "typed" else "simulated")
        basis = str(p.get("basis") or "-")
        way = _basis_cell(basis, "typical" if p.get("typical") else "typed" if "typed" in basis.lower() else "default")
        limit = p.get("limit")
        most = _basis_cell(_fmt_temp(limit, "°C"), "typical" if p.get("limit_typical") else "typed") if _is_num(limit) else _basis_cell("-", "default")
        part_rows.append(_part_basis(ref, power, way, most, parts_cfg.get(ref), p.get("sink_power")))
    for ref in sorted(parts_cfg):
        if ref not in shown and isinstance(parts_cfg[ref], Mapping) and parts_cfg[ref]:
            part_rows.append(_part_basis(ref, "<td>-</td>", "<td>-</td>", "<td>-</td>", parts_cfg[ref]))

    tbl = (
        '<table>'
        '<thead><tr><th>Setting</th><th>Value</th><th>Origin</th></tr></thead>'
        '<tbody>%s</tbody>'
        '</table>'
    ) % "".join(rows)
    if part_rows:
        tbl += (
            '<h3>Parts</h3><table>'
            '<thead><tr><th>Ref</th><th>Power</th><th>Thermal resistance</th><th>Limit</th><th>Other</th></tr></thead>'
            '<tbody>%s</tbody>'
            '</table>'
        ) % "".join(part_rows)

    notes = [str(n) for n in (answer.get("notes") or []) if str(n).strip()]
    part_notes = [
        "%s: %s" % (p.get("ref", ""), n)
        for p in (answer.get("parts") or [])
        if p.get("source") != "none"
        for n in (p.get("notes") or [])
        if str(n).strip()
    ]
    all_notes = notes + part_notes
    if all_notes:
        notes_html = '<h3>Notes</h3><ul class="notes">%s</ul>' % "".join("<li>%s</li>" % _esc(n) for n in all_notes)
    else:
        notes_html = '<h3>Notes</h3><p class="empty">No notes.</p>'

    return '<h2>What this is based on</h2>%s%s' % (tbl, notes_html)


def page(answer: Mapping[str, Any], project: Any, bench: Mapping[str, Any], when: Optional[Any] = None) -> str:
    """Build one self-contained HTML5 document describing a heat study result."""
    name = str(getattr(project, "name", "") or "project")
    board = project.board() if project is not None and callable(getattr(project, "board", None)) else None
    when_text = _fmt_when(when)
    state_label, state_cls = _overall_state(answer)

    stale_html = (
        '<div class="stale" role="alert">Out of date: the bench or the board changed after this result. Work out temperatures again before relying on it.</div>'
        if answer.get("stale") else ""
    )

    title_html = (
        '<header>'
        '<h1>Temperature of %s <span class="overall %s">%s</span></h1>'
        '<p class="meta">%s &middot; KiSpice %s</p>'
        '<p class="estimate">An estimate, not a measurement. A single temperature can be wrong by 40&nbsp;%% of the rise or more. See <a href="https://github.com/Hydr0neFN/KiSpice/blob/main/docs/HEAT.md" target="_blank" rel="noopener">docs/HEAT.md</a>.</p>'
        '</header>'
        % (_esc(name), state_cls, _esc(state_label), _esc(when_text), _esc(__version__))
    )

    body = "".join([
        stale_html,
        title_html,
        _summary_section(answer, bench),
        _map_section(answer, board),
        _parts_section(answer, project),
        _shares_section(answer),
        _copper_section(answer),
        _basis_section(answer, bench, board),
    ])

    return (
        '<!doctype html>'
        '<html lang="en">'
        '<head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Temperature of %s</title>'
        '<style>%s</style>'
        '</head>'
        '<body><main>%s</main></body>'
        '</html>\n'
    ) % (_esc(name), _CSS, body)
