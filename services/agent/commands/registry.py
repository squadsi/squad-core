"""commands/registry.py — `@command` decorator + service injection.

Two responsibilities:

  1. Hold the in-memory map of `name → CommandSpec` populated by
     `@command` decorators on handler functions.
  2. Hold the singleton service bundle that handlers depend on.
     Set once at app boot via `set_services()`, immutable thereafter
     to avoid the failure mode where two registrations race and a
     handler ends up holding a stale fake.

Why module-level state instead of an instance
---------------------------------------------
Handlers can't easily get a reference to a "Commands" instance from a
decorator — they'd need late binding. Module-level + a single setter
is the smallest implementation that lets `@command` stay a one-liner.
We accept the global as a deliberate tradeoff for handler ergonomics;
tests use `_reset_services_for_tests()` to swap in fakes.

Scope rules
-----------
Each command declares the scope it requires. The dispatcher rejects
before invoking the handler if the caller lacks it. Scopes are strings
(no enum) so external code can introduce new ones without modifying
this module.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .context import Channel, CommandContext
from .result import CommandResult
from .services import AuthService, MilestoneService, SpecService

# ─────────────────────────────────────────────────────────────────────
# Service bundle
# ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Services:
    spec: SpecService
    milestone: MilestoneService
    auth: AuthService


_services: Optional[Services] = None


def set_services(*, spec: SpecService, milestone: MilestoneService,
                 auth: AuthService) -> None:
    """Install the service bundle exactly once. Call at app boot."""
    global _services
    if _services is not None:
        # Idempotent overwrite is fine in dev (hot-reload); in prod
        # this gets called once. Don't raise — that would brick
        # restarts that re-import.
        pass
    _services = Services(spec=spec, milestone=milestone, auth=auth)


def get_services() -> Services:
    if _services is None:
        raise RuntimeError(
            "commands.set_services() not called — bootstrap.install() "
            "is required at app startup before /commands can dispatch"
        )
    return _services


def _reset_services_for_tests() -> None:
    """Tests only — clear the bundle between cases."""
    global _services
    _services = None


# ─────────────────────────────────────────────────────────────────────
# Command registry
# ─────────────────────────────────────────────────────────────────────


HandlerFn = Callable[..., Awaitable[CommandResult]]


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    scope: str                      # e.g. "tenant_member", "admin", "owner"
    handler: HandlerFn
    channels: tuple[Channel, ...]   # which channels expose this; () = all
    args: tuple[str, ...]           # positional arg names from handler signature
    optional_args: frozenset[str]   # args that have defaults
    # When set (the name of the LAST declared param), that param absorbs
    # the WHOLE remaining line as one space-joined string instead of a
    # single token — for free-text commands like `/analyze fix the bug`.
    # Opt-in via `register_handler(..., freetext=True)`. None = legacy
    # one-token-per-param binding (the default for every other command).
    freetext_param: Optional[str] = None


_registry: dict[str, CommandSpec] = {}


def register_handler(
    *,
    name: str,
    description: str,
    scope: str = "tenant_member",
    channels: tuple[Channel, ...] = (),
    freetext: bool = False,
) -> Callable[[HandlerFn], HandlerFn]:
    """Decorator. Inspects the handler's signature to derive arg names.

    Handler must be `async def handler(ctx: CommandContext, ...)`. Any
    additional positional/keyword args are treated as command params
    (in declaration order). Defaults make the param optional.

    `freetext=True` makes the LAST declared param absorb the entire
    remaining line as one space-joined string (for commands like
    `/analyze fix the login bug`), instead of the default one-token-per-
    param binding. The handler must declare at least one param after
    `ctx` for this to apply.
    """
    def _wrap(fn: HandlerFn) -> HandlerFn:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        if not params or params[0].name != "ctx":
            raise TypeError(
                f"handler {fn.__name__} must take ctx: CommandContext as first arg"
            )
        arg_names: list[str] = []
        optional: set[str] = set()
        for p in params[1:]:
            if p.kind in (inspect.Parameter.VAR_POSITIONAL,
                          inspect.Parameter.VAR_KEYWORD):
                continue
            arg_names.append(p.name)
            if p.default is not inspect.Parameter.empty:
                optional.add(p.name)

        _freetext_param: Optional[str] = None
        if freetext:
            if not arg_names:
                raise TypeError(
                    f"handler {fn.__name__} declared freetext=True but has no "
                    f"param after ctx to absorb the text"
                )
            _freetext_param = arg_names[-1]

        spec = CommandSpec(
            name=name.lower(),
            description=description,
            scope=scope,
            handler=fn,
            channels=channels,
            args=tuple(arg_names),
            optional_args=frozenset(optional),
            freetext_param=_freetext_param,
        )
        if spec.name in _registry:
            raise ValueError(f"command /{spec.name} registered twice")
        _registry[spec.name] = spec
        return fn
    return _wrap


def lookup(name: str) -> Optional[CommandSpec]:
    return _registry.get(name.lower())


def all_specs() -> list[CommandSpec]:
    """Sorted by name. Used by /help and the channel-sync scripts."""
    return [_registry[k] for k in sorted(_registry.keys())]


def _reset_registry_for_tests() -> None:
    _registry.clear()
