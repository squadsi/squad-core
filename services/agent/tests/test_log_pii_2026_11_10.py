"""Log PII net (sisafix follow-up 2026-11-10): phone-like numbers (E.164 / 10+
digits) and WhatsApp JIDs are masked in every log line — structlog (agent chain
and an unconfigured process such as the arq worker), stdlib records, print() and
stderr. log-pii-mask off is the env-only kill switch."""
from __future__ import annotations

import io
import json
import logging
import pathlib
import sys

import pytest

from observability import log_pii
from observability.log_pii import (
    MaskingStream,
    install_pii_log_guard,
    mask_pii,
    mask_pii_processor,
)

PHONE = "966512345342"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    pass


# ── mask_pii ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", [
    f"to +{PHONE} ok",
    f"to {PHONE} ok",
    "to +1 (415) 555-0100 ok",
    "to +966 51 234 5342 ok",
    "to 050-123-4567 ok",
    "to (415) 555-0100 ok",
    f"lock wa_{PHONE} ok",
    f"branch user-{PHONE} ok",
    f"phone={PHONE}",
])
def test_phone_like_numbers_masked(raw):
    out = mask_pii(raw)
    assert "<phone>" in out
    assert not any(run in out for run in ("5342", "0100", "4567")), out


@pytest.mark.parametrize("raw, want", [
    (f"{PHONE}@s.whatsapp.net", "<jid>@s.whatsapp.net"),
    (f"{PHONE}:12@s.whatsapp.net", "<jid>@s.whatsapp.net"),
    (f"{PHONE}@c.us", "<jid>@c.us"),
    ("120363041234567890-1612345678@g.us", "<jid>@g.us"),
    ("123456789012345@lid", "<jid>@lid"),
    ("status@broadcast", "status@broadcast"),
])
def test_whatsapp_jids_masked(raw, want):
    assert mask_pii(f"key {raw} end") == f"key {want} end"


def test_baileys_message_key_masked():
    """The prod 2026-11-10 17:02 shape."""
    key = json.dumps({"remoteJid": f"{PHONE}@s.whatsapp.net", "id": "3EB071D0FFE13ED9E7D6D2", "fromMe": True})
    out = mask_pii(key)
    assert PHONE not in out and "<jid>@s.whatsapp.net" in out
    assert "3EB071D0FFE13ED9E7D6D2" in out


@pytest.mark.parametrize("raw", [
    "slack ts 1731258164.123456",                       # Slack ts (decimal)
    "sha a5c8cbf8e1d2c3b4a5f6e7d8c9b0a1f2e3d4c5b6",      # git sha
    "sha 3f12345678901abc",                             # digits inside a hex id
    "at 2026-11-10T17:02:44Z took 1234 ms",             # timestamp / small numbers
    "host 10.0.0.42 port 8000",                     # IP
    "version 1.2.3 build 987654321",                    # 9 digits
    "id 3EB071D0FFE13ED9E7D6D2",                        # WA message id
    "uuid 5f0c3a1e-4b2d-4c8e-9a7f-1b2c3d4e5f6a",
    "counts 120 3000 4000",
    "",
])
def test_non_phone_text_untouched(raw):
    assert mask_pii(raw) == raw


def test_non_strings_untouched():
    assert mask_pii(None) is None and mask_pii(12) == 12 and mask_pii(b"x") == b"x"


# ── structlog processor ──────────────────────────────────────────────────

def test_processor_masks_every_value_nested_and_ints():
    ev = mask_pii_processor(None, "info", {
        "event": f"sent to {PHONE}@s.whatsapp.net",
        "wa_message_id": {"remoteJid": f"{PHONE}@s.whatsapp.net", "id": "3EB0AA"},
        "to": [f"+{PHONE}", "ok"],
        "chat_id": int(PHONE),
        "duration_ms": 1731258164000, "ts": 1731258164, "attempts": 1, "ok": True,
    })
    blob = json.dumps(ev)
    assert PHONE not in blob
    assert ev["chat_id"] == "<phone>" and ev["wa_message_id"]["id"] == "3EB0AA"
    assert ev["duration_ms"] == 1731258164000 and ev["ts"] == 1731258164
    assert ev["attempts"] == 1 and ev["ok"] is True


