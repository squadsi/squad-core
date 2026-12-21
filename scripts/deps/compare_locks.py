#!/usr/bin/env python3
"""Compare two pip lock files by their name==version pins (hashes ignored).

Usage: compare_locks.py COMMITTED.lock FRESH.lock
Exit 1 and print the differences when the pinned sets differ. Hash lists are
deliberately ignored: PyPI can add a wheel to an existing release (new platform
build), which changes the hash list without changing what gets installed here.
"""

import re
import sys


def pins(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith(("#", "-", "--")):
                continue
            m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;\\]+)", line)
            if m:
                name = re.sub(r"[-_.]+", "-", m.group(1)).lower()
                out[name] = m.group(3)
    return out


def main() -> int:
    a, b = pins(sys.argv[1]), pins(sys.argv[2])
    diff = []
    for name in sorted(set(a) | set(b)):
        if a.get(name) != b.get(name):
            diff.append(f"  {name}: committed={a.get(name, '-')} fresh={b.get(name, '-')}")
    if diff:
        print(f"lock drift in {sys.argv[1]}:")
        print("\n".join(diff))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
