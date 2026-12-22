#!/usr/bin/env python3
"""Check Claude Code and Codex usage limits from the command line.

Reads the same endpoints Claude Code's /usage and Codex's /status use, caches
the result for other tools (a taskbar widget, a status bar), and keeps a small
local history of quota readings.

  ai-usage                 refresh the cache and history, update the keyboard light
  ai-usage status          fetch and print current limits
  ai-usage history         show saved quota readings
  ai-usage tokens          estimate token use from local session logs
  ai-usage stats           browse token use as charts
  ai-usage kbd 37          preview the keyboard colour for 37% left
"""
import argparse
import colorsys
import csv
import fcntl
import hashlib
import json
import math
import os
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import termios
import time
import tty
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import BrokenExecutor, ProcessPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

__version__ = "0.1.0"

HOME = Path.home()
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "ai-usage.json"
HISTORY = Path(os.environ.get("XDG_STATE_HOME", HOME / ".local/state")) / "ai-usage"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "ai-usage" / "config.json"

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"

# Reuse a successful reading for this long, and never back off longer than this.
FRESH_SECONDS = 60
MIN_BACKOFF = 300
MAX_BACKOFF = 3600


class Account(NamedTuple):
    id: str
    label: str
    short: str
    provider: str  # "claude" or "codex"
    home: Path     # the CLI's config directory, e.g. ~/.claude

    @property
    def credentials(self):
        return self.home / ("auth.json" if self.provider == "codex" else ".credentials.json")


DEFAULT_ACCOUNTS = [
    Account("claude", "Claude", "C", "claude", HOME / ".claude"),
    Account("codex", "Codex", "X", "codex", HOME / ".codex"),
]

# Set by configure(). Accounts without credentials are skipped at fetch time.
ACCOUNTS = list(DEFAULT_ACCOUNTS)
KEYBOARD = None  # {"account": id, "command": [argv with {hex}]} or None


class ClaudeSignInError(Exception):
    """Claude's stored session is expired and could not be renewed."""


# --------------------------------------------------------------------------
# Configuration

def configure(raw):
    """Apply a parsed config file. Raises ValueError on invalid input."""
    global ACCOUNTS, KEYBOARD
    accounts = list(DEFAULT_ACCOUNTS)
    if "accounts" in raw:
        accounts = []
        for item in raw["accounts"]:
            try:
                id_, provider = item["id"], item["provider"]
            except (KeyError, TypeError):
                raise ValueError("each account needs an id and a provider") from None
            if provider not in ("claude", "codex"):
                raise ValueError(f"account {id_!r}: provider must be 'claude' or 'codex'")
            default_home = HOME / (".codex" if provider == "codex" else ".claude")
            home = Path(item.get("home", default_home)).expanduser()
            label = item.get("label") or id_
            accounts.append(Account(id_, label, item.get("short") or label[:1].upper(), provider, home))
        if len({a.id for a in accounts}) != len(accounts):
            raise ValueError("account ids must be unique")
    keyboard = raw.get("keyboard")
    if keyboard is not None:
        command = keyboard.get("command")
        if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
            raise ValueError("keyboard.command must be a list of strings")
        if keyboard.get("account") not in {a.id for a in accounts}:
            raise ValueError("keyboard.account must name a configured account")
    ACCOUNTS, KEYBOARD = accounts, keyboard


def load_config():
    try:
        raw = json.loads(CONFIG.read_text())
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError) as exc:
        sys.exit(f"ai-usage: cannot read {CONFIG}: {exc}")
    try:
        configure(raw)
    except (ValueError, AttributeError) as exc:
        sys.exit(f"ai-usage: invalid {CONFIG}: {exc}")


# --------------------------------------------------------------------------
# Fetching

def get(url, headers):
    req = urllib.request.Request(url, headers={"User-Agent": "ai-usage", **headers})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def refresh_claude_session(creds):
    """Have the claude CLI renew its OAuth token, then return the stored session.

    Starting the CLI without a prompt lets it own token rotation, so this stays
    safe next to any other Claude Code process using the same profile.
    """
    env = os.environ.copy()
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_SIMPLE", "CLAUDECODE"):
        env.pop(name, None)
    env.update(CLAUDE_CONFIG_DIR=str(creds.parent), DISABLE_AUTOUPDATER="1",
               DISABLE_TELEMETRY="1")
    binary = shutil.which("claude") or str(HOME / ".local/bin/claude")
    request = {"type": "control_request", "request_id": "ai-usage",
               "request": {"subtype": "initialize"}}
    subprocess.run(
        [binary, "--print", "--input-format", "stream-json",
         "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
         "--setting-sources", "", "--no-session-persistence"],
        input=json.dumps(request) + "\n", text=True, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=env, cwd="/", timeout=20,
    )
    return json.loads(creds.read_text())["claudeAiOauth"]


def claude_usage(token):
    return get(CLAUDE_USAGE_URL, {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
    })


def claude(creds):
    """Return (windows, plan, extra) for a Claude Code profile."""
    oauth = json.loads(creds.read_text())["claudeAiOauth"]
    expired = (oauth.get("expiresAt") or float("inf")) <= time.time() * 1000
    if expired:
        oauth = refresh_claude_session(creds)
        if (oauth.get("expiresAt") or 0) <= time.time() * 1000:
            raise ClaudeSignInError
    try:
        data = claude_usage(oauth["accessToken"])
    except urllib.error.HTTPError as error:
        error.close()
        if error.code != 401 or expired:
            raise
        renewed = refresh_claude_session(creds)
        if renewed["accessToken"] == oauth["accessToken"]:
            raise
        oauth = renewed
        data = claude_usage(oauth["accessToken"])
    windows = []
    for limit in data.get("limits") or []:
        # Keep inactive limits too: the 5-hour one is inactive until a session
        # starts, but it still exists (0% used, no reset time yet).
        if limit.get("percent") is None:
            continue
        name = {"session": "5h"}.get(limit.get("kind"), limit.get("group") or limit.get("kind"))
        if surface := ((limit.get("scope") or {}).get("surface") or {}).get("display_name"):
            name += f" {surface}"
        windows.append({"name": name, "used": limit["percent"], "resets_at": limit.get("resets_at")})
    if not windows:  # older response shape
        for key, name in (("five_hour", "5h"), ("seven_day", "week")):
            if (w := data.get(key)) and w.get("utilization") is not None:
                windows.append({"name": name, "used": w["utilization"], "resets_at": w.get("resets_at")})
    grants = (data.get("cedar_ember") or {}).get("grants") or []
    resets = [{"title": g.get("label"), "expires_at": g.get("ends_at"),
               "left": g.get("resets_left"), "usable_now": g.get("usable_now")}
              for g in grants if (g.get("resets_left") or 0) > 0 and not g.get("paused")]
    resets.sort(key=lambda r: r["expires_at"] or "")
    return windows, oauth.get("subscriptionType"), {"resets": resets}


