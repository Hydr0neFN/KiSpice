"""The features on top of an open project. A new feature is one module here and one name in FEATURES.

A feature module can have:
  ROUTES                 its part of the HTTP API: (method, pattern, function), see api.py
  add_commands(command)  its commands for the terminal, see terminal.py
A class that keeps results for a session gets the session: session.part(Heat).
"""

from . import balance, emi, faults, heat, heat_compare, heat_reach, heat_report, loop, noise, report, spectrum, studies

FEATURES = (studies, faults, heat, heat_reach, heat_report, heat_compare, report, spectrum, noise, loop, balance, emi)
