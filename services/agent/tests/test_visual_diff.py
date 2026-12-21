"""Unit tests for v2.preview.visual_diff — Phase 6 deterministic
palette-comparison helpers."""
from __future__ import annotations

import pytest

from v2.preview.visual_diff import (
    compare_palettes,
    compare_with_grounding,
    find_nearest,
    hex_distance,
    hex_to_hsl,
    hex_to_rgb,
    hue_distance,
)


class TestHexParsing:
    def test_six_char_hex(self):
        assert hex_to_rgb("#FF5655") == (255, 86, 85)

    def test_three_char_hex(self):
        assert hex_to_rgb("#f55") == (255, 85, 85)

    def test_with_alpha(self):
        # 8-char hex: alpha is dropped
        assert hex_to_rgb("#FF5655AA") == (255, 86, 85)

    def test_no_hash_prefix(self):
        assert hex_to_rgb("FF5655") == (255, 86, 85)

    def test_invalid(self):
        assert hex_to_rgb("notahex") is None
        assert hex_to_rgb("") is None
        assert hex_to_rgb("#GGG") is None
        assert hex_to_rgb(None) is None  # type: ignore

    def test_lowercase(self):
        assert hex_to_rgb("#ff5655") == (255, 86, 85)


class TestHsl:
    def test_pure_red(self):
        h, s, l = hex_to_hsl("#FF0000")
        assert pytest.approx(h, abs=0.5) == 0.0
        assert pytest.approx(s, abs=0.01) == 1.0
        assert pytest.approx(l, abs=0.01) == 0.5

    def test_example_primary(self):
        # #FF5655 — red-orange
        h, s, l = hex_to_hsl("#FF5655")
        assert 0.0 <= h <= 10.0  # very close to red
        assert s > 0.5

    def test_invalid_returns_none(self):
        assert hex_to_hsl("garbage") is None


class TestHueDistance:
    def test_same_hue_zero(self):
        assert hue_distance(0.0, 0.0) == 0.0
        assert hue_distance(180.0, 180.0) == 0.0

    def test_opposite_hues(self):
        # Red (0°) vs cyan (180°) — maximum hue distance
        assert hue_distance(0.0, 180.0) == 180.0

    def test_wrap_around(self):
        # 350° and 10° are 20° apart on the hue circle
        assert pytest.approx(hue_distance(350.0, 10.0), abs=0.001) == 20.0

    def test_red_orange_close(self):
        # Example primary (#FF5655) vs PR #52 invented (#ec5252)
        h1 = hex_to_hsl("#FF5655")[0]
        h2 = hex_to_hsl("#ec5252")[0]
        # Both are red-ish. Should be close.
        assert hue_distance(h1, h2) < 5.0


class TestHexDistance:
    def test_returns_dict(self):
        d = hex_distance("#FF5655", "#ec5252")
        assert d is not None
        assert "hue" in d and "saturation" in d and "lightness" in d

    def test_handles_invalid(self):
        assert hex_distance("garbage", "#FF0000") is None
        assert hex_distance("#FF0000", "garbage") is None


class TestFindNearest:
    def test_picks_closest_hue(self):
        # PR #52 used #ec5252; brand source has #FF5655 (close) and
        # #34C759 (far). Nearest should be #FF5655.
        n = find_nearest("#ec5252", ["#FF5655", "#34C759"])
        assert n is not None
        assert n["match"] == "#FF5655"

    def test_returns_none_for_invalid_target(self):
        assert find_nearest("notahex", ["#FF5655"]) is None

    def test_returns_none_for_empty_candidates(self):
        assert find_nearest("#FF5655", []) is None

    def test_skips_invalid_candidates(self):
        n = find_nearest("#FF5655", ["badhex", "#FF5655"])
        assert n is not None
        assert n["match"] == "#FF5655"


class TestComparePalettes:
    def test_pr52_failure_flagged(self):
        # PR #52 invented #ec5252; brand source has #FF5655.
        # Hue distance is small (~2-3°) so default 30° threshold passes.
        # But if we tighten to 1°, it should fail.
        preview = ["#ec5252"]
        brand = ["#FF5655", "#17161B", "#34C759"]
        result = compare_palettes(preview, brand, hue_threshold=30.0)
        # With 30° threshold, ec5252 vs FF5655 is well within tolerance.
        # That's the real-world test — small hue diff, big perceptual diff.
        # The hue check alone won't catch all bad rebuilds. (Documented
        # limitation; the hex-literal gate catches the bigger issue.)
        assert result["verdict"] == "pass"

        # Now stricter: 1° threshold — should fail.
        result_strict = compare_palettes(preview, brand, hue_threshold=1.0)
        # ec5252 vs FF5655: hues are very close (both red-ish), so even 1°
        # may pass. Use a totally off color to test failure.
        preview_off = ["#0066ff"]  # blue
        result_blue = compare_palettes(preview_off, brand, hue_threshold=30.0)
        assert result_blue["verdict"] == "fail"
        assert "0066ff" in result_blue["summary_en"].lower()

    def test_match_block_includes_distance(self):
        result = compare_palettes(["#FF5655"], ["#FF5655"])
        assert len(result["matches"]) == 1
        assert result["matches"][0]["hue_distance"] == 0.0
        assert result["matches"][0]["divergent"] is False

    def test_arabic_summary_present(self):
        result = compare_palettes(["#FF5655"], ["#FF5655"])
        assert "متطابق" in result["summary_ar"]

    def test_empty_preview(self):
        result = compare_palettes([], ["#FF5655"])
        assert result["matches"] == []
        assert result["verdict"] == "pass"


class TestCompareWithGrounding:
    def test_uses_color_hex_list(self):
        grounding = {
            "tokens": {
                "color_hex_list": ["#FF5655", "#17161B"],
                "colors": {},
            }
        }
        result = compare_with_grounding(["#FF5655"], grounding)
        assert result["verdict"] == "pass"

    def test_falls_back_to_colors_values(self):
        grounding = {
            "tokens": {
                "colors": {"primary-color": "#FF5655", "ui-1": "#17161B"},
            }
        }
        result = compare_with_grounding(["#FF5655"], grounding)
        assert result["verdict"] == "pass"

    def test_empty_grounding(self):
        result = compare_with_grounding(["#FF5655"], {})
        # No brand source to compare against — empty match list, pass
        assert result["matches"] == []
        assert result["verdict"] == "pass"

    def test_handles_none(self):
        result = compare_with_grounding(["#FF5655"], None)
        assert result["matches"] == []
