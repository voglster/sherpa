"""Tests for the piper notify tool (posts to local Piper core).

Run: uv run --with pytest --with httpx pytest tests/test_piper.py -v
No network required — httpx.post is stubbed.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import httpx
import pytest

_SPEC = importlib.util.spec_from_file_location(
    "piper", Path(__file__).resolve().parent.parent / "tools" / "piper.py"
)
piper = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(piper)



@pytest.fixture(autouse=True)
def outside_tmux(tmp_path, monkeypatch):
    """Every test starts outside tmux and lumbergh, in a directory that isn't a repo."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("LUMBERGH_SESSION", raising=False)
    workdir = tmp_path / "plain-dir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    return workdir


@pytest.fixture
def inside_tmux(monkeypatch):
    def attach(session: str | None):
        monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1,0")
        monkeypatch.setattr(piper, "current_tmux_session", lambda: session)

    return attach


@pytest.fixture
def webhook(monkeypatch):
    calls = []
    outcome = {"status": 200, "raise": None}

    def fake_post(url, *, json, timeout, **kwargs):
        calls.append({"url": url, "json": json, "kwargs": kwargs, "timeout": timeout})
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return httpx.Response(outcome["status"], request=httpx.Request("POST", url))

    monkeypatch.setattr(piper.httpx, "post", fake_post)
    return calls, outcome


def run(argv, capsys):
    code = 0
    try:
        piper.main(argv)
    except SystemExit as exit_:
        code = exit_.code
    out, err = capsys.readouterr()
    return code, out, err


def test_posts_the_documented_payload_to_local_piper(webhook, capsys, inside_tmux, outside_tmux, monkeypatch):
    monkeypatch.delenv("PIPER_NOTIFY_URL", raising=False)
    inside_tmux("kb-1")
    calls, _ = webhook

    code, out, err = run(["shipped KB-1", "--host", "desk", "--kind", "done", "--json"], capsys)

    assert code == 0
    [call] = calls
    assert call["url"] == "http://localhost:8100/api/notify"
    assert "headers" not in call["kwargs"]
    assert call["timeout"] <= 3
    payload = call["json"]
    assert set(payload) == {"source", "host", "session", "cwd", "kind", "message", "ts"}
    assert payload | {"ts": None} == {
        "source": "sherpa", "host": "desk", "session": "kb-1", "cwd": str(outside_tmux),
        "kind": "done", "message": "shipped KB-1", "ts": None,
    }
    assert json.loads(out) == {"sent": True, "status": 200, "kind": "done", "session": "kb-1"}


def test_env_overrides_url(webhook, capsys, monkeypatch):
    monkeypatch.setenv("PIPER_NOTIFY_URL", "http://piper.test:9000/api/notify")
    calls, _ = webhook

    run(["hello"], capsys)

    assert calls[0]["url"] == "http://piper.test:9000/api/notify"


def test_needs_no_vault_secrets(webhook, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    code, _, err = run(["hello"], capsys)

    assert code == 0
    assert "MISSING_SECRET" not in err


@pytest.mark.parametrize("error", [httpx.ConnectTimeout("timed out"), httpx.ConnectError("refused")])
def test_unreachable_piper_warns_and_exits_zero(webhook, capsys, error):
    _, outcome = webhook
    outcome["raise"] = error

    code, out, err = run(["hello", "--json"], capsys)

    assert code == 0
    assert "warning: Piper unreachable" in err
    assert json.loads(out)["sent"] is False


def test_rejected_post_warns_with_status_and_exits_zero(webhook, capsys):
    _, outcome = webhook
    outcome["status"] = 422

    code, out, err = run(["hello", "--json"], capsys)

    assert code == 0
    assert "HTTP 422" in err
    assert json.loads(out) == {"sent": False, "status": 422, "kind": "fyi", "session": "plain-dir"}


def test_long_multiline_messages_are_flattened_and_clipped(webhook, capsys):
    calls, _ = webhook

    run(["line one\nline two " + "x" * 2000, "--session", "s"], capsys)

    message = calls[0]["json"]["message"]
    assert "\n" not in message
    assert message.startswith("line one line two")
    assert len(message) == piper.MAX_MESSAGE_CHARS


def sent_session(argv, webhook, capsys):
    calls, _ = webhook
    run(["hello", *argv], capsys)
    return calls[0]["json"]["session"]


def test_inside_tmux_the_real_session_wins_over_a_wrong_explicit_one(webhook, capsys, inside_tmux):
    inside_tmux("blurt")

    assert sent_session(["--session", "aio"], webhook, capsys) == "blurt"


def test_inside_tmux_an_explicit_session_is_the_fallback_when_tmux_cannot_answer(webhook, capsys, inside_tmux):
    inside_tmux(None)

    assert sent_session(["--session", "kb-1"], webhook, capsys) == "kb-1"


def test_outside_tmux_a_wrong_explicit_session_is_ignored(webhook, capsys, monkeypatch):
    monkeypatch.setattr(piper, "current_tmux_session", lambda: pytest.fail("tmux consulted outside tmux"))

    assert sent_session(["--session", "aio"], webhook, capsys) == "plain-dir"


def test_outside_tmux_lumbergh_session_names_the_session(webhook, capsys, monkeypatch):
    monkeypatch.setenv("LUMBERGH_SESSION", "blurt-fix")

    assert sent_session(["--session", "aio"], webhook, capsys) == "blurt-fix"


def test_outside_tmux_in_a_repo_subdirectory_the_repo_names_the_session(webhook, capsys, tmp_path, monkeypatch):
    repo = tmp_path / "blurt"
    subdir = repo / "src" / "deep"
    subdir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(subdir)

    assert sent_session([], webhook, capsys) == "blurt"


def test_cwd_is_reported_as_an_absolute_path(webhook, capsys, outside_tmux):
    calls, _ = webhook

    run(["hello"], capsys)

    assert calls[0]["json"]["cwd"] == str(outside_tmux)


def test_unknown_kind_is_rejected_before_any_post(webhook, capsys):
    calls, _ = webhook

    code, _, _ = run(["hello", "--kind", "panic"], capsys)

    assert code == 2
    assert calls == []
