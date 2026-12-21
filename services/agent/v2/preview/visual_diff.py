"""
v2/preview/visual_diff.py — Phase 6 deterministic palette comparison.

Pure-logic core for the visual-verification phase. Does NOT capture
screenshots — that's the Playwright runtime integration (a follow-on
task once preview deploys reliably emit screenshots to S3).

What this module DOES:
  - Convert hex literal → HSL.
  - Compute hue / saturation / lightness distance between two hex colors.
  - Compare two color palettes (preview vs brand-source) and report
    each preview color's nearest brand-source match + the distance.
  - Decide pass/fail given a hue threshold.
  - Format a customer-facing summary (Arabic + English) of the diff.

The Playwright runtime (capture screenshots, extract dominant colors
via pixel-clustering, post-deploy hook) is intentionally NOT here —
that's an infra change, not pure logic. When the runtime lands, it
calls these helpers with the dominant-colors lists.
"""
from __future__ import annotations

import re
from typing import Optional

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{3,8})$")


def hex_to_rgb(h: str) -> Optional[tuple[int, int, int]]:
    """Parse `#RRGGBB`, `#RGB`, or `#RRGGBBAA` → (R, G, B). None if invalid."""
    if not h:
        return None
    s = h.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 8:
        s = s[:6]  # drop alpha
    if len(s) != 6 or not _HEX_RE.match(s):
        return None
    try:
        r = int(s[0:2], 16)
        g = int(s[2:4], 16)
        b = int(s[4:6], 16)
    except ValueError:
        return None
    return r, g, b


def rgb_to_hsl(r: int, g: int, b: int) -> tuple[float, float, float]:
    """RGB(0-255) → HSL(hue: 0-360, sat: 0-1, lum: 0-1)."""
    rf, gf, bf = r / 255.0, g / 255.0, b / 255.0
    cmax, cmin = max(rf, gf, bf), min(rf, gf, bf)
    delta = cmax - cmin
    lum = (cmax + cmin) / 2.0
    if delta == 0:
        h = 0.0
        s = 0.0
    else:
        s = delta / (1.0 - abs(2.0 * lum - 1.0)) if lum != 0 and lum != 1 else 0.0
        if cmax == rf:
            h = 60.0 * (((gf - bf) / delta) % 6.0)
        elif cmax == gf:
            h = 60.0 * (((bf - rf) / delta) + 2.0)
        else:
            h = 60.0 * (((rf - gf) / delta) + 4.0)
    if h < 0:
        h += 360.0
    return h, s, lum


def hex_to_hsl(h: str) -> Optional[tuple[float, float, float]]:
    """Parse hex → HSL. None if hex is invalid."""
    rgb = hex_to_rgb(h)
    if rgb is None:
        return None
    return rgb_to_hsl(*rgb)


def hue_distance(h1: float, h2: float) -> float:
    """Shortest distance between two hues on the 0-360 circle.
    Always in [0, 180]."""
    d = abs(h1 - h2) % 360.0
    return min(d, 360.0 - d)


def hex_distance(a: str, b: str) -> Optional[dict]:
    """Compute hue/sat/lum distance between two hex colors. Returns
    {hue, saturation, lightness} or None if either hex is invalid."""
    ha = hex_to_hsl(a)
    hb = hex_to_hsl(b)
    if ha is None or hb is None:
        return None
    return {
        "hue": hue_distance(ha[0], hb[0]),
        "saturation": abs(ha[1] - hb[1]),
        "lightness": abs(ha[2] - hb[2]),
    }


