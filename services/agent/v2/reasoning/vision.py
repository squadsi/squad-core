"""
vision.py — Analyze screenshots/images using LLM vision.

Converts a user screenshot into a structured description that helps
the agent understand what the user sees and where the bug is.

Supports: Gemini (primary), Sonnet via Bedrock (fallback)
"""
from __future__ import annotations

import base64

from observability.logging import get_logger

log = get_logger("vision")


def analyze_image(image_base64: str, image_type: str = "image/jpeg", user_text: str = "", language: str = "en") -> str:
    """
    Analyze a screenshot and return a description of what's shown.

    Returns a structured description like:
      "Screenshot shows a course lesson page. The attachments section is at the bottom
       of the page, below the fold. There is no indicator or badge showing that attachments
       exist for this lesson. The user would need to scroll down to discover them."
    """
    if not image_base64:
        return ""

    # Ops-tunable primary (2026-07-19). Vision was hardcoded Gemini→Sonnet,
    # outside the ops-tunable stage ladder the rest of the system uses. The
    # `vision_model` flag now picks the primary; the OTHER is always the
    # fallback — so this one narrow, low-volume side-task stays swappable live
    # (no redeploy). Default Gemini-Flash (cheapest + fast + large-image, right
    # tool for a describe-screenshot task); Sonnet on Bedrock is the quality
    # fallback and can be promoted to primary per tenant when it matters.
    order = ((_analyze_sonnet, _analyze_gemini)
             if _vision_primary() == "sonnet"
             else (_analyze_gemini, _analyze_sonnet))
    for _analyzer in order:
        result = _analyzer(image_base64, image_type, user_text)
        if result:
            return result

    return "[Image received but could not be analyzed]"


def _vision_primary() -> str:
    """Which vision model runs first — 'gemini' (default) or 'sonnet'. Live
    ops flag `vision_model`; anything unrecognized falls back to gemini. Never
    raises."""
    try:
        from flags import get as _flag_get
        v = (_flag_get("vision_model", default="gemini") or "gemini").strip().lower()
        return "sonnet" if v == "sonnet" else "gemini"
    except Exception as exc:
        log.warning("vision.flag_read_failed", error=str(exc))
        return "gemini"


def _build_prompt(user_text: str) -> str:
    """Build the vision analysis prompt."""
    context = f'The user says: "{user_text}"\n\n' if user_text else ""
    return f"""{context}Analyze this screenshot from a software application. Describe:

1. What page/screen is shown (login, dashboard, course page, settings, etc.)
2. What UI elements are visible (buttons, forms, lists, navigation)
3. What appears broken, missing, or confusing based on the user's description
4. Any specific text, labels, or error messages visible

Be specific about element positions (top, bottom, sidebar, hidden below fold).
Keep it under 200 words. Focus on what's actionable for a developer."""


def _analyze_gemini(image_base64: str, image_type: str, user_text: str) -> str | None:
    """Analyze with Gemini Vision."""
    import os
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        return None

    try:
        import google.generativeai as genai
        genai.configure(api_key=api_key)
        model = genai.GenerativeModel("gemini-2.5-flash")

        image_data = base64.b64decode(image_base64)
        response = model.generate_content([
            _build_prompt(user_text),
            {"mime_type": image_type, "data": image_data},
        ])

        return response.text.strip() if response.text else None
    except Exception as e:
        print(f"[vision] Gemini failed: {e}", flush=True)
        return None


def _analyze_sonnet(image_base64: str, image_type: str, user_text: str) -> str | None:
    """Analyze with Sonnet via Bedrock."""
    try:
        from claude_runner import model_out_limit
        from v2.api_client import get_anthropic_client
        client, model, _ = get_anthropic_client("execution")  # Sonnet — best vision on Bedrock
        if not client:
            return None

        response = client.messages.create(
            model=model,
            max_tokens=model_out_limit(model),
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": image_type,
                            "data": image_base64,
                        },
                    },
                    {
                        "type": "text",
                        "text": _build_prompt(user_text),
                    },
                ],
            }],
        )

        return response.content[0].text.strip() if response.content else None
    except Exception as e:
        print(f"[vision] Sonnet failed: {e}", flush=True)
        return None
