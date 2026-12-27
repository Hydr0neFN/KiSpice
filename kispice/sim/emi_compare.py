"""Compare two magnetic field maps and convert peak A/m to RMS dBuA/m."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Tuple

CLIP = 40.0       # dB clip range for map and peak changes
FLOOR_DB = 40.0   # dB below the larger peak where map points become null
GRID_TOL = 1e-6   # mm tolerance for height and grid origin/step matching
FREQ_TOL = 0.02   # relative tolerance (2 %) for switching frequencies

_SQRT2 = math.sqrt(2.0)
_REF_UA = 1e-6
_FLOOR_RATIO = 10.0 ** (-FLOOR_DB / 20.0)


def level(h: Optional[float]) -> Optional[float]:
    """Return the RMS magnetic field level in dBuA/m from a peak value in A/m.

    Uses 20 * log10((H / sqrt(2)) / 1e-6). Returns None for None, non-finite, or <= 0.
    """
    if h is None:
        return None
    val = float(h)
    if not math.isfinite(val) or val <= 0.0:
        return None
    return 20.0 * math.log10((val / _SQRT2) / _REF_UA)


def _db_change(before: Optional[float], now: Optional[float]) -> Optional[float]:
    """Return 20 * log10(now / before) clipped to +-CLIP dB and rounded to 2 decimals."""
    if before is None or now is None:
        return None
    b = float(before)
    n = float(now)
    if not math.isfinite(b) or not math.isfinite(n):
        return None
    if b <= 0.0 and n <= 0.0:
        return None
    if b <= 0.0:
        return CLIP
    if n <= 0.0:
        return -CLIP
    db = 20.0 * math.log10(n / b)
    if db > CLIP:
        db = CLIP
    elif db < -CLIP:
        db = -CLIP
    out = round(db, 2)
    return 0.0 if out == 0.0 else out


def _check_grid(before: Mapping[str, Any], now: Mapping[str, Any]) -> Tuple[int, int]:
    if before.get("side") != now.get("side"):
        raise ValueError(
            "The two maps are on different sides (%s and %s)."
            % (before.get("side"), now.get("side"))
        )
    hb = before.get("height")
    hn = now.get("height")
    if hb is None or hn is None or abs(float(hb) - float(hn)) > GRID_TOL:
        raise ValueError(
            "The two maps are at different heights (%s mm and %s mm)." % (hb, hn)
        )
    gb = before.get("grid")
    gn = now.get("grid")
    if not isinstance(gb, Mapping) or not isinstance(gn, Mapping):
        raise ValueError("One of the maps has no grid.")
    for key in ("nx", "ny"):
        if key not in gb or key not in gn or int(gb[key]) != int(gn[key]):
            raise ValueError(
                "The two maps have different grids (%s: %s and %s)."
                % (key, gb.get(key), gn.get(key))
            )
    for key in ("dx", "dy", "x0", "y0"):
        vb = gb.get(key)
        vn = gn.get(key)
        if vb is None or vn is None or abs(float(vb) - float(vn)) > GRID_TOL:
            raise ValueError(
                "The two maps have different grids (%s: %s and %s)."
                % (key, vb, vn)
            )
    fb = before.get("frequency")
    fn = now.get("frequency")
    if fb is None or fn is None:
        raise ValueError("One of the maps has no switching frequency.")
    fb_f = float(fb)
    fn_f = float(fn)
    if fb_f <= 0.0 or fn_f <= 0.0 or abs(fn_f - fb_f) > FREQ_TOL * min(fb_f, fn_f):
        raise ValueError(
            "The switching frequencies differ by more than 2 %% (%g Hz and %g Hz)."
            % (fb_f, fn_f)
        )
    return int(gb["nx"]), int(gb["ny"])


def _compare_map(
    map_b: List[List[Optional[float]]],
    map_n: List[List[Optional[float]]],
    peak_b: Optional[float],
    peak_n: Optional[float],
    nx: int,
    ny: int,
) -> List[List[Optional[float]]]:
    if len(map_b) != ny or len(map_n) != ny:
        raise ValueError("The map rows do not match the grid.")
    largest = max(float(peak_b or 0.0), float(peak_n or 0.0))
    floor = largest * _FLOOR_RATIO
    rows: List[List[Optional[float]]] = []
    for iy in range(ny):
        rb = map_b[iy]
        rn = map_n[iy]
        if len(rb) != nx or len(rn) != nx:
            raise ValueError("The map columns do not match the grid.")
        row: List[Optional[float]] = []
        for ix in range(nx):
            vb = rb[ix]
            vn = rn[ix]
            if vb is None or vn is None:
                row.append(None)
                continue
            bf = float(vb)
            nf = float(vn)
            if largest <= 0.0 or (bf < floor and nf < floor):
                row.append(None)
            else:
                row.append(_db_change(bf, nf))
        rows.append(row)
    return rows


def compare(before: Mapping[str, Any], now: Mapping[str, Any]) -> Dict[str, Any]:
    """Compare two answers of EmiModel.answer() on the same side, height, grid and frequency."""
    nx, ny = _check_grid(before, now)

    before_lines: Dict[int, Mapping[str, Any]] = {
        int(ln["harmonic"]): ln for ln in (before.get("lines") or [])
    }
    now_lines: Dict[int, Mapping[str, Any]] = {
        int(ln["harmonic"]): ln for ln in (now.get("lines") or [])
    }

    lines_out: List[Dict[str, Any]] = []
    left_out: List[Dict[str, Any]] = []
    for h in sorted(set(before_lines) | set(now_lines)):
        lb = before_lines.get(h)
        ln = now_lines.get(h)
        if lb is None:
            assert ln is not None
            left_out.append({
                "harmonic": h,
                "freq": ln.get("freq"),
                "side": "now",
                "reason": "Only in the present layout.",
            })
            continue
        if ln is None:
            left_out.append({
                "harmonic": h,
                "freq": lb.get("freq"),
                "side": "before",
                "reason": "Only in the before layout.",
            })
            continue
        rb = lb.get("refused") or ""
        rn = ln.get("refused") or ""
        if rb or rn or lb.get("h") is None or ln.get("h") is None:
            if (rb or lb.get("h") is None) and (rn or ln.get("h") is None):
                side = "both"
                reason = "Refused in both: before (%s); now (%s)." % (
                    rb or "no map",
                    rn or "no map",
                )
            elif rb or lb.get("h") is None:
                side = "before"
                reason = "Refused in before: %s" % (rb or "no map")
            else:
                side = "now"
                reason = "Refused in now: %s" % (rn or "no map")
            left_out.append({
                "harmonic": h,
                "freq": ln.get("freq", lb.get("freq")),
                "side": side,
                "reason": reason,
            })
            continue
        peak_b = lb.get("peak")
        peak_n = ln.get("peak")
        map_rows = _compare_map(lb["h"], ln["h"], peak_b, peak_n, nx, ny)
        lines_out.append({
            "harmonic": h,
            "freq": ln.get("freq", lb.get("freq")),
            "before": peak_b,
            "now": peak_n,
            "change": _db_change(peak_b, peak_n),
            "map": map_rows,
        })

    before_loops: Dict[frozenset, Mapping[str, Any]] = {}
    for lp in before.get("loops") or []:
        key = frozenset(lp.get("parts") or ())
        if key not in before_loops:
            before_loops[key] = lp
    now_loops: Dict[frozenset, Mapping[str, Any]] = {}
    for lp in now.get("loops") or []:
        key = frozenset(lp.get("parts") or ())
        if key not in now_loops:
            now_loops[key] = lp

    loops_out: List[Dict[str, Any]] = []
    seen_keys = set()
    for key, ln in now_loops.items():
        seen_keys.add(key)
        lb = before_loops.get(key)
        peak_n = ln.get("peak")
        peak_b = lb.get("peak") if lb is not None else None
        loops_out.append({
            "parts": list(ln.get("parts") or ()),
            "before": peak_b,
            "now": peak_n,
            "change": _db_change(peak_b, peak_n) if lb is not None else None,
            "area_before": lb.get("area") if lb is not None else None,
            "area_now": ln.get("area"),
        })
    for key, lb in before_loops.items():
        if key in seen_keys:
            continue
        loops_out.append({
            "parts": list(lb.get("parts") or ()),
            "before": lb.get("peak"),
            "now": None,
            "change": None,
            "area_before": lb.get("area"),
            "area_now": None,
        })

    notes: List[str] = []
    pb = before.get("plane")
    pn = now.get("plane")
    if (pb is None) != (pn is None):
        notes.append("Only one layout has a reference plane.")
    elif pb is not None and pn is not None:
        if pb.get("layer") != pn.get("layer") or pb.get("net") != pn.get("net"):
            notes.append(
                "The reference plane changed from %s on %s to %s on %s."
                % (pb.get("net"), pb.get("layer"), pn.get("net"), pn.get("layer"))
            )

    return {
        "lines": lines_out,
        "loops": loops_out,
        "left": left_out,
        "notes": notes,
    }
