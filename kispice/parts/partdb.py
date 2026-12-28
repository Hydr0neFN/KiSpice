"""Typical data of common parts for the generic models.

The numbers are typical values. A generic model is an estimate: KiSpice always shows its origin.
Voltages are in V, currents in A, frequencies in Hz, slew rates in V/us.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

# name pattern: (gbw, slew V/us, input bias A, supply current per amplifier A, headroom to V+, headroom to V-,
#                input range below V+, input range above V-, output current A, worst offset V, lowest supply V, highest supply V)
_OPAMPS: List[Tuple[str, Tuple[float, ...]]] = [
    (r"LM[123]58|LM[123]24|LM290[24]|LM321|TS321|NJM290[24]", (1.0e6, 0.5, -20e-9, 0.35e-3, 1.4, 0.01, 1.5, 0.0, 30e-3, 7e-3, 3, 32)),
    (r"TL0[78][124]", (3.0e6, 13, 65e-12, 1.4e-3, 1.5, 1.5, 0.0, 3.0, 25e-3, 10e-3, 7, 36)),
    (r"TL06[124]", (1.0e6, 3.5, 30e-12, 0.2e-3, 1.5, 1.5, 0.0, 3.0, 10e-3, 15e-3, 7, 36)),
    (r"(NE|SA|SE)5532|NE5534|SA5534", (10e6, 9, 200e-9, 4e-3, 2.0, 2.0, 2.0, 2.0, 38e-3, 4e-3, 6, 40)),
    (r"(LM|UA|MC1|CA)?741", (1.0e6, 0.5, 80e-9, 1.7e-3, 1.0, 1.0, 2.0, 2.0, 25e-3, 6e-3, 10, 36)),
    (r"(RC|MC|NJM|LM|UPC|JRC)?4558", (3e6, 1.7, 150e-9, 1.25e-3, 1.0, 1.0, 1.5, 1.5, 25e-3, 6e-3, 8, 36)),
    (r"LM833|LM837", (15e6, 7, 500e-9, 2.5e-3, 1.4, 1.4, 1.0, 1.0, 30e-3, 5e-3, 10, 36)),
    (r"LM4562|LME497[12]0", (55e6, 20, 10e-9, 5e-3, 1.0, 1.0, 1.5, 1.5, 26e-3, 0.7e-3, 5, 34)),
    (r"MC3307[89]", (16e6, 7, 300e-9, 2.05e-3, 1.3, 1.3, 1.0, 1.0, 29e-3, 2e-3, 10, 36)),
    (r"MC3[34]07[1245]", (4.5e6, 13, 100e-9, 1.6e-3, 1.0, 0.3, 1.8, 0.0, 30e-3, 5e-3, 3, 44)),
    (r"MC3317[1248]", (1.8e6, 2.1, 20e-9, 0.18e-3, 1.0, 0.3, 1.8, 0.0, 15e-3, 4.5e-3, 3, 44)),
    (r"MC3320[1247]", (2.2e6, 1.0, 80e-9, 0.9e-3, 0.05, 0.05, 0.0, 0.0, 80e-3, 10e-3, 1.8, 12)),
    (r"MCP6L?0[0][1246]", (1.0e6, 0.6, 1e-12, 0.1e-3, 0.025, 0.025, 0.0, 0.0, 23e-3, 4.5e-3, 1.8, 6)),
    (r"MCP60[1234]", (2.8e6, 2.3, 1e-12, 0.23e-3, 0.02, 0.02, 1.2, 0.0, 22e-3, 2e-3, 2.7, 6)),
    (r"MCP60[6789]", (155e3, 0.08, 1e-12, 19e-6, 0.02, 0.02, 1.1, 0.0, 17e-3, 0.25e-3, 2.5, 6)),
    (r"MCP602[1-4]", (10e6, 7, 1e-12, 1e-3, 0.02, 0.02, 0.0, 0.0, 30e-3, 0.5e-3, 2.5, 5.5)),
    (r"MCP62[34][1-5]", (550e3, 0.3, 1e-12, 50e-6, 0.025, 0.025, 0.0, 0.0, 23e-3, 5e-3, 1.8, 5.5)),
    (r"MCP627[1-5]", (2e6, 0.9, 1e-12, 0.17e-3, 0.02, 0.02, 0.0, 0.0, 25e-3, 3e-3, 2.0, 6)),
    (r"MCP628[1-5]", (5e6, 2.5, 1e-12, 0.45e-3, 0.02, 0.02, 0.0, 0.0, 25e-3, 3e-3, 2.2, 6)),
    (r"MCP629[1-5]", (10e6, 7, 1e-12, 1e-3, 0.02, 0.02, 0.0, 0.0, 25e-3, 3e-3, 2.4, 6)),
    (r"MCP6V[0-9]+", (1.3e6, 0.5, 1e-12, 0.3e-3, 0.02, 0.02, 0.0, 0.0, 22e-3, 8e-6, 1.8, 5.5)),
    (r"LMV3(21|58|24)", (1.0e6, 1.0, 15e-9, 0.13e-3, 0.07, 0.07, 0.8, 0.0, 40e-3, 7e-3, 2.7, 5.5)),
    (r"TLV237[0-5]", (3e6, 2.4, 1e-12, 0.55e-3, 0.05, 0.05, 0.0, 0.0, 40e-3, 4.5e-3, 2.7, 16)),
    (r"TLV900[1-4]", (1e6, 2, 5e-12, 60e-6, 0.02, 0.02, 0.0, 0.0, 40e-3, 1.6e-3, 1.8, 5.5)),
    (r"TLV905[1-4]", (5e6, 15, 2e-12, 0.33e-3, 0.02, 0.02, 0.0, 0.0, 50e-3, 1.6e-3, 1.8, 5.5)),
    (r"TLV906[1-4]", (10e6, 6.5, 0.5e-12, 0.54e-3, 0.02, 0.02, 0.0, 0.0, 50e-3, 1.6e-3, 1.8, 5.5)),
    (r"TLC27[1247]", (1.7e6, 3.6, 1e-12, 0.7e-3, 1.2, 0.01, 1.5, 0.0, 20e-3, 10e-3, 3, 16)),
    (r"TLC227[1-4]", (2.2e6, 3.6, 1e-12, 1.1e-3, 0.05, 0.05, 1.0, 0.0, 10e-3, 2.5e-3, 4.4, 16)),
    (r"LMC66[02]", (1.4e6, 1.1, 1e-12, 0.4e-3, 0.1, 0.1, 1.9, 0.0, 20e-3, 6e-3, 4.75, 15.5)),
    (r"LMC648[24]", (1.5e6, 1.3, 1e-12, 0.5e-3, 0.05, 0.05, 0.0, 0.0, 20e-3, 3e-3, 3, 15.5)),
    (r"OPA[24]?134", (8e6, 20, 5e-12, 4e-3, 1.2, 0.5, 2.5, 2.5, 35e-3, 2e-3, 5, 36)),
    (r"OPA[24]?604", (20e6, 25, 50e-12, 5.3e-3, 3.0, 3.0, 2.0, 2.0, 35e-3, 5e-3, 9, 48)),
    (r"OPA[24]?340", (5.5e6, 6, 0.2e-12, 0.75e-3, 0.01, 0.01, 0.0, 0.0, 50e-3, 0.5e-3, 2.5, 5.5)),
    (r"OPA[24]?350", (38e6, 22, 0.5e-12, 5.2e-3, 0.05, 0.05, 0.0, 0.0, 80e-3, 0.5e-3, 2.5, 5.5)),
    (r"OPA[24]?333", (350e3, 0.16, 70e-12, 17e-6, 0.03, 0.03, 0.0, 0.0, 5e-3, 10e-6, 1.8, 5.5)),
    (r"OPA[24]?376", (5.5e6, 2, 0.2e-12, 0.76e-3, 0.01, 0.01, 1.3, 0.0, 30e-3, 25e-6, 2.2, 5.5)),
    (r"OPA161[12]", (40e6, 27, 60e-9, 3.6e-3, 0.6, 0.6, 2.0, 2.0, 40e-3, 0.5e-3, 4.5, 36)),
    (r"OPA16[0][24]", (35e6, 20, 20e-12, 2.6e-3, 0.6, 0.6, 1.5, 1.5, 50e-3, 1e-3, 4.5, 36)),
    (r"OPA167[89]", (16e6, 9, 10e-12, 2e-3, 0.8, 0.8, 0.5, 0.0, 50e-3, 2e-3, 4.5, 36)),
    (r"OPA[24]?277", (1e6, 0.8, 0.5e-9, 0.79e-3, 1.2, 0.5, 2.0, 2.0, 35e-3, 50e-6, 4, 36)),
    (r"OPA[24]?188", (2e6, 0.8, 0.16e-9, 0.43e-3, 0.2, 0.2, 1.5, 0.0, 18e-3, 25e-6, 4, 36)),
    (r"OPA[24]?197", (10e6, 20, 5e-12, 1e-3, 0.03, 0.03, 0.0, 0.0, 65e-3, 0.1e-3, 4.5, 36)),
    (r"OPA[24]?19[16]", (2.5e6, 7, 5e-12, 0.14e-3, 0.02, 0.02, 0.0, 0.0, 65e-3, 25e-6, 1.7, 36)),
    (r"OP0?07", (0.6e6, 0.3, 1.8e-9, 2.7e-3, 2.0, 2.0, 1.5, 1.5, 20e-3, 150e-6, 6, 36)),
    (r"OP27|OP227", (8e6, 2.8, 10e-9, 3e-3, 1.4, 1.4, 2.7, 2.7, 25e-3, 100e-6, 8, 44)),
    (r"OP37", (63e6, 17, 10e-9, 3e-3, 1.4, 1.4, 2.7, 2.7, 25e-3, 100e-6, 8, 44)),
    (r"OP[24]?177", (0.6e6, 0.3, 1.5e-9, 1.6e-3, 1.0, 1.0, 1.0, 1.0, 20e-3, 60e-6, 6, 36)),
    (r"AD860[568]", (10e6, 5, 0.2e-12, 1e-3, 0.02, 0.02, 0.0, 0.0, 80e-3, 65e-6, 2.7, 5.5)),
    (r"AD8628|AD8629|AD8630", (2.5e6, 1, 30e-12, 0.85e-3, 0.01, 0.01, 0.0, 0.0, 30e-3, 5e-6, 2.7, 5)),
    (r"AD86[12]0", (25e6, 50, 2e-12, 2.5e-3, 1.5, 1.5, 2.0, 2.0, 45e-3, 0.1e-3, 9, 27)),
    (r"AD712|AD711", (4e6, 20, 25e-12, 2.5e-3, 1.5, 1.5, 0.5, 3.0, 25e-3, 3e-3, 9, 36)),
    (r"ADA4522.*", (2.7e6, 1.3, 50e-12, 0.83e-3, 0.1, 0.1, 1.5, 0.0, 20e-3, 5e-6, 4.5, 55)),
    (r"LT101[34]", (0.8e6, 0.4, 15e-9, 0.35e-3, 0.8, 0.02, 1.5, 0.0, 25e-3, 0.3e-3, 3.4, 44)),
    (r"LT149[01]", (200e3, 0.07, 1e-9, 40e-6, 0.05, 0.05, 0.0, 0.0, 20e-3, 0.8e-3, 2.5, 44)),
    (r"LF35[13]|LF347|LF351", (4e6, 13, 50e-12, 1.8e-3, 1.5, 1.5, 0.0, 3.0, 25e-3, 10e-3, 7, 36)),
    (r"LF35[56]", (5e6, 12, 30e-12, 5e-3, 2.0, 2.0, 0.0, 3.0, 25e-3, 5e-3, 10, 36)),
    (r"CA3140", (4.5e6, 9, 10e-12, 4e-3, 2.0, 0.1, 3.0, 0.0, 20e-3, 15e-3, 4, 36)),
    (r"LM318", (15e6, 70, 150e-9, 5e-3, 2.0, 2.0, 3.0, 3.0, 21e-3, 10e-3, 10, 40)),
    (r"NJM4580", (15e6, 5, 100e-9, 3e-3, 1.5, 1.5, 1.5, 1.5, 50e-3, 3e-3, 4, 36)),
    (r"TSV91[1-4]", (8e6, 4.5, 1e-12, 0.82e-3, 0.02, 0.02, 0.0, 0.0, 35e-3, 4.5e-3, 2.5, 5.5)),
    (r"TSV99[1-4]", (20e6, 10, 1e-12, 0.82e-3, 0.02, 0.02, 0.0, 0.0, 35e-3, 4.5e-3, 2.5, 5.5)),
    (r"TS91[24]", (1.4e6, 0.8, 1e-12, 0.4e-3, 0.05, 0.05, 0.0, 0.0, 60e-3, 10e-3, 2.7, 16)),
]

# Per-part corrections over the _OPAMPS family rows. Sources: docs/PART-DATA.md
_OPAMP_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"OPA160[24]", {"ib": 20e-9}),
    (r"OPA167[89]", {"vcmh": 2.0, "vcml": 0.5}),
    (r"OPA[24]?19[16]", {"vs_min": 4.5}),
    (r"OPA[24]?196", {"vos_max": 100e-6}),
    (r"(?:RC|MC)4558", {"ib": 80e-9}),
    (r"LM833", {"ib": 300e-9}),
    (r"LM837", {"gbw": 25e6}),
    (r"MC3317[124]", {"imax": 5e-3}),
    (r"OPA[24]?134", {"vos_max": 3.5e-3}),
    (r"LF355", {"gbw": 2.5e6, "sr": 5}),
    (r"MCP623[1-4]", {"gbw": 300e3, "sr": 0.15, "iq": 20e-6}),
    (r"LM321", {"ib": -45e-9}),
]

# name pattern: (output type, delay s, input bias A, supply current per comparator A, sink current A, headroom V+, input range below V+, input range above V-, worst offset V)
_COMPARATORS: List[Tuple[str, Tuple[Any, ...]]] = [
    (r"LM[123]93|LM2903|LM[123]39|LM2901|NCV2903", ("oc", 1.0e-6, -25e-9, 0.2e-3, 16e-3, 0.0, 1.5, 0.0, 5e-3)),
    (r"LM[123]11", ("oc", 0.2e-6, 100e-9, 5e-3, 50e-3, 0.0, 1.0, 0.5, 7.5e-3)),
    (r"LMV331|LMV393|LMV339|TS391|LMV762", ("oc", 0.4e-6, 1e-9, 40e-6, 20e-3, 0.0, 0.8, 0.0, 7e-3)),
    (r"MCP654[1-9]", ("pp", 4e-6, 1e-12, 0.6e-6, 25e-3, 0.02, 0.0, 0.0, 7e-3)),
    (r"MCP656[679]", ("oc", 50e-9, 1e-12, 0.1e-3, 25e-3, 0.0, 0.0, 0.0, 10e-3)),
    (r"MCP656[1-5]", ("pp", 50e-9, 1e-12, 0.1e-3, 25e-3, 0.02, 0.0, 0.0, 10e-3)),
    (r"TLV320[12]", ("pp", 40e-9, 1e-12, 40e-6, 30e-3, 0.05, 0.0, 0.0, 5e-3)),
    (r"TLV350[12]", ("pp", 4.5e-9, 2e-12, 3.2e-3, 40e-3, 0.05, 0.0, 0.0, 6.5e-3)),
    (r"TLV701[12]|TLV704[12]", ("pp", 0.26e-6, 5e-12, 5e-6, 30e-3, 0.05, 0.0, 0.0, 5e-3)),
    (r"LMV7219|LMV7239|LMV7235", ("pp", 7e-9, 450e-9, 1.1e-3, 40e-3, 0.05, 1.0, 0.0, 6e-3)),
    (r"MAX999|MAX96[1-4]", ("pp", 4.5e-9, 15e-6, 5e-3, 20e-3, 0.1, 0.0, 0.0, 3.5e-3)),
    (r"TLC372|TLC393|TLC374", ("oc", 0.65e-6, 5e-12, 0.075e-3, 16e-3, 0.0, 1.5, 0.0, 5e-3)),
]

# Per-part corrections over the _COMPARATORS family rows. Sources: docs/PART-DATA.md
_COMPARATOR_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"TS391", {"iq": 0.2e-3, "delay": 1.3e-6}),
    (r"LMV762", {"out": "pp", "iq": 0.27e-3, "ib": 0.2e-12, "delay": 0.12e-6}),
    (r"MCP654[6-9]", {"out": "oc"}),
    (r"TLV704[12]", {"out": "oc", "delay": 3e-6, "iq": 0.315e-6}),
    (r"LMV7239", {"delay": 96e-9, "ib": 30e-9, "iq": 65e-6}),
    (r"LMV7235", {"out": "oc", "delay": 96e-9, "ib": 30e-9, "iq": 65e-6}),
    (r"TLC393", {"iq": 11e-6, "delay": 1.1e-6}),
]

# name pattern: (reference V, reference point, pin current A, dropout V, highest current A, supply current A). Reference point: out or gnd.
_ADJUSTABLE: List[Tuple[str, Tuple[Any, ...]]] = [
    (r"(LM|TL)?[123]?17[TLMK]?|LM[123]17.*|LD1117(ADJ|A-ADJ)?|TL317", (1.25, "out", 50e-6, 1.7, 1.5, 5e-3)),
    (r"LM[123]50|LM338", (1.25, "out", 50e-6, 2.0, 5.0, 5e-3)),
    (r"(AMS|AP|AZ|NCP|LM|TLV|LD|LT|ZLDO|SPX|CJ|UA|TS|XC|ADP|REG|TS)1117.*", (1.25, "out", 55e-6, 1.1, 1.0, 5e-3)),
    (r"LT1086.*|LT1084.*|LT1085.*|LT1083.*|LM1085.*|LM1086.*|LM1084.*", (1.25, "out", 55e-6, 1.3, 3.0, 5e-3)),
    (r"LM[123]37.*", (-1.25, "out", 65e-6, 1.7, 1.5, 5e-3)),
    (r"LM2941.*", (1.275, "gnd", 0.0, 0.5, 1.0, 10e-3)),
    (r"MIC2920[12].*|MIC2930[2].*", (1.24, "gnd", 0.0, 0.4, 1.0, 5e-3)),
    (r"TPS7A[4][7].*", (1.4, "gnd", 0.0, 0.31, 1.0, 0.6e-3)),
    (r"TPS7A49.*", (1.185, "gnd", 0.0, 0.26, 0.15, 60e-6)),
    (r"TPS7A30.*", (-1.184, "gnd", 0.0, 0.22, 0.2, 55e-6)),
    (r"TPS7A20.*|TPS7A02.*", (1.2, "gnd", 0.0, 0.1, 0.3, 10e-6)),
    (r"TPS736.*", (1.204, "gnd", 0.0, 0.08, 0.4, 0.4e-3)),
    (r"TPS795.*|TPS796.*", (1.2246, "gnd", 0.0, 0.2, 0.5, 0.27e-3)),
    (r"LT1763.*|LT1761.*|LT1762.*|LT1764.*|LT1962.*|LT1963.*", (1.22, "gnd", 0.0, 0.3, 0.5, 0.03e-3)),
    (r"LT3080.*|LT3081.*|LT3083.*", (0.0, "gnd", 0.0, 0.35, 1.1, 1e-3)),
    (r"LT304[25].*", (0.0, "gnd", 0.0, 0.35, 0.2, 2e-3)),
    (r"AP2112.*|AP2127.*|AP7365.*|AP7366.*", (0.8, "gnd", 0.0, 0.25, 0.6, 55e-6)),
    (r"LP2951.*|LP2950.*", (1.235, "gnd", 0.0, 0.38, 0.1, 75e-6)),
    (r"MIC5205.*|MIC5219.*|MIC5209.*", (1.242, "gnd", 0.0, 0.165, 0.15, 80e-6)),
]

# Per-part corrections over the _ADJUSTABLE family rows. Sources: docs/PART-DATA.md
_ADJUSTABLE_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"LM317M", {"imax": 0.5}),
    (r"LM317L", {"imax": 0.1}),
    (r"TL317", {"imax": 0.1}),
    (r"LD1117.*", {"imax": 0.8, "drop": 1.1}),
    (r"LM350", {"imax": 3.0}),
    (r"LM1117.*|TLV1117.*", {"imax": 0.8}),
    (r"LM1086.*", {"imax": 1.5}),
    (r"LM1084.*", {"imax": 5.0}),
    (r"TPS7A30.*", {"drop": 0.325}),
    (r"TPS7A02.*", {"imax": 0.2, "iq": 25e-9, "drop": 0.27}),
    (r"TPS7A20.*", {"iq": 6.5e-6}),
    (r"TPS795.*", {"drop": 0.11}),
    (r"TPS796.*", {"imax": 1.0}),
    (r"LT3045.*", {"imax": 0.5}),
    (r"AP2127.*", {"imax": 0.3}),
    (r"MIC29302.*", {"imax": 3.0}),
    (r"MIC5219.*|MIC5209.*", {"imax": 0.5, "drop": 0.35}),
]

# name pattern: ((current A, forward V) three times, capacitance F, recovery s, reverse V)
_DIODES: List[Tuple[str, Tuple[Any, ...]]] = [
    (r"1N4148.*|1N914.*|LL4148|BAS16.*|BAV9[09].*|BAV70.*|BAW56.*|1N4448.*|BAV19.*|BAV20.*|BAV21.*|1N4150.*|MMBD4148.*|MMSD4148.*|MMBD914.*|SMMBD7000.*",
     (((1e-3, 0.62), (10e-3, 0.73), (100e-3, 0.92)), 2e-12, 6e-9, 100.0)),
    (r"1N400[1-7].*|M[1-7]|S1[A-M]\b.*|S1[A-M]|1N4004GP|GF1[A-M]", (((10e-3, 0.67), (100e-3, 0.77), (1.0, 0.93)), 15e-12, 5e-6, 400.0)),
    (r"UF400[1-7]|US1[A-M]|ES1[A-M]|MUR1[0-9]+|RS1[A-M]|1N493[3-7]|FR10[1-7]", (((10e-3, 0.68), (100e-3, 0.80), (1.0, 1.00)), 15e-12, 75e-9, 400.0)),
    (r"1N540[0-8].*|S3[A-M]|ES3[A-M]|SK3[0-9]+G", (((0.1, 0.70), (1.0, 0.82), (3.0, 0.95)), 30e-12, 5e-6, 400.0)),
    (r"1N581[789].*|SS1[2-9].*|SS1[12]0.*|SK1[2-9].*|B58[1][789]W.*|MBR[SAM]*1[2-9]0.*|MBR0[5]\d+.*|SR1[2-6]0.*|B1[2-6]0.*|PMEG\d{2,3}(05|10).*|STPS1.*",
     (((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.47)), 110e-12, 5e-9, 40.0)),
    (r"1N582[0-2].*|SS3[2-9].*|SS5[2-9].*|SK3[2-9].*|B3[2-6]0.*|MBR[SAM]*3[2-6]0.*|SR[35][2-6]0.*|SB[35][2-6]0.*|STPS3.*|B5[2-6]0.*|PMEG\d{2,3}[2-5]0.*", (((0.1, 0.27), (1.0, 0.37), (3.0, 0.48)), 200e-12, 8e-9, 40.0)),
    (r"BAT54.*|BAT43.*|BAT42.*|BAT64.*|BAT46.*|BAT60.*|BAT20.*|BAT160.*", (((0.1e-3, 0.21), (1e-3, 0.28), (100e-3, 0.62)), 8e-12, 5e-9, 30.0)),
    (r"BAS40.*|BAS70.*|1N5711.*|1N6263.*|BAR42.*|BAR43.*|HSMS.*|RB751.*|SD103.*|BAT85.*|BAT8[1-6].*", (((0.1e-3, 0.27), (1e-3, 0.36), (15e-3, 0.68)), 2e-12, 1e-9, 40.0)),
]

# Per-part corrections over the _DIODES family rows. Sources: docs/PART-DATA.md
_DIODE_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"1N4150.*", {"bv": 50.0}),
    (r"BAW56.*", {"bv": 70.0}),
    (r"BAV19.*", {"bv": 120.0, "tt": 50e-9}),
    (r"BAV20.*", {"bv": 200.0, "tt": 50e-9}),
    (r"BAV21.*", {"bv": 250.0, "tt": 50e-9}),
    (r"S1[A-M].*", {"tt": 1.8e-6}),
    (r"ES1[A-D]", {"tt": 25e-9, "cj": 10e-12}),
    (r"UF400[1-4]", {"tt": 50e-9}),
    (r"RS1A", {"tt": 150e-9}),
    (r"RS1J", {"tt": 250e-9}),
    (r"RS1[KM]", {"tt": 500e-9}),
    (r"1N5817.*", {"points": ((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.45))}),
    (r"MBR120VLSF.*", {"points": ((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.34))}),
    (r"BAT20J.*", {"points": ((0.1e-3, 0.13), (10e-3, 0.27), (100e-3, 0.35)), "bv": 23.0, "cj": 20e-12}),
    (r"BAT46.*", {"bv": 100.0}),
    (r"BAT85.*", {"points": ((0.1e-3, 0.164), (1e-3, 0.227), (10e-3, 0.309)), "bv": 30.0, "cj": 10e-12, "tt": 5e-9}),
    (r"SD103[A-C].*", {"points": ((0.1e-3, 0.16), (1e-3, 0.24), (20e-3, 0.37)), "cj": 50e-12, "tt": 10e-9}),
    (r"SD103B.*", {"bv": 30.0}),
    (r"SD103C.*", {"bv": 20.0}),
    (r"1N5711.*", {"bv": 70.0}),
    (r"1N6263.*", {"bv": 60.0}),
    (r"BAR4[23].*", {"bv": 30.0}),
    (r"BAS70.*", {"bv": 70.0}),
    (r"RB751.*", {"bv": 30.0}),
]

LED_COLOURS: List[Tuple[str, str, float]] = [
    (r"\bIR\b|infra", "infrared", 1.25),
    (r"\bUV\b|ultra", "ultraviolet", 3.4),
    (r"white|\bW(HT)?\b|wei(ss|\u00df)", "white", 3.0),
    (r"blue|\bBLU?\b|blau", "blue", 3.0),
    (r"green|\bGRN?\b|\bG\b|gr\u00fcn", "green", 2.1),
    (r"yellow|\bYEL?\b|\bY\b|amber|gelb", "yellow", 2.0),
    (r"orange|\bORG?\b", "orange", 2.0),
    (r"red|\bRD?\b|\bR\b|rot", "red", 1.9),
]

# name pattern: (beta, Early voltage V, Vbe at 10 mA, base-emitter capacitance F, base-collector capacitance F, transit time s, highest current A)
_BJTS: List[Tuple[str, Tuple[float, ...]]] = [
    (r"(PN|MMBT|PZT|MPS|SMMBT|PMBT|KST|FMMT|2N|SST)?3904.*|MMBT4124.*", (200, 100, 0.72, 5e-12, 3e-12, 0.35e-9, 0.2)),
    (r"(PN|MMBT|PZT|MPS|SMMBT|PMBT|KST|FMMT|2N|SST)?3906.*", (180, 60, 0.73, 8e-12, 4e-12, 0.5e-9, 0.2)),
    (r"(PN|MMBT|PZT|MPS|SMMBT|PMBT|KST|FMMT|2N|SST)?2222.*|2N2219.*|MMBT4401.*|2N4401.*", (200, 100, 0.68, 20e-12, 6e-12, 0.4e-9, 0.6)),
    (r"(PN|MMBT|PZT|MPS|SMMBT|PMBT|KST|FMMT|2N|SST)?2907.*|MMBT4403.*|2N4403.*", (180, 100, 0.68, 20e-12, 7e-12, 0.5e-9, 0.6)),
    (r"(BC5[4]|BC8[4])[678].*A.*", (180, 80, 0.70, 9e-12, 3e-12, 0.4e-9, 0.1)),
    (r"(BC5[4]|BC8[4])[678].*C.*", (520, 45, 0.70, 9e-12, 3e-12, 0.4e-9, 0.1)),
    (r"(BC5[4]|BC8[45])[5-9].*|BC107.*|BC10[89].*|BC23[789].*", (290, 60, 0.70, 9e-12, 3e-12, 0.4e-9, 0.1)),
    (r"(BC5[56]|BC8[56]|BC30[789])[0-9]?.*C.*", (420, 35, 0.70, 10e-12, 4.5e-12, 0.6e-9, 0.1)),
    (r"(BC5[56]|BC8[56]|BC30[789])[0-9]?.*", (230, 45, 0.70, 10e-12, 4.5e-12, 0.6e-9, 0.1)),
    (r"BC(817|337|327|807|338|328).*", (250, 80, 0.68, 30e-12, 9e-12, 0.9e-9, 0.5)),
    (r"S?S8050.*|S?S8550.*|S901[2-5].*", (200, 60, 0.66, 30e-12, 9e-12, 1e-9, 0.8)),
    (r"(BD|MJD|BCP|BCX|MJE)(13[5-9]|140|5[1-6]|6[89]|243|253|350|340).*", (110, 80, 0.62, 60e-12, 20e-12, 1.5e-9, 1.5)),
    (r"TIP(3[12]|4[12]).*|MJD(3[12]|4[45]).*|D4[45].*", (60, 80, 0.60, 200e-12, 80e-12, 20e-9, 5.0)),
    (r"2N3055.*|TIP3055.*|MJE3055.*|MJ2955.*|TIP2955.*", (50, 80, 0.56, 500e-12, 250e-12, 60e-9, 15.0)),
]

# Per-part corrections over the _BJTS family rows. Sources: docs/PART-DATA.md
_BJT_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"MJE3[45]0.*", {"ic_max": 0.5}),
    (r"BCP56.*", {"ic_max": 1.0}),
    (r"BCP68.*", {"ic_max": 1.0}),
    (r"BCX56.*", {"ic_max": 1.0}),
    (r"BD243.*", {"ic_max": 6.0}),
    (r"MJD243.*", {"ic_max": 4.0}),
    (r"TIP31.*|MJD31.*", {"ic_max": 3.0}),
    (r"MJD44H11.*", {"ic_max": 8.0}),
    (r"D44H.*", {"ic_max": 10.0}),
    (r"MJE3055.*", {"ic_max": 10.0}),
    (r"S9012.*", {"ic_max": 0.5}),
    (r"S9014.*", {"ic_max": 0.1}),
    (r"BC327.*", {"ic_max": 0.8}),
]

# name pattern: (threshold V, on resistance ohm, gate voltage of that resistance, gate charge C, highest Vds)
_MOSFETS: List[Tuple[str, Tuple[float, ...]]] = [
    (r"2N7002.*|BSS138.*|BS170.*|2N7000.*|DMN65.*|BSS123.*", (1.6, 1.8, 10.0, 0.9e-9, 60)),
    (r"AO3400.*|SI2302.*|IRLML2502.*|DMG2302.*|SI2300.*|IRLML6244.*|FDN337.*|IRLML6344.*|DMN2041.*", (0.9, 0.035, 4.5, 6e-9, 30)),
    (r"IRLML0030.*|IRLML2030.*|IRLML0060.*|SI2304.*|SI2308.*|AO3422.*|DMN6.*", (1.7, 0.05, 10.0, 4e-9, 60)),
    (r"AO3401.*|SI2301.*|IRLML6402.*|IRLML6401.*|DMG2301.*|DMG3415.*|FDN340.*|SI2333.*|AO3415.*|DMP2035.*|NTR4101.*", (-0.8, 0.06, 4.5, 8e-9, 20)),
    (r"BSS84.*|DMP510.*|BS250.*|TP0610.*", (-1.7, 6.0, 5.0, 0.6e-9, 50)),
    (r"IRF540.*", (3.0, 0.044, 10.0, 71e-9, 100)),
    (r"IRF530.*|IRF520.*", (3.0, 0.15, 10.0, 25e-9, 100)),
    (r"IRFZ44N?.*", (3.0, 0.0175, 10.0, 63e-9, 55)),
    (r"IRLZ44.*|IRLZ34.*", (1.6, 0.025, 5.0, 48e-9, 55)),
    (r"IRF3205.*", (3.0, 0.008, 10.0, 146e-9, 55)),
    (r"IRL540.*|IRL530.*", (1.5, 0.05, 5.0, 60e-9, 100)),
    (r"IRF9540.*", (-3.0, 0.117, 10.0, 97e-9, 100)),
    (r"IRF9530.*|IRF9520.*", (-3.0, 0.2, 10.0, 38e-9, 100)),
    (r"IRF4905.*", (-3.0, 0.02, 10.0, 180e-9, 55)),
    (r"IRF[678]40.*|IRF[68]30.*", (3.2, 0.7, 10.0, 60e-9, 400)),
]

# Per-part corrections over the _MOSFETS family rows. Sources: docs/PART-DATA.md
_MOSFET_PARTS: List[Tuple[str, Dict[str, Any]]] = [
    (r"BSS138.*", {"vds_max": 50, "ron": 0.7}),
    (r"BSS123.*", {"vds_max": 100, "ron": 1.2}),
    (r"BSS84.*", {"ron": 1.2}),
    (r"BS250.*", {"vds_max": 45}),
    (r"SI2302.*|DMG2302UK.*|IRLML2502.*|IRLML6244.*|DMN2041L.*", {"vds_max": 20}),
    (r"AO3400.*", {"ron": 0.019}),
    (r"FDN337N.*", {"ron": 0.054}),
    (r"IRLML6244.*", {"ron": 0.016}),
    (r"IRLML6344.*", {"ron": 0.022}),
    (r"DMG2302UK.*", {"ron": 0.061}),
    (r"DMN2041L.*", {"ron": 0.020}),
    (r"SI2300.*", {"ron": 0.055}),
    (r"IRLML0030.*|IRLML2030.*|SI2304.*", {"vds_max": 30}),
    (r"AO3422.*", {"vds_max": 55, "ron": 0.125, "vgs": 4.5}),
    (r"IRLML0030.*", {"ron": 0.022}),
    (r"IRLML2030.*", {"ron": 0.08}),
    (r"IRLML0060.*", {"ron": 0.092}),
    (r"SI2308.*", {"ron": 0.125}),
    (r"DMN6075S.*", {"ron": 0.069}),
    (r"IRLML6401.*", {"vds_max": 12, "ron": 0.05}),
    (r"SI2333.*", {"vds_max": 12, "ron": 0.0285}),
    (r"SI2301.*", {"ron": 0.09}),
    (r"DMG3415U.*", {"ron": 0.031}),
    (r"DMP2035U.*", {"ron": 0.023}),
    (r"AO3415.*", {"ron": 0.034}),
    (r"AO3401A.*", {"vds_max": 30}),
    (r"IRF520.*", {"ron": 0.27, "qg": 16e-9}),
    (r"IRF540(?![NZ])", {"ron": 0.077}),
    (r"IRF640.*", {"vds_max": 200, "ron": 0.18}),
    (r"IRF830.*", {"ron": 1.5}),
    (r"IRLZ34.*", {"ron": 0.05}),
    (r"IRL540(?!N)", {"ron": 0.077}),
    (r"IRL530.*", {"ron": 0.16, "qg": 28e-9}),
    (r"IRF9540(?!N)", {"ron": 0.20}),
    (r"IRF9520.*", {"ron": 0.6}),
]

_ZENER_CODES = {
    5221: 2.4, 5222: 2.5, 5223: 2.7, 5224: 2.8, 5225: 3.0, 5226: 3.3, 5227: 3.6, 5228: 3.9, 5229: 4.3, 5230: 4.7, 5231: 5.1, 5232: 5.6, 5233: 6.0,
    5234: 6.2, 5235: 6.8, 5236: 7.5, 5237: 8.2, 5238: 8.7, 5239: 9.1, 5240: 10.0, 5241: 11.0, 5242: 12.0, 5243: 13.0, 5244: 14.0, 5245: 15.0,
    5246: 16.0, 5247: 17.0, 5248: 18.0, 5249: 19.0, 5250: 20.0, 5251: 22.0, 5252: 24.0, 5253: 25.0, 5254: 27.0, 5255: 28.0, 5256: 30.0,
    5257: 33.0, 5258: 36.0, 5259: 39.0, 5260: 43.0, 5261: 47.0,
    4728: 3.3, 4729: 3.6, 4730: 3.9, 4731: 4.3, 4732: 4.7, 4733: 5.1, 4734: 5.6, 4735: 6.2, 4736: 6.8, 4737: 7.5, 4738: 8.2, 4739: 9.1, 4740: 10.0,
    4741: 11.0, 4742: 12.0, 4743: 13.0, 4744: 15.0, 4745: 16.0, 4746: 18.0, 4747: 20.0, 4748: 22.0, 4749: 24.0, 4750: 27.0, 4751: 30.0, 4752: 33.0,
}


def _clean(name: str) -> str:
    return re.sub(r"[\s_]+", "", name.upper())


def _is_empty_value(name: str) -> bool:
    return not name or not name.strip() or name.strip() == "~"


def _find(table: List[Tuple[str, Any]], names: List[str]) -> Optional[Tuple[str, Any]]:
    for name in names:
        if _is_empty_value(name):
            continue
        clean = _clean(name)
        if not clean:
            continue
        for pattern, data in table:
            m = re.match(r"(?:%s)(?![0-9])" % pattern, clean, re.I)
            if m:
                return clean, data
    return None


def _base_match(pattern: str, clean: str) -> Tuple[str, bool]:
    """Return (matched base part text, whether clean matched a wildcard suffix)."""
    base_pat = re.sub(r"\.\*(?=\||$)", "", pattern)
    m = re.match(r"(?:%s)(?![0-9])" % base_pat, clean, re.I)
    if not m:
        return clean, False
    return m.group(0), m.end() < len(clean)


def match_info(kind: str, value: str, part: str) -> Optional[Dict[str, str]]:
    """Return match provenance for a partdb lookup: exact, family, symbol_empty or symbol_unknown."""
    tables = {"diode": _DIODES, "bjt": _BJTS, "mosfet": _MOSFETS, "opamp": _OPAMPS, "comparator": _COMPARATORS}
    table = tables[kind]
    primary_empty = _is_empty_value(value)
    candidates = [] if primary_empty else [(value, False)]
    if part and not _is_empty_value(part):
        candidates.append((part, True))
    for raw, from_symbol in candidates:
        clean = _clean(raw)
        if not clean:
            continue
        for pattern, _data in table:
            if re.match(r"(?:%s)(?![0-9])" % pattern, clean, re.I):
                if from_symbol:
                    label = raw.strip()
                    if primary_empty:
                        return {"kind": "symbol_empty", "name": label, "text": "Value empty; using %s symbol model" % label}
                    return {"kind": "symbol_unknown", "name": label, "text": "Value not recognized; using %s symbol model" % label}
                base, has_suffix = _base_match(pattern, clean)
                if has_suffix:
                    return {"kind": "family", "name": base, "text": "Generic %s-family model" % base}
                label = raw.strip()
                return {"kind": "exact", "name": label, "text": "typical values of %s" % label}
    return None


def _part_patch(parts: List[Tuple[str, Dict[str, Any]]], name: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for pattern, patch in parts:
        if re.match(r"(?:%s)(?![0-9])" % pattern, name, re.I):
            out.update(patch)
    return out


def _corrected(row: Dict[str, Any], parts: List[Tuple[str, Dict[str, Any]]], name: str) -> Dict[str, Any]:
    """Return a family row with the numbers of one part over it."""
    out = dict(row)
    out.update(_part_patch(parts, name))
    return out


def adjustable_patch(names: List[str]) -> Dict[str, Any]:
    """Return per-part overrides from _ADJUSTABLE_PARTS for the resolved adjustable regulator name."""
    found = _find(_ADJUSTABLE, names)
    if not found:
        return {}
    return _part_patch(_ADJUSTABLE_PARTS, found[0])


_RECT_BV = (50.0, 100.0, 200.0, 400.0, 600.0, 800.0, 1000.0)
_LETTER_BV = {"A": 50.0, "B": 100.0, "D": 200.0, "G": 400.0, "J": 600.0, "K": 800.0, "M": 1000.0}
_5400_BV = (50.0, 100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 800.0, 1000.0)


def _reverse_volts(name: str) -> Optional[float]:
    """Return the reverse voltage that the name of a rectifier or of a Schottky diode holds, for example 60 V for SS16."""
    s = name.upper()
    m = re.match(r"(?:1N|UF)400([1-7])", s) or re.match(r"FR10([1-7])", s) or re.match(r"M([1-7])(?![0-9])", s)
    if m:
        return _RECT_BV[int(m.group(1)) - 1]
    m = re.match(r"1N493([3-7])", s)
    if m:
        return _RECT_BV[int(m.group(1)) - 3]
    if re.match(r"ES[13]C(?![0-9])", s):
        return 150.0
    m = re.match(r"(?:(?:US|ES|RS|GF)1|ES3|S[13])([ABDGJKM])", s)
    if m:
        return _LETTER_BV[m.group(1)]
    m = re.match(r"1N540([0-8])", s)
    if m:
        return _5400_BV[int(m.group(1))]
    m = re.match(r"MUR1(?:[56]?(\d\d)|(100))(?!\d)", s)
    if m:
        return float(int(m.group(1) or m.group(2)) * 10)
    m = re.match(r"1N581([789])|B581([789])W", s)
    if m:
        return (20.0, 30.0, 40.0)[int(m.group(1) or m.group(2)) - 7]
    m = re.match(r"1N582([012])", s)
    if m:
        return (20.0, 30.0, 40.0)[int(m.group(1))]
    m = re.match(r"MBR05(20|30|40)", s)
    if m:
        return float(m.group(1))
    m = re.match(r"PMEG(\d{2,3})\d{2}(?!\d)", s)
    if m:
        return float(m.group(1))
    m = re.match(r"(?:SS|SK)[135](\d{1,2})(?!\d)", s)
    if m:
        return float(int(m.group(1)) * 10)
    m = re.match(r"(?:B|SR|SB|MBR[SAM]*)[135](\d{1,2})0(?!\d)", s)
    if m:
        return float(int(m.group(1)) * 10)
    m = re.match(r"STPS\d[LH]?(\d{2,3})(?!\d)", s)
    if m:
        return float(m.group(1))
    return None


def opamp(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_OPAMPS, names)
    if not found:
        return None
    keys = ("gbw", "sr", "ib", "iq", "voh", "vol", "vcmh", "vcml", "imax", "vos_max", "vs_min", "vs_max")
    return _corrected(dict(zip(keys, found[1])), _OPAMP_PARTS, found[0])


def comparator(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_COMPARATORS, names)
    if not found:
        return None
    row = dict(zip(("out", "delay", "ib", "iq", "imax", "voh", "vcmh", "vcml", "vos_max"), found[1]))
    return _corrected(row, _COMPARATOR_PARTS, found[0])


def adjustable(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_ADJUSTABLE, names)
    if not found:
        return None
    row = dict(zip(("vref", "ref_to", "iadj", "drop", "imax", "iq"), found[1]))
    return _corrected(row, _ADJUSTABLE_PARTS, found[0])


def diode(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_DIODES, names)
    if not found:
        return None
    out = _corrected(dict(zip(("points", "cj", "tt", "bv"), found[1])), _DIODE_PARTS, found[0])
    bv = _reverse_volts(found[0])
    if bv is not None:
        out["bv"] = bv
    return out


def bjt(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_BJTS, names)
    if not found:
        return None
    row = dict(zip(("bf", "vaf", "vbe", "cje", "cjc", "tf", "ic_max"), found[1]))
    return _corrected(row, _BJT_PARTS, found[0])


def mosfet(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_MOSFETS, names)
    if not found:
        return None
    row = dict(zip(("vth", "ron", "vgs", "qg", "vds_max"), found[1]))
    return _corrected(row, _MOSFET_PARTS, found[0])


_ZENER_WATTS = [
    (r"1N53\d\d", 5.0),
    (r"1N47\d\d", 1.0),
    (r"1N52\d\d", 0.5),
    (r"(?:SZ)?MMSZ(?:46|52)\d\d", 0.5),
    (r"MMBZ52\d\d", 0.225),
    (r"BZX584", 0.15),
    (r"BZX384", 0.3),
    (r"BZX84", 0.25),
    (r"BZX85", 1.3),
    (r"BZX(?:55|79)", 0.5),
    (r"BZT52", 0.5),
    (r"(?:BZT55|TZM|ZMM)", 0.5),
    (r"SMAZ", 1.0),
    (r"SMBZ", 2.0),
]


def zener_watts(names: List[str]) -> Optional[float]:
    """Return the published power rating in W for known Zener families."""
    for name in names:
        clean = re.sub(r"[\s_-]+", "", name.upper())
        for pattern, watts in _ZENER_WATTS:
            if re.search(r"(?<![A-Z0-9])%s" % pattern, clean):
                return watts
    return None


def zener_voltage(names: List[str]) -> Optional[float]:
    """Return the Zener voltage in a part name such as BZX84C5V1, MMSZ5231B, 1N4733A or 5V1."""
    for name in names:
        s = name.upper().replace(" ", "")
        m = re.search(r"(?<!\d)(\d{1,3})V(\d{1,2})(?!\d)", s)
        if m:
            return float("%s.%s" % (m.group(1), m.group(2)))
        m = re.search(r"(?:1N|MMSZ|MMBZ|BZT|SZMMSZ|TZM|ZMM|SMAZ)(5[2]\d\d|47\d\d)", s)
        if m and int(m.group(1)) in _ZENER_CODES:
            return _ZENER_CODES[int(m.group(1))]
        m = re.search(r"(?:BZ[XVTG]\d+-?[A-Z]?|ZMM|C)(\d{1,3})(?!\d|V)", s) or re.search(r"(?<![\dA-Z.])(\d{1,3}(?:\.\d+)?)V(?!\d)", s)
        if m:
            v = float(m.group(1))
            if 1.5 <= v <= 200:
                return v
    return None


def tvs_standoff(names: List[str]) -> Optional[float]:
    """Return the stand-off voltage in a TVS name such as SMBJ12A or SMAJ5.0CA."""
    for name in names:
        m = re.search(r"(?:SM[ABCF]J?|SMDJ|SMF|P4SMAJ?|P6SMBJ?|1\.5SMCJ?|SA|ESDA|SMLJ|5KP|SMAF)-?(\d{1,3}(?:\.\d+)?)(?:C?A)?", name.upper().replace(" ", ""))
        if m:
            return float(m.group(1))
    return None


def led_colour(text: str) -> Optional[Tuple[str, float]]:
    for pattern, name, vf in LED_COLOURS:
        if re.search(pattern, text, re.I):
            return name, vf
    return None
