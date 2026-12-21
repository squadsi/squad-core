"""
observability/logging.py — Structured JSON logging via structlog + colorized CLI output.

Usage:
    from observability.logging import get_logger
    log = get_logger(__name__)
    log.info("task_started", task_id="abc", tenant_id="xyz")

CLI logs: all print("[component] ...") statements are colorized per component.
"""
from __future__ import annotations

import logging
import re
import sys

import structlog

from observability.log_pii import install_pii_log_guard, mask_pii_processor
from observability.log_privacy import redact_content_processor

# ── Colorized stdout for CLI logs ────────────────────────────────────────
# Each [component] tag gets a unique ANSI color. Makes scanning logs instant.

_ANSI_COLORS = {
    "message":              "\033[97m",       # bright white
    "v2":                   "\033[96m",       # bright cyan
    "engine":               "\033[93m",       # bright yellow
    "unified":              "\033[95m",       # bright magenta
    "session_orchestrator": "\033[94m",       # bright blue
    "router":               "\033[33m",       # yellow
    "classifier":           "\033[33m",       # yellow
    "reasoning":            "\033[35m",       # magenta
    "learning":             "\033[35m",       # magenta
    "lifecycle":            "\033[35m",       # magenta
    "claude_runner":        "\033[92m",       # bright green
    "spec_pipeline":        "\033[92m",       # bright green
    "spec":                 "\033[96m",       # bright cyan
    "brain":                "\033[95m",       # bright magenta
    "analyzer":             "\033[93m",       # bright yellow
    "pipeline":             "\033[92m",       # bright green
    "planner":              "\033[93m",       # bright yellow
    "preflight":            "\033[33m",       # yellow
    "ratchet":              "\033[33m",       # yellow
    "recovery":             "\033[91m",       # bright red
    "startup":              "\033[32m",       # green
    "shutdown":             "\033[31m",       # red
    "health":               "\033[32m",       # green
    "webhook":              "\033[34m",       # blue
    "github":               "\033[34m",       # blue
    "jira":                 "\033[34m",       # blue
    "lid":                  "\033[90m",       # gray
    "dedup":                "\033[90m",       # gray
    "rate_limit":           "\033[90m",       # gray
    "security":             "\033[91m",       # bright red
    "billing":              "\033[33m",       # yellow
    "pr_notify":            "\033[96m",       # bright cyan
    "vision":               "\033[95m",       # bright magenta
    "lang":                 "\033[37m",       # white
    "linked":               "\033[37m",       # white
    "canonical":            "\033[90m",       # gray
    "quality":              "\033[90m",       # gray
    "indexer":              "\033[32m",       # green
    "skill_gen":            "\033[32m",       # green
    "models":               "\033[93m",       # bright yellow
    "jobs":                 "\033[90m",       # gray
    "audit":                "\033[90m",       # gray
    "ci_watcher":           "\033[34m",       # blue
    "waitlist":             "\033[96m",       # bright cyan
}
_ANSI_RESET = "\033[0m"
_ANSI_BOLD = "\033[1m"
_TAG_RE = re.compile(r"^\[(\w+)\]")


class _ColorizedStream:
    """Wraps stdout to colorize [component] tags in print() output."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        if text and text.strip():
            match = _TAG_RE.match(text.strip())
            if match:
                tag = match.group(1)
                color = _ANSI_COLORS.get(tag, "\033[37m")  # default white
                text = _TAG_RE.sub(f"{_ANSI_BOLD}{color}[{tag}]{_ANSI_RESET}{color}", text.strip(), count=1) + _ANSI_RESET + "\n"
        self._stream.write(text)

    def flush(self):
        self._stream.flush()

    # Pass through all other attributes
    def __getattr__(self, name):
        return getattr(self._stream, name)


def configure_logging(log_level: str = "INFO", json_logs: bool = True) -> None:
    """Configure structlog + colorized CLI output. Call once at startup."""

    shared_processors: list = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.ExceptionRenderer(),
        # 2026-10-27 (owner decision): no message content in logs. Safety net
        # behind the CI guard — drops content keys (text/text_preview/body/
        # prompt/answer…) and secret-redacts every string value. Last, so it
        # also sees the rendered exception text. See observability/log_privacy.py.
        redact_content_processor,
        # 2026-11-10 (sisafix): no phone numbers / WhatsApp JIDs in any log line
        # (E.164, 10+ digit runs, <n>@s.whatsapp.net …) — observability/log_pii.py.
        mask_pii_processor,
    ]

    renderer = structlog.processors.JSONRenderer() if json_logs else structlog.dev.ConsoleRenderer(colors=True)

    structlog.configure(
        processors=shared_processors + [structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
        foreign_pre_chain=shared_processors,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    # Silence noisy libraries
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    # ── 2026-06-02 ──
    # litellm + langchain transitively create short-lived aiohttp
    # ClientSession objects in worker threads for vendor SDK calls
    # (Bedrock signing, Anthropic streaming retry, Vertex AI cache,
    # etc.) and let them go out of scope without explicit `.close()`.
    # When the GC sweeps them, aiohttp emits:
    #   logger=asyncio level=error
    #   "Unclosed client session\nclient_session: <...ClientSession ...>"
    # This is harmless (no work in flight, no socket leak — just GC
    # noise from a session whose owner forgot to await its __aexit__)
    # but it floods prod logs every 1-5 min and obscures real asyncio
    # errors. Filter ONLY this specific message; any other asyncio
    # error still logs as before.
    class _UnclosedSessionFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            msg = record.getMessage()
            if "Unclosed client session" in msg:
                return False
            if "Unclosed connector" in msg:
                # Same root cause one layer down (TCPConnector inside
                # the leaked session). Drop too — same justification.
                return False
            return True

    _asyncio_logger = logging.getLogger("asyncio")
    if not any(isinstance(f, _UnclosedSessionFilter) for f in _asyncio_logger.filters):
        _asyncio_logger.addFilter(_UnclosedSessionFilter())

    # Colorize print() output — wraps sys.stdout
    if not isinstance(sys.stdout, _ColorizedStream):
        sys.stdout = _ColorizedStream(sys.stdout)

    # print() / tracebacks / stdlib records (uvicorn, asyncio …) masked too.
    install_pii_log_guard(structlog_net=False)


def get_logger(name: str = "squadcode") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
