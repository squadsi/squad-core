#!/usr/bin/env python3
"""Render the real scripted e2e transcript as an animated terminal SVG (README hero).

    python3 scripts/docs/cli_svg.py [docs/examples/e2e-mock-transcript.txt] [docs/assets/cli-run.svg]

Takes the `squad run` section of the transcript (what the CLI printed) plus Squad's
verdict, and replays it line by line in a ~30 s loop. Pure SVG + CSS (no JS), so it
animates inside a GitHub README <img>; prefers-reduced-motion shows the final frame.
"""
from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs/examples/e2e-mock-transcript.txt"
OUT = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "docs/assets/cli-run.svg"

KEEP = re.compile(r"squad run as|squad> |I'll do|^\s+\d\. |Done when|--yes: answering|🔀 PR|verdict on PR|RESULT ")
SKIP = re.compile(r"Approve the whole plan|one moment|Squad is building and checking")


def pick(lines: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    in_run = False
    for raw in lines:
        line = raw.rstrip()
        if line.startswith("== 4. squad run"):
            in_run = True
            out.append(("cmd", "$ squad run " + line.split("squad run ", 1)[1].replace(" (ref e2e-", " #").split(" #")[0] + "' --repos demo-api --yes"))
            continue
        if line.startswith("== 5."):
            in_run = False
        if "verdict on PR" in line or line.startswith("RESULT "):
            out.append(("ok", line))
            continue
        if not in_run or not KEEP.search(line) or SKIP.search(line) or line.startswith("squad run as"):
            continue
        kind = "dim" if "--yes" in line else "pr" if "🔀" in line else "ok" if "✅" in line else "out"
        line = re.sub(r" \(ref e2e-\d+\)", "", line)
        out.append((kind, line if len(line) <= 116 else line[:115] + "…"))
    return out


def render(rows: list[tuple[str, str]]) -> str:
    lh, pad, top = 22, 22, 52
    w, h = 1000, top + pad + lh * len(rows) + 8
    cycle, show_until = 30.0, 26.0
    step = (show_until - 2.0) / max(1, len(rows))
    colors = {"cmd": "#fbf7f2", "out": "#e6dfd6", "dim": "#857a70", "ok": "#8fd3a8", "pr": "#ff8a63"}
    kf, texts = [], []
    for i, (kind, text) in enumerate(rows):
        t0 = (0.6 + i * step) / cycle * 100
        t1 = t0 + 0.8
        kf.append(f"@keyframes l{i}{{0%,{t0:.2f}%{{opacity:0;transform:translateY(3px)}}{t1:.2f}%,96%{{opacity:1;transform:none}}100%{{opacity:0}}}}"
                  f".l{i}{{animation:l{i} {cycle}s cubic-bezier(.22,1,.36,1) infinite}}")
        y = top + pad + lh * i
        weight = ' font-weight="600"' if kind in ("cmd", "pr") else ""
        texts.append(f'<text class="l{i}" x="{pad}" y="{y}" fill="{colors[kind]}"{weight} xml:space="preserve">{html.escape(text)}</text>')
    css = "".join(kf) + "@media (prefers-reduced-motion: reduce){text{animation:none!important;opacity:1}}"
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" aria-label="squad run: request, plan, approval, two steps, pull request, verified">
<title>squad run — the real offline end-to-end run (mock model, local git host, builder)</title>
<style>text{{font:13px 'JetBrains Mono','SFMono-Regular',Menlo,Consolas,monospace}}{css}</style>
<rect width="{w}" height="{h}" rx="14" fill="#110f0d"/>
<rect x="0.5" y="0.5" width="{w - 1}" height="{h - 1}" rx="13.5" fill="none" stroke="#2e2924"/>
<path d="M0 14a14 14 0 0 1 14-14h{w - 28}a14 14 0 0 1 14 14v22H0z" fill="#191612"/>
<circle cx="22" cy="18" r="5.5" fill="#ff5f57"/><circle cx="40" cy="18" r="5.5" fill="#febc2e"/><circle cx="58" cy="18" r="5.5" fill="#28c840"/>
<text x="{w / 2}" y="22" fill="#968c82" text-anchor="middle" style="font:12px Inter,system-ui,sans-serif">squad run — mock model · local git host · sandboxed builder</text>
{chr(10).join(texts)}
</svg>
"""


def main() -> int:
    rows = pick(SRC.read_text(encoding="utf-8").splitlines())
    if len(rows) < 6:
        print(f"transcript {SRC} has no squad run section", file=sys.stderr)
        return 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(rows), encoding="utf-8")
    print(f"wrote {OUT} ({len(rows)} lines)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
