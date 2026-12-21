"""
api/response.py — Consistent API response envelope.

Every endpoint should return one of these shapes:

Success: {"ok": true, "data": {...}}
Error:   {"ok": false, "error": "message", "code": "ERROR_CODE"}
List:    {"ok": true, "data": [...], "count": N}

Usage in endpoints:
    from api.response import ok, fail, ok_list

    return ok({"workspace_id": "ws_123", "name": "My Workspace"})
    return ok_list(workspaces, count=len(workspaces))
    return fail("Workspace not found", code="NOT_FOUND", status=404)
"""

from fastapi import HTTPException
from fastapi.responses import JSONResponse


def ok(data: dict | list | None = None, **extra) -> dict:
    """Success response with data."""
    response = {"ok": True}
    if data is not None:
        response["data"] = data
    response.update(extra)
    return response


def ok_list(items: list, count: int = None, **extra) -> dict:
    """Success response for list endpoints."""
    return {
        "ok": True,
        "data": items,
        "count": count if count is not None else len(items),
        **extra,
    }


def fail(message: str, code: str = "ERROR", status: int = 400) -> JSONResponse:
    """Error response. Returns JSONResponse with proper status code."""
    return JSONResponse(
        status_code=status,
        content={"ok": False, "error": message, "code": code},
    )


# ── Error codes ──────────────────────────────────────────────────────────

class ErrorCode:
    NOT_FOUND = "NOT_FOUND"
    ALREADY_EXISTS = "ALREADY_EXISTS"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHORIZED = "UNAUTHORIZED"
    TENANT_REQUIRED = "TENANT_REQUIRED"
    INDEXING_IN_PROGRESS = "INDEXING_IN_PROGRESS"
    EXTERNAL_SERVICE_ERROR = "EXTERNAL_SERVICE_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# ── Global exception handler ─────────────────────────────────────────────

def register_error_handlers(app):
    """Register global exception handlers on the FastAPI app."""

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request, exc):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "error": exc.detail,
                "code": _status_to_code(exc.status_code),
            },
        )

    @app.exception_handler(Exception)
    async def general_exception_handler(request, exc):
        import traceback
        # Suppress upstream-disconnect spam (Slack/ngrok drops the
        # connection mid-request → ClientDisconnect / "No response
        # returned"). Not our bug; we recover cleanly.
        # Also suppresses ExceptionGroup wrappers that contain only
        # disconnect errors (Starlette anyio TaskGroup unwind).
        def _is_disconnect(e: BaseException) -> bool:
            _s = str(e) or ""
            if (
                "No response returned" in _s
                or "ClientDisconnect" in _s
                or e.__class__.__name__ == "ClientDisconnect"
            ):
                return True
            # Unwrap ExceptionGroup — Python 3.11+
            if hasattr(e, "exceptions"):
                return all(_is_disconnect(sub) for sub in e.exceptions)
            return False

        if _is_disconnect(exc):
            return JSONResponse(
                status_code=200,
                content={"ok": True, "note": "client_disconnected"},
            )
        print(f"[api] Unhandled error: {exc}\n{traceback.format_exc()}")
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "error": "Internal server error",
                "code": ErrorCode.INTERNAL_ERROR,
            },
        )


def _status_to_code(status: int) -> str:
    return {
        400: ErrorCode.VALIDATION_ERROR,
        401: ErrorCode.UNAUTHORIZED,
        404: ErrorCode.NOT_FOUND,
        409: ErrorCode.ALREADY_EXISTS,
        500: ErrorCode.INTERNAL_ERROR,
        502: ErrorCode.EXTERNAL_SERVICE_ERROR,
    }.get(status, "ERROR")
