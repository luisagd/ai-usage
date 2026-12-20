import io
import json
import time
import urllib.error
from datetime import datetime, timezone

import pytest

import ai_usage


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Point every path at a temp dir and reset configuration."""
    monkeypatch.setattr(ai_usage, "HOME", tmp_path)
    monkeypatch.setattr(ai_usage, "CACHE", tmp_path / "cache" / "ai-usage.json")
    monkeypatch.setattr(ai_usage, "HISTORY", tmp_path / "state")
    monkeypatch.setattr(ai_usage, "CONFIG", tmp_path / "config.json")
    accounts = [
        ai_usage.Account("claude", "Claude", "C", "claude", tmp_path / ".claude"),
        ai_usage.Account("codex", "Codex", "X", "codex", tmp_path / ".codex"),
    ]
    monkeypatch.setattr(ai_usage, "ACCOUNTS", accounts)
    monkeypatch.setattr(ai_usage, "KEYBOARD", None)
    return tmp_path


def write_claude_creds(home, expires_in=3600):
    path = home / ".claude" / ".credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    expires = (time.time() + expires_in) * 1000
    path.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "tok", "expiresAt": expires, "subscriptionType": "max"}}))
    return path


# -- colour and time formatting ------------------------------------------

@pytest.mark.parametrize("left, expected", [
    (0, "ff0000"), (50, "ffff00"), (100, "00ff00"), (-5, "ff0000"), (250, "00ff00"),
])
def test_colour(left, expected):
    assert ai_usage.colour(left) == expected


def test_when_future_and_past():
    now = 1_800_000_000.0
    future = datetime.fromtimestamp(now + 90 * 60, timezone.utc).isoformat()
    past = datetime.fromtimestamp(now - 3 * 3600, timezone.utc).isoformat()
    assert "(in 1h 30m)" in ai_usage.when(future, now)
    assert "(3h ago)" in ai_usage.when(past, now)
    assert ai_usage.when(None, now) == "no reset scheduled"
    assert ai_usage.when("garbage", now) == "garbage"


# -- configuration --------------------------------------------------------

def test_configure_accounts_and_keyboard(sandbox):
    ai_usage.configure({
        "accounts": [
            {"id": "work", "provider": "claude", "label": "Claude (work)", "home": "~/.claude-work"},
            {"id": "codex", "provider": "codex"},
        ],
        "keyboard": {"account": "work", "command": ["rgb", "set", "{hex}"]},
    })
    work, codex = ai_usage.ACCOUNTS
    assert work.short == "C" and work.credentials.name == ".credentials.json"
    assert codex.credentials.name == "auth.json"
    assert ai_usage.KEYBOARD["account"] == "work"


@pytest.mark.parametrize("raw", [
    {"accounts": [{"id": "a"}]},
    {"accounts": [{"id": "a", "provider": "gemini"}]},
    {"accounts": [{"id": "a", "provider": "codex"}, {"id": "a", "provider": "codex"}]},
    {"keyboard": {"account": "claude", "command": "vrgb"}},
    {"keyboard": {"account": "missing", "command": ["x"]}},
])
def test_configure_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        ai_usage.configure(raw)


def test_paint_runs_configured_command(monkeypatch):
    ran = []
    monkeypatch.setattr(ai_usage.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    ai_usage.configure({"keyboard": {"account": "claude", "command": ["rgb", "--color", "{hex}"]}})
    ai_usage.paint(100)
    assert ran == [["rgb", "--color", "00ff00"]]


def test_paint_without_keyboard_runs_nothing(monkeypatch):
    monkeypatch.setattr(ai_usage.subprocess, "run", lambda *a, **kw: pytest.fail("ran"))
    ai_usage.paint(40)


# -- Claude and Codex parsing --------------------------------------------

def test_claude_parses_limits_and_resets(sandbox, monkeypatch):
    creds = write_claude_creds(sandbox)
    monkeypatch.setattr(ai_usage, "get", lambda url, headers: {
        "limits": [
            {"kind": "session", "percent": 12, "resets_at": "2026-01-01T00:00:00+00:00"},
            {"kind": "weekly", "group": "week", "percent": 40,
             "scope": {"surface": {"display_name": "Opus"}}},
            {"kind": "weekly", "percent": None},
        ],
        "cedar_ember": {"grants": [
            {"label": "late", "ends_at": "2026-03-01", "resets_left": 1, "usable_now": True},
            {"label": "early", "ends_at": "2026-02-01", "resets_left": 2},
            {"label": "paused", "ends_at": "2026-01-01", "resets_left": 1, "paused": True},
            {"label": "spent", "ends_at": "2026-01-01", "resets_left": 0},
        ]},
    })
    windows, plan, extra = ai_usage.claude(creds)
    assert [(w["name"], w["used"]) for w in windows] == [("5h", 12), ("week Opus", 40)]
    assert plan == "max"
    assert [r["title"] for r in extra["resets"]] == ["early", "late"]


def test_claude_falls_back_to_older_response_shape(sandbox, monkeypatch):
    creds = write_claude_creds(sandbox)
    monkeypatch.setattr(ai_usage, "get", lambda url, headers: {
        "five_hour": {"utilization": 5, "resets_at": None},
        "seven_day": {"utilization": 60, "resets_at": None},
    })
    windows, _, _ = ai_usage.claude(creds)
    assert [(w["name"], w["used"]) for w in windows] == [("5h", 5), ("week", 60)]


def test_claude_expired_session_that_cannot_renew(sandbox, monkeypatch):
    creds = write_claude_creds(sandbox, expires_in=-60)
    monkeypatch.setattr(ai_usage, "refresh_claude_session",
                        lambda c: json.loads(c.read_text())["claudeAiOauth"])
    with pytest.raises(ai_usage.ClaudeSignInError):
        ai_usage.claude(creds)


def test_codex_parses_windows(sandbox, monkeypatch):
    creds = sandbox / ".codex" / "auth.json"
    creds.parent.mkdir()
    creds.write_text(json.dumps({"tokens": {"access_token": "a", "account_id": "id"}}))
    reset = int(time.time()) + 100

    def fake_get(url, headers):
        if url == ai_usage.CODEX_USAGE_URL:
            return {"plan_type": "plus", "rate_limit": {
                "primary_window": {"used_percent": 10, "limit_window_seconds": 18000, "reset_at": reset},
                "secondary_window": {"used_percent": 70, "limit_window_seconds": 604800, "reset_at": reset},
            }}
        raise urllib.error.HTTPError(url, 404, "nope", {}, io.BytesIO())

    monkeypatch.setattr(ai_usage, "get", fake_get)
    windows, plan, extra = ai_usage.codex(creds)
    assert [(w["name"], w["used"]) for w in windows] == [("5h", 10), ("week", 70)]
    assert plan == "plus" and extra == {}


# -- fetch, cache, backoff, history ---------------------------------------

def test_fetch_writes_cache_and_history(sandbox, monkeypatch):
    write_claude_creds(sandbox)
    monkeypatch.setattr(ai_usage, "get", lambda url, headers: {
        "limits": [{"kind": "session", "percent": 25}]})
    accounts = ai_usage.fetch()
    assert accounts[0]["id"] == "claude" and accounts[0]["used"] == 25
    cached = json.loads(ai_usage.CACHE.read_text())["accounts"]
    assert cached[0]["error"] is None
    stored = list(ai_usage.samples())
    assert len(stored) == 1 and stored[0]["windows"][0]["used"] == 25
    assert not list(ai_usage.CACHE.parent.glob("tmp*")), "temp file left behind"


def test_fetch_reuses_fresh_reading(sandbox, monkeypatch):
    write_claude_creds(sandbox)
    calls = []

    def fake_get(url, headers):
        calls.append(url)
        return {"limits": [{"kind": "session", "percent": 25}]}

    monkeypatch.setattr(ai_usage, "get", fake_get)
    ai_usage.fetch()
    ai_usage.fetch()
    assert len(calls) == 1


def test_rate_limit_backs_off_and_keeps_last_value(sandbox, monkeypatch):
    write_claude_creds(sandbox)
    monkeypatch.setattr(ai_usage, "get", lambda url, headers: {
        "limits": [{"kind": "session", "percent": 25}]})
    ai_usage.fetch()
    cached = json.loads(ai_usage.CACHE.read_text())
    cached["accounts"][0]["checked"] = 0  # make it stale
    ai_usage.CACHE.write_text(json.dumps(cached))

    def limited(url, headers):
        raise urllib.error.HTTPError(url, 429, "slow down", {"retry-after": "900"}, io.BytesIO())

    monkeypatch.setattr(ai_usage, "get", limited)
    entry = ai_usage.fetch()[0]
    assert entry["error"] == "HTTP 429"
    assert entry["used"] == 25, "last good value is kept"
    assert entry["backoff"] == 900
    assert entry["next_try"] > time.time() + 800


def test_samples_survive_partial_and_invalid_lines(sandbox):
    ai_usage.save_samples([
        {"time": time.time(), "id": "claude", "source": "live",
         "windows": [{"name": "5h", "used": 10, "resets_at": None}]},
    ])
    path = next(ai_usage.HISTORY.glob("*.jsonl"))
    with path.open("ab") as f:
        f.write(b'{"time": 1, "id": "claude", "sour')  # cut off mid-write
    ai_usage.save_samples([
        {"time": time.time(), "id": "claude", "source": "live",
         "windows": [{"name": "5h", "used": 20, "resets_at": None}]},
        {"time": time.time(), "id": "claude", "source": "live",
         "windows": [{"name": "5h", "used": 500, "resets_at": None}]},  # out of range
    ])
    assert [s["windows"][0]["used"] for s in ai_usage.samples()] == [10, 20]


def test_history_files_are_private(sandbox):
    ai_usage.save_samples([{"time": time.time(), "id": "claude", "source": "live",
                            "windows": [{"name": "5h", "used": 1, "resets_at": None}]}])
    assert oct(ai_usage.HISTORY.stat().st_mode & 0o777) == "0o700"
    assert oct(next(ai_usage.HISTORY.glob("*.jsonl")).stat().st_mode & 0o777) == "0o600"


# -- token log parsing ----------------------------------------------------

def line(**event):
    return (json.dumps(event) + "\n").encode()


def test_claude_token_events_dedupe_by_message_and_skip_synthetic():
    ts = "2026-01-01T00:00:00+00:00"
    usage = {"input_tokens": 10, "cache_read_input_tokens": 5,
             "cache_creation_input_tokens": 3, "output_tokens": 7}
    stream = io.BytesIO(
        line(type="assistant", timestamp=ts, requestId="r1",
             message={"id": "m1", "model": "opus", "usage": usage})
        + line(type="assistant", timestamp=ts, message={"id": "m2", "model": "<synthetic>", "usage": usage})
        + b"not json but has \"usage\" and \"assistant\"\n"
    )
    events = list(ai_usage.token_events(stream, False))
    assert len(events) == 1
    key, _, model, inputs, cached, output = events[0]
    assert key == ("m1", "r1") and model == "opus"
    assert (inputs, cached, output) == (18, 5, 7)


def test_codex_token_events_use_last_call_and_skip_repeats():
    ts = "2026-01-01T00:00:00+00:00"

    def count(total, last_in, last_out):
        return line(type="event_msg", timestamp=ts, payload={"type": "token_count", "info": {
            "total_token_usage": {"total_tokens": total},
            "last_token_usage": {"input_tokens": last_in, "cached_input_tokens": 1, "output_tokens": last_out}}})

    stream = io.BytesIO(
        line(type="turn_context", timestamp=ts, payload={"model": "gpt-x"})
        + count(100, 80, 20) + count(100, 80, 20) + count(250, 120, 30)
    )
    events = list(ai_usage.token_events(stream, True))
    assert [(e[2], e[3], e[4], e[5]) for e in events] == [("gpt-x", 80, 1, 20), ("gpt-x", 120, 1, 30)]


# -- command line ---------------------------------------------------------

def test_interval_parsing():
    parser = ai_usage.build_parser()
    args = parser.parse_args(["history", "--since", "2d"])
    ai_usage.interval(args, parser)
    assert args.stop - args.start == pytest.approx(2 * 86400)
    bad = parser.parse_args(["history", "--since", "0d"])
    with pytest.raises(SystemExit):
        ai_usage.interval(bad, parser)


def test_main_rejects_unknown_account(capsys):
    with pytest.raises(SystemExit):
        ai_usage.main(["status", "--cached", "-a", "nobody"])
    assert "unknown account" in capsys.readouterr().err


def test_status_cached_json(sandbox, capsys):
    ai_usage.CACHE.parent.mkdir(parents=True)
    ai_usage.CACHE.write_text(json.dumps({"accounts": [
        {"id": "claude", "label": "Claude", "used": 30, "error": None,
         "windows": [{"name": "5h", "used": 30, "resets_at": None}]}]}))
    ai_usage.main(["--cached", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out[0]["left"] == 70 and out[0]["windows"][0]["left"] == 70


def test_history_table(sandbox, capsys):
    now = time.time()
    ai_usage.save_samples([
        {"time": now - 60 * i, "id": "claude", "source": "live",
         "windows": [{"name": "5h", "used": 10 + i, "resets_at": None}]} for i in range(3)])
    ai_usage.main(["history", "--since", "1d", "--csv"])
    rows = capsys.readouterr().out.splitlines()
    assert rows[0].startswith("period,account,window") and "claude,5h" in rows[1]