def codex(creds):
    """Return (windows, plan, extra) for a Codex profile."""
    tokens = json.loads(creds.read_text())["tokens"]
    headers = {
        "Authorization": f"Bearer {tokens['access_token']}",
        "ChatGPT-Account-Id": tokens["account_id"],
        "Accept": "application/json",
    }
    data = get(CODEX_USAGE_URL, headers)
    windows = []
    for key in ("primary_window", "secondary_window"):
        w = (data.get("rate_limit") or {}).get(key)
        if not w or w.get("used_percent") is None:
            continue
        secs = w.get("limit_window_seconds") or 0
        name = "5h" if secs <= 5 * 3600 else "week" if secs >= 6 * 86400 else f"{secs // 3600}h"
        reset = w.get("reset_at")
        windows.append({
            "name": name, "used": w["used_percent"],
            "resets_at": datetime.fromtimestamp(reset, timezone.utc).isoformat() if reset else None,
        })
    # Free "Full reset (Weekly + 5 hr)" credits Codex grants. Read-only: a
    # request to the consume endpoint would spend one, so this never makes it.
    extra = {}
    try:
        got = get(CODEX_CREDITS_URL, headers)
        usable = ((data.get("rate_limit_reset_credits") or {}).get("applicable_available_count") or 0) > 0
        extra["resets"] = sorted(
            ({"title": c.get("title"), "expires_at": c.get("expires_at"), "left": 1, "usable_now": usable}
             for c in got.get("credits") or [] if c.get("status") == "available"),
            key=lambda c: c["expires_at"] or "")
    except urllib.error.HTTPError as error:
        error.close()
    except (OSError, ValueError):
        pass
    return windows, data.get("plan_type"), extra


@contextmanager
def locked():
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with CACHE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def fetch():
    with locked():
        return fetch_locked()


def fetch_locked():
    try:
        old = {a["id"]: a for a in json.loads(CACHE.read_text()).get("accounts", [])}
    except (OSError, ValueError):
        old = {}

    accounts = []
    readings = []
    for account in ACCOUNTS:
        try:
            creds_modified = account.credentials.stat().st_mtime
        except FileNotFoundError:
            continue
        entry = {"id": account.id, "label": account.label, "short": account.short}
        prev = old.get(account.id, {})
        # Reuse fresh data, and honour a backoff until the credentials change
        # (Claude only; Codex credentials are not re-read on change).
        last_attempt = prev.get("next_try", 0) - prev.get("backoff", 0)
        credentials_changed = account.provider == "claude" and creds_modified > last_attempt
        if (not prev.get("error") and time.time() - prev.get("checked", 0) < FRESH_SECONDS) \
                or (time.time() < prev.get("next_try", 0) and not credentials_changed):
            accounts.append(prev)
            continue
        last = {k: v for k, v in prev.items() if k not in ("backoff", "next_try")}
        try:
            fetcher = codex if account.provider == "codex" else claude
            windows, plan, extra = fetcher(account.credentials)
            if not windows or any(not w["name"] or not 0 <= w["used"] <= 100 for w in windows):
                raise ValueError("No valid usage windows returned")
            top = max(windows, key=lambda w: (w["used"], w["resets_at"] is not None))
            entry.update(windows=windows, plan=plan, used=top["used"], resets_at=top["resets_at"],
                         checked=time.time(), error=None, **extra)
            readings.append(observation(entry))
        except (urllib.error.HTTPError, ClaudeSignInError) as e:
            code = 401 if isinstance(e, ClaudeSignInError) else e.code
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            entry.update({k: v for k, v in last.items() if k not in entry})
            entry["error"] = f"HTTP {code}"
            if code == 429 or (code == 401 and account.provider == "claude"):
                backoff = min(max(prev.get("backoff", 0) * 2, MIN_BACKOFF), MAX_BACKOFF)
                if code == 429:
                    try:
                        backoff = max(backoff, int(e.headers.get("retry-after") or 0))
                    except ValueError:
                        pass
                entry.update(backoff=backoff, next_try=time.time() + backoff)
        except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired) as e:
            entry.update({k: v for k, v in last.items() if k not in entry})
            entry["error"] = str(e) or type(e).__name__
        accounts.append(entry)

    write_cache(accounts)
    try:
        save_samples(readings)
    except (OSError, ValueError) as exc:
        print(f"Could not save usage history: {exc}", file=sys.stderr)
    return accounts


def write_cache(accounts):
    """Replace the cache atomically so readers never see a partial file."""
    with tempfile.NamedTemporaryFile("w", dir=CACHE.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump({"updated": time.time(), "accounts": accounts}, stream, indent=1)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    tmp.replace(CACHE)


# --------------------------------------------------------------------------
# Keyboard light

def colour(left):
    """0..100 left -> hex, sweeping hue red (0) -> yellow -> green (120)."""
    left = max(0.0, min(100.0, left))
    r, g, b = colorsys.hsv_to_rgb(left / 100 * 120 / 360, 1.0, 1.0)
    return f"{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


def paint(left):
    hexcol = colour(left)
    print(f"keyboard: {left:.0f}% left -> #{hexcol}")
    if not KEYBOARD:
        return
    command = [part.replace("{hex}", hexcol) for part in KEYBOARD["command"]]
    # Always repaint: after suspend the keyboard can come back white.
    try:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"keyboard: {e}", file=sys.stderr)


# --------------------------------------------------------------------------
# History. Append-only monthly JSON Lines files holding only successful quota
# readings, never credentials or session content.

def valid_sample(item):
    if item["source"] not in ("live", "journal") or not isinstance(item["id"], str):
        return False
    if not item["windows"] or not math.isfinite(item["time"]) or item["time"] <= 0:
        return False
    for window in item["windows"]:
        if not isinstance(window["name"], str) or not window["name"].isprintable():
            return False
        if not 0 <= window["used"] <= 100:
            return False
    return True


def samples(start=0, stop=None):
    if not HISTORY.is_dir():
        return
    first = datetime.fromtimestamp(start).strftime("%Y-%m")
    last = datetime.fromtimestamp(stop).strftime("%Y-%m") if stop else "9999-12"
    for path in sorted(HISTORY.glob("????-??.jsonl")):
        if path.is_symlink() or not first <= path.stem <= last:
            continue
        with path.open("rb") as data:
            for line in data:
                try:
                    item = json.loads(line)
                    if valid_sample(item):
                        yield item
                except (ValueError, KeyError, TypeError, OverflowError):
                    # A partial last line must not make the rest unreadable.
                    continue


def save_samples(entries):
    by_month = defaultdict(list)
    for entry in entries:
        month = datetime.fromtimestamp(entry["time"]).strftime("%Y-%m")
        by_month[month].append(json.dumps(entry, separators=(",", ":"), allow_nan=False))
    if not by_month:
        return
    HISTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    for month, lines in by_month.items():
        path = HISTORY / f"{month}.jsonl"
        fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a+b") as data:
            # Start on a fresh line if an earlier write was cut short.
            if data.seek(0, os.SEEK_END):
                data.seek(-1, os.SEEK_END)
                if data.read(1) != b"\n":
                    data.write(b"\n")
            data.write(("\n".join(lines) + "\n").encode())


def observation(account):
    windows = [{"name": w["name"], "used": w["used"], "resets_at": w.get("resets_at")}
               for w in account["windows"]]
    return {"time": account["checked"], "id": account["id"], "windows": windows, "source": "live"}


def local_time(stamp):
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def group_key(stamp, period):
    local = datetime.fromtimestamp(stamp).astimezone()
    if period == "hour":
        return local.strftime("%Y-%m-%d %H:00%z")
    if period == "day":
        return local.strftime("%Y-%m-%d")
    return "range"


