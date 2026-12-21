"""DSML → OpenAI tool_calls translator.

DeepSeek-v4-pro (and other DeepSeek family models) routed through
litellm's openai-compatible adapter sometimes emit their native
DSML tool-call markup as plain TEXT in the response body instead
of using OpenAI's structured `tool_calls` field. The adapter does
not translate this, so the upstream parser sees garbage and treats
the response as malformed.

Real failure mode (2026-05-27 spec_3ff67b00 incident, again seen on
2026-06-04 spec_4d81b14c-388): discovery's final-round prompt asked
for a DiscoveryReport JSON, DeepSeek emitted
    <｜｜DSML｜｜tool_calls>
    <｜｜DSML｜｜invoke name="read_file"> ... </...>
    </｜｜DSML｜｜tool_calls>
as raw text. Discovery's parser detected the leak and returned an
empty report. spec_gen ran blind, produced scope='unknown', wasted
LLM cycles.

This module fixes the leak AT THE WIRE by post-processing the
litellm response object: when the message content matches the DSML
pattern, we (1) clear `content` of the markup, and (2) inject the
translated calls into `tool_calls` so the upstream code dispatches
the tool naturally. The model's INTENT (call read_file) is honored;
the wrong-encoding is normalized.

The pipe characters in the markup are U+FF5C (FULLWIDTH VERTICAL
LINE), not ASCII |. The regexes here match the U+FF5C form.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

# ─────────────────────────────────────────────────────────────────────
# Regex set — anchored to DeepSeek's actual DSML markup as observed
# in prod (2026-05-27 + 2026-06-04 incidents).
# ─────────────────────────────────────────────────────────────────────

# Outer wrapper: <｜｜DSML｜｜tool_calls> ... </｜｜DSML｜｜tool_calls>
_DSML_WRAPPER_RE = re.compile(
    r"<｜｜DSML｜｜tool_calls>.*?</｜｜DSML｜｜tool_calls>",
    re.DOTALL,
)

# Each invocation: <｜｜DSML｜｜invoke name="..."> ... </...invoke>
_DSML_INVOKE_RE = re.compile(
    r'<｜｜DSML｜｜invoke name="(?P<name>[^"]+)">'
    r"(?P<body>.*?)"
    r"</｜｜DSML｜｜invoke>",
    re.DOTALL,
)

# Each parameter:
#   <｜｜DSML｜｜parameter name="X" string="true">value</...parameter>
# The `string` flag tells us whether to keep the value as a string
# (string="true") or coerce to int/bool/etc. (string="false").
_DSML_PARAM_RE = re.compile(
    r'<｜｜DSML｜｜parameter name="(?P<pname>[^"]+)"'
    r'(?:\s+string="(?P<is_string>true|false)")?\s*>'
    r"(?P<pvalue>.*?)"
    r"</｜｜DSML｜｜parameter>",
    re.DOTALL,
)


def _coerce_param_value(raw: str, is_string: bool) -> Any:
    """Coerce a DSML parameter's text value to the right Python type
    based on the `string` flag DeepSeek emits. `string="true"` keeps
    the value as-is; `string="false"` tries int → float → bool → JSON
    → string fallback."""
    value = raw.strip()
    if is_string:
        return value
    # Non-string: try common scalar coercions.
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    if value.lower() == "null":
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    # JSON object / array literal
    if value.startswith(("{", "[")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    # Fallback: return as string.
    return value


def parse_dsml_invocations(text: str) -> list[dict[str, Any]]:
    """Extract all DSML invocations from `text`. Returns a list of
    `{name: str, arguments: dict}` dicts ready to insert into an
    OpenAI tool_calls field.

    Empty list when no DSML wrapper is present OR no invocations
    parse cleanly. Never raises — bad markup is silently skipped
    so the caller's fallback path (parser-level error) still applies.
    """
    if not text or "DSML" not in text:
        return []
    wrapper_match = _DSML_WRAPPER_RE.search(text)
    if not wrapper_match:
        return []
    body = wrapper_match.group(0)
    out: list[dict[str, Any]] = []
    for inv_match in _DSML_INVOKE_RE.finditer(body):
        name = (inv_match.group("name") or "").strip()
        if not name:
            continue
        args: dict[str, Any] = {}
        for param_match in _DSML_PARAM_RE.finditer(inv_match.group("body") or ""):
            pname = param_match.group("pname")
            pvalue_raw = param_match.group("pvalue") or ""
            is_string = (param_match.group("is_string") or "true") == "true"
            args[pname] = _coerce_param_value(pvalue_raw, is_string)
        out.append({"name": name, "arguments": args})
    return out


def has_dsml_leak(response: Any) -> bool:
    """True if the litellm response object's first choice's message
    content contains DSML markup. Defensive: any attribute miss is
    treated as 'no leak'."""
    try:
        msg = response.choices[0].message
        content = getattr(msg, "content", None)
        if not content:
            return False
        if not isinstance(content, str):
            return False
        return "DSML" in content and bool(_DSML_WRAPPER_RE.search(content))
    except (AttributeError, IndexError, TypeError):
        return False


def translate_response(response: Any) -> bool:
    """When the response's content contains DSML markup, translate
    every invocation into OpenAI-style tool_calls and clear the
    markup from content. Returns True if a translation occurred.

    Idempotent: re-running on an already-translated response is a
    no-op. Defensive: any failure leaves the response unmodified
    (caller's parser-level fallback still applies).

    NOTE: this mutates `response` in place because that's what the
    litellm callers expect. We don't construct a new object because
    litellm's response classes vary by provider.
    """
    if not has_dsml_leak(response):
        return False
    try:
        msg = response.choices[0].message
        content = getattr(msg, "content", None) or ""
        invocations = parse_dsml_invocations(content)
        if not invocations:
            return False

        # Build OpenAI tool_calls payload.
        #
        # ── 2026-06-07 H3 fix — Pydantic warning suppression ──
        # Pre-fix this appended raw dicts to the list. Downstream
        # litellm wraps the message in its `Message` Pydantic model,
        # which expects `tool_calls: list[ChatCompletionMessageToolCall]`
        # — a typed Pydantic model. Pydantic's setter accepts the dict
        # (loose validation mode) but emits 1 warning PER call:
        #   PydanticSerializationUnexpectedValue(
        #     Expected `ChatCompletionMessageToolCall` —
        #     serialized value may not be as expected
        #     [field_name='tool_calls', input_value={'id': ..., ...}])
        # 16 warnings/day in production logs (forensics §H3). Fix is
        # to instantiate the real Pydantic model so the SDK gets the
        # type it expects — no warning, no behavioral change.
        # Fallback to dict on import-fail keeps the code resilient to
        # future openai SDK reshuffling.
        try:
            from openai.types.chat import (
                ChatCompletionMessageToolCall,
            )
            from openai.types.chat.chat_completion_message_tool_call import (
                Function as _OpenAIFunction,
            )
            _use_typed = True
        except Exception:
            _use_typed = False
        tool_calls = []
        for inv in invocations:
            call_id = f"call_{uuid.uuid4().hex[:16]}"
            name = inv["name"]
            args_json = json.dumps(inv["arguments"])
            if _use_typed:
                try:
                    tool_calls.append(
                        ChatCompletionMessageToolCall(
                            id=call_id,
                            type="function",
                            function=_OpenAIFunction(name=name, arguments=args_json),
                        )
                    )
                    continue
                except Exception:
                    # Validation error on the typed model — fall through
                    # to the dict path so we don't lose the tool call
                    # to a Pydantic schema change.
                    pass
            tool_calls.append({
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args_json,
                },
            })

        # Strip the DSML wrapper from content so the upstream parser
        # doesn't try to JSON-parse it.
        cleaned_content = _DSML_WRAPPER_RE.sub("", content).strip()

        # Mutate the message. Pydantic models (litellm uses these)
        # support attribute set + dict assignment.
        try:
            msg.tool_calls = tool_calls
        except Exception:
            # Some response shapes use a dict-style assignment.
            try:
                msg["tool_calls"] = tool_calls  # type: ignore[index]
            except Exception:
                return False
        try:
            msg.content = cleaned_content or None
        except Exception:
            try:
                msg["content"] = cleaned_content or None  # type: ignore[index]
            except Exception:
                pass

        return True
    except Exception:
        return False


__all__ = [
    "has_dsml_leak",
    "parse_dsml_invocations",
    "translate_response",
]