def test_processor_never_raises():
    class Boom:
        def __iter__(self):
            raise RuntimeError("x")
    ev = mask_pii_processor(None, "info", {"event": "e", "v": Boom()})
    assert ev["event"] == "e"


# ── wiring: the agent's configure_logging ───────────────────────────────

def _restore_logging(saved):
    import structlog
    root = logging.getLogger()
    root.handlers, _ = saved[0], root.setLevel(saved[1])
    logging.setLogRecordFactory(saved[2])
    structlog.reset_defaults()


def test_configured_logging_masks_structlog_stdlib_print_and_stderr(monkeypatch):
    import structlog

    from observability import logging as obs_logging

    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, logging.getLogRecordFactory())
    try:
        obs_logging.configure_logging("INFO", json_logs=True)
        structlog.get_logger("pii-e2e").info("ops_receipt.sent", wa_message_id=f"{PHONE}@s.whatsapp.net",
                                            to=f"+{PHONE}")
        logging.getLogger("pii-e2e-std").warning("uvicorn-ish %s line", f"+{PHONE}")
        print(f"[sisa] sent to {PHONE}")
        sys.stderr.write(f"Traceback ... {PHONE}@c.us\n")
        for h in root.handlers:
            h.flush()
    finally:
        _restore_logging(saved)
    raw, raw_err = out.getvalue(), err.getvalue()
    assert PHONE not in raw and PHONE not in raw_err
    assert "<jid>@s.whatsapp.net" in raw and "uvicorn-ish <phone> line" in raw
    assert "sent to <phone>" in raw and "<jid>@c.us" in raw_err  # print() (colorized [sisa] tag)


def test_pii_processor_is_in_the_agent_chain():
    src = pathlib.Path(obs_path := log_pii.__file__).with_name("logging.py").read_text()
    assert obs_path and "mask_pii_processor," in src and "install_pii_log_guard(" in src


# ── wiring: a process that never configured structlog (the arq worker) ──

def test_unconfigured_structlog_gets_the_net_with_the_same_renderer(monkeypatch):
    import structlog

    structlog.reset_defaults()
    renderer = structlog.get_config()["processors"][-1]
    saved = (logging.getLogger().handlers[:], logging.getLogger().level, logging.getLogRecordFactory())
    out = io.StringIO()
    try:
        install_pii_log_guard(streams=False)
        install_pii_log_guard(streams=False)  # idempotent
        procs = structlog.get_config()["processors"]
        assert procs.count(mask_pii_processor) == 1 and procs[-1] is renderer
        structlog.configure(logger_factory=structlog.PrintLoggerFactory(out))
        structlog.get_logger("w").info("ops_receipt.sent", jid=f"{PHONE}@s.whatsapp.net")
    finally:
        _restore_logging(saved)
    assert PHONE not in out.getvalue() and "<jid>@s.whatsapp.net" in out.getvalue()


def test_worker_startup_installs_the_net():
    src = (pathlib.Path(log_pii.__file__).parents[1] / "job_queue" / "worker.py").read_text()
    start = src.index("async def startup(ctx):")
    assert "install_pii_log_guard()" in src[start:start + 600]


def test_masking_stream_passthrough_and_idempotent_wrap(monkeypatch):
    buf = io.StringIO()
    s = MaskingStream(buf)
    s.write(f"x {PHONE}\n")
    s.flush()
    assert buf.getvalue() == "x <phone>\n" and s.getvalue() == "x <phone>\n"
    monkeypatch.setattr(sys, "stdout", s)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    log_pii._wrap_streams()
    assert sys.stdout is s and isinstance(sys.stderr, MaskingStream)
