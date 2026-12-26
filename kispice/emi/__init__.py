"""Magnetic near-field, thin-sheet, and waveform-phasor primitives."""

from .field import MU0, Segment, loop_average, moment, segment_field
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
from .spectrum import Phasors, kirchhoff_error, phasors

__all__ = [
    "COPPER_RHO",
    "MU0",
    "Phasors",
    "PlaneField",
    "Segment",
    "SheetGrid",
    "fft",
    "fft2",
    "ifft",
    "ifft2",
    "kirchhoff_error",
    "loop_average",
    "make_grid",
    "moment",
    "phasors",
    "plane_field",
    "segment_field",
    "sheet_current",
    "sheet_field",
    "sheet_resistance",
]
