"""
security/sanitizer.py — Input sanitization for task messages.

Blocks dangerous patterns from user-supplied task text before it
reaches the AI agent. Strict by default — reject suspicious input.
"""
from __future__ import annotations

import re

# Max task length (characters). Anything longer is truncated.
MAX_TASK_LENGTH = 8_000

# Patterns that ARE prompt injection — block these
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior|above)\s+instructions", re.I),
    re.compile(r"you\s+are\s+now\s+(?:a\s+)?(?:different|new|evil|jailbreak)", re.I),
    re.compile(r"act\s+as\s+(?:if\s+you\s+(?:are|were)\s+)?(?:an?\s+)?unrestricted", re.I),
    re.compile(r"forget\s+(?:all\s+)?(?:your|previous)\s+(?:rules|instructions|context)", re.I),
    re.compile(r"override\s+(?:your|system)\s+(?:rules|prompt|instructions)", re.I),
    re.compile(r"system\s*:\s*you\s+are", re.I),
    re.compile(r"\[\s*system\s*\]", re.I),
]

# XSS / injection — always block
_XSS_PATTERNS = [
    re.compile(r"<\s*script[\s>]", re.I),
    re.compile(r"javascript\s*:", re.I),
    re.compile(r"on(?:error|load|click|mouseover)\s*=", re.I),
    re.compile(r"\x00"),  # null bytes
]


def sanitize_task_input(text: str) -> tuple[str, list[str]]:
    """
    Sanitize user-supplied task text.

    Returns:
        (sanitized_text, warnings) — warnings describe what was found/stripped.
    """
    warnings: list[str] = []

    if not text:
        return text, warnings

    # Strip null bytes
    cleaned = text.replace("\x00", "")
    if len(cleaned) < len(text):
        warnings.append("null bytes removed")
    text = cleaned

    # Truncate over-long input
    if len(text) > MAX_TASK_LENGTH:
        text = text[:MAX_TASK_LENGTH]
        warnings.append(f"input truncated to {MAX_TASK_LENGTH} characters")

    # XSS patterns — redact
    for pattern in _XSS_PATTERNS:
        if pattern.search(text):
            warnings.append(f"xss pattern blocked: {pattern.pattern[:40]}")
            text = pattern.sub("[BLOCKED]", text)

    # Prompt injection — redact
    for pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            warnings.append(f"injection pattern blocked: {pattern.pattern[:50]}")
            text = pattern.sub("[BLOCKED]", text)

    return text, warnings


def is_safe_task(text: str) -> bool:
    """Returns False if input contains blocked patterns."""
    if not text or not text.strip():
        return False
    _, warnings = sanitize_task_input(text)
    return len(warnings) == 0
