# @squadcode/ui

Shared design tokens + React primitives for Ops v2 (and, later, the customer portal).
Source: the approved Ops redesign mockups (2026-10-26, `DESIGN-SYSTEM.md`).

* `src/tokens.css` — colour / type / space tokens (light + `[data-theme=dark]`), scoped under `.ov2`.
* `src/ops.css` — component classes (`.card`, `.kpi`, `.badge`, `.table`, `.attn`, `.health`, …).
* `src/index.tsx` — Badge, Card, Kpi, StateBlock (loading / error / empty / all-clear), Callout,
  Tabs, Seg, Chips, Freshness, Drawer, Health, Spark, BarList, Progress.
* `src/format.ts` — money / percent / age formatters, status → tone.

Every app image builds from its own directory (docker build context = `apps/<app>`), so apps
**vendor** this package: `node scripts/sync-ui.mjs` copies `src/` into `apps/admin/src/ui/`.
`apps/admin/tests/ui-sync.test.mjs` fails CI if the vendored copy drifts. Edit here, never there.
