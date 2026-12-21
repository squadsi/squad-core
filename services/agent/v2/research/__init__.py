"""External-grounding research subsystem (knowledge-bound feature research).

Pure, dependency-light core first (schema + validator) — net-new, importable
without a DB, fully unit-testable with fakes. The live agent / Brave search /
persistence layer build on top. Everything is flag-gated (`SQ_EXTERNAL_RESEARCH`)
and shadow-first: nothing here changes a customer message until P3/apply.
"""
