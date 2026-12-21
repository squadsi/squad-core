"""DESIGN.md auto-generation: grounded extraction of a project's real design
tokens at index time, so generated UI matches THIS project (not a generic look)."""
from __future__ import annotations

from indexer.design_extractor import build_design_md


def test_extracts_tokens_from_a_frontend_project(tmp_path):
    (tmp_path / "package.json").write_text(
        '{"dependencies": {"@angular/core": "17.0.0", "tailwindcss": "3.4.0"}}',
        encoding="utf-8")
    styles = tmp_path / "src"
    styles.mkdir()
    (styles / "styles.scss").write_text(
        "$primary: #ff6a00;\n$secondary: #1a1a1a;\n"
        ":root { --brand-bg: #ffffff; --radius: 8px; }\n"
        "body { font-family: 'Inter', sans-serif; }\n",
        encoding="utf-8")

    md = build_design_md(str(tmp_path), "Example Website")
    assert md  # non-empty
    assert "Angular" in md and "TailwindCSS" in md
    assert "primary" in md and "#ff6a00" in md          # color token captured
    assert "Inter" in md                                 # typography captured
    assert "radius" in md                                # non-color token captured
    assert "DESIGN.md" in md and "MATCH this" in md      # the guidance header


def test_backend_only_project_returns_empty(tmp_path):
    (tmp_path / "main.py").write_text("print('api')", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    assert build_design_md(str(tmp_path), "Backend") == ""


def test_skips_node_modules(tmp_path):
    nm = tmp_path / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "theme.css").write_text(":root{--evil:#000}", encoding="utf-8")
    (tmp_path / "package.json").write_text('{"dependencies":{"react":"18"}}', encoding="utf-8")
    md = build_design_md(str(tmp_path), "X")
    assert "--evil" not in md and "evil" not in md       # node_modules pruned
