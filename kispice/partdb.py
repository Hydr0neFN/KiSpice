"""Typical data of common parts for the generic models.

The numbers are typical values. A generic model is an estimate: KiSpice always shows its origin.
Voltages are in V, currents in A, frequencies in Hz, slew rates in V/s.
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

# name pattern: (output type, delay s, input bias A, supply current per comparator A, sink current A, headroom V+, input range below V+, input range above V-, worst offset V)
_COMPARATORS: List[Tuple[str, Tuple[Any, ...]]] = [
    (r"LM[123]93|LM2903|LM[123]39|LM2901|NCV2903", ("oc", 1.0e-6, -25e-9, 0.4e-3, 16e-3, 0.0, 1.5, 0.0, 5e-3)),
    (r"LM[123]11", ("oc", 0.2e-6, 100e-9, 5e-3, 50e-3, 0.0, 1.0, 0.5, 7.5e-3)),
    (r"LMV331|LMV393|LMV339|TS391|LMV762", ("oc", 0.4e-6, 25e-9, 0.06e-3, 20e-3, 0.0, 0.8, 0.0, 7e-3)),
    (r"MCP654[1-9]", ("pp", 4e-6, 1e-12, 0.6e-6, 25e-3, 0.02, 0.0, 0.0, 7e-3)),
    (r"MCP6546|MCP656[679]", ("oc", 50e-9, 1e-12, 0.1e-3, 25e-3, 0.0, 0.0, 0.0, 10e-3)),
    (r"MCP656[1-5]", ("pp", 50e-9, 1e-12, 0.1e-3, 25e-3, 0.02, 0.0, 0.0, 10e-3)),
    (r"TLV320[12]", ("pp", 40e-9, 1e-12, 40e-6, 30e-3, 0.05, 0.0, 0.0, 5e-3)),
    (r"TLV350[12]", ("pp", 4.5e-9, 2e-12, 3.2e-3, 40e-3, 0.05, 0.0, 0.0, 6.5e-3)),
    (r"TLV701[12]|TLV704[12]", ("pp", 0.26e-6, 5e-12, 5e-6, 30e-3, 0.05, 0.0, 0.0, 5e-3)),
    (r"LMV7219|LMV7239|LMV7235", ("pp", 7e-9, 450e-9, 1.1e-3, 40e-3, 0.05, 1.0, 0.0, 6e-3)),
    (r"MAX999|MAX996[1-9]", ("pp", 4.5e-9, 15e-6, 5e-3, 20e-3, 0.1, 0.0, 0.0, 3.5e-3)),
    (r"TLC372|TLC393|TLC374", ("oc", 0.65e-6, 5e-12, 0.075e-3, 16e-3, 0.0, 1.5, 0.0, 5e-3)),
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

# name pattern: ((current A, forward V) three times, capacitance F, recovery s, reverse V)
_DIODES: List[Tuple[str, Tuple[Any, ...]]] = [
    (r"1N4148.*|1N914.*|LL4148|BAS16.*|BAV9[09].*|BAV70.*|BAW56.*|1N4448.*|BAV19.*|BAV20.*|BAV21.*|1N4150.*|MMBD4148.*|MMSD4148.*|MMBD914.*|SMMBD7000.*",
     (((1e-3, 0.62), (10e-3, 0.73), (100e-3, 0.92)), 2e-12, 6e-9, 100.0)),
    (r"1N400[1-7].*|M[1-7]|S1[A-M]\b.*|S1[A-M]|1N4004GP|GF1[A-M]", (((10e-3, 0.67), (100e-3, 0.77), (1.0, 0.93)), 15e-12, 5e-6, 400.0)),
    (r"UF400[1-7]|US1[A-M]|ES1[A-M]|MUR1[0-9]+|RS1[A-M]|1N493[3-7]|FR10[1-7]", (((10e-3, 0.68), (100e-3, 0.80), (1.0, 1.00)), 15e-12, 75e-9, 400.0)),
    (r"1N540[0-8].*|S3[A-M]|ES3[A-M]|SK3[0-9]+G", (((0.1, 0.70), (1.0, 0.82), (3.0, 0.95)), 30e-12, 5e-6, 400.0)),
    (r"1N581[789].*|SS1[2-9].*|SS1[12]0.*|SK1[2-9].*|B58[1][789]W.*|MBR[SAM]*1[2-9]0.*|MBR0[5]\d+.*|SR1[2-6]0.*|B1[2-6]0.*|PMEG\d+[AE][EHJ]0?1.*|STPS1.*",
     (((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.47)), 110e-12, 5e-9, 40.0)),
    (r"1N582[0-2].*|SS3[2-9].*|SS5[2-9].*|SK3[2-9].*|B3[2-6]0.*|MBR[SAM]*3[2-6]0.*|SR[35][2-6]0.*|SB[35][2-6]0.*|STPS3.*|B5[2-6]0.*", (((0.1, 0.27), (1.0, 0.37), (3.0, 0.48)), 200e-12, 8e-9, 40.0)),
    (r"BAT54.*|BAT43.*|BAT42.*|BAT64.*|BAT46.*|BAT60.*|BAT20.*|BAT160.*", (((0.1e-3, 0.21), (1e-3, 0.28), (100e-3, 0.62)), 8e-12, 5e-9, 30.0)),
    (r"BAS40.*|BAS70.*|1N5711.*|1N6263.*|BAR42.*|BAR43.*|HSMS.*|RB751.*|SD103.*|BAT85.*|BAT8[1-6].*", (((0.1e-3, 0.27), (1e-3, 0.36), (15e-3, 0.68)), 2e-12, 1e-9, 40.0)),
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

_ZENER_CODES = {
    5221: 2.4, 5222: 2.5, 5223: 2.7, 5224: 2.8, 5225: 3.0, 5226: 3.3, 5227: 3.6, 5228: 3.9, 5229: 4.3, 5230: 4.7, 5231: 5.1, 5232: 5.6, 5233: 6.0,
    5234: 6.2, 5235: 6.8, 5236: 7.5, 5237: 8.2, 5238: 8.7, 5239: 9.1, 5240: 10.0, 5241: 11.0, 5242: 12.0, 5243: 13.0, 5244: 14.0, 5245: 15.0,
    5246: 16.0, 5247: 17.0, 5248: 18.0, 5249: 19.0, 5250: 20.0, 5251: 22.0, 5252: 24.0, 5253: 25.0, 5254: 27.0, 5255: 28.0, 5256: 30.0,
    5257: 33.0, 5258: 36.0, 5259: 39.0, 5260: 43.0, 5261: 47.0,
    4728: 3.3, 4729: 3.6, 4730: 3.9, 4731: 4.3, 4732: 4.7, 4733: 5.1, 4734: 5.6, 4735: 6.2, 4736: 6.8, 4737: 7.5, 4738: 8.2, 4739: 9.1, 4740: 10.0,
    4741: 11.0, 4742: 12.0, 4743: 13.0, 4744: 15.0, 4745: 16.0, 4746: 18.0, 4747: 20.0, 4748: 22.0, 4749: 24.0, 4750: 27.0, 4751: 30.0, 4752: 33.0,
}


def _find(table: List[Tuple[str, Any]], names: List[str]) -> Optional[Tuple[str, Any]]:
    for name in names:
        clean = re.sub(r"[\s_]+", "", name.upper())
        if not clean:
            continue
        for pattern, data in table:
            m = re.match(r"(?:%s)(?![0-9])" % pattern, clean, re.I)
            if m:
                return clean, data
    return None


def opamp(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_OPAMPS, names)
    if not found:
        return None
    keys = ("gbw", "sr", "ib", "iq", "voh", "vol", "vcmh", "vcml", "imax", "vos_max", "vs_min", "vs_max")
    out = dict(zip(keys, found[1]))
    out["sr"] *= 1e6
    return out


def comparator(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_COMPARATORS, names)
    if not found:
        return None
    return dict(zip(("out", "delay", "ib", "iq", "imax", "voh", "vcmh", "vcml", "vos_max"), found[1]))


def adjustable(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_ADJUSTABLE, names)
    return dict(zip(("vref", "ref_to", "iadj", "drop", "imax", "iq"), found[1])) if found else None


def diode(names: List[str]) -> Optional[Dict[str, Any]]:
    found = _find(_DIODES, names)
    if not found:
        return None
    out = dict(zip(("points", "cj", "tt", "bv"), found[1]))
    m = re.match(r"(?:1N|UF)400([1-7])", found[0])
    if m:
        out["bv"] = (50.0, 100.0, 200.0, 400.0, 600.0, 800.0, 1000.0)[int(m.group(1)) - 1]
    return out


def bjt(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_BJTS, names)
    return dict(zip(("bf", "vaf", "vbe", "cje", "cjc", "tf", "ic_max"), found[1])) if found else None


def mosfet(names: List[str]) -> Optional[Dict[str, float]]:
    found = _find(_MOSFETS, names)
    return dict(zip(("vth", "ron", "vgs", "qg", "vds_max"), found[1])) if found else None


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
