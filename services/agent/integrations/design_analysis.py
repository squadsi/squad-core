"""integrations/design_analysis.py — the VISION stage of the Figma→code feature.

A Figma link is fundamentally an IMAGE. The text models that run the rest of the
pipeline (glm-5.2, deepseek) are blind — verified 2026-06-22: glm-5.2 replies
"I can only process text"; deepseek-v4 rejects image_url. So a dedicated
`design_analysis` stage routes to a VISION-capable model (kimi-k2.7-code by
default; glm-4.6v also works) and turns the rendered design image + the exact
structured Figma data into a precise, implementation-ready understanding.

That understanding (plain text) then feeds the normal text pipeline — discovery
(which projects this design belongs to) and spec (the stories/work plan). The
vision model ONLY does the seeing; the strong text models do the reasoning,
project-grounding, and code. (See the stage-architecture decision: one bounded
vision step, not converting every stage.)
"""
from __future__ import annotations

import asyncio
import json

_ANALYSIS_PROMPT = (
    "You are a senior frontend engineer analyzing a UI design for FAITHFUL, "
    "pixel-accurate implementation. Study the IMAGE (the source of truth for how "
    "it looks) together with the structured Figma data (exact values). Produce a "
    "precise, implementation-ready analysis as JSON with these keys:\n"
    "  screen_purpose,\n"
    "  layout_regions  (list),\n"
    "  components       (list of {name, role, details, exact_styles}),\n"
    "  palette          (hex colors actually used),\n"
    "  typography       (sizes / weights / families),\n"
    "  data_shown       (concrete labels, values, columns visible),\n"
    "  implied_features (interactions / data / endpoints this UI implies),\n"
    "  build_breakdown  (ordered list of concrete components to build).\n\n"
    "Rules: be LITERAL to the image. Use exact values from the Figma data where "
    "present (hex colors, px sizes, spacing, font weights). Do NOT invent brand "
    "names, copy, or content that isn't visible. This analysis becomes the "
    "engineering plan, so it must be concrete and faithful to the design."
)


def _structured_block(design_data: dict | None) -> str:
    if not design_data or "error" in design_data:
        return ""
    try:
        from integrations.figma import format_design_context
        return format_design_context(design_data)
    except Exception:
        try:
            return json.dumps(design_data, ensure_ascii=False)[:6000]
        except Exception:
            return ""


async def analyze_design(image_url: str, design_data: dict | None = None,
                         *, max_tokens: int = 1800) -> dict:
    """Run the `design_analysis` vision stage on one design.

    image_url   : a fetchable PNG url (Figma CDN from fetch_render_image) or a
                  data: URL.
    design_data : optional fetch_design() output — its exact values sharpen the
                  reading ("use these hex/px, don't guess").

    Returns {"analysis": "<structured text>"} or {"error": "..."}.
    Routing/temperature/cost/logging all reuse quick_llm → the stage_model_config
    chain for "design_analysis" (so the operator picks the vision model in the
    stage-models UI; kimi-k2.7-code's required temp=1 is auto-applied)."""
    if not image_url:
        return {"error": "No design image to analyze."}

    text = _ANALYSIS_PROMPT
    block = _structured_block(design_data)
    if block:
        text += "\n\n--- Structured Figma data (exact values) ---\n" + block[:9000]

    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": image_url}},
        ],
    }]
    try:
        from claude_runner import quick_llm
        # quick_llm is a blocking litellm call — run off the event loop.
        out = await asyncio.to_thread(
            quick_llm, messages, "design_analysis", max_tokens, 0.2
        )
        if not out or not out.strip():
            return {"error": (
                "design_analysis returned empty — the 'design_analysis' stage is "
                "unconfigured, or its model can't see images. Point it at "
                "kimi-k2.7-code or glm-4.6v in the stage-models UI."
            )}
        return {"analysis": out.strip()}
    except Exception as e:
        return {"error": f"design_analysis failed: {str(e)[:200]}"}


def format_analysis_context(result: dict | None) -> str:
    """Wrap the analysis for injection into the spec/discovery context."""
    if not result or "error" in result:
        why = result.get("error", "?") if result else "no result"
        return f"## Design Analysis\n\n(unavailable: {why})"
    return (
        "## Design Analysis — from the RENDERED design image (authoritative for "
        "look & intent)\n\n" + result.get("analysis", "")
    )
