"""Tests of translate.py. All circuits are synthetic. The simulated values are checked in ngspice."""
import math
import re
import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import ngrun
from kispice.ltspice.library import parse_text
from kispice.ltspice.translate import translate, translate_lines

STEP = "PULSE(0 1 1u 1n 1n 1)"

# name, netlist, time in seconds (None: operating point), {node: volts}, absolute tolerance
CASES = [
    ("unit signs", ["I1 0 out 10µ", "R1 out 0 1K"], None, {"out": 0.01}, 1e-6),
    ("resistor temperature", ["I1 0 out 1m", "R1 out 0 1k tc=0.01 temp=37"], None, {"out": 1.1}, 1e-4),
    ("resistor expression", ["I1 0 out 1m", "Vc c 0 1", "R1 out 0 R=1k*(1+V(c))"], None, {"out": 2}, 1e-4),
    ("resistor noiseless", ["I1 0 out 1m", "R1 out 0 1k noiseless"], None, {"out": 1}, 1e-5),
    ("capacitor Rpar", ["I1 0 out 1m", "C1 out 0 1n Rpar=2k"], None, {"out": 2}, 1e-4),
    ("capacitor Rser", ["I1 0 out PWL(0 0 1n 10m)", "C1 out 0 1u Rser=10", "R1 out 0 1G"], 1e-4, {"out": 1.1}, 2e-3),
    ("capacitor Rser and Rpar", ["I1 0 out PWL(0 0 1n 1m)", "C1 out 0 1n Rser=1k Rpar=1k"], 2e-5, {"out": 1.0}, 2e-3),
    ("capacitor of an expression", ["I1 0 out PWL(0 0 1n 1m)", "R1 out 0 1G", "Vc c 0 1", "C1 out 0 {1n+1n}"], 1e-5, {"out": 5.0}, 0.02),
    ("capacitor charge", ["V1 in 0 " + STEP, "R1 in out 1k", "C1 out 0 Q=1n*x"], 2e-6, {"out": 1 - math.exp(-1)}, 5e-3),
    ("capacitor of a voltage", ["V1 in 0 " + STEP, "Vc c 0 1", "R1 in out 1k", "C1 out 0 {0.5n*(1+V(c))}"], 2e-6,
     {"out": 1 - math.exp(-1)}, 5e-3),
    ("capacitor ic", ["V1 in 0 5", "R1 in out 1k", "C1 out 0 1n ic=2"], None, {"out": 2}, 1e-4),
    ("inductor ic", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 1m ic=1m"], None, {"out": 3.999996}, 5e-3),
    ("inductor ic, transient", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 1m ic=1m"], 1e-6, {"out": 1.471523}, 5e-3),
    ("inductor ic with Rpar", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 1m ic=1m Rpar=1k"], None, {"out": 2}, 5e-3),
    ("two inductors, one ic for both", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 1m ic=1m m=2"], None, {"out": 3.999992}, 1e-2),
    ("two inductors, one ic for both, transient", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 1m ic=1m m=2"], 1e-6, {"out": 0.541331}, 5e-3),
    ("coupled inductor ic", ["V1 in 0 5", "R1 in a 1k", "L1 a 0 1m ic=1m", "L2 b 0 1m ic=2m", "R2 b 0 1k", "K1 L1 L2 0.9"], None, {"a": 3.960392, "b": -1.980196}, 1e-4),
    ("Flux inductor ic", ["V1 in 0 5", "R1 in out 1k", "L1 out 0 Flux=1m*x ic=1m"], None, {"out": 3.960396}, 1e-4),
    ("a transient does not start from the DC value", ["V1 out 0 5 SINE(1 1 1k 0 0 0 3)", "R1 out x 1k", "C1 x 0 1u"], 1e-7, {"out": 1, "x": 1}, 1e-3),
    ("DC value of a sine that stops", ["V1 out 0 5 SINE(1 1 1k 0 0 0 3)", "I1 0 o2 4 SFFM(1 1 1k 2 100)", "R2 o2 0 1"], None, {"out": 5, "o2": 4}, 1e-6),
    ("cycles of a parameter", [".subckt burst out params: n=3", "V1 out 0 SINE(0 1 1k 0 0 0 {n})", ".ends", "X1 out burst n=2", "X2 o2 burst", "X3 o3 burst n=0", "R1 out 0 1k", "R2 o2 0 1k",
                               "R3 o3 0 1k"], 2.25e-3, {"out": 0, "o2": 1, "o3": 1}, 2e-3),
    ("node ic", ["V1 in 0 5", "R1 in out 1k", "C1 out 0 1n", ".ic V(out)=1.5"], None, {"out": 1.5}, 1e-4),
    # ngspice puts functions of the temperature in the place of the words vt and temp, and in the line of a resistor it reads tc as two coefficients.
    ("names that ngspice has for itself", ["X1 out 0 own vt=2 temp=5 tc=1k", "X2 o2 0 other", "R1 out 0 1k", "R2 o2 0 1k", ".subckt own a b params: vt=1 temp=1 tc=1", "Vt vt b {vt}",
                                           "R1 vt temp {tc}", "R2 temp b {tc}", "B1 a b V=vt*temp+V(vt)+10*V(temp)+tc*I(Vt)", ".ends", ".subckt other a b", "B1 a b V=temp", ".ends"],
     None, {"out": 21, "o2": 27}, 1e-4),
    # A devices: the values of LTspice 26
    ("SR flip-flop at the start", ["V1 s 0 1", "A1 s 0 0 0 0 0 out 0 SRFLOP", "R1 out 0 1k"], None, {"out": 0}, 1e-3),
    ("SR flip-flop after the start", ["V1 s 0 1", "A1 s 0 0 0 0 0 out 0 SRFLOP", "R1 out 0 1k"], 1e-6, {"out": 1}, 2e-3),
    ("SR flip-flop ic", ["V1 r 0 1", "A1 0 r 0 0 0 0 out 0 SRFLOP ic=1", "R1 out 0 1k"], None, {"out": 1}, 2e-3),
    ("D flip-flop at the start", ["V1 s 0 1", "A1 0 0 0 s 0 0 out 0 DFLOP", "R1 out 0 1k"], None, {"out": 0}, 1e-3),
    ("D flip-flop after the start", ["V1 s 0 1", "A1 0 0 0 s 0 0 out 0 DFLOP", "R1 out 0 1k"], 1e-6, {"out": 1}, 2e-3),
    ("slow output is weak", ["V1 in 0 1", "A1 in 0 0 0 0 0 out 0 BUF Trise=1m", "R1 out 0 1k"], None, {"out": 0.1}, 1e-4),
    ("slow output near its level", ["V1 in 0 1", "A1 in 0 0 0 0 0 out 0 BUF Trise=100u", "R1 out 0 1k"], None, {"out": 0.95238}, 1e-4),
    ("slow output that is low", ["V1 in 0 1", "Vh h 0 1", "A1 in 0 0 0 0 out 0 0 BUF Trise=395u Tfall=100u", "R1 h out 1k"], None, {"out": 0.0739}, 1e-4),
    ("slow output with Rout", ["V1 in 0 1", "A1 in 0 0 0 0 0 out 0 BUF Trise=1m Rout=5", "R1 out 0 1k"], None, {"out": 0.00049751}, 1e-6),
    ("slow edge", ["V1 in 0 PULSE(0 1 100u 1n 1n 1)", "A1 in 0 0 0 0 0 out 0 BUF Trise=100u Cout=1n", "R1 out 0 1k"], 2e-4, {"out": 0.6321}, 3e-3),
    ("diodes in series", ["I1 0 a 1m", "D1 a 0 MX", "I2 0 b 1m", "D2 b 0 MX n=2", "I3 0 c 1m", "D3 c 0 MX n=2.5", "B1 out 0 V=V(b)/V(a)", "B2 o2 0 V=V(c)/V(a)",
     ".model MX D(Is=1e-14 Rs=20 N=1.1)"], None, {"out": 2, "o2": 2.5}, 1e-3),
    ("sample and hold follows", ["V1 in 0 0.8", "V2 s 0 1", "A1 in 0 0 s 0 0 out 0 SAMPLEHOLD", "R1 out 0 1k"], None, {"out": 0.4}, 1e-3),
    ("sample and hold ic", ["V1 in 0 0.8", "A1 in 0 0 0 0 0 out 0 SAMPLEHOLD ic=0.3", "R1 out 0 1k"], 1e-3, {"out": 0.15}, 1e-3),
    ("sample and hold keeps", ["V1 in 0 PWL(0 0 10u 1)", "V2 s 0 PULSE(1 0 5u 1n 1n 1)", "A1 in 0 0 s 0 0 out 0 SAMPLEHOLD Rout=1", "R1 out 0 1G"],
     1e-5, {"out": 0.5}, 2e-3),
    ("sample and hold at an edge", ["V1 in 0 PWL(0 0 10u 1)", "V2 c 0 PULSE(0 1 2u 1n 1n 1u 4u)", "A1 in 0 c 0 0 0 out 0 SAMPLEHOLD", "R1 out 0 1G"],
     9e-6, {"out": 0.6}, 2e-3),
    ("sample and hold limits", ["V1 in 0 5", "V2 s 0 1", "A1 in 0 0 s 0 0 out 0 SAMPLEHOLD Vhigh=2", "R1 out 0 1G"], None, {"out": 2.003}, 1e-3),
    ("VDMOS Is=0 has no body diode", ["V1 in 0 2.5", "R1 in out 100k", "M1 out out 0 0 MX",
     ".model MX VDMOS(Kp=.12 Vto=-.5 pchan Is=0 mtriode=1.05 Cgs=.2p Ksubthres=.02)"], None, {"out": 2.5}, 1e-3),
    ("VDMOS Is=0 as a square law", ["V1 in 0 2.5", "R1 in out 100k", "M1 out out 0 0 MX", ".model MX VDMOS(Kp=.12 Vto=-.5 pchan Is=0)"],
     None, {"out": 2.5}, 1e-3),
    # LTspice 26: -5.55548, -5.14132 and -6.00543 V, and a VDMOS has no breakdown. ngspice gives none to any junction without a saturation current.
    ("breakdown with Is=0", ["V1 a 0 -10", "R1 a out 1k", "D1 out 0 DA", "R2 a o2 1k", "D2 o2 0 DB", "R3 a o3 1k", "D3 o3 0 DC", ".model DA D(Is=0 Bv=5.1)", ".model DB D(Is=0 N=2 Bv=5.1 Ibv=1m)",
                             ".model DC D(Is=0 Bv=5.1 Nbv=2)"], None, {"out": -5.5555, "o2": -5.1411, "o3": -6.0054}, 5e-4),
    ("no breakdown of a VDMOS with Is=0", ["V1 a 0 200", "R1 a out 10k", "M1 out 0 0 0 MX", "R2 a o2 10k", "M2 o2 0 0 0 MY", "R3 a o3 10k", "M3 o3 0 0 0 MZ", ".model MX VDMOS(Vto=2 Kp=1 Is=0 Bv=20)",
                                           ".model MY VDMOS(Vto=2 Kp=1 Is=0 Bv=20 Ksubthres=.05)", ".model MZ VDMOS(Vto=2 Kp=1 Is=1e-14 Bv=20 Ibv=1m)"],
     None, {"out": 200, "o2": 200, "o3": 20.0747}, 0.01),
    ("no current forward with Is=0", ["V1 a 0 40", "R1 a out 1k", "D1 out 0 DA", ".model DA D(Is=0 Bv=5.1)"], None, {"out": 40}, 1e-3),
    ("inductor default Rser", ["I1 0 out 1", "L1 out 0 1u", "R1 out 0 1k"], None, {"out": 1e-3}, 1e-6),
    ("inductor Rpar", ["I1 0 out PWL(0 0 1n 10m)", "L1 out 0 1 Rser=0 Rpar=100"], 1e-6, {"out": 1}, 3e-3),
    ("voltage source Rser", ["V1 out 0 10 Rser=1k", "R1 out 0 1k"], None, {"out": 5}, 1e-5),
    ("load current source", ["V1 in 0 0.25", "R1 in out 1", "I1 out 0 1m load"], None, {"out": 0.24925}, 1e-5),
    ("current source table", ["V1 in 0 5", "R1 in out 1k", "I1 out 0 tbl=(0,0,1,1m,2,1m)"], None, {"out": 4}, 1e-3),
    ("ideal diode forward", ["V1 in 0 5", "R1 in out 1k", "D1 out 0 DI", ".model DI D(Ron=100 Roff=1G Vfwd=1)"],
     None, {"out": 1 + 400 / 1100}, 1e-3),
    ("ideal diode reverse", ["V1 in 0 5", "R1 in out 1k", "D1 0 out DI", ".model DI D(Ron=1 Roff=1G Vfwd=1 Vrev=3 Rrev=10)"],
     None, {"out": 3 + 20 / 1010}, 1e-3),
    ("ideal diode current limit", ["V1 out 0 5", "Vs d 0 0", "D1 out d DI", "H1 i 0 Vs 1k", "R1 i 0 1k", ".model DI D(Ron=1 Ilimit=2m)"],
     None, {"i": 2}, 0.01),
    ("ideal diode epsilon", ["V1 in 0 1.1", "D1 in out DI", "R1 out 0 1", ".model DI D(Ron=1 Roff=1G Vfwd=1 epsilon=0.2)"],
     None, {"out": 0.0171573}, 1e-4),
    # nA of three ideal diodes with a low off resistance, from LTspice 26
    ("ideal diode knee", ["V1 a 0 0.1", "V2 b 0 0.2", "V3 c 0 0.05", "D1 a d DI", "D2 b e DI", "D3 c f DJ", "Vd d 0 0", "Ve e 0 0", "Vf f 0 0",
                          "H1 o1 0 Vd 1g", "H2 o2 0 Ve 1g", "H3 o3 0 Vf 1g", "R1 o1 0 1k", "R2 o2 0 1k", "R3 o3 0 1k",
                          ".model DI D(Ron=400Meg Roff=2G epsilon=100m ilimit=900p)", ".model DJ D(Ron=400Meg Roff=2G Vfwd=-50m epsilon=100m)"],
     None, {"o1": 0.14668, "o2": 0.37394, "o3": 0.125}, 1e-3),
    ("switch on resistance", ["V1 in 0 1", "Vc c 0 1", "S1 in out c 0 SX", "R1 out 0 1k", ".model SX SW(Ron=1k Roff=1G Vt=0.5)"],
     None, {"out": 0.5}, 1e-3),
    ("switch smooth", ["V1 in 0 1", "Vc c 0 0.5", "S1 in out c 0 SX", "R1 out 0 1k", ".model SX SW(Ron=1 Roff=1Meg Vt=0.5 Vh=-0.4)"],
     None, {"out": 0.5}, 1e-3),
    ("switch oneway", ["V1 in 0 1", "Vc c 0 1k", "S1 in out c 0 SX", "S2 o2 in c 0 SX", "R1 out 0 1k", "R2 o2 0 1k",
                       ".model SX SW(level=2 Ron=1k Roff=1G Vt=0.5 Vh=-0.1 oneway)"], None, {"out": 0, "o2": 0.49989}, 1e-4),
    ("switch hysteresis", ["V1 in 0 1", "Vc c 0 PWL(0 0 1m 1 2m 0)", "S1 in out c 0 SX", "R1 out 0 1k",
                           ".model SX SW(Ron=1 Roff=1G Vt=0.5 Vh=0.2)"], 1.6e-3, {"out": 0.999}, 2e-3),
    ("VDMOS square law", ["V1 in 0 5", "Vg g 0 2", "R1 in out 1k", "M1 out g 0 0 MX", ".model MX VDMOS(Vto=1 Kp=4m)"],
     None, {"out": 3}, 1e-3),
    ("VDMOS body diode", ["I1 out 0 1m", "R1 out 0 1G", "M1 out 0 0 0 MX", ".model MX VDMOS(Vto=1 Kp=4m Is=1e-14)"],
     None, {"out": -0.0258649 * math.log(1e-3 / 1e-14)}, 1e-3),
    ("VDMOS subthreshold", ["V1 in 0 5", "Vg g 0 2", "R1 in out 1k", "M1 out g 0 0 MX", ".model MX VDMOS(Vto=1 Kp=4m Ksubthres=0.05)"],
     None, {"out": 3}, 1e-2),
    ("VDMOS without capacitance", ["I1 0 g PWL(0 0 1n 1u)", "C1 g 0 100p", "R2 g 0 1G", "M1 0 g 0 0 MX", ".model MX VDMOS(Vto=1 Kp=4m Ksubthres=0.05)"],
     1e-4, {"g": 1.0}, 5e-3),
    ("bipolar area", ["V1 in 0 5", "R1 in out 100k", "Q1 out out 0 0 QX 4", ".model QX NPN(Is=1e-15 Bf=1Meg)"],
     None, {"out": 0.0258649 * math.log((5 - 0.5994) / 1e5 / 4e-15)}, 1e-3),
    ("AKO model", ["V1 in 0 5", "R1 in out 1k", "D1 out 0 D2", ".model D1 D(Is=1e-14 N=1)", ".model D2 AKO:D1 D(N=2)"],
     None, {"out": 1.37683}, 1e-4),
    ("stray bracket in a model", ["I1 0 out 1m", "R1 out 0 1G", "D1 out 0 D1", ".model D1 D Is=1e-14 N=1)"],
     None, {"out": 0.0258649 * math.log(1e11)}, 1e-3),
    ("gate BUF", ["V1 in 0 3", "A1 in 0 0 0 0 inv out 0 BUF Vhigh=5", "R1 out 0 1k", "R2 inv 0 1k"], None, {"out": 5 / 1.001, "inv": 0}, 1e-3),
    ("gate AND", ["V1 a 0 1", "V2 b 0 0", "A1 a b 0 0 0 inv out 0 AND", "R1 out 0 1G", "R2 inv 0 1G"], None, {"out": 0, "inv": 1}, 1e-3),
    ("gate OR", ["V1 a 0 1", "V2 b 0 0", "A1 a b 0 0 0 inv out 0 OR", "R1 out 0 1G", "R2 inv 0 1G"], None, {"out": 1, "inv": 0}, 1e-3),
    ("gate XOR", ["V1 a 0 1", "V2 b 0 1", "A1 a b 0 0 0 inv out 0 XOR", "R1 out 0 1G", "R2 inv 0 1G"], None, {"out": 0, "inv": 1}, 1e-3),
    ("gate delay", ["V1 a 0 " + STEP, "A1 a 0 0 0 0 0 out 0 BUF Td=1u", "R1 out 0 1G"], 1.9e-6, {"out": 0}, 1e-3),
    ("gate delay of a long pulse", ["V1 a 0 PULSE(0 1 1u 1n 1n 2u)", "A1 a 0 0 0 0 0 out 0 BUF Td=1u", "R1 out 0 1G"], 3.9e-6, {"out": 1}, 1e-3),
    ("gate delay and rise time", ["V1 a 0 " + STEP, "A1 a 0 0 0 0 0 out 0 BUF Td=1u Trise=0.4u", "R1 out 0 1G"], 2.1e-6, {"out": 0.25}, 0.01),
    ("DFLOP before its delay", ["V1 d 0 1", "V2 c 0 " + STEP, "A1 d 0 c 0 0 inv out 0 DFLOP Td=1u", "R1 out 0 1G", "R2 inv 0 1G"], 1.9e-6, {"out": 0, "inv": 1}, 1e-3),
    ("DFLOP after its delay", ["V1 d 0 1", "V2 c 0 " + STEP, "A1 d 0 c 0 0 inv out 0 DFLOP Td=1u", "R1 out 0 1G", "R2 inv 0 1G"], 2.1e-6, {"out": 1, "inv": 0}, 1e-3),
    ("SCHMITT ic below Ref", ["V1 a 0 0.5", "A1 a 0 0 0 0 0 out 0 SCHMITT Vt=0.5 Vh=0.1 Vhigh=5 ic=2.4", "R1 out 0 1G"], None, {"out": 0}, 1e-3),
    ("SCHMITT ic above Ref", ["V1 a 0 0.5", "A1 a 0 0 0 0 0 out 0 SCHMITT Vt=0.5 Vh=0.1 Vhigh=5 ic=2.6", "R1 out 0 1G"], None, {"out": 5}, 1e-3),
    ("gate rise time", ["V1 a 0 " + STEP, "A1 a 0 0 0 0 0 out 0 BUF Trise=1u", "R1 out 0 1G"], 1.5e-6, {"out": 0.5}, 0.01),
    ("gate threshold", ["V1 a 0 0.6", "A1 a 0 0 0 0 0 low 0 AND Vt=0.8", "A2 a 0 0 0 0 0 high 0 AND Ref=0.8", "R1 low 0 1G", "R2 high 0 1G"], None, {"low": 1, "high": 0}, 1e-3),
    ("SCHMITT default threshold", ["V1 a 0 0.8", "A1 a 0 0 0 0 0 out 0 SCHMITT Vhigh=2 Vh=0.1", "R1 out 0 1G"], None, {"out": 0}, 1e-3),
    ("floating node", ["V1 a 0 1", "X1 a out amp", "R1 out 0 1k", ".subckt amp in out", "G1 0 n in 0 1p", "C1 n 0 1p", "G2 0 out n 0 1m", ".ends"], None, {"out": 1}, 2e-3),
    ("element with the name of a command", ["I1 0 out 1m", "R1 out 0 1k", "Cd out 0 1n"], None, {"out": 1}, 1e-4),
    ("SCHMITT", ["V1 a 0 PWL(0 0 1m 1 2m 0)", "A1 a 0 0 0 0 0 out 0 SCHMITT Vt=0.5 Vh=0.2", "R1 out 0 1G"], 1.6e-3, {"out": 1}, 1e-3),
    ("SRFLOP", ["V1 s 0 PULSE(0 1 1u 10n 10n 1u)", "A1 s 0 0 0 0 inv out 0 SRFLOP", "R1 out 0 1G", "R2 inv 0 1G"], 4e-6, {"out": 1, "inv": 0}, 1e-3),
    ("DFLOP", ["V1 d 0 PWL(0 1 5u 1 5.01u 0)", "V2 c 0 PULSE(0 1 2u 10n 10n 1u 6u)", "A1 d 0 c 0 0 inv out 0 DFLOP",
               "R1 out 0 1G", "R2 inv 0 1G"], 7e-6, {"out": 1, "inv": 0}, 1e-3),
    ("OTA", ["V1 a 0 1m", "A1 0 a 0 0 0 0 out 0 OTA G=1m Iout=1m Asym", "R1 out 0 100k"], None, {"out": 0.1}, 1e-2),
    ("OTA default Rout", ["V1 a 0 5m", "A1 0 a 0 0 0 0 out 0 OTA G=1n linear Vlow=-1e308 Vhigh=1e308", "R1 out 0 1e11"], None, {"out": 0.45455}, 1e-4),
    ("VARISTOR", ["V1 in 0 5", "V2 c 0 2", "R1 in out 1k", "A1 c 0 0 0 0 0 out 0 VARISTOR Rclamp=1"], None, {"out": 2 + 3 / 1001}, 1e-3),
    ("MODULATOR", ["V1 f 0 1", "A1 f 0 0 0 0 0 out 0 MODULATOR Mark=1k Space=0", "R1 out 0 1G"], 2.5e-4, {"out": 1}, 0.02),
    ("SAMPLEHOLD", ["V1 a 0 PWL(0 0 1m 1)", "V2 s 0 PWL(0 1 0.4999m 1 0.5m 0)", "A1 a 0 0 s 0 0 out 0 SAMPLEHOLD", "R1 out 0 1G"],
     9e-4, {"out": 0.5}, 0.01),
    ("table of a voltage source", ["V1 a 0 1.5", "E1 out 0 a 0 table=(1,10,2,20)", "R1 out 0 1k"], None, {"out": 15}, 1e-3),
    ("table limits", ["V1 a 0 9", "E1 out 0 TABLE {V(a)} = (1,10) (2,20)", "R1 out 0 1k"], None, {"out": 20}, 1e-3),
    ("VALUE expression", ["V1 a 0 3", "E1 out 0 VALUE={V(a)**2}", "R1 out 0 1k"], None, {"out": 9}, 1e-3),
    ("POLY", ["V1 a 0 3", "V2 b 0 2", "E1 out 0 POLY(2) (a,0) (b,0) 1 2 3 0 5", "R1 out 0 1k"], None, {"out": 43}, 1e-3),
    ("LAPLACE", ["V1 a 0 " + STEP, "E1 out 0 a 0 Laplace=2/(1+1u*s)", "R1 out 0 1k"], 2e-6, {"out": 2 * (1 - math.exp(-1))}, 0.02),
    ("LAPLACE operating point", ["V1 a 0 3", "E1 out 0 a 0 Laplace=2/(1+1u*s)", "E2 o2 0 LAPLACE {V(a)} = {1u*s/(1+1u*s)}", "E3 o3 0 LAPLACE {V(a)} {(4+3u*s+1e-12*s^2)/(1+1u*s+1e-12*s^2)}",
                                 "B4 o4 0 V=V(a) Laplace=(1+1m*s)*5", "R1 out 0 1k", "R2 o2 0 1k", "R3 o3 0 1k", "R4 o4 0 1k"],
     None, {"out": 6, "o2": 0, "o3": 12, "o4": 15}, 1e-3),
    ("LAPLACE second order", ["V1 a 0 " + STEP, "E1 out 0 a 0 Laplace=1/((1+1u*s)*(1+0.25u*s))", "R1 out 0 1k"], 3e-6, {"out": 1 - (4 * math.exp(-2) - math.exp(-8)) / 3}, 5e-3),
    ("LAPLACE of a ramp", ["V1 a 0 PWL(0 0 10u 10)", "E1 out 0 a 0 Laplace=1u*s", "E2 o2 0 a 0 Laplace=(1+3u*s+2e-12*s*s)/(1+1u*s)", "R1 out 0 1k", "R2 o2 0 1k"], 1e-5,
     {"out": 1, "o2": 12}, 0.01),
    ("LAPLACE integral", ["V1 a 0 2", "E1 out 0 a 0 Laplace=1k/s", "R1 out 0 1k"], 1e-3, {"out": 2}, 5e-3),
    ("LAPLACE with parameters", [".param tau=2u k=3", "V1 a 0 2", "E1 out 0 a 0 Laplace={k}/(1+{tau}*s)", "R1 out 0 1k"], None, {"out": 6}, 1e-3),
    ("LAPLACE in a loop", ["V1 a 0 3", "E1 out 0 x 0 Laplace=1000/(1+1m*s)", "B1 x 0 V=V(a)-V(out)", "R1 out 0 1k"], None, {"out": 3000 / 1001}, 1e-3),
    # forms of PSpice, HSPICE and IsSpice
    ("model multiplies the value", ["I1 0 out 1m", "R1 out 0 RX 1k", ".model RX RES(R=2 TC1=0)", "I2 0 o2 PWL(0 0 1n 1m)", "C1 o2 0 CX 1n", "R2 o2 0 1G", ".model CX CAP(C=2)"],
     1e-6, {"out": 2, "o2": 0.49975}, 2e-3),
    ("ISWITCH", ["V1 a 0 3", "V2 a b 0", "R2 b 0 1k", "W1 a out V2 WM", "R1 out 0 1k", "W2 a o2 V2 WN", "R3 o2 0 1k",
                 ".model WM ISWITCH(Ron=1k Roff=1e9 Ion=2m Ioff=1m)", ".model WN ISWITCH(Ron=1 Roff=1e9 Ion=5m Ioff=4m)"], None, {"out": 1.5, "o2": 0}, 1e-3),
    ("VSWITCH with the letter A", ["V1 in 0 1", "Vc c 0 1", "A1 in out c 0 SX", "A2 in o2 0 c SX", "R1 out 0 1k", "R2 o2 0 1k", ".model SX VSWITCH(Ron=1k Roff=1G Von=1 Voff=0)"],
     None, {"out": 0.5, "o2": 0}, 1e-3),
    ("table without a bracket", ["V1 a 0 0.5", "E1 out 0 TABLE {V(a)} (0 0 (1 10)", "E2 o2 0 TABLE = {V(a)} ((0 1) (1 2))", "B3 o3 0 V=table(V(a),0,{1+1} 1,4)", "R1 out 0 1k", "R2 o2 0 1k", "R3 o3 0 1k"],
     None, {"out": 5, "o2": 1.5, "o3": 3}, 1e-3),
    ("function with the name of a current", [".func Ig(x,y) {x*y+1}", ".func ib(z) {2*z}", ".param k=3", "V1 a 0 2", "B1 out 0 V=Ig(V(a),k-1)+ib(V(a))", "R1 out 0 1k"], None, {"out": 9}, 1e-3),
    ("a part with a sign in its name", ["V1 a 0 3", "V_sense+ a b 0", "R2 b 0 1k", "G1 0 out VALUE={I(V_sense+)-I(V_sense+)/3}", "R1 out 0 1k"], None, {"out": 2}, 1e-3),
    ("braces for brackets", ["V1 a 0 2", "B1 out 0 V=limit{V(a),0,1}+M(-V(a))", "R1 out 0 1k"], None, {"out": 3}, 1e-3),
    ("HSPICE sources", ["V1 a 0 3", "E1 out 0 vol='V(a)*2'", "G1 0 o2 cur='V(a)*1m'", "R1 out 0 1k", "R2 o2 0 1k"], None, {"out": 6, "o2": 3}, 1e-3),
    ("initial condition without =", ["V1 in 0 5", "R1 in out 1k", "C1 out 0 1n", ".param half=1.5", ".IC V(out) {half}"], None, {"out": 1.5}, 1e-4),
    ("G with Rpar", ["V1 a 0 1", "B1 0 out I=1m*V(a) Rpar=1k"], None, {"out": 1}, 1e-3),
    ("integral", ["B1 out 0 V=idt(2k)", "R1 out 0 1k"], 1e-3, {"out": 2}, 5e-3),
    ("integral start", ["B1 out 0 V=sdt(0,3)", "R1 out 0 1k"], None, {"out": 3}, 1e-3),
    ("derivative", ["V1 a 0 PWL(0 0 1m 1)", "B1 out 0 V=ddt(V(a))*1m", "R1 out 0 1k"], 5e-4, {"out": 1}, 5e-3),
    ("delay", ["V1 a 0 PWL(0 0 1m 1)", "B1 out 0 V=delay(V(a),0.2m)", "R1 out 0 1k"], 7e-4, {"out": 0.5}, 5e-3),
    ("delay 0 of a parameter", ["V1 a 0 SINE(0 1 1k)", "X1 a out late tp=0", "X2 a o2 late", "R1 out 0 1k", "R2 o2 0 1k", ".subckt late in out params: tp=10u",
                                "B1 out 0 V=delay(V(in),{tp})", ".ends"], 0.25e-3, {"out": 1, "o2": math.sin(0.48 * math.pi)}, 2e-3),
    ("two lines in parallel", ["V1 a 0 1", "R1 a b 50", "T1 b 0 out 0 Td=10n Z0=50", "T2 b 0 out 0 Td=10n Z0=50", "R2 out 0 50"], None, {"b": 0.5, "out": 0.5}, 1e-5),
    ("resistance of a line", ["I1 0 a 1", "T1 a 0 b 0 Td=20m Z0=50", "R1 b 0 1", "G1 0 out a b 1", "R2 out 0 1T", "V1 c 0 1", "R3 c d 1Meg", "T2 d 0 o2 0 Td=1n Z0=50", "R4 o2 0 1Meg"],
     None, {"out": 50, "o2": 0.5}, 0.01),
    ("line without a delay", ["V1 a 0 PULSE(0 1 100n 1n 1n 1)", "R1 a b 50", "T1 b 0 out 0 Z0=50", "R2 out 0 50"], 1.02e-7, {"out": 0.5}, 1e-3),
    ("line with a frequency", ["V1 a 0 PULSE(0 1 100n 1n 1n 1)", "R1 a b 50", "T1 b 0 out 0 Z0=50 F=10Meg", "T2 b 0 o2 0 Z0=1Meg F=10Meg NL=0.5", "R2 out 0 50", "R3 o2 0 1Meg"], 1.3e-7,
     {"out": 0.5, "o2": 0}, 1e-3),
    ("parameter order", [".param b={a*2}", ".param a=3", "V1 out 0 {b}", "R1 out 0 1k"], None, {"out": 6}, 1e-5),
    ("function", [".func f(x,y) {x*y+1}", "V1 a 0 2", "B1 out 0 V=f(V(a),3)", "R1 out 0 1k"], None, {"out": 7}, 1e-4),
    ("nested braces", [".param a=2", "V1 out 0 {a*{a+1}}", "R1 out 0 1k"], None, {"out": 6}, 1e-5),
]

# a digital part as the libraries of PSpice write it
NAND = """.subckt nand2 a b y
+ optional: DPWR=$G_DPWR DGND=$G_DGND
+ params: MNTYMXDLY=0 IO_LEVEL=0
U1 nand(2) DPWR DGND a b y D_00 IO_STD MNTYMXDLY={MNTYMXDLY} IO_LEVEL={IO_LEVEL}
.model D_00 ugate (tplhty=11ns tphlty=7ns)
.model IO_STD uio (drvh=96.4 drvl=104)
.ends
"""

# expression with x = 1 V from a source, value
FUNCTIONS = [
    ("limit(5*V(x),0,3)", 3), ("if(V(x)>2,3,4)", 4), ("if(V(x),3,4)", 3), ("buf(0.7*V(x))", 1), ("inv(0.7*V(x))", 0),
    ("(V(x))^(V(x))", 0), ("(3*V(x))**2", 9), ("!(V(x))", 0), ("(V(x)>0)&(V(x)>2)", 0), ("(V(x)>0)|(V(x)>2)", 1),
    ("table(1.5*V(x),1,10,2,20)", 15), ("table(9*V(x),1,10,2,20)", 20), ("round(2.5*V(x))", 3), ("int(-2.5*V(x))", -2), ("fmod(-7*V(x),4)", -3),
    ("floor(-2.5*V(x))", -3), ("ceil(2.1*V(x))", 3), ("sqrt(-1*V(x))", 0), ("pwr(-2*V(x),2)", 4), ("pwrs(-2*V(x),2)", -4),
    ("uramp(-3*V(x))", 0), ("uramp(3*V(x))", 3), ("u(V(x))", 1), ("sgn(-4*V(x))", -1), ("hypot(3*V(x),4)", 5),
    ("atan2(V(x),1)", math.pi / 4), ("max(2,min(5,3*V(x)))", 3), ("ln(V(x))", 0), ("log10(100*V(x))", 2), ("log(V(x)*10)", math.log(10)),
    ("exp(V(x))", math.e), ("acos(3*V(x))", 0), ("asin(3*V(x))", 0), ("acos(-3*V(x))", 0), ("asin(0.5*V(x))", math.pi / 6), ("db(10*V(x))", 20), ("tanh(V(x))", math.tanh(1)),
    ("uplim(9*V(x),3,0.1)", 3), ("dnlim(-9*V(x),-3,0.1)", -3), ("white(V(x)*0+1)*0", 0),
    # above 230.1249, exp() of LTspice 26 is a straight line
    ("log10(exp(500*V(x)))", 102.3747), ("log10(exp(500)*V(x))", 102.3747), ("exp(400*V(x))/exp(399*V(x))", 1.00589), ("min(exp(1000*V(x)),5)", 5),
]


def deck(lines, time):
    return ["* test"] + lines + [".op" if time is None else ".tran %g %g 0 %g" % (time / 200, time, time / 200), ".end", ""]


def simulate(lines, time=None):
    """Translate a netlist, run it, return the last value of each vector."""
    out = translate_lines(lines)
    vectors, log, good = ngrun.run("\n".join(deck(out.lines, time)))
    return {k: v[-1] for k, v in vectors.items() if v}, log if not good else "", out


@unittest.skipUnless(ngrun.available(), "libngspice not found")
class RuleTest(unittest.TestCase):
    """One simulated number for each translation rule."""

    def check(self, lines, time, wanted, tolerance):
        got, log, out = simulate(lines, time)
        self.assertEqual(log, "")
        self.assertEqual(out.unsupported, [])
        for node, volts in wanted.items():
            self.assertAlmostEqual(got[node], volts, delta=tolerance, msg="\n".join(out.lines))

    def test_functions(self):
        lines = ["Vx x 0 1"] + ["B%d f%d 0 V=%s" % (k, k, text) for k, (text, _) in enumerate(FUNCTIONS)]
        got, log, out = simulate(lines)
        self.assertEqual(log, "")
        self.assertEqual(out.unsupported, [])
        for k, (text, value) in enumerate(FUNCTIONS):
            with self.subTest(text):
                self.assertAlmostEqual(got["f%d" % k], value, delta=1e-3)

    def library(self, text, call, bench=()):
        lib = parse_text(text)
        defs = [d for d in lib.defs.values()]
        out = translate(defs, lib.globals, [call])
        vectors, log, good = ngrun.run("\n".join(["* test"] + out.lines + translate_lines([call]).lines + list(bench) + [".op", ".end", ""]))
        self.assertTrue(good, log[-1500:])
        return {k: v[-1] for k, v in vectors.items()}, out

    def test_the_derivative_of_a_node_is_a_capacitor(self):
        lines = translate_lines(["I1 0 out PULSE(0 1u 1u 10n 10n 1 2) AC 1u", "C1 out 0 10p", "R1 out 0 1G", "B1 out 0 I=300p*ddt(V(out))"]).lines
        for command, volts in ((".tran 50n 10u 0 50n", 1e-6 * 8.995e-6 / 310e-12), (".ac lin 1 1k 1k", 1e-6 / (2 * math.pi * 1e3 * 310e-12))):
            vectors, log, good = ngrun.run("\n".join(["* test"] + lines + [command, ".end", ""]))
            self.assertTrue(good, log[-1500:])
            last = vectors["out"][-1]
            self.assertAlmostEqual((math.hypot(*last) if isinstance(last, list) else last) / volts, 1, delta=0.02, msg=command)

    def wave(self, lines, command, node="out"):
        out = translate_lines(lines)
        self.assertEqual(out.unsupported, [])
        vectors, log, good = ngrun.run("\n".join(["* test"] + out.lines + [command, ".end", ""]))
        self.assertTrue(good, log[-1500:])
        return vectors["time"], vectors[node]

    def test_a_delay_that_is_shorter_than_the_time_step(self):
        # element T of ngspice gives -4 V to 2.25 V here
        for line in ("T1 a 0 out 0 ZO=50 TD=100n", "T1 a 0 out 0 Z0=50 F=2.5Meg", "T1 a 0 out 0 LEN=2 L=2.5u C=1n", "B1 out 0 V=delay(V(a),100n)"):
            with self.subTest(line=line):
                x, y = self.wave(["V1 a 0 PULSE(0 1 1u 1n 1n 5u 10u)", "R1 out 0 50", line], ".tran 100n 20u 0 1u")
                self.assertTrue(-1e-3 < min(y) and max(y) < 1.001, (min(y), max(y)))
                edges = [b for b, before, after in zip(x[1:], y, y[1:]) if (before < 0.5) != (after < 0.5)]
                self.assertEqual(len(edges), 4)
                for edge, wanted in zip(edges, (1.1e-6, 6.1e-6, 11.1e-6, 16.1e-6)):
                    self.assertAlmostEqual(edge, wanted, delta=1e-8)

    def test_a_pulse_that_is_shorter_than_the_delay_of_a_gate(self):
        out = translate_lines(["V1 a 0 PULSE(0 1 1u 1n 1n 0.5u)", "A1 a 0 0 0 0 0 out 0 BUF Td=1u", "R1 out 0 1G"])
        vectors, log, good = ngrun.run("\n".join(deck(out.lines, 5e-6)))
        self.assertTrue(good, log[-1500:])
        if "(inertial_delay) - ignored" in log:
            self.skipTest("ngspice before version 40 lets the pulse through")
        self.assertAlmostEqual(max(vectors["out"]), 0, delta=1e-3)

    def test_gates_in_a_ring_have_an_operating_point_and_oscillate(self):
        x, y = self.wave(["A1 out 0 0 0 0 b 0 0 BUF Td=10n", "A2 b 0 0 0 0 c 0 0 BUF Td=10n", "A3 c 0 0 0 0 out 0 0 BUF Td=10n"], ".tran 1n 1u 0 5n")
        edges = [b for b, before, after in zip(x[1:], y, y[1:]) if b > 1e-7 and (before < 0.5) != (after < 0.5)]
        self.assertAlmostEqual((edges[-1] - edges[0]) / (len(edges) - 1), 31e-9, delta=1.5e-9)  # 10 ns: three edges in the ring

    def test_random_numbers_change_at_each_whole_number(self):
        lines = ["B1 bit 0 V=rand(time*1Meg)", "B2 smooth 0 V=random(time*1Meg)", "B3 out 0 V=white(time*1Meg)", "R1 bit a 1k", "C1 a 0 1p"]
        x, bits = self.wave(lines, ".tran 100n 60u 0 1u", "bit")
        edges = [b for b, before, after in zip(x[1:], bits, bits[1:]) if before != after]
        self.assertEqual(len(edges), 59)
        for k, edge in enumerate(edges, 1):
            self.assertAlmostEqual(edge, k * 1e-6, delta=5e-8)
        near = lambda x, y, spot: min(zip(x, y), key=lambda pair: abs(pair[0] - spot))[1]  # noqa: E731
        values = [near(x, bits, (k + 0.5) * 1e-6) for k in range(60)]
        self.assertAlmostEqual(values[0], 0.5)  # as in LTspice, so the operating point is the same
        self.assertTrue(min(values) < 0.15 and max(values) > 0.85 and 0.4 < sum(values) / 60 < 0.6, values)
        x, smooth = self.wave(lines, ".tran 100n 60u 0 50n", "smooth")
        self.assertAlmostEqual(near(x, smooth, 7.05e-6), values[7], delta=1e-6)
        self.assertAlmostEqual(near(x, smooth, 7.95e-6), values[8], delta=1e-6)
        x, white = self.wave(lines, ".tran 100n 60u 0 50n")
        self.assertAlmostEqual(near(x, white, 7e-6), values[7] - 0.5, delta=2e-3)
        self.assertLess(max(abs(b - a) for a, b in zip(white, white[1:])), 0.12)  # no jumps
        x, y = self.wave(["V1 a 0 SIN(0 5 100k)", "B1 out 0 V=rand(V(a)+5)"], ".tran 100n 20u 0 50n")  # not a function of the time alone
        self.assertGreater(len({round(v, 6) for v in y}), 6)

    def test_waveforms_that_ngspice_does_not_have(self):
        turn = 2 * math.pi
        cases = [  # the source, its value at a time
            ("SFFM(1 2 1k 3 100)", lambda t: 1 + 2 * math.sin(turn * 1e3 * t + 3 * math.sin(turn * 100 * t))),
            ("SINE(1 2 1k 1m 100 30 3)", lambda t: 1 + 2 * (math.exp(-100 * (t - 1e-3)) * math.sin(turn * 1e3 * (t - 1e-3) + math.pi / 6) if 1e-3 < t < 4e-3 else 0.5)),
            ("SINE(1 2 0 0 0 90)", lambda t: 3), ("PULSE(1 2 -1m 1u 1u 2m 5m)", lambda t: 2 if 0 < t % 5e-3 < 2e-3 else 1),
        ]
        for text, value in cases:
            for line, bench in (("V1 out 0 " + text, []), ("I1 0 out " + text, ["R1 out 0 1"])):
                with self.subTest(line=line):
                    x, y = self.wave([line] + bench, ".tran 10u 8m 0 10u")
                    self.assertLess(max(abs(b - value(a)) for a, b in zip(x, y) if all(abs(a - edge) > 2e-5 for edge in (0, 2e-3, 5e-3, 7e-3))), 1e-3)
        # LTspice takes the value at time 0 as the DC value, ngspice takes the offset
        for text, volts in (("SINE(1 2 1k 0 0 90)", 3), ("SINE(1 2 1k -0.25m)", 3), ("SINE(1 2 1k 0 0 90 3)", 3), ("5 SINE(1 2 1k 0 0 90)", 5), ("PWL(1m 3 2m 4)", 3)):
            self.check(["V1 out 0 " + text], None, {"out": volts}, 1e-6)

    def test_an_open_data_input_of_a_flip_flop_is_high(self):
        clock = ["V1 clk 0 PULSE(0 1 1u 1n 1n 1u)", "V2 low 0 0"]
        for data, volts in (("0", 1), ("low", 0)):  # LTspice writes 0 for an open pin
            self.check(clock + ["A1 %s 0 clk 0 0 0 out 0 DFLOP" % data], 3e-6, {"out": volts}, 1e-6)

    def test_a_junction_without_a_saturation_current_does_not_conduct(self):
        self.check(["V1 a 0 10", "R1 a out 1k", "D1 out 0 dx", ".model dx D(is=0 cjo=1n)"], None, {"out": 10}, 1e-3)
        mos = ["V1 a 0 -5", "R1 a out 1k", "M1 out out 0 0 mx"]  # the gate is on the drain: only the body diode can conduct
        self.check(mos + [".model mx VDMOS(vto=2 kp=1 mtriode=.5 is=0)"], None, {"out": -5}, 1e-2)
        self.check(mos + [".param i0=1e-14", ".model mx VDMOS(vto=2 kp=1 mtriode=.5 is={i0})"], None, {"out": -0.7}, 0.05)

    def test_a_negative_epsilon_is_0(self):
        ideal = "D(Ron=100 Roff=1G Vfwd=.3 Vrev=.1 %s)"
        for volts, more, wanted in ((-0.6, "revepsilon=-.1", -0.35), (0.9, "epsilon=-.1", 0.6), (-0.6, "revepsilon=.1", -0.375)):
            self.check(["V1 a 0 %g" % volts, "R1 a out 100", "D1 out 0 dx", ".model dx " + ideal % more], None, {"out": wanted}, 1e-4)

    def test_an_exclusive_or_of_two_equal_inputs_is_0(self):
        for volts in (-1, 0, 1):
            self.check(["V1 a 0 %d" % volts, "A1 a a 0 0 0 0 out 0 XOR Ref=0"], None, {"out": 0}, 1e-6)

    def test_an_initial_condition_does_not_hold_in_ac(self):
        for part in (["C1 out 0 159.155n ic=2"], ["C1 out 0 159.155n", ".ic V(out)=2"], ["L1 out 0 159.155m ic=3m"]):
            out = translate_lines(part)
            self.assertNotIn("hertz", "\n".join(out.lines))  # with it, ngspice finds a new operating point at each frequency
            deck = ["* t", "V1 in 0 5 AC 1", "R1 in out 1k", "B1 0 q I=v(out)*v(out)*1m", "R2 q 0 1k"] + out.lines + [".ac lin 1 1k 1k", ".end", ""]
            vec, log, ok = ngrun.run("\n".join(deck))
            self.assertTrue(ok, log)
            self.assertAlmostEqual(abs(complex(*vec["out"][0])), math.sqrt(0.5), delta=1e-4)
            self.assertAlmostEqual(abs(complex(*vec["q"][0])), 4 * math.sqrt(0.5), delta=4e-3)  # the slope at 2 V

    def test_subcircuit_parameters(self):
        text = ".subckt div in out params: ratio=2\nR1 in out {1k*(ratio-1)}\nR2 out 0 1k\n.ends other\n"
        got, _ = self.library(text, "X1 a out div ratio=4", ["V1 a 0 8"])
        self.assertAlmostEqual(got["out"], 2, delta=1e-4)
        got, _ = self.library(text, "X1 a out div", ["V1 a 0 8"])
        self.assertAlmostEqual(got["out"], 4, delta=1e-4)

    def test_the_subcircuits_of_hspice_and_isspice(self):
        got, _ = self.library(".macro amp i o gain=1\nE1 o 0 i 0 'gain*2'\n.eom\n", "X1 a out amp gain=2", ["V1 a 0 3"])
        self.assertAlmostEqual(got["out"], 12, delta=1e-4)
        text = ".subckt core a b {res=1k k=2}\nR1 a b {res*k}\n.ends\n.subckt two a\nX1 a 0 core {res=500}\n.ends\n"
        got, _ = self.library(text, "X1 out two", ["I1 0 out 1m"])
        self.assertAlmostEqual(got["out"], 1, delta=1e-4)
        for call in ("X1 a out div{ratio=4 r=2k}", "X1 a out div {ratio=4}", "X1 a out div params: ratio = 4"):
            with self.subTest(call=call):
                got, _ = self.library(".subckt div in out {ratio=2 r=1k}\nR1 in out {r*(ratio-1)}\nR2 out 0 {r}\n.ends\n", call, ["V1 a 0 8"])
                self.assertAlmostEqual(got["out"], 2, delta=1e-4)

    def test_a_digital_part_of_pspice(self):
        for a, b, volts in ((5, 5, 0), (5, 0, 5), (0, 0, 5)):
            got, out = self.library(NAND, "X1 a b out nand2", [".param vcc=5", "V1 a 0 %d" % a, "V2 b 0 %d" % b, "R1 out 0 1k"])
            self.assertEqual((out.unsupported, out.digital), ([], True))
            self.assertAlmostEqual(got["out"], volts, delta=1e-3)

    def test_the_delay_of_a_digital_part(self):
        lib = parse_text(NAND)
        lines = translate(list(lib.defs.values()), lib.globals, ["X1 a a out nand2"]).lines
        vec, log, ok = ngrun.run("\n".join(["* t"] + lines + ["X1 a a out nand2", ".param vcc=5", "V1 a 0 PULSE(0 5 100n 1n 1n 200n 1u)", "R1 out 0 1k",
                                                              ".tran 0.2n 500n 0 0.2n", ".end", ""]))
        self.assertTrue(ok, log[-1500:])
        edges = [t for t, before, after in zip(vec["time"][1:], vec["out"], vec["out"][1:]) if t > 50e-9 and (before < 2.5) != (after < 2.5)]
        self.assertEqual(len(edges), 2)
        self.assertAlmostEqual(edges[0], 107.5e-9, delta=2.5e-9)
        self.assertAlmostEqual(edges[1], 312.5e-9, delta=2.5e-9)

    def test_the_optional_nodes_of_pspice(self):
        text = ".subckt half out optional: VDD=$G_VDD GND=$G_GND\nR1 VDD out 1k\nR2 out GND 1k\n.ends\n"
        got, out = self.library(text, "X1 out half", [".param vcc=5"])
        self.assertAlmostEqual(got["out"], 2.5, delta=1e-4)
        self.assertEqual((out.unsupported, out.digital), ([], True))
        lib = parse_text(text.replace("$G_VDD", "MINE"))
        self.assertEqual([c.rule for c in translate(list(lib.defs.values())).unsupported], ["optional node"])
        for call, rules in (("X1 a P G half", []), ("X1 a $G_DPWR 0 half", []), ("X1 a S 0 half", ["optional node"])):
            with self.subTest(call=call):  # a call inside another part can give the supply
                lib = parse_text(text + ".subckt top a s optional: P=$G_DPWR G=$G_DGND\n%s\n.ends\n" % call)
                out = translate(list(lib.defs.values()))
                self.assertEqual([c.rule for c in out.changes if c.level != "exact"], rules)
                self.assertIn("x1 a half", out.lines)

    def test_laplace_in_ac(self):
        lines = translate_lines(["V1 a 0 AC 1", "E1 out 0 a 0 Laplace=(1+1u*s)/(1+0.2u*s+1e-12*s^2)"]).lines
        vectors, log, good = ngrun.run("\n".join(["* test"] + lines + [".ac dec 5 10k 1meg", ".end", ""]))
        self.assertTrue(good, log[-1500:])
        for f, out in zip(vectors["frequency"], vectors["out"]):
            s = 2j * math.pi * (f[0] if isinstance(f, list) else abs(f))
            self.assertAlmostEqual(abs(complex(*out) / ((1 + 1e-6 * s) / (1 + 0.2e-6 * s + 1e-12 * s * s)) - 1), 0, delta=1e-4)

    def test_undeclared_parameter_from_the_call(self):
        text = ".subckt res a\n.param r=1k\nR1 a 0 {r}\n.ends\n"
        got, _ = self.library(text, "X1 out res r=3k", ["I1 0 out 1m"])
        self.assertAlmostEqual(got["out"], 3, delta=1e-4)

    def test_name_with_a_dot(self):
        got, out = self.library(".subckt ref-1.25 a\nV1 a 0 1.25\nR1 a 0 1k\n.ends\n", "X1 out ref-1.25")
        self.assertAlmostEqual(got["out"], 1.25, delta=1e-5)
        self.assertIn(".subckt ref-1_x2e25 a", out.lines)

    def test_one_model_name_for_two_types_of_device(self):
        # LT1227 has a transistor and a MOSFET with the model N, and AD8041 a diode and a switch with one name. LTspice has a list of names for each type.
        text = """.model N NPN(is=1e-15 bf=100)
.subckt both b c s d
.model N VDMOS(vto=1 kp=2)
.model N SW(ron=1k roff=1e9 vt=0.5)
.model N D(ron=2k roff=1e9)
Q1 c b 0 0 N
M1 d b 0 0 N
S1 s 0 b 0 N
D1 s 0 N
.ends
"""
        got, out = self.library(text, "X1 b c s d both", ["V1 b 0 0.7", "I2 0 s 1m", "V3 c 0 5", "R4 v5 d 1k", "V5 v5 0 5"])
        self.assertEqual(out.unsupported, [])
        self.assertAlmostEqual(got["s"], 1000 * 2000 / 3000 * 1e-3, delta=1e-3)
        self.assertAlmostEqual(got["d"], 5, delta=1e-3)  # 0.7 V is less than vto
        self.assertAlmostEqual(-got["v3#branch"], 1e-15 * math.exp(0.7 / 0.025865), delta=2e-5)

    def test_the_text_does_not_change_from_run_to_run(self):
        text = ".subckt res a\n.param r1=1 r2=1 r3=1 r4=1 r5=1 r6=1\nR1 a 0 {r1+r2+r3+r4+r5+r6}\n.ends\n"
        lib = parse_text(text)
        out = translate(list(lib.defs.values()), lib.globals, ["X1 out res r6=1 r5=1 r4=1 r3=1 r2=1 r1=1"])
        self.assertIn(".subckt res a params: r1=1 r2=1 r3=1 r4=1 r5=1 r6=1", out.lines)

    def test_nested_definition_and_global(self):
        text = ".param g=5\n.subckt top a\n.subckt in b\nR1 b 0 {g*1k}\n.ends in\nX1 a in\n.ends top\n"
        got, _ = self.library(text, "X1 out top", ["I1 0 out 1m"])
        self.assertAlmostEqual(got["out"], 5, delta=1e-3)


def _add(name, lines, time, wanted, tolerance):
    setattr(RuleTest, "test_" + re.sub(r"\W+", "_", name.lower()),
            lambda self: self.check(lines, time, wanted, tolerance))


for _case in CASES:
    _add(*_case)


class SecurityTest(unittest.TestCase):
    """ngspice runs .control blocks and can start a shell. Nothing of that may pass."""

    BAD = [".control", "shell touch /tmp/kispice_test", "write /tmp/kispice_test", ".endc", ".CONTROL", "!touch /tmp/kispice_test", ".ENDC",
           ".shell touch x", ".exec x", ".system x", ".csparam a=1", ".include /etc/passwd", ".lib /etc/passwd",
           ".save all", ".wave x.wav 16 44.1k V(a)", ".probe alli", ".print tran v(a)", ".meas tran x max v(a)", ".measure tran x max v(a)",
           "V9 a 0 wavefile=/etc/passwd", "A9 [a] [b] mine", ".model mine d_source(input_file=\"/etc/passwd\")",
           ".model tab table2d(file=\"/etc/passwd\")", ".hdl x.va", ".osdi x.osdi", ".pre_osdi x", "N1 a b x", "codemodel /tmp/x.cm",
           "+ shell x", "R8 a 0 1k; shell x", "R7 a 0 {system(1)}", ".options acct logfile=/tmp/x", ".backanno", "* .control"]
    WORDS = re.compile(r"(?i)control|endc|shell|/tmp|/etc|exec|system|touch|\.inc|\.lib|write|wave|probe|print|meas|osdi|hdl|codemodel|file|csparam|save")

    def test_no_command_passes(self):
        text = "\n".join([".subckt q a b"] + self.BAD + ["R1 a b 1k", ".ends"])
        lib = parse_text(text)
        out = translate(list(lib.defs.values()), lib.globals)
        self.assertTrue(any(l.lower().startswith("r1 a b") for l in out.lines))
        for line in out.lines + translate_lines(self.BAD + ["R1 a b 1k"]).lines:
            self.assertIsNone(self.WORDS.search(line), line)

    def test_no_line_break_in_a_field(self):
        for line in translate_lines(["R1 a b 1k\n.control\nshell x\n.endc", "R2 a\r.control b 1k"]).lines:
            self.assertNotIn("\n", line)
            self.assertNotIn("\r", line)
            self.assertFalse(line.lower().startswith((".control", "shell")), line)


class ReportTest(unittest.TestCase):
    """Every construct that has no translation is listed."""

    def refused(self, *lines):
        return " ".join(c.before + " " + c.after for c in translate_lines(lines).unsupported)

    def test_unsupported_is_listed(self):
        self.assertIn("L1", self.refused("L1 a 0 Hc=16 Bs=.44 Br=.10 A=0.0000251 Lm=0.0198 Lg=0.0006858 N=1000"))
        self.assertIn("I(L1)", self.refused("L1 a 0 1u", ".ic I(L1)=1"))
        self.assertIn("V1", self.refused("V1 a 0 wavefile=x.wav"))
        self.assertIn("nothere", self.refused("R1 a 0 {nothere*2}"))
        self.assertIn(".machine", self.refused(".machine"))

    def test_levels(self):
        out = translate_lines(["C1 a 0 1n Rpar=1k", "M1 a a 0 0 MX", ".model MX VDMOS(Vto=1 Kp=1 Cgdmax=1n Cgdmin=10p)"])
        self.assertTrue({c.level for c in out.changes} <= {"exact", "approx", "dropped"})
        self.assertTrue(any(c.level == "approx" for c in out.changes))

    def test_high_current_diode_is_approximate(self):
        for ikf, wanted in (("1m", True), ("0", False)):
            out = translate_lines(["D1 a 0 MX", ".model MX D(Is=1e-14 N=2 Ikf=%s)" % ikf])
            self.assertEqual(wanted, any(c.rule == "diode IKF" and c.level == "approx" for c in out.changes))


class Names(unittest.TestCase):
    """Names, values and flags that ngspice reads in another way than LTspice."""

    def volts(self, lines, node="out"):
        if not ngrun.available():
            self.skipTest("libngspice not found")
        got, log, out = simulate(lines)
        self.assertEqual(out.unsupported, [], lines)
        self.assertIn(node, got, log[-300:])
        return got[node]

    def test_a_pin_with_the_name_of_the_ground(self):
        source = ["V1 s1 0 10", "R1 s1 out 1k", "V2 s2 0 4", "R2 s2 low 1k", "X1 out low s"]
        for pin, lines, volts in (("0", ["R1 a 0 1k"], 8.0), ("GND", ["R1 a gnd 1k"], 8.0), ("GND", ["R1 a 0 1k", "R2 a GND 3k"], 4.8889),
                                  ("0", ["R1 a gnd 1k", "R2 a 0 3k"], 4.8889)):  # the voltages are those of LTspice
            with self.subTest(pin=pin, lines=lines):
                self.assertAlmostEqual(self.volts(source + [".subckt s a " + pin] + lines + [".ends"]), volts, delta=1e-3)

    def test_a_word_of_ngspice_as_a_name(self):
        self.assertAlmostEqual(self.volts(["V1 temper 0 2", "E1 out 0 temper 0 1", "R1 out 0 1k"]), 2, delta=1e-3)
        for word in ("ron", "vrev", "epsilon", "value", "plain"):
            with self.subTest(word=word):
                lines = ["V1 in 0 5", "R1 in WORD 1k", "X1 WORD x", "E1 out 0 WORD 0 1", "R2 out 0 1k", ".subckt x a params: WORD=2", "D1 a 0 WORD",
                         ".model WORD D(is={WORD*5e-15} cjo={WORD*1p})", ".ends"]
                self.assertAlmostEqual(self.volts([ln.replace("WORD", word) for ln in lines]), 0.6929, delta=2e-3)

    def test_a_flag_of_a_transistor_as_a_name(self):
        for word in ("off", "thermal", "tnodeout", "plain"):
            for lines, volts in ((["V1 in 0 5", "R1 in WORD 430k", "Q1 out WORD 0 WORD", "R2 in out 1k", ".model WORD NPN(Is=1e-14 Bf=100)"], 3.9973),
                                 (["V1 in 0 5", "R1 in WORD 1k", "R3 WORD 0 1k", "M1 out WORD 0 0 WORD", "R2 in out 1k", ".model WORD VDMOS(Vto=1 Kp=1m)"], 3.875)):
                with self.subTest(word=word, line=lines[2]):
                    self.assertAlmostEqual(self.volts([ln.replace("WORD", word) for ln in lines]), volts, delta=2e-2)

    def test_the_model_of_a_switch_has_a_free_name(self):
        for name in ("s1", "s1_m", "S1_M_", "plain"):
            with self.subTest(name=name):
                self.assertAlmostEqual(self.volts(["V1 in 0 5", "S1 in out in 0 NAME".replace("NAME", name), "R1 out 0 1k", "D1 0 in %s" % name, "D2 0 in s1_m",
                                                   ".model %s D(Is=1e-14)" % name, ".model %s SW(Ron=1k Roff=1G Vt=1 Vh=0)" % name]
                                                  + [".model s1_m D(Is=1e-14)"] * (name != "s1_m")), 2.5, delta=1e-3)

    def test_the_parts_of_a_source_in_any_order(self):
        for line, volts in (("V1 out 0 DC=5", 5), ("I1 0 out DC = 2m", 2), ("V1 out 0 AC 1 DC 5", 5), ("V1 out 0 PULSE(1 5 0 1u 1u 1m 2m) DC 3", 3),
                            ("V1 out 0 PULSE(1 5 0 1u 1u 1m 2m)", 1), ("V1 out 0 DC=5 AC=2 90", 5), ("V1 out 0 AC=2 90 DC 5", 5),
                            ("I1 0 out DC=1m load", 0)):  # the voltages are those of LTspice
            with self.subTest(line=line):
                self.assertAlmostEqual(self.volts([line, "R1 out 0 1k"]), volts, delta=1e-3)
        self.assertTrue(translate_lines(["V1 a 0 AC=2,90"]).lines[0].endswith("AC 2 90"))

    def test_the_flag_off(self):
        for line, model in (("D1 a 0 m OFF", "D(is=1e-14)"), ("Q1 a b 0 m OFF", "NPN(bf=100)"), ("M1 a b 0 0 m OFF", "NMOS(level=1)"), ("J1 a b 0 m off", "NJF(vto=-1)")):
            with self.subTest(line=line):
                self.assertTrue(any(ln.endswith(" off") for ln in translate_lines([line, ".model m " + model]).lines))

    def test_the_temperature_of_a_model(self):
        """T_ABS is the temperature of the devices of a model, and T_MEASURED is TNOM. The voltages are those of LTspice."""
        for line, model, volts in (("D1 out 0 m", "D(is=1e-14 T_ABS=-10)", 0.72014), ("D1 out 0 m", "D(is=1e-14 T_ABS=127)", 0.47382),
                                   ("D1 out 0 m temp=57", "D(is=1e-14 T_ABS=127)", 0.60152), ("D1 out 0 m", "D(is=1e-14 T_MEASURED=127)", 0.95483),
                                   ("Q1 out out 0 m", "NPN(is=1e-14 T_ABS=127)", 0.47348), ("M1 out out 0 0 m", "NMOS(kp=1m vto=1 T_ABS=127)", 2.65392),
                                   ("J1 out 0 0 m", "NJF(beta=1m vto=-2 vtotc=-10m T_ABS=127)", 0.17157), ("R1 out 0 m 1k", "RES(R=1 TC1=0.01 T_ABS=127)", 2.0)):
            with self.subTest(line=line, model=model):
                self.assertAlmostEqual(self.volts(["I1 0 out 1m", line, ".model m " + model]), volts, delta=1e-3)
        self.assertIn("noisy=0", " ".join(translate_lines(["R1 a 0 m 1k", ".model m RES(T_ABS=-273.15)"]).lines))

    def test_the_drift_of_a_capacitor_and_an_inductor(self):
        got = translate_lines(["C1 a 0 1u tc=0.01,0.0001 temp=127", "L1 a 0 1m tc1=0.02 temp=127"]).lines
        self.assertTrue(any(ln.startswith("C1 ") and ln.endswith("tc1=0.01 tc2=0.0001 temp=127") for ln in got), got)
        self.assertTrue(any(ln.endswith("tc1=0.02 temp=127") for ln in got), got)

    def test_the_area_of_a_mesfet(self):
        self.assertAlmostEqual(self.volts(["V1 in 0 5", "R1 in out 1k", "Z1 out 0 0 m 3", ".model m NMF(beta=1m vto=-1)"]), 2.6923, delta=1e-3)

    def test_two_pins_with_the_same_name(self):
        """LTspice connects the last one of them."""
        lines = ["V1 a 0 1", "R1 a out 1k", "V2 b 0 5", "R2 b in 1k", "X1 out in x", ".subckt x p p", "R1 p 0 1k", ".ends"]
        self.assertAlmostEqual(self.volts(lines), 1.0, delta=1e-3)
        self.assertAlmostEqual(self.volts(lines, "in"), 2.5, delta=1e-3)
        self.assertIn("two pins with the same name", [c.rule for c in translate_lines(lines).changes])

    def test_an_option_without_effect_gets_a_note(self):
        for line, model in (("J1 a b 0 m 1 foo=3", "NJF(vto=-1)"), ("T1 a 0 b 0 Z0=50 TD=1n foo=3", ""), ("S1 a 0 b 0 m foo=3", "SW(vt=1)"),
                            ("W1 a 0 V1 m foo=3", "CSW(it=1)"), ("E1 a 0 value={V(b)} foo=3", ""), ("F1 a 0 V1 2 foo=3", "")):
            with self.subTest(line=line):
                out = translate_lines([line, "V1 b 0 1"] + ([".model m " + model] if model else []))
                self.assertIn("ignored option", [c.rule for c in out.changes])
        self.assertTrue(translate_lines([".param temper=5", "R1 a 0 {temper}"]).unsupported)

    def test_ignored_option_names_the_option_in_attach_note(self):
        # ltspice P2: attach note includes the ignored option name from c.before.
        import tempfile
        from pathlib import Path
        from kispice.parts import attach
        text = ".subckt testb 1 2\nB1 1 2 V={1} table=1\n.ends\n"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "b.lib"
            p.write_text(text, encoding="utf-8")
            found = attach.read_model(p, "testb")
            self.assertTrue(any("Approximate translation: ignored option: table." in n for n in found.notes), found.notes)

    def test_the_version_of_bsim3(self):
        lines = translate_lines(["M1 d g 0 0 m L=1u W=1u", ".model m NMOS(level=49 version=3.1 tox=4e-8)"]).lines
        self.assertTrue(any("version=3.3" in ln for ln in lines), lines)


if __name__ == "__main__":
    unittest.main()
