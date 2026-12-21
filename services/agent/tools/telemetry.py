"""python -m tools.telemetry status | preview | enable | disable | send-now

Opt-in anonymous usage counts (docs/telemetry.md). OFF by default; nothing is sent until you
enable it here / in Admin -> Setup (or set SQ_TELEMETRY=on) AND set SQ_TELEMETRY_ENDPOINT.
"""
from __future__ import annotations

import argparse
import json
import sys

import telemetry


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.telemetry")
    ap.add_argument("cmd", choices=["status", "preview", "enable", "disable", "send-now"])
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps(telemetry.status(), indent=2))
    elif a.cmd == "preview":
        print(json.dumps(telemetry.preview(), indent=2))
    elif a.cmd in ("enable", "disable"):
        telemetry.set_enabled(a.cmd == "enable")
        st = telemetry.status()
        print(json.dumps(st, indent=2))
        if st["source"] == "env":
            print("note: SQ_TELEMETRY is set in the environment and overrides this toggle", file=sys.stderr)
    else:
        res = telemetry.send_once()
        print(json.dumps(res))
        return 0 if res["sent"] or res["why"] in ("off", "no_endpoint") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
