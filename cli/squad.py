#!/usr/bin/env python3
"""squad — talk to a running squad-core from the terminal (stdlib only).

    squad admin create --email you@example.com [--name "You"]
    squad whoami
    squad chat                                  interactive; Ctrl-D to quit
    squad run "<task>" [--repos a,b] [--wait 600] [--yes]
    squad --no-color …                          plain output (also: NO_COLOR=1, or not a TTY)

Environment:
    SQUAD_URL      API base (default http://127.0.0.1:8000)
    SQUAD_TOKEN    admin token (ADMIN_WEB_TOKEN or a service token from
                   `python -m tools.first_run admin-token`); also read from
                   ~/.config/squad/token
    SQUAD_OPERATOR operator e-mail when several exist (optional)
    NO_COLOR       any value turns colours off (https://no-color.org)

Cards (approvals, plans, questions) show their options; answer with
[Y]es (the primary option), [n]o (reject/cancel), [e]dit (type a change),
or the option number. PR links are printed as they appear.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

PR_RE = re.compile(r"(?:https://github\.com/|local://)[\w.-]+/[\w.-]+/pull/\d+")   # local:// = githost.local
YES_KEYS = ("approve", "yes", "use", "ok", "go", "start", "confirm")
NO_KEYS = ("reject", "no", "cancel", "deny", "stop", "cancel_yes")
EDIT_KEYS = ("change", "edit", "note", "answer", "other")

# ── output style ─────────────────────────────────────────────────────────────
# Colours only on a TTY, never with NO_COLOR / --no-color, so piped output
# (CI transcripts, the e2e driver) stays plain text.
_COLOR = sys.stdout.isatty() and not os.getenv("NO_COLOR")
_SGR = {"dim": "2", "bold": "1", "teal": "36", "green": "32", "yellow": "33", "red": "31", "sand": "33;2"}


def set_color(on: bool) -> None:
    global _COLOR
    _COLOR = bool(on)


def c(text: str, *styles: str) -> str:
    """Wrap text in ANSI styles when colour is on."""
    if not _COLOR or not styles:
        return text
    codes = ";".join(_SGR[s] for s in styles if s in _SGR)
    return f"\033[{codes}m{text}\033[0m"


def _status_style(text: str) -> tuple[str, ...]:
    """Colour of a message by its leading status emoji."""
    head = text.lstrip()[:2]
    if head.startswith(("\u2705", "\U0001f7e2")):
        return ("green",)
    if head.startswith(("\u274c", "\U0001f534", "\u26d4")):
        return ("red",)
    if head.startswith(("\u26a0", "\u23f3", "\U0001f6e0")):
        return ("yellow",)
    return ()
# A text message whose tail is action lines ("✅ Looks good — go" / "📝 Tweak" / "❌ Cancel")
# is answered with the emoji itself (the same reply a chat user would type).
ACTION_YES, ACTION_EDIT, ACTION_NO = "\u2705", "\U0001f4dd", "\u274c"


def action_lines(text: str) -> list[str]:
    """Emojis of the action lines at the tail of a message ([] = no question)."""
    tail = []
    for line in reversed((text or "").strip().splitlines()):
        s = line.strip()
        if not s:
            if tail:
                break
            continue
        e = next((e for e in (ACTION_YES, ACTION_EDIT, ACTION_NO, "\U0001f4cb", "\U0001f44d", "\U0001f44e") if s.startswith(e)), "")
        if not e:
            break
        tail.append(e)
    return list(reversed(tail)) if len(tail) >= 2 else []


def still_finishing(text: str) -> bool:
    """The last message is the «⏳ still finishing» final (the verdict follows later)."""
    return (text or "").lstrip().startswith("\u23f3")


def _token() -> str:
    tok = os.getenv("SQUAD_TOKEN", "").strip()
    if not tok:
        p = os.path.expanduser("~/.config/squad/token")
        if os.path.exists(p):
            tok = open(p, encoding="utf-8").read().strip()
    if not tok:
        sys.exit("squad: no token — set SQUAD_TOKEN (the ADMIN_WEB_TOKEN or a service token) "
                 "or write it to ~/.config/squad/token")
    return tok


def _call(method: str, path: str, body: dict | None = None, timeout: float = 600.0) -> dict:
    base = os.getenv("SQUAD_URL", "http://127.0.0.1:8000").rstrip("/")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method)
    req.add_header("X-Admin-Token", _token())
    req.add_header("Content-Type", "application/json")
    if os.getenv("SQUAD_OPERATOR"):
        req.add_header("X-Squad-Operator", os.environ["SQUAD_OPERATOR"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:400]
        sys.exit(f"squad: {method} {path} -> HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        sys.exit(f"squad: cannot reach {base} ({e.reason}) — is the stack up? (docker compose up -d)")


def _ts(t: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t or time.time()))


class Printer:
    def __init__(self) -> None:
        self.since = 0.0
        self.seen: set[str] = set()
        self.prs: list[str] = []
        self.open_card: dict | None = None
        self.open_actions: list[str] = []
        self.last = ""

    def show(self, m: dict) -> None:
        if m.get("id") in self.seen:
            return
        self.seen.add(m.get("id"))
        self.since = max(self.since, float(m.get("created_at") or 0))
        text = (m.get("text") or "").rstrip()
        self.last = text
        meta = m.get("meta") or {}
        tag = meta.get("kind") or "squad"
        print(f"\n{c('[' + _ts(m.get('created_at')) + ']', 'dim')} {c(tag + '>', 'teal', 'bold')} "
              f"{c(text, *_status_style(text))}")
        self._prs_in(text)
        acts = action_lines(text)
        if acts and ACTION_YES in acts:
            self.open_actions = acts
            print(c("  answer:", "dim") + " [Y] " + ACTION_YES + (" / [e] " + ACTION_EDIT if ACTION_EDIT in acts else "")
                  + (" / [n] " + ACTION_NO if ACTION_NO in acts else ""))
        card = m.get("card") or {}
        if card.get("action_id") and card.get("options"):
            self.open_card = card
            opts = "  ".join(f"{c('[' + str(i) + ']', 'bold')} {o.get('label') or o.get('key')}"
                             for i, o in enumerate(card["options"], 1))
            print(f"{c('  options:', 'dim')} {opts}")
            print(c("  answer:", "dim") + " [Y/n/e] or a number")

    def _prs_in(self, text: str) -> None:
        for url in PR_RE.findall(text):
            if url not in self.prs:
                self.prs.append(url)
                print(f"  🔀 PR: {c(url, 'sand', 'bold')}")

    def reply(self, text: str) -> None:
        if text:
            text = text.rstrip()
            print(f"\n{c('[' + _ts(time.time()) + ']', 'dim')} {c('squad>', 'teal', 'bold')} "
                  f"{c(text, *_status_style(text))}")
            self._prs_in(text)

    def poll(self) -> int:
        out = _call("GET", f"/api/chat/messages?since={self.since}")
        n = 0
        for m in out.get("messages") or []:
            if m.get("id") not in self.seen:
                self.show(m)
                n += 1
        return n


def _pick(card: dict, ans: str) -> tuple[str, bool]:
    """(option key, needs_text) for an answer to a card."""
    opts = card.get("options") or []
    keys = [str(o.get("key") or "") for o in opts]
    a = ans.strip().lower()
    if a.isdigit() and 1 <= int(a) <= len(keys):
        k = keys[int(a) - 1]
    elif a in ("", "y", "yes"):
        k = next((k for k in keys if k in YES_KEYS), keys[0] if keys else "")
    elif a in ("n", "no"):
        k = next((k for k in keys if k in NO_KEYS), "")
    elif a in ("e", "edit"):
        k = next((k for k in keys if k in EDIT_KEYS), "")
    else:
        k = ""
    return k, k in EDIT_KEYS


def _answer_actions(p: Printer, ans: str) -> bool:
    a = ans.strip().lower()
    emoji = {"": ACTION_YES, "y": ACTION_YES, "yes": ACTION_YES, "n": ACTION_NO, "no": ACTION_NO,
             "e": ACTION_EDIT, "edit": ACTION_EDIT}.get(a)
    if not emoji or emoji not in p.open_actions:
        return False
    text = emoji
    if emoji == ACTION_EDIT:
        text = emoji + " " + input("  your change> ").strip()
    p.open_actions = []
    out = _call("POST", "/api/chat/send", {"text": text})
    p.reply(out.get("reply") or "")
    return True


def _answer(p: Printer, ans: str) -> bool:
    if not p.open_card and p.open_actions:
        return _answer_actions(p, ans)
    card = p.open_card or {}
    key, needs_text = _pick(card, ans)
    if not key:
        return False
    body = {"action_id": card["action_id"], "key": key}
    if needs_text:
        body["text"] = input("  your change> ").strip()
    out = _call("POST", "/api/chat/click", body)
    p.open_card = None
    p.reply(out.get("reply") or f"({out.get('state')})")
    return True


def cmd_admin_create(a) -> int:
    out = _call("POST", "/api/setup/operator", {"email": a.email, "name": a.name or ""})
    state = "created" if out.get("created") else "already exists"
    mark = c("✔", "green") if out.get("created") else c("•", "dim")
    print(f"{mark} operator {out.get('email')} ({out.get('user_id')}, role {out.get('role')}) {state}")
    return 0


def cmd_whoami(_a) -> int:
    print(json.dumps(_call("GET", "/api/chat/whoami"), indent=2))
    return 0


def cmd_chat(_a) -> int:
    me = _call("GET", "/api/chat/whoami")
    print(f"{c('squad chat', 'teal', 'bold')} — {me.get('email')} {c('(' + str(me.get('conversation')) + ')', 'dim')}. "
          "Ctrl-D to quit.")
    p = Printer()
    p.since = time.time() - 1
    while True:
        p.poll()
        try:
            line = input("\n" + c("you>", "bold") + " ")
        except EOFError:
            print()
            return 0
        if (p.open_card or p.open_actions) and line.strip().lower() in ("", "y", "yes", "n", "no", "e", "edit") or \
                (p.open_card and line.strip().isdigit()):
            if _answer(p, line):
                continue
        if not line.strip():
            continue
        out = _call("POST", "/api/chat/send", {"text": line})
        p.reply(out.get("reply") or "")
        time.sleep(1.0)


def cmd_run(a) -> int:
    me = _call("GET", "/api/chat/whoami")
    t_start = time.time()
    print(f"{c('▸ squad run', 'teal', 'bold')} as {me.get('email')}: {a.task!r}"
          + (f" on {c(a.repos, 'bold')}" if a.repos else ""))
    p = Printer()
    p.since = time.time() - 1
    repos = [r for r in (a.repos or "").split(",") if r.strip()]
    out = _call("POST", "/api/chat/send", {"text": a.task, "repos": repos})
    p.reply(out.get("reply") or "")
    deadline = time.time() + a.wait
    quiet = 0
    told = False
    while time.time() < deadline:
        n = p.poll()
        if p.open_card or p.open_actions:
            if a.yes:
                print(c("  --yes: answering Y", "dim"))
                _answer(p, "y")
            else:
                try:
                    ans = input("  " + c("[Y/n/e]>", "bold") + " ")
                except EOFError:
                    break
                if not _answer(p, ans):
                    out = _call("POST", "/api/chat/send", {"text": ans})
                    p.reply(out.get("reply") or "")
            quiet = 0
            continue
        quiet = 0 if n else quiet + 1
        if p.prs and quiet >= 10:
            if a.final_wait > 0 and still_finishing(p.last):
                # «⏳ still finishing»: the final verdict comes later in this chat — follow it
                if not told:
                    print(c(f"  waiting for the final result (up to {a.final_wait}s; Ctrl-C to stop)…", "dim"))
                    deadline = max(deadline, time.time() + a.final_wait)
                    told = True
            else:
                break
        time.sleep(2.0)
    took = f"{time.time() - t_start:.0f}s"
    if p.prs:
        n = len(p.prs)
        label = f"{n} pull request" + ("s" if n != 1 else "")
        print(f"\n{c('✔', 'green')} {c(label, 'bold')} in {took}:\n"
              + "\n".join(f"  {c(u, 'sand', 'bold')}" for u in p.prs))
        first = (p.last or "").strip().splitlines()[0] if (p.last or "").strip() else ""
        if first:
            print(f"  result: {c(first, *_status_style(first))}"
                  + (c("  (not final yet — follow with: squad chat)", "dim") if still_finishing(p.last) else ""))
    else:
        print(f"\n{c('•', 'dim')} no pull request yet after {took} — keep watching with: squad chat")
    return 0


def main(argv: list[str] | None = None) -> int:
    # `squad run ... > run.log` follows a task for many minutes: write each line as it
    # happens (block buffering kept the log empty until exit, and lost it on a kill)
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(prog="squad", description="Talk to a running squad-core.")
    ap.add_argument("--no-color", action="store_true", help="plain output (also NO_COLOR=1)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    adm = sub.add_parser("admin", help="operator accounts")
    adm_sub = adm.add_subparsers(dest="admin_cmd", required=True)
    c = adm_sub.add_parser("create", help="create the first operator (admin)")
    c.add_argument("--email", required=True)
    c.add_argument("--name", default="")
    c.set_defaults(fn=cmd_admin_create)
    w = sub.add_parser("whoami", help="show the operator this token acts as")
    w.set_defaults(fn=cmd_whoami)
    ch = sub.add_parser("chat", help="interactive chat with Squad")
    ch.set_defaults(fn=cmd_chat)
    r = sub.add_parser("run", help="send one task and follow it (stages, approvals, PR links)")
    r.add_argument("task")
    r.add_argument("--repos", default="", help="comma-separated repo names (a,b)")
    r.add_argument("--wait", type=int, default=600, help="seconds to follow (default 600)")
    r.add_argument("--yes", action="store_true", help="answer every card with its primary option")
    r.add_argument("--final-wait", type=int, default=1200,
                   help="after the PR, seconds to wait for the final verdict when Squad is still finishing "
                        "(default 1200; 0 = stop at the PR)")
    r.set_defaults(fn=cmd_run)
    a = ap.parse_args(argv)
    if a.no_color:
        set_color(False)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