def find_nearest(target: str, candidates: list[str]) -> Optional[dict]:
    """For `target` hex, find the perceptually-nearest hex in
    `candidates`. Returns {match, distance, hue_distance} or None
    if target is invalid / candidates empty."""
    if not target or not candidates:
        return None
    target_hsl = hex_to_hsl(target)
    if target_hsl is None:
        return None
    best: Optional[dict] = None
    for c in candidates:
        chsl = hex_to_hsl(c)
        if chsl is None:
            continue
        h_dist = hue_distance(target_hsl[0], chsl[0])
        # Combined perceptual score: hue dominates, then sat, then lum.
        score = h_dist + abs(target_hsl[1] - chsl[1]) * 100 + abs(target_hsl[2] - chsl[2]) * 50
        if best is None or score < best["score"]:
            best = {
                "match": c,
                "score": score,
                "hue_distance": h_dist,
                "saturation_distance": abs(target_hsl[1] - chsl[1]),
                "lightness_distance": abs(target_hsl[2] - chsl[2]),
            }
    return best


def compare_palettes(
    preview: list[str],
    brand_source: list[str],
    *,
    hue_threshold: float = 30.0,
) -> dict:
    """Compare two color palettes. Each preview color is matched to
    its nearest brand-source color; if the nearest match's hue
    distance > `hue_threshold`, the color is flagged as divergent.

    Args:
      preview: dominant colors from the preview screenshot.
      brand_source: dominant colors from the brand-source screenshot.
      hue_threshold: hue distance (degrees, 0-180) above which a
        preview color is considered "off-brand". Default 30°.

    Returns:
      {
        "matches": [
          {"preview": "#ec5252", "nearest": "#FF5655", "hue_distance": 1.5, "divergent": false},
          ...
        ],
        "divergent_colors": [...],
        "verdict": "pass" | "fail",
        "summary_en": "...",
        "summary_ar": "...",
      }
    """
    matches = []
    divergent = []
    for c in preview:
        n = find_nearest(c, brand_source)
        if n is None:
            continue
        is_div = n["hue_distance"] > hue_threshold
        m = {
            "preview": c,
            "nearest": n["match"],
            "hue_distance": round(n["hue_distance"], 1),
            "divergent": is_div,
        }
        matches.append(m)
        if is_div:
            divergent.append(m)

    verdict = "fail" if divergent else "pass"
    summary_en = (
        f"Visual palette match: {verdict.upper()}. "
        + (
            f"{len(divergent)} color(s) differ from brand source by >{hue_threshold:.0f}° hue: "
            + ", ".join(
                f"`{d['preview']}` (closest brand: `{d['nearest']}`, "
                f"{d['hue_distance']:.0f}° off)"
                for d in divergent
            )
            if divergent else "All preview colors match the brand palette within tolerance."
        )
    )
    summary_ar = (
        "تطابق ألوان المعاينة مع العلامة التجارية: "
        + (
            f"غير متطابق ({len(divergent)} لون مختلف بأكثر من {hue_threshold:.0f}°)."
            if divergent else "متطابق."
        )
    )
    return {
        "matches": matches,
        "divergent_colors": divergent,
        "verdict": verdict,
        "summary_en": summary_en,
        "summary_ar": summary_ar,
    }


def compare_with_grounding(
    preview_palette: list[str],
    design_grounding: dict,
    *,
    hue_threshold: float = 30.0,
) -> dict:
    """Convenience: compare a preview palette directly against the
    color list inside a `design_grounding` dict (Phase 5.1 output).

    `design_grounding["tokens"]["color_hex_list"]` is the canonical
    brand-source hex list — feed that as the `brand_source` argument.
    """
    if not isinstance(design_grounding, dict):
        return compare_palettes(preview_palette, [], hue_threshold=hue_threshold)
    brand_hex = (
        (design_grounding.get("tokens") or {}).get("color_hex_list")
        or list((design_grounding.get("tokens") or {}).get("colors", {}).values())
    )
    return compare_palettes(preview_palette, brand_hex, hue_threshold=hue_threshold)


__all__ = [
    "compare_palettes",
    "compare_with_grounding",
    "find_nearest",
    "hex_distance",
    "hex_to_hsl",
    "hex_to_rgb",
    "hue_distance",
    "rgb_to_hsl",
]
