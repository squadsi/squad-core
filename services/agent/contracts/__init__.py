"""contracts/ — neutral, dependency-free contracts shared by the API edge and
the Core.

Modules here MUST stay pure: no imports from the API edge (main / api / routers)
and none from the Core (claude_runner / v2.orchestration / v2.agents / atlas).
They are the small pieces both sides legitimately need (parsers, reply/return
shapes, lookup tables), extracted so the edge can use them WITHOUT pulling Core
into the API process. See scripts/check_api_core_boundary.py.
"""
