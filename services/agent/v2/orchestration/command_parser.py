"""
v2/orchestration/command_parser.py — back-compat shim.

The parser moved to the neutral, dependency-free `contracts.command_parser` so
the API edge can parse commands without importing Core (see
scripts/check_api_core_boundary.py). This module re-exports it so existing
`from v2.orchestration.command_parser import parse_command` callers keep working.
New code should import from `contracts.command_parser` directly.
"""

from contracts.command_parser import _ALIAS_RE, _ALIASES, _COMMAND_RE, parse_command

__all__ = ["parse_command", "_COMMAND_RE", "_ALIASES", "_ALIAS_RE"]
