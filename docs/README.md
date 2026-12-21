# squad-core documentation

The documentation is published at **<https://squadsi.github.io/squad-core/>** — English, Türkçe,
العربية (RTL), 简体中文, 한국어 and 日本語, with local search. Its source is
**[docs-site/](../docs-site/)** (Astro Starlight). Build it with `npm --prefix docs-site ci && npm --prefix docs-site run build`
and serve it locally with `npm --prefix docs-site run serve` (<http://127.0.0.1:4321/squad-core/>).

| Topic | Page (docs-site/src/content/docs/) |
|---|---|
| What / why / how it works | `introduction.mdx` |
| Quickstart (5 commands) | `quickstart.mdx` |
| Pipeline, projects, approvals, verification, Atlas, channels, single tenant | `concepts/` |
| Models: providers, presets, capabilities, costs | `models/` |
| Atlas deep dive, Admin UI, builder & security, telemetry, self-hosting, benchmark | `guides/` |
| Configuration (generated from `.env.example` + the flag registry), CLI | `reference/` |
| Contributing, security, licence | `project/` |

Engineering notes kept as Markdown in this folder:

- [architecture/](architecture/README.md) — channels, database, environment, GitHub integration
- [WORKFLOW-INVARIANTS.md](WORKFLOW-INVARIANTS.md) — invariants of the request path
- [e2e-mock.md](e2e-mock.md) — the scripted offline end-to-end run
- [builder-sandbox.md](builder-sandbox.md), [model-presets.md](model-presets.md), [telemetry.md](telemetry.md), [admin-guide.md](admin-guide.md)
- [examples/](examples/) — the offline end-to-end transcript
