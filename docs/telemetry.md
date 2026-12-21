# Telemetry (opt-in, off by default)

squad-core sends **nothing** about your install unless you turn it on. Telemetry is
**off by default**; there is no "phone home" at boot, no crash reporting, no update check.

## Turning it on (explicit, two steps)

1. Enable it — any one of:
   - Admin UI → **Setup** → "Anonymous usage counts" → on (stored as the global feature flag `SQ_TELEMETRY`),
   - `docker compose exec agent python -m tools.telemetry enable`,
   - `SQ_TELEMETRY=on` in `.env`.
   An environment value always wins: `SQ_TELEMETRY=off` forces it off whatever the UI says.
2. Set where it goes: `SQ_TELEMETRY_ENDPOINT=https://…` (https only; `http://localhost` for testing).
   Empty (the default) = nowhere to send, so nothing is sent even when enabled.

Turn it off again the same way (`python -m tools.telemetry disable`, the UI switch, or `SQ_TELEMETRY=off`).

## Exactly what is sent

Once a day (worker cron, 04:17 UTC), one HTTPS `POST` with this JSON body — nothing else:

```json
{
  "schema": 1,
  "install_id": "3f0c…(32 hex)",
  "version": "0.1.0-dev",
  "period_hours": 24,
  "counts": {
    "projects": 3,
    "operators": 1,
    "specs_created": 12,
    "specs_completed": 9,
    "prs_opened": 10
  }
}
```

| Field | Meaning |
|---|---|
| `schema` | payload format version (1) |
| `install_id` | a **random** uuid4 made on this install the first time telemetry is enabled; not derived from the host, IP, user, repo or licence |
| `version` | the squad-core version (`SQUAD_CORE_VERSION`, default `0.1.0-dev`) |
| `period_hours` | the window the counts cover (24) |
| `counts.projects` | number of projects (total) |
| `counts.operators` | number of users (total) |
| `counts.specs_created` | requests that became a spec in the window |
| `counts.specs_completed` | specs that finished (completed / completed_unverified) in the window |
| `counts.prs_opened` | pull requests Squad opened for specs created in the window |

**Never sent:** source code, diffs, file or repository names, project / user names, e-mail
addresses, prompts, model output, model or provider names, API keys, hostnames. The payload is
built from a fixed allow-list and validated before sending (only the keys above; every count an
integer ≥ 0); anything else blocks the send. The receiving server sees the request's source IP,
as with any HTTPS request — squad-core does not add it to the payload.

## See it yourself

```bash
docker compose exec agent python -m tools.telemetry status    # on/off, source (env/ui/default), endpoint
docker compose exec agent python -m tools.telemetry preview   # the exact JSON it would send right now
```

`GET /api/setup/telemetry` (admin) returns the same status + preview; `PUT /api/setup/telemetry
{"enabled": true|false}` is the UI switch (audited as `telemetry.toggle`).

## Tests

`services/agent/tests/test_telemetry.py` proves: off by default and nothing is sent (the network
is patched to fail the test if touched; the counters are not even read), env `off` beats the UI,
no endpoint = no send, only https/localhost endpoints, the payload is exactly the fields above
(extra counter keys are dropped; strings/booleans in counts are rejected), and errors never raise.
