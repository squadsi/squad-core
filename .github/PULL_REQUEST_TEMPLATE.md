## What and why

<!-- One or two sentences: what changes, and the problem it solves. Link the issue. -->

## How it was tested

- [ ] Unit tests (`cd services/agent && pytest -m "not integration and not e2e"`) pass
- [ ] `ruff check .` is clean
- [ ] Behaviour change covered by a new / updated test
- [ ] If it touches the run loop: `scripts/ci/e2e_mock.sh` ends VERIFIED

## Checklist

- [ ] No secrets, tokens or real keys (gitleaks runs on the PR)
- [ ] No customer names, domains or data (`scripts/ci/check_denylist.sh`)
- [ ] No hidden model fallback; a missing model/key fails with a clear error
- [ ] Core does not import add-ons or a hosted-only service (`tests/test_core_addon_boundary.py`)
- [ ] Docs updated (README / docs/) when behaviour or configuration changed
- [ ] I agree to the CLA (the CLA bot will ask on the first PR)
