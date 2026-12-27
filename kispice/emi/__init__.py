"""Magnetic near-field, thin-sheet, waveform-phasor, and hot-loop primitives."""

from .area import FieldMap
from .field import MU0, Segment, loop_area, loop_average, moment, segment_field
from .loops import Edge, Loop, LoopReport, find_edges, find_loops
from .sheet import (
    COPPER_RHO,
    PlaneField,
    SheetGrid,
    fft,
    fft2,
    ifft,
    ifft2,
    make_grid,
    plane_field,
    sheet_current,
    sheet_field,
    sheet_resistance,
)
from .spectrum import (
    Phasors,
    Rhythm,
    cut,
    find_other_frequencies,
    find_rhythm,
    kirchhoff_error,
    phasors,
    pin_crossings,
)

__all__ = [
    "COPPER_RHO",
    "Edge",
    "FieldMap",
    "Loop",
    "LoopReport",
    "MU0",
    "Phasors",
    "PlaneField",
    "Rhythm",
    "Segment",
    "SheetGrid",
    "cut",
    "fft",
    "fft2",
    "find_edges",
    "find_loops",
    "find_other_frequencies",
    "find_rhythm",
    "ifft",
    "ifft2",
    "kirchhoff_error",
    "loop_area",
    "loop_average",
    "make_grid",
    "moment",
    "phasors",
    "pin_crossings",
    "plane_field",
    "segment_field",
    "sheet_current",
    "sheet_field",
    "sheet_resistance",
]
