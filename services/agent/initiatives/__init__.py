"""initiatives — Squad "Projects" (DB name: initiatives) foundations.

Phase 0 (PROJECTS-GAP-MAP.md §4): schema (alembic 089), the projects
per-tenant flag, spec lifecycle timestamps, Jev decide() durable log.
Nothing here is user-visible; (the default) no
initiative table is read or written (R9.2).

Naming: the package is `initiatives` (NOT `projects`) because
"project" already means a single repo (`projects` table / data dir).
"""