def trend(series, args):
    if not series:
        print("No readings for that range and account.", file=sys.stderr)
        return
    start = datetime.fromtimestamp(args.start)
    stop = datetime.fromtimestamp(args.stop)
    label = max(len(account) for account, _ in series)
    limits = max(len(window) for _, window in series)
    width = min(80, max(8, shutil.get_terminal_size().columns - label - limits - 26))
    cells = width
    scale = "fit to range"
    if args.by in ("day", "hour"):
        # Align daily readings to local dates even across a clock change.
        if args.by == "day":
            def bucket(stamp):
                return (datetime.fromtimestamp(stamp).date() - start.date()).days
        else:
            origin = start.replace(minute=0, second=0, microsecond=0).timestamp()

            def bucket(stamp):
                return int((stamp - origin) // 3600)

        count = 1 + bucket(args.stop - 0.000001)
        step = math.ceil(count / width)
        cells = math.ceil(count / step)
        scale = f"{step} {args.by}{'s' if step > 1 else ''} per mark"
    print(f"{start:%Y-%m-%d %H:%M} → {stop:%Y-%m-%d %H:%M}  ·  quota left  ·  {scale}")
    for (account, window), points in sorted(series.items()):
        bins = ["·"] * cells
        points = sorted(points, key=lambda p: p[0])
        for stamp, left, _, _ in points:
            if args.by in ("day", "hour"):
                position = bucket(stamp) // step
            else:
                position = int((stamp - args.start) * width / (args.stop - args.start))
            bins[min(cells - 1, max(0, position))] = "▁▂▃▄▅▆▇█"[min(7, max(0, round(left * 7 / 100)))]
        stamp, left = points[-1][:2]
        last = datetime.fromtimestamp(stamp)
        print(f"{account:<{label}}  {window:<{limits}}  {''.join(bins)} {left:>3.0f}%  {last:%Y-%m-%d %H:%M}")
    print("▁ 0%   █ 100%   · no reading   Last observation and local time at right.")


def history(args):
    series = defaultdict(list)
    for entry in samples(args.start, args.stop):
        stamp = entry["time"]
        if not (args.start <= stamp < args.stop and matches(args, entry["id"])):
            continue
        for w in entry["windows"]:
            if args.window and args.window.casefold() not in w["name"].casefold():
                continue
            series[entry["id"], w["name"]].append(
                (stamp, 100 - w["used"], w.get("resets_at"), entry["source"]))
    if args.chart:
        return trend(series, args)
    rows = []
    for (account, name), points in sorted(series.items()):
        groups = {}
        prev = None
        for stamp, left, reset, source in sorted(points, key=lambda point: point[0]):
            if args.by == "sample":
                rows.append(dict(time=local_time(stamp), account=account, window=name,
                                 left=left, used=100 - left, resets_at=reset, source=source))
                continue
            period = group_key(stamp, args.by)
            if period not in groups:
                groups[period] = dict(period=period, account=account, window=name, first=left,
                                      last=left, low=left, spent=0, refilled=0, samples=0)
            row = groups[period]
            row["last"] = left
            row["low"] = min(left, row["low"])
            row["samples"] += 1
            if args.by == "range":
                row["last_seen"] = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
            if prev is not None:
                row["spent"] += max(0, prev - left)
                row["refilled"] += max(0, left - prev)
            prev = left
        rows.extend(groups.values())
    if args.by == "sample":
        rows.sort(key=lambda row: datetime.fromisoformat(row["time"]).timestamp())
    else:
        rows.sort(key=lambda row: row["period"])
    report(rows, args, "First, last and low show % left. Spent and refilled count observed changes in percentage points.")


# --------------------------------------------------------------------------
# Token estimates from local session logs

def session_files(account):
    if account.provider == "codex":
        roots = [account.home / "sessions", account.home / "archived_sessions"]
    else:
        roots = [account.home / "projects"]
    for root in roots:
        for pattern in ("*.jsonl", "*.jsonl.zst"):  # Codex compresses old sessions
            for path in root.rglob(pattern):
                if not path.is_symlink() and path.is_file():
                    yield path


@contextmanager
def open_log(path):
    """Open a session log for reading lines. Raises OSError if it cannot be decompressed."""
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        with subprocess.Popen(["zstd", "-dcq", "--", str(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as process:
            yield process.stdout
        if process.returncode:
            raise OSError(f"cannot decompress {path}") from None
        return
    try:
        with zstd.open(path, "rb") as stream:
            yield stream
    except (EOFError, zstd.ZstdError) as exc:
        raise OSError(f"cannot decompress {path}: {exc}") from exc


def token_events(stream, is_codex):
    """Yield just (key, time, model, input including cache, cache reads, cache writes, output)."""
    model, previous = "unknown", None
    for line in stream:
        if is_codex:
            if b'"token_count"' not in line and b'"turn_context"' not in line:
                continue
        elif b'"usage"' not in line or b'"assistant"' not in line:
            continue
        try:
            event = json.loads(line)
            kind = event["type"]
            # Python 3.10 cannot parse a trailing Z.
            stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
            if is_codex:
                payload = event["payload"]
                if kind == "turn_context":
                    model = payload.get("model") or "unknown"
                    continue
                if kind != "event_msg" or payload.get("type") != "token_count":
                    continue
                info = payload["info"]
                count = info["total_token_usage"]["total_tokens"]
                if not isinstance(count, int) or count <= 0 or count == previous:
                    continue
                previous = count
                key = (stamp, count)
                # The last call only. Cumulative counters may include a parent
                # thread. Input includes cache reads, output includes reasoning.
                use = info["last_token_usage"]
                cached = use.get("cached_input_tokens", 0)
                written = use.get("cache_write_input_tokens") or 0
                inputs = use["input_tokens"]
            else:
                if kind != "assistant":
                    continue
                msg = event["message"]
                model = msg.get("model") or "unknown"
                if model == "<synthetic>" or not msg.get("id"):
                    continue
                request = event.get("requestId")
                if not isinstance(msg["id"], str) or (request is not None and not isinstance(request, str)):
                    continue
                key = (msg["id"], request)
                use = msg["usage"]
                cached = use.get("cache_read_input_tokens", 0)
                written = use.get("cache_creation_input_tokens", 0)
                inputs = use["input_tokens"] + cached + written
            output = use["output_tokens"]
            if not all(isinstance(v, int) and v >= 0 for v in (cached, written, inputs, output)):
                continue
            if cached > inputs or not isinstance(model, str):
                continue
            yield key, stamp, model, inputs, cached, written, output
        except (AttributeError, TypeError, KeyError, ValueError, OverflowError):
            # Incomplete writes and older logs without usage fields.
            continue


def tokens(args):
    rows = {}
    pattern = args.model.casefold()
    for account in ACCOUNTS:
        if not matches(args, account.id):
            continue
        calls = {}
        for path in session_files(account):
            try:
                if path.stat().st_mtime < args.start:
                    continue
                with open_log(path) as stream:
                    for key, stamp, model, inputs, cached, _, output in token_events(stream, account.provider == "codex"):
                        if args.start <= stamp < args.stop:
                            calls[key] = stamp, model, inputs, cached, output
            except OSError:
                continue
        for stamp, model, inputs, cached, output in calls.values():
            if pattern and pattern not in model.casefold():
                continue
            if args.by == "model":
                group = re.sub(r"[^A-Za-z0-9_./:+@-]", "_", model)
                if not group[:1].isalnum():
                    group = "_" + group
            else:
                group = group_key(stamp, args.by)
            row = rows.setdefault((account.id, group), dict(account=account.id, group=group, calls=0,
                                  input=0, cached=0, output=0, total=0))
            row["calls"] += 1
            row["input"] += inputs
            row["cached"] += cached
            row["output"] += output
            row["total"] += inputs + output
    note = "Local log estimates by profile. Input includes cached reads. Total counts input and output once."
    if args.details:
        for row in rows.values():
            row["uncached"] = row["input"] - row["cached"]
            row["cache_pct"] = None
            if row["input"]:
                row["cache_pct"] = round(100 * row["cached"] / row["input"], 2)
        note += " Cache percentage is the share of input tokens read from cache."
    report([rows[key] for key in sorted(rows)], args, note)


# --------------------------------------------------------------------------
# Stats: a visual summary of token use. Counts are copied from the session logs
# into a small database, so only new or changed logs are read again and totals
# outlive the logs that Claude Code deletes after a while.

RANGES = {"all": ("All time", None), "7d": ("Last 7 days", 7), "30d": ("Last 30 days", 30)}
VIEWS = ("overview", "models")
PARTS = ("input", "cache_read", "cache_write", "output", "unsplit")
SERIES = ("338ced", "e76624", "00a888", "d28e05", "e24d8b", "0aac23", "9887ef", "eb6263")
OTHER = "808080"
ACCENT = SERIES[0]
POOL_BYTES = 64 << 20  # read logs in parallel above this much data
SCAN_SECONDS = 86400  # how often a plain ai-usage run copies token counts


def short_id(*parts):
    """Hash a log identifier to a signed 64-bit integer, which SQLite stores compactly."""
    digest = hashlib.blake2b(json.dumps(parts).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def log_session(account, path):
    """The session a Claude log belongs to. Subagent logs sit in a folder named after it."""
    if account.provider == "codex":
        return None  # named in the log's first line
    return path.relative_to(account.home / "projects").parts[1:2][0].removesuffix(".jsonl")


def scan_log(job):
    """Read one log. Returns database rows, or None if it could not be read."""
    account, path, session = job
    is_codex = account.provider == "codex"
    calls = {}
    try:
        with open_log(path) as stream:
            if is_codex:
                session = path.name
                try:
                    meta = json.loads(next(stream, b""))["payload"]
                    session = meta.get("session_id") or meta.get("id") or session
                except (AttributeError, KeyError, TypeError, ValueError):
                    pass
            for key, stamp, model, inputs, cached, written, output in token_events(stream, is_codex):
                calls[short_id(*key)] = (stamp, model, max(0, inputs - cached - written), cached, written, output)
    except OSError:
        return None
    session = short_id(session)
    return [(account.id, key, session, *call) for key, call in calls.items()]


def store_path():
    return HISTORY / "tokens.sqlite"


def open_store():
    HISTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = store_path()
    os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
    db = sqlite3.connect(path, timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS logs (
            account TEXT, path TEXT, size INTEGER, modified INTEGER, PRIMARY KEY (account, path)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS calls (
            account TEXT, id INTEGER, session INTEGER, time REAL, model TEXT,
            input INTEGER, cache_read INTEGER, cache_write INTEGER, output INTEGER,
            PRIMARY KEY (account, id)) WITHOUT ROWID;""")
    return db


def scan_logs(db, progress=None):
    """Bring the database up to date with the logs. Returns how many could not be read."""
    seen = {(a, p): (s, m) for a, p, s, m in db.execute("SELECT account, path, size, modified FROM logs")}
    found = []
    for account in ACCOUNTS:
        for path in session_files(account):
            try:
                info = path.stat()
            except OSError:
                continue
            state = info.st_size, info.st_mtime_ns
            if seen.get((account.id, str(path))) != state:
                found.append((state, (account, path, log_session(account, path))))
    # Oldest first, so a call copied into a resumed session stays with the original.
    found.sort(key=lambda item: item[0][1])
    jobs = [job for _, job in found]
    pool = None
    if sum(state[0] for state, _ in found) > POOL_BYTES:
        pool = ProcessPoolExecutor(min(8, os.cpu_count() or 1))
    failed = 0
    try:
        results = pool.map(scan_log, jobs, chunksize=4) if pool else map(scan_log, jobs)
        for done, ((state, (account, path, _)), rows) in enumerate(zip(found, results), 1):
            if rows is None:
                failed += 1
            else:
                # Claude logs a streaming message several times: keep the most complete one.
                db.executemany("""
                    INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (account, id) DO UPDATE SET time=excluded.time, model=excluded.model, input=excluded.input,
                        cache_read=excluded.cache_read, cache_write=excluded.cache_write, output=excluded.output
                    WHERE excluded.output >= output""", rows)
                db.execute("REPLACE INTO logs VALUES (?, ?, ?, ?)", (account.id, str(path), *state))
            if done % 200 == 0:
                db.commit()
            if progress:
                progress(done, len(jobs))
        db.commit()
    except BrokenExecutor as exc:  # e.g. killed when memory ran out
        raise OSError(f"reading session logs stopped early: {exc}") from exc
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
    os.utime(store_path())  # when the logs were last read, for save_tokens_daily()
    return failed


def save_tokens_daily():
    """Copy token counts at most once a day, so they are kept even if nobody opens stats."""
    try:
        if 0 <= time.time() - store_path().stat().st_mtime < SCAN_SECONDS:
            return
    except FileNotFoundError:
        pass
    try:
        with closing(open_store()) as db:
            scan_logs(db)
    except (OSError, sqlite3.Error) as exc:
        print(f"Could not save token counts: {exc}", file=sys.stderr)


def model_name(raw):
    """claude-opus-5-5-20260101 -> Opus 5.5. Other names only lose unprintable characters."""
    name = re.sub(r"[^A-Za-z0-9_./:+@-]", "_", raw)
    match = re.fullmatch(r"claude-([a-z]+)-(\d{1,2}(?:-\d{1,2})?)(?:-\d{8})?", name)
    return f"{match[1].title()} {match[2].replace('-', '.')}" if match else name


class Usage:
    """Token use of one account, by local day and model. Each count is a list ordered like PARTS."""

    def __init__(self):
        self.days = defaultdict(lambda: defaultdict(lambda: [0] * len(PARTS)))
        self.active = set()
        self.sessions = defaultdict(dict)  # session -> {day: (first, last)}
        self.lifetime = {}  # model -> counts, where Claude's own totals go back further
        self.extra_sessions = 0
        self.longest = 0

    def add_claude_cache(self, path):
        """Fill in days whose logs are gone from the totals Claude Code keeps for its own /stats."""
        try:
            cache = json.loads(path.read_text())
            counted = date.fromisoformat(cache["lastComputedDate"])
            daily = [(date.fromisoformat(d["date"]), d["tokensByModel"]) for d in cache["dailyModelTokens"]]
            active = {date.fromisoformat(d["date"]) for d in cache["dailyActivity"]}
            models = [(model_name(model), [use[k] for k in (
                "inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")] + [0])
                for model, use in cache["modelUsage"].items()]
            sessions = int(cache["totalSessions"])
            longest = (cache.get("longestSession") or {}).get("duration", 0) / 1000
            fill = []
            for day, by_model in daily:
                totals = defaultdict(int)
                for model, count in by_model.items():
                    totals[model_name(model)] += int(count)
                fill += [(day, model, count) for model, count in totals.items()]
            lifetime = defaultdict(lambda: [0] * len(PARTS))
            for model, counts in models:
                add(lifetime[model], counts)
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            return
        for day, model, count in fill:
            missing = count - sum(self.days[day][model])
            if missing > count / 100:  # smaller gaps are rounding between the two counts
                self.days[day][model][-1] += missing
        self.active |= active
        for day, by_model in self.days.items():
            if day > counted:
                for model, counts in by_model.items():
                    add(lifetime[model], counts)
        self.lifetime = lifetime
        self.longest = longest
        known = sum(min(days) <= counted for days in self.sessions.values())
        self.extra_sessions = max(0, sessions - known)


def add(total, counts):
    for i, count in enumerate(counts):
        total[i] += count


def load_usage(db):
    usage = {account.id: Usage() for account in ACCOUNTS}
    day = "date(time, 'unixepoch', 'localtime')"
    for account, when_, model, *counts in db.execute(f"""
            SELECT account, {day}, model, sum(input), sum(cache_read), sum(cache_write), sum(output)
            FROM calls GROUP BY 1, 2, 3"""):
        if account in usage:
            add(usage[account].days[date.fromisoformat(when_)][model_name(model)], counts)
    for account, session, when_, first, last in db.execute(
            f"SELECT account, session, {day}, min(time), max(time) FROM calls GROUP BY 1, 2, 3"):
        if account in usage:
            usage[account].sessions[session][date.fromisoformat(when_)] = first, last
    for account in ACCOUNTS:
        item = usage[account.id]
        if account.provider == "claude":
            item.add_claude_cache(account.home / "stats-cache.json")
        item.active |= {d for d, models in item.days.items() if any(map(sum, models.values()))}
    return usage


def streaks(active, today):
    """(longest, current) runs of consecutive days. Today may still be unused."""
    longest = run_length = 0
    previous = None
    for day in sorted(active):
        run_length = run_length + 1 if previous and (day - previous).days == 1 else 1
        longest = max(longest, run_length)
        previous = day
    current = run_length if previous and (today - previous).days <= 1 else 0
    return longest, current


def summarize(usages, span, today):
    """Totals for some accounts over one of RANGES."""
    length = RANGES[span][1]
    active = set().union(*(u.active for u in usages))
    first = today - timedelta(days=length - 1) if length else min(active, default=today)
    days = defaultdict(lambda: defaultdict(int))
    models = defaultdict(lambda: [0] * len(PARTS))
    sessions = longest = 0
    for usage in usages:
        in_days = defaultdict(lambda: [0] * len(PARTS))
        for day, by_model in usage.days.items():
            if first <= day <= today:
                for model, counts in by_model.items():
                    days[day][model] += sum(counts)
                    add(in_days[model], counts)
        for model in in_days.keys() | (set() if length else usage.lifetime.keys()):
            counts = in_days[model]
            lifetime = usage.lifetime.get(model)
            # Claude's own totals have the full breakdown, so prefer them unless they lag the logs.
            if not length and lifetime and sum(lifetime) >= 0.99 * sum(counts):
                counts = lifetime
            add(models[model], counts)
        for by_day in usage.sessions.values():
            times = [t for day, t in by_day.items() if first <= day <= today]
            if times:
                sessions += 1
                longest = max(longest, max(t[1] for t in times) - min(t[0] for t in times))
        if not length:
            sessions += usage.extra_sessions
            longest = max(longest, usage.longest)
    models = {m: c for m, c in sorted(models.items(), key=lambda item: -sum(item[1])) if sum(c)}
    totals = [sum(column) for column in zip(*models.values())] or [0] * len(PARTS)
    longest_streak, current_streak = streaks(active, today)
    by_day = {day: sum(by_model.values()) for day, by_model in days.items()}
    return {
        "first": first, "last": today, "days": days, "models": models, "totals": totals,
        "sessions": sessions, "longest_session": longest,
        "active_days": sum(first <= day <= today for day in active), "span_days": (today - first).days + 1,
        "top_day": max(by_day, key=by_day.get) if any(by_day.values()) else None,
        "longest_streak": longest_streak, "current_streak": current_streak,
    }


def compact(count):
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if count >= size * 0.99995:
            return f"{count / size:.1f}{unit}"
    return f"{count:.0f}"


def duration_text(seconds):
    minutes = int(seconds // 60)
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    return " ".join(f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "m")) if n) or "0m"


def day_text(day):
    return f"{day:%b} {day.day}"


class Ink:
    """Terminal styling that turns into plain text when colour is off."""

    def __init__(self, colour_on, true_colour=False):
        self.on, self.true_colour = colour_on, true_colour

    def code(self, hexcol, base):
        rgb = [int(hexcol[i:i + 2], 16) for i in (0, 2, 4)]
        if self.true_colour:
            return f"{base};2;{rgb[0]};{rgb[1]};{rgb[2]}"
        r, g, b = (round(v / 255 * 5) for v in rgb)
        return f"{base};5;{16 + 36 * r + 6 * g + b}"

    def __call__(self, text, fg=None, bg=None, bold=False, dim=False, reverse=False):
        codes = [c for c, wanted in (("1", bold), ("2", dim), ("7", reverse)) if wanted]
        codes += [self.code(col, base) for col, base in ((fg, 38), (bg, 48)) if col]
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m" if self.on and codes and text else text


def pad(text, width):
    return text + " " * max(0, width - len(re.sub(r"\x1b\[[\d;]*m", "", text)))


def heatmap(usages, today, width, ink):
    """A year of days, one column per week. Shades are quartiles, so one huge day does not hide the rest."""
    totals = defaultdict(int)
    for usage in usages:
        for day in usage.active:
            totals[day] += sum(map(sum, usage.days[day].values())) if day in usage.days else 0
    cell = 2 if width >= 5 + 53 * 2 else 1
    weeks = max(1, min(53, (width - 5) // cell))
    start = today - timedelta(days=(today.weekday() + 1) % 7 + 7 * (weeks - 1))  # a Sunday
    ranked = sorted(count for day, count in totals.items() if start <= day <= today and count)
    limits = [ranked[len(ranked) * q // 4] for q in (1, 2, 3)] if ranked else []

    months = [" "] * (weeks * cell + 3)
    free = 0
    for week in range(weeks):
        starts = [d for d in (start + timedelta(days=7 * week + i) for i in range(7)) if d.day == 1]
        if starts and starts[0] <= today and week * cell >= free:
            months[week * cell:week * cell + 3] = f"{starts[0]:%b}"
            free = week * cell + 4
    lines = ["     " + "".join(months).rstrip()]
    for row in range(7):
        cells = []
        for week in range(weeks):
            day = start + timedelta(days=7 * week + row)
            if day > today:
                break
            if day in totals:
                cells.append(ink("░▒▓█"[sum(totals[day] >= limit for limit in limits)] * cell, fg=ACCENT))
            else:
                cells.append(ink("·".ljust(cell), dim=True))
        lines.append(f"{('', 'Mon', '', 'Wed', '', 'Fri', '')[row]:<5}" + "".join(cells))
    shades = " ".join(ink(shade * cell, fg=ACCENT) for shade in "░▒▓█")
    return lines + ["", f"     Less {shades} More"]


def nice_ceiling(value):
    size = 10 ** math.floor(math.log10(value))
    return next(step * size for step in (1, 1.5, 2, 3, 4, 5, 6, 8, 10) if step * size >= value * 0.999999)


def token_chart(summary, colours, width, ink, height=10):
    """Stacked columns of tokens over time, one colour per model."""
    plot = max(10, min(width, 130) - 9)
    count = summary["span_days"]
    step = math.ceil(count / plot)
    # Bins end today, so only the oldest one can be short.
    bins = [defaultdict(int) for _ in range(math.ceil(count / step))]
    for day, by_model in summary["days"].items():
        position = len(bins) - 1 - (summary["last"] - day).days // step
        for model, tokens_ in by_model.items():
            bins[position][colours.get(model, OTHER) if ink.on else OTHER] += tokens_
    peak = max((sum(b.values()) for b in bins), default=0)
    title = ink("Tokens per day" if step == 1 else f"Tokens per {step} days", bold=True)
    if not peak:
        return [title, "", ink("No tokens recorded in this range.", dim=True)]
    top = nice_ceiling(peak)
    slot = min(8, plot // len(bins))
    bar = slot - 1 if slot > 2 else slot
    order = [c for c in (*SERIES, OTHER) if any(b.get(c) for b in bins)]
    grid = [[" " * slot] * len(bins) for _ in range(height)]
    for x, amounts in enumerate(bins):
        # Colour of each eighth of a row, bottom to top.
        eighths, total = [], 0
        for col in order:
            total += amounts.get(col, 0)
            eighths += [col] * (round(total / top * height * 8) - len(eighths))
        if total and not eighths:
            eighths = [max(amounts, key=amounts.get)]
        for y in range(math.ceil(len(eighths) / 8)):
            part = eighths[y * 8:y * 8 + 8]
            lower = part[0]
            filled = part.count(lower)
            rest = part[filled:]
            if rest and len(part) < 8:  # a cell holds two colours, so the tip takes the main one
                lower, filled, rest = max(part, key=part.count), len(part), []
            glyph = "▁▂▃▄▅▆▇█"[filled - 1] * bar
            text = ink(glyph, fg=lower, bg=max(rest, key=rest.count) if rest else None)
            grid[y][x] = pad(text, slot)
    lines = [title, f"{compact(top):>7} ┐"]
    for y in reversed(range(height)):
        label = compact(top / 2) if y == height // 2 else ""
        lines.append(f"{label:>7} {'┤' if label else '│'}" + "".join(grid[y]).rstrip())
    lines.append(f"{'0':>7} └" + "─" * (slot * len(bins)))
    axis, free = "", 0
    for x in range(len(bins)):
        day = max(summary["first"], summary["last"] - timedelta(days=(len(bins) - x) * step - 1))
        label = day_text(day)
        if x * slot >= free and x * slot + len(label) <= max(slot * len(bins), len(label)):
            axis = axis.ljust(x * slot) + label
            free = x * slot + max(12, len(label) + 2)
    return lines + [ink(" " * 9 + axis, dim=True)]


def share(part, whole):
    percent = 100 * part / whole if whole else 0
    return "<0.1%" if 0 < percent < 0.1 else f"{percent:.1f}%" if percent < 1 else f"{percent:.0f}%"


def split_text(counts):
    names = ("Input", "Cache read", "Cache write", "Output", "No breakdown")
    return " · ".join(f"{name} {compact(n)}" for name, n in zip(names, counts) if n or name != "No breakdown")


class Dashboard:
    def __init__(self, usage, ink, view="overview", account=None, span="all"):
        self.ink, self.view, self.account, self.span = ink, view, account, span
        self.scroll = 0
        self.message = ""
        self.set_usage(usage)

    def set_usage(self, usage):
        self.usage = usage
        self.accounts = [a for a in ACCOUNTS if usage[a.id].active or a.id == self.account]
        # Colours follow the model over every account and range, so switching never repaints it.
        # Models in use lately come first. Those past the last colour share a gray.
        ranked = [model for span in ("30d", "all") for model in summarize(list(usage.values()), span, date.today())["models"]]
        self.colours = dict(zip(dict.fromkeys(ranked), SERIES))

    def selected(self):
        return [self.usage[a.id] for a in self.accounts if self.account in (None, a.id)]

    def choices(self, options, current):
        ink = self.ink
        return ink(" · ", dim=True).join(
            ink(text, fg=ACCENT, bold=True) if key == current and ink.on
            else f"[{text}]" if key == current else ink(text, dim=True) for key, text in options)

    def header(self):
        ink = self.ink
        tabs = [ink(f" {v.title()} ", bold=True, reverse=True) if v == self.view and ink.on
                else f"[{v.title()}]" if v == self.view else f" {v.title()} " for v in VIEWS]
        lines = [" ".join(tabs), ""]
        if len(self.accounts) > 1:
            lines.append(self.choices([(None, "All accounts")] + [(a.id, a.label) for a in self.accounts], self.account))
        return lines + [self.choices([(key, name) for key, (name, _) in RANGES.items()], self.span), ""]

    def body(self, width, today):
        usages = self.selected()
        summary = summarize(usages, self.span, today)
        return (self.models if self.view == "models" else self.overview)(usages, summary, width, today)

    def overview(self, usages, s, width, today):
        ink = self.ink
        total = sum(s["totals"])

        def fact(name, value, rest=""):
            return f"{name}: {ink(value, fg=ACCENT, bold=True)}{rest}"

        def days(count):
            return " day" if count == 1 else " days"

        facts = [
            fact("Favorite model", next(iter(s["models"]), "–")), fact("Total tokens", compact(total)),
            fact("Sessions", f"{s['sessions']:,}"), fact("Longest session", duration_text(s["longest_session"])),
            fact("Active days", str(s["active_days"]), f"/{s['span_days']}"),
            fact("Longest streak", str(s["longest_streak"]), days(s["longest_streak"])),
            fact("Most active day", day_text(s["top_day"]) if s["top_day"] else "–"),
            fact("Current streak", str(s["current_streak"]), days(s["current_streak"])),
        ]
        lines = heatmap(usages, today, width, ink) + [""]
        lines += [pad(left, 36) + right for left, right in zip(facts[::2], facts[1::2])]
        lines += ["", ink(split_text(s["totals"]), dim=True)]
        if self.account is None and len(self.accounts) > 1 and total:
            lines += ["", ink("By account", bold=True)]
            label = max(len(a.label) for a in self.accounts)
            for account in self.accounts:
                part = sum(summarize([self.usage[account.id]], self.span, today)["totals"])
                filled = "█" * round(24 * part / total) or ("▏" if part else "")
                lines.append(f"{account.label:<{label}}  {pad(ink(filled, fg=ACCENT), 24)} "
                             f"{compact(part):>7}  {share(part, total):>5}")
        return lines

    def models(self, usages, s, width, today):
        ink = self.ink
        total = sum(s["totals"])
        lines = token_chart(s, self.colours, width, ink) + [""]
        if ink.on and any(model not in self.colours for model in s["models"]):
            lines += [f"{ink('●', fg=OTHER)} {ink('Gray is every other model combined', dim=True)}", ""]
        blocks = []
        for model, counts in s["models"].items():
            text = split_text(counts).split(" · ")
            blocks.append([
                f"{ink('●', fg=self.colours.get(model, OTHER))} {ink(model, bold=True)} "
                f"{compact(sum(counts))} ({share(sum(counts), total)})",
                ink("  " + " · ".join([text[0], *text[3:]]), dim=True),
                ink("  " + " · ".join(text[1:3]), dim=True), ""])
        columns = 2 if width >= 108 else 1
        for i in range(0, len(blocks), columns):
            lines += ["".join(pad(cell, 55) for cell in row).rstrip() for row in zip(*(
                blocks[i:i + columns] + [[""] * 4] * (columns - len(blocks[i:i + columns]))))]
        return lines[:-1] if blocks else lines

    def frame(self, width, height, today):
        """The visible lines. The body scrolls between a fixed header and footer."""
        header, body = self.header(), self.body(width, today)
        room = max(1, height - len(header) - 2)
        self.scroll = max(0, min(self.scroll, len(body) - room))
        keys = "←/→ view · r dates · R refresh · q close"
        if len(self.accounts) > 1:
            keys = keys.replace("r dates", "a account · r dates")
        if len(body) > room:
            keys = "↑/↓ scroll · " + keys
        shown = body[self.scroll:self.scroll + room]
        return (header + shown + ["", self.ink(self.message or keys, dim=True)])[:height]

    def press(self, key):
        """Apply a key. Returns "quit", "refresh" or None."""
        if key in ("q", "esc"):
            return "quit"
        if key == "R":
            return "refresh"
        if key in ("left", "right", "\t", "h", "l"):
            step = -1 if key in ("left", "h") else 1
            self.view = VIEWS[(VIEWS.index(self.view) + step) % len(VIEWS)]
            self.scroll = 0
        elif key == "a" and len(self.accounts) > 1:
            ids = [None] + [a.id for a in self.accounts]
            self.account = ids[(ids.index(self.account) + 1) % len(ids)]
        elif key == "r":
            spans = list(RANGES)
            self.span = spans[(spans.index(self.span) + 1) % len(spans)]
        else:
            self.scroll += {"up": -1, "k": -1, "down": 1, "j": 1, "pgup": -10, "pgdn": 10}.get(key, 0)
        return None


def parse_keys(data):
    named = {b"A": "up", b"B": "down", b"C": "right", b"D": "left", b"5~": "pgup", b"6~": "pgdn"}
    for match in re.finditer(rb"\x1b[\[O]([0-9;]*[A-Za-z~])|([\x00-\xff])", data):
        if match[1]:
            yield named.get(match[1], "")
        else:
            yield "esc" if match[2] == b"\x1b" else match[2].decode("latin-1")


def interact(dashboard, refresh):
    """Full-screen loop. Always gives the terminal back as it was."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def draw():
        size = shutil.get_terminal_size()
        lines = dashboard.frame(size.columns, size.lines, date.today())
        # Lines past the edge are cut, not wrapped (?7l is set below).
        sys.stdout.write("\x1b[H" + "\r\n".join(line + "\x1b[K" for line in lines) + "\x1b[J")
        sys.stdout.flush()
        return size

    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
        size = draw()
        while True:
            if not select.select([fd], [], [], 0.25)[0]:
                if shutil.get_terminal_size() != size:
                    size = draw()
                continue
            data = os.read(fd, 1024)
            if not data:
                return
            if data == b"\x1b" and select.select([fd], [], [], 0.05)[0]:
                data += os.read(fd, 1024)  # an arrow key that arrived in two parts, not Esc
            for key in parse_keys(data):
                action = dashboard.press(key)
                if action == "quit":
                    return
                if action == "refresh":
                    dashboard.message = "Reading session logs…"
                    draw()
                    dashboard.set_usage(refresh())
                    dashboard.message = ""
            size = draw()
    except KeyboardInterrupt:
        return
    finally:
        sys.stdout.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def stats(args):
    on_terminal = sys.stdout.isatty()

    def progress(done, total):
        if sys.stderr.isatty() and total > 20 and (done % 20 == 0 or done == total):
            sys.stderr.write(f"\rReading session logs {done:,}/{total:,}" + ("\r\x1b[K" if done == total else ""))
            sys.stderr.flush()

    with closing(open_store()) as db:
        failed = scan_logs(db, progress)
        usage = load_usage(db)
        if failed:
            print(f"Skipped {failed} unreadable session logs. Compressed Codex logs need Python 3.14 or the zstd command.",
                  file=sys.stderr)
        if args.json:
            chosen = [usage[a.id] for a in ACCOUNTS if matches(args, a.id)]
            s = summarize(chosen, args.range, date.today())
            s["days"] = {str(day): dict(models) for day, models in sorted(s["days"].items())}
            s["models"] = {model: dict(zip(PARTS, counts)) for model, counts in s["models"].items()}
            s["totals"] = dict(zip(PARTS, s["totals"]))
            print(json.dumps(s, indent=2, default=str))
            return
        ink = Ink(on_terminal and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb",
                  os.environ.get("COLORTERM") in ("truecolor", "24bit"))
        dashboard = Dashboard(usage, ink, args.view, args.account, args.range)
        if not dashboard.selected() or not any(u.active for u in dashboard.selected()):
            print("No session logs found for that account.", file=sys.stderr)
        elif args.print or not on_terminal or not sys.stdin.isatty():
            width = shutil.get_terminal_size().columns
            print("\n".join(line.rstrip() for line in dashboard.header() + dashboard.body(width, date.today())))
        else:
            def refresh():
                scan_logs(db)
                return load_usage(db)

            interact(dashboard, refresh)


# --------------------------------------------------------------------------
# Output

def matches(args, ident):
    return args.account is None or ident == args.account


def report(rows, args, note):
    if args.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No readings for that range and account.", file=sys.stderr)
    elif args.csv:
        out = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator="\n")
        out.writeheader()
        out.writerows(rows)
    else:
        keys = list(rows[0])
        table = [keys]
        for row in rows:
            table.append([f"{x:,}" if isinstance(x, (int, float)) else str(x or "–") for x in row.values()])
        widths = [max(map(len, col)) for col in zip(*table)]
        for row in table:
            cells = []
            for text, width, key in zip(row, widths, keys):
                if isinstance(rows[0][key], (int, float)):
                    cells.append(text.rjust(width))
                else:
                    cells.append(text.ljust(width))
            print("  ".join(cells).rstrip())
        if args.by != "sample":
            print("\n" + note)


def when(iso, now):
    if not iso:
        return "no reset scheduled"
    try:
        target = datetime.fromisoformat(iso).astimezone()
    except (ValueError, TypeError):
        return str(iso)
    remaining = target.timestamp() - now
    minutes = math.ceil(abs(remaining) / 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    delta = " ".join(parts)
    relative = f"in {delta}" if remaining > 0 else f"{delta} ago"
    return f"{target:%a %b %d %H:%M %Z} ({relative})"


def status(args, keyboard):
    if args.cached:
        if not CACHE.exists():
            sys.exit("No cache yet. Run ai-usage status to fetch usage.")
        accounts = json.loads(CACHE.read_text())["accounts"]
    else:
        accounts = fetch()
    active = [a for a in accounts if matches(args, a["id"])]
    if args.json:
        for a in active:
            for item in [a, *a.get("windows", [])]:
                if "used" in item:
                    item["left"] = 100 - item["used"]
        print(json.dumps(active, indent=2))
        return
    if not active:
        sys.exit("No matching accounts. Check the profile or sign in with its CLI.")
    now = time.time()
    for a in active:
        if "used" not in a:
            print(f"{a['label']}: {a.get('error') or 'unavailable'}")
            continue
        wins = ", ".join(f"{w['name']} {100 - w['used']:.0f}%" for w in a["windows"])
        err = f"  ({a['error']}, showing last value)" if a["error"] else ""
        left = 100 - a["used"]
        if args.details:
            plan = a.get("plan") or "unknown plan"
            print(f"{a['label']}  {left:.0f}% left  ·  {plan}{err}")
            if a.get("checked"):
                print(f"  Checked {when(local_time(a['checked']), now)}")
            for w in a["windows"]:
                print(f"  {w['name']:<16} {100 - w['used']:>3.0f}% left  {w['used']:>3.0f}% used  ·  {when(w['resets_at'], now)}")
            if a.get("next_try", 0) > now:
                print(f"  Retry {when(local_time(a['next_try']), now)}")
        else:
            print(f"{a['label']}: {left:.0f}% left [{wins}]{err}")
        for r in a.get("resets") or []:
            expiry = r.get("expires_at")
            if args.details and expiry:
                expiry = when(expiry, now)
            print(f"  free reset x{r.get('left', 1)}: {r['title']}, expires {expiry}"
                  + ("" if r.get("usable_now") else " (not usable right now)"))
        if keyboard and KEYBOARD and a["id"] == KEYBOARD["account"] and not a["error"]:
            paint(left)


def interval(args, parser):
    try:
        stop = time.time()
        if args.until:
            stop = (datetime.strptime(args.until, "%Y-%m-%d") + timedelta(days=1)).timestamp()
        duration = re.fullmatch(r"([1-9]\d*)([mhdw])", args.since)
        if duration:
            scale = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
            start = stop - int(duration[1]) * scale[duration[2]]
        else:
            start = datetime.strptime(args.since, "%Y-%m-%d").timestamp()
        if start >= stop or start < 0:
            raise ValueError
        args.start, args.stop = start, stop
    except (ValueError, OverflowError, OSError):
        parser.error("Use --since 30m, 24h, 7d, 4w or YYYY-MM-DD, and an optional --until YYYY-MM-DD on or after it.")


# --------------------------------------------------------------------------
# Command line

def build_parser():
    parser = argparse.ArgumentParser(
        prog="ai-usage",
        allow_abbrev=False,
        description="Claude and Codex usage. With no arguments, update the cache and history, "
                    "and the keyboard light if one is configured.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples
  ai-usage status --details             limits, resets and plan in local time
  ai-usage --cached --account codex     read the last check without network access
  ai-usage history --since 24h --by hour
  ai-usage history --since 4w --chart
  ai-usage history -a claude --window week --since 4w --csv
  ai-usage tokens --since 7d --by model
  ai-usage tokens --model gpt --by hour --details
  ai-usage tokens -a codex --since 2026-12-01 --until 2026-12-07 --json
  ai-usage stats                        browse charts of token use
  ai-usage stats --view models --range 30d --print

Use COMMAND --help for all options. Status flags also work without 'status'.
Config: {CONFIG}
History: {HISTORY}
Reports never spend a reset or change the keyboard.""")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    cmds = parser.add_subparsers(dest="command", metavar="COMMAND")
    current = cmds.add_parser("status", help="check current limits without changing the keyboard")
    current.add_argument("-v", "--details", action="store_true", help="show plans, all limits and reset countdowns")
    current.add_argument("--cached", action="store_true", help="read the cache without refreshing")
    hist = cmds.add_parser("history", help="summarize saved percentages or export individual observations")
    hist.add_argument("--by", choices=["day", "hour", "range", "sample"], help="default: day for tables, range for charts")
    hist.add_argument("--window", help="part of a limit name, e.g. 5h or week")
    logs = cmds.add_parser("tokens", help="estimate token counts from local session logs on demand")
    logs.add_argument("--model", default="", help="part of a model name, ignoring case, e.g. gpt or opus")
    logs.add_argument("-v", "--details", action="store_true", help="include uncached input and percentage read from cache")
    logs.add_argument("--by", choices=["model", "day", "hour", "range"], default="model", help="default: model")
    for p in [current, hist, logs]:
        p.add_argument("-a", "--account", metavar="ID", help="only this configured account")
        fmt = p.add_mutually_exclusive_group()
        fmt.add_argument("--json", action="store_true", help="write JSON")
        if p != current:
            fmt.add_argument("--csv", action="store_true", help="write CSV")
            if p == hist:
                fmt.add_argument("--chart", action="store_true", help="plot remaining quota, using the last reading per mark")
            default = "7d" if p == hist else "24h"
            p.add_argument("--since", default=default, help=f"30m, 24h, 7d, 4w or local YYYY-MM-DD (default: {default})")
            p.add_argument("--until", help="include this local date, YYYY-MM-DD (default: now)")
    visual = cmds.add_parser("stats", help="browse token use as charts: activity, streaks and models")
    visual.add_argument("-a", "--account", metavar="ID", help="start on this configured account")
    visual.add_argument("--view", choices=VIEWS, default=VIEWS[0], help="start on this view (default: overview)")
    visual.add_argument("--range", choices=list(RANGES), default="all", help="start on this range (default: all)")
    out = visual.add_mutually_exclusive_group()
    out.add_argument("--print", action="store_true", help="print one view instead of opening the interactive screen")
    out.add_argument("--json", action="store_true", help="write JSON")
    light = cmds.add_parser("kbd", help="preview a keyboard colour without fetching usage")
    light.add_argument("left", type=float, help="percent remaining, 0 to 100")
    return parser


def main(argv=None):
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    keyboard = not argv
    if keyboard or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "status")
    args = parser.parse_args(argv)
    load_config()
    known = {a.id for a in ACCOUNTS}
    if getattr(args, "account", None) and args.account not in known:
        parser.error(f"unknown account {args.account!r} (configured: {', '.join(sorted(known))})")
    if args.command == "kbd":
        if not 0 <= args.left <= 100:
            parser.error("kbd needs a percentage from 0 to 100")
        if not KEYBOARD:
            sys.exit(f"ai-usage: no keyboard command configured in {CONFIG}")
        paint(args.left)
    elif args.command == "stats":
        stats(args)
    elif args.command == "status":
        status(args, keyboard)
        if keyboard:  # a plain run, usually from a timer
            save_tokens_daily()
    else:
        interval(args, parser)
        if args.command == "tokens":
            tokens(args)
        else:
            if args.chart and args.by == "sample":
                parser.error("--chart accepts --by range, day or hour. Use --by sample alone for individual readings.")
            if args.by is None:
                args.by = "range" if args.chart else "day"
            history(args)


def run():
    try:
        main()
    except BrokenPipeError:
        pass
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        sys.exit(f"ai-usage: {exc}")


if __name__ == "__main__":
    run()
