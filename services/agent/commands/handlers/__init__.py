"""commands/handlers/ — handler modules.

This package's __init__ is intentionally empty. bootstrap.install()
imports each handler module explicitly so the @register_handler
decorators run against the registry exactly once.

If you add a new handler module under this directory, also add an
import for it in bootstrap.install() — there's no auto-discovery on
purpose. Auto-discovery here would make the registration order non-
deterministic and would cause double-registration when test fixtures
need to reset+reload.
"""
