"""
webhooks/sentry.py — Real Sentry webhook handler
Sentry sends POST to /webhook/sentry with header: sentry-hook-signature
"""
import hashlib
import hmac
import os


def verify_sentry_signature(body: bytes, signature: str, secret: str) -> bool:
    """Verify `sentry-hook-signature`: hex HMAC-SHA256 of the RAW request body
    keyed with the integration's client secret (Sentry integration-platform docs),
    compared in constant time.

    W1 audit B4: this used `signature.lstrip("sha256=")`, which strips a
    CHARACTER SET, not a prefix — every valid digest starting with a/2/5/6
    (~25% of deliveries) lost leading hex chars and was rejected. Sentry sends
    the bare hex digest; an optional literal "sha256=" prefix is tolerated."""
    if not secret:
        # Secure default: reject when no secret is configured (fail closed).
        # Set SQ_ALLOW_UNSIGNED_WEBHOOKS=true ONLY for local/dev testing.
        return os.getenv("SQ_ALLOW_UNSIGNED_WEBHOOKS", "").lower() in ("1", "true", "yes")
    if not signature:
        return False
    provided = signature.strip()
    if provided[:7].lower() == "sha256=":
        provided = provided[7:]
    expected = hmac.new(secret.encode("utf-8"), body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), provided.lower().encode("ascii", "replace"))


def parse_sentry_payload(payload: dict) -> dict | None:
    """
    Converts real Sentry payload to a unified format.

    Sentry event types:
      - error/exception: payload["event"]["exception"]
      - issue alert: payload["data"]["event"]
      - comment: ignore
    """
    # event type
    event_type = payload.get("action") or payload.get("event")

    # Sentry Issue Alert format
    if "data" in payload and "event" in payload.get("data", {}):
        ev = payload["data"]["event"]
        title = ev.get("title") or ev.get("culprit", "Unknown Error")
        message = ev.get("message", "")
        project = ev.get("project", "")
        level = ev.get("level", "error")

        # stack trace
        stack = ""
        exceptions = ev.get("exception", {}).get("values", [])
        if exceptions:
            exc = exceptions[-1]
            exc_type = exc.get("type", "")
            exc_value = exc.get("value", "")
            stack = f"{exc_type}: {exc_value}\n"
            frames = exc.get("stacktrace", {}).get("frames", [])
            # Last 10 frames
            for frame in frames[-10:]:
                f_file = frame.get("filename", "")
                f_line = frame.get("lineno", "")
                f_func = frame.get("function", "")
                stack += f"  at {f_func} ({f_file}:{f_line})\n"

        return {
            "project_slug": project,
            "title": title,
            "message": message,
            "stack_trace": stack.strip(),
            "level": level,
            "url": ev.get("web_url") or ev.get("url", ""),
        }

    # Simple error format
    if "exception" in payload:
        exc_data = payload.get("exception", {})
        title = payload.get("title") or payload.get("culprit", "Error")
        project = payload.get("project", "")
        values = exc_data.get("values", [])
        stack = ""
        if values:
            v = values[-1]
            stack = f"{v.get('type','')}: {v.get('value','')}\n"
            for f in (v.get("stacktrace") or {}).get("frames", [])[-8:]:
                stack += f"  at {f.get('function','')} ({f.get('filename','')}:{f.get('lineno','')})\n"

        return {
            "project_slug": project,
            "title": title,
            "message": payload.get("message", ""),
            "stack_trace": stack.strip(),
            "level": payload.get("level", "error"),
            "url": payload.get("url", ""),
        }

    return None
