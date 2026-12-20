#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-toon==0.1.3", "httpx"]
# ///
"""
name: piper
description: Tell Piper (Jim's local voice assistant) a short status note — task done, blocked, error, or fyi — so she can announce it.
categories: [notification, piper, agents, handoff]
axi: true
usage: |
  piper "<one-line summary>" [--kind done|blocked|error|fyi] [--host HOST] [--session NAME] [--json]
  Posts {source, host, session, cwd, kind, message, ts} to Piper core's /api/notify
  ($PIPER_NOTIFY_URL, default http://localhost:8100/api/notify). Never blocks long:
  a failed post warns on stderr and still exits 0. Piper speaks notes from her workshop
  session; other sessions are spoken only when blocked or erroring, and always shown on /live.
  The session resolves itself — don't pass --session. Inside tmux it is the real current tmux
  session; outside tmux it is $LUMBERGH_SESSION, else the git repo (or directory) name of $PWD.
  An explicit --session is only used inside tmux when tmux can't be asked.
"""

import argparse
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sherpa.render import emit, fail, parse_strict

DEFAULT_NOTIFY_URL = "http://localhost:8100/api/notify"
KINDS = ("done", "blocked", "error", "fyi")
SOURCE = "sherpa"
POST_TIMEOUT_SECONDS = 3.0
MAX_MESSAGE_CHARS = 500


def current_tmux_session() -> str | None:
    if not os.environ.get("TMUX"):
        return None
    try:
        result = subprocess.run(
            ["tmux", "display-message", "-p", "#S"],
            capture_output=True, text=True, timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None


def git_root(cwd: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = result.stdout.strip()
    return Path(top) if result.returncode == 0 and top else None


def resolve_session(requested: str | None, cwd: Path) -> str:
    """A label the caller can't get wrong.

    Outside tmux, `tmux display -p '#S'` answers with the most recently attached
    session — an unrelated one — so a caller-supplied name there is untrustworthy
    and tmux is never consulted.
    """
    if os.environ.get("TMUX"):
        return current_tmux_session() or requested or workspace_name(cwd)
    return os.environ.get("LUMBERGH_SESSION") or workspace_name(cwd)


def workspace_name(cwd: Path) -> str:
    return (git_root(cwd) or cwd).name or str(cwd)


def clip(message: str) -> str:
    message = " ".join(message.split())
    if len(message) <= MAX_MESSAGE_CHARS:
        return message
    return message[: MAX_MESSAGE_CHARS - 1] + "…"


def build_payload(message: str, *, kind: str, session: str | None, host: str | None) -> dict:
    cwd = Path.cwd()
    return {
        "source": SOURCE,
        "host": host or socket.gethostname(),
        "session": resolve_session(session, cwd),
        "cwd": str(cwd),
        "kind": kind,
        "message": clip(message),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def notify_url() -> str:
    return os.environ.get("PIPER_NOTIFY_URL") or DEFAULT_NOTIFY_URL


def post(url: str, payload: dict) -> int | None:
    """Return the HTTP status, or None if Piper could not be reached."""
    try:
        response = httpx.post(url, json=payload, timeout=POST_TIMEOUT_SECONDS)
    except httpx.HTTPError as error:
        print(f"warning: Piper unreachable at {url} ({type(error).__name__})", file=sys.stderr)
        return None
    if not response.is_success:
        print(f"warning: Piper answered HTTP {response.status_code}", file=sys.stderr)
    return response.status_code


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="sherpa piper", description="Tell Piper a short status note.")
    parser.add_argument("message", nargs="?", help="One-line, factual summary (no secrets, no diffs)")
    parser.add_argument(
        "--session", default=None,
        help="Fallback session name, used only inside tmux when tmux can't be asked "
        "(default: resolved automatically — don't pass it)",
    )
    parser.add_argument("--host", default=None, help="Host name (default: this machine)")
    parser.add_argument("--kind", choices=KINDS, default="fyi", help="done | blocked | error | fyi")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of TOON")
    args = parse_strict(parser, argv=argv)

    if not args.message or not args.message.strip():
        fail("a message is required", help='sherpa piper "<one-line summary>" --kind done', usage=True)

    payload = build_payload(args.message, kind=args.kind, session=args.session, host=args.host)
    status = post(notify_url(), payload)
    emit(
        {
            "sent": status is not None and 200 <= status < 300,
            "status": status,
            "kind": payload["kind"],
            "session": payload["session"],
        },
        as_json=args.json,
    )


if __name__ == "__main__":
    main()
