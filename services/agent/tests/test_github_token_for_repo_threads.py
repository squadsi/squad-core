"""get_github_token_for_repo must mint a token from ANY thread.

asyncio.get_event_loop() raises in a worker thread (asyncio.to_thread /
run_in_executor) — the old code fell into its outer except and returned "",
so callers went UNAUTH and got 404 on private repos (the Projects merge watch
never saw a merged PR; sandbox real run 2026-10-25).
"""
from __future__ import annotations

import asyncio
import threading

import api.github_app as gha
import identity.resolver as resolver
from identity import github_token as gt


def _patch(monkeypatch):
    monkeypatch.setattr(resolver, "load_json", lambda name: {
        "t1": {"github_app": [{"account_login": "Acme", "installation_id": 42}]}})
    calls = []

    async def fake_token(inst_id):
        calls.append(inst_id)
        return f"ghs_{inst_id}"
    monkeypatch.setattr(gha, "get_installation_token", fake_token)
    return calls


def test_token_minted_in_a_worker_thread(monkeypatch):
    calls = _patch(monkeypatch)
    out = {}
    th = threading.Thread(target=lambda: out.update(t=gt.get_github_token_for_repo("acme/repo")))
    th.start()
    th.join(10)
    assert out["t"] == "ghs_42" and calls == [42]


def test_token_minted_via_asyncio_to_thread(monkeypatch):
    _patch(monkeypatch)

    async def main():
        return await asyncio.to_thread(gt.get_github_token_for_repo, "Acme/repo")
    assert asyncio.run(main()) == "ghs_42"


def test_unknown_owner_still_empty(monkeypatch):
    calls = _patch(monkeypatch)
    out = {}
    th = threading.Thread(target=lambda: out.update(t=gt.get_github_token_for_repo("other/repo")))
    th.start()
    th.join(10)
    assert out["t"] == "" and calls == []
