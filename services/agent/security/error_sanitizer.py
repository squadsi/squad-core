"""
security/error_sanitizer.py — Sanitize ALL error messages before showing to users.

NEVER send raw exception strings, stack traces, module names, file paths,
API errors, or internal state to customers. This module is the single gate.
"""


def sanitize_for_user(error: str, context: str = "") -> str:
    """
    Sanitize an error message for user display.
    Strips: file paths, module names, stack traces, API keys, internal details.
    Returns a safe, generic message.
    """
    if not error:
        return "Something went wrong. Please try again."

    error_lower = error.lower()

    # API key / credential / billing exposure
    if any(s in error_lower for s in ["api_key", "api key", "token", "credential", "secret", "password", "auth",
                                       "credit balance", "billing", "quota exceeded", "anthropic", "openai", "bedrock"]):
        return "A configuration issue occurred. The team has been notified."

    # Database errors
    if any(s in error_lower for s in ["psycopg2", "sqlalchemy", "database", "connection pool", "cursor"]):
        return "A temporary system issue occurred. Please try again in a moment."

    # Network errors
    if any(s in error_lower for s in ["timeout", "connection refused", "econnreset", "socket hang up"]):
        return "A connection issue occurred. Please try again."

    # Rate limits
    if any(s in error_lower for s in ["rate limit", "too many requests", "429", "quota"]):
        return "The system is busy. Please try again in a moment."

    # File system errors
    if any(s in error_lower for s in ["no such file", "permission denied", "filenotfounderror", "oserror"]):
        return "Something went wrong. Please try again."

    # Python internals
    if any(s in error_lower for s in ["traceback", "module", "importerror", "attributeerror", "typeerror",
                                       "keyerror", "valueerror", "nameerror", "indexerror"]):
        return "Something went wrong. Please try again."

    # Stack trace patterns
    if "File \"" in error or "line " in error_lower and ".py" in error:
        return "Something went wrong. Please try again."

    # If the error is short and doesn't contain sensitive patterns, allow it through
    # but strip any file paths
    import re
    clean = re.sub(r'/[\w/.-]+\.py', '', error)
    clean = re.sub(r'[\w.]+Error:', '', clean)
    clean = re.sub(r'line \d+', '', clean)
    clean = clean.strip()

    if len(clean) < 10:
        return "Something went wrong. Please try again."

    # Cap at 150 chars
    if len(clean) > 150:
        clean = clean[:150] + "..."

    return clean


def safe_error_message(context: str = "task") -> str:
    """Return a generic safe error message for a given context."""
    messages = {
        "analysis": "The analysis couldn't be completed because of a problem inside Squad. Nothing was changed.",
        "execution": "The changes couldn't be applied. Please try again.",
        "planning": "The plan couldn't be generated. Please try again.",
        "classification": "Couldn't understand the request. Please provide more details.",
        "task": "Something went wrong. Please try again.",
        "reanalysis": "Re-analysis couldn't be completed because of a problem inside Squad. Nothing was changed.",
    }
    return messages.get(context, messages["task"])
