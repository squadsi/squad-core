"""
errors.py — Error classification and logging tools
"""
import traceback
from datetime import datetime, timezone


class AgentError(Exception):
    """Base class for all agent errors"""
    def __init__(self, message: str, code: str = "unknown", retryable: bool = False):
        super().__init__(message)
        self.code      = code
        self.retryable = retryable


class RateLimitError(AgentError):
    def __init__(self, provider: str = ""):
        super().__init__(f"Rate limit: {provider}", code="rate_limit", retryable=True)


class AllModelsExhaustedError(AgentError):
    def __init__(self):
        super().__init__("All models exhausted", code="all_models_exhausted", retryable=False)


class RecursionLimitError(AgentError):
    def __init__(self):
        super().__init__("Recursion limit reached", code="recursion_limit", retryable=False)


class ToolError(AgentError):
    def __init__(self, tool: str, detail: str = ""):
        super().__init__(f"Tool error [{tool}]: {detail}", code="tool_error", retryable=True)


# ── Raw error classification ─────────────────────────────────────────────
def classify(err: Exception) -> AgentError:
    msg = str(err).lower()

    if "429" in msg or "rate_limit" in msg or "quota" in msg:
        return RateLimitError()
    if "overloaded" in msg or "capacity" in msg:
        return RateLimitError("overloaded")
    if "recursion" in msg:
        return RecursionLimitError()
    if "500" in msg or "internal server error" in msg or "api_error" in msg:
        return AgentError(str(err), code="server_error", retryable=True)

    return AgentError(str(err), code="unexpected", retryable=False)


# ── User error messages (multilingual) ──────────────────────────────
_USER_MESSAGES = {
    "rate_limit": {
        "en": "⏳ System busy right now — try again in 2 minutes",
        "tr": "⏳ Sistem şu an meşgul — 2 dakika sonra tekrar dene",
    },
    "all_models_exhausted": {
        "en": "⏳ All AI models are busy — try again in 5 minutes",
        "tr": "⏳ Tüm modeller meşgul — 5 dakika sonra tekrar dene",
    },
    "recursion_limit": {
        "en": "⚠️ Request too complex — try breaking it into smaller steps",
        "tr": "⚠️ İstek çok karmaşık — daha küçük adımlara böl",
    },
    "server_error": {
        "en": "⏳ AI server temporarily unavailable — try again in a minute",
        "tr": "⏳ Yapay zeka sunucusu geçici olarak kullanılamıyor — bir dakika sonra tekrar dene",
    },
    "unexpected": {
        "en": "❌ Unexpected error — please try again",
        "tr": "❌ Beklenmeyen hata — lütfen tekrar dene",
    },
}

def user_message(code: str, lang: str = "en") -> str:
    msgs = _USER_MESSAGES.get(code, _USER_MESSAGES["unexpected"])
    return msgs.get(lang, msgs.get("en", "❌ Error"))


# ── Structured logging ───────────────────────────────────────────────
def log_error(context: str, err: Exception, extra: dict = None):
    ts    = datetime.now(timezone.utc).strftime("%H:%M:%S")
    code  = getattr(err, "code", "unknown")
    extra_str = " | ".join(f"{k}={v}" for k, v in (extra or {}).items())
    print(f"[{ts}][ERROR][{context}] code={code} {extra_str} — {err}")
    if not isinstance(err, AgentError):
        # Print traceback for unknown errors only
        traceback.print_exc()
