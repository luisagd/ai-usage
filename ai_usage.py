#!/usr/bin/env python3
"""Check Claude Code and Codex usage limits from the command line.

Reads the same endpoints Claude Code's /usage and Codex's /status use, caches
the result for other tools (a taskbar widget, a status bar), and keeps a small
local history of quota readings.

  ai-usage                 refresh the cache and history, update the keyboard light
  ai-usage status          fetch and print current limits
  ai-usage history         show saved quota readings
  ai-usage tokens          estimate token use from local session logs
  ai-usage kbd 37          preview the keyboard colour for 37% left
"""
import argparse
import colorsys
import csv
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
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
        for path in root.rglob("*.jsonl"):
            if not path.is_symlink() and path.is_file():
                yield path


def token_events(stream, is_codex):
    """Yield just (key, time, model, input including cache, cache reads, output)."""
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
            stamp = datetime.fromisoformat(event["timestamp"]).timestamp()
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
                inputs = use["input_tokens"] + cached + use.get("cache_creation_input_tokens", 0)
            output = use["output_tokens"]
            if not all(isinstance(v, int) and v >= 0 for v in (cached, inputs, output)):
                continue
            if cached > inputs or not isinstance(model, str):
                continue
            yield key, stamp, model, inputs, cached, output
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
                with path.open("rb") as stream:
                    for key, stamp, model, inputs, cached, output in token_events(stream, account.provider == "codex"):
                        if args.start <= stamp < args.stop:
                            calls[key] = stamp, model, inputs, cached, output
            except (FileNotFoundError, PermissionError):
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
    elif args.command == "status":
        status(args, keyboard)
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
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"ai-usage: {exc}")


if __name__ == "__main__":
    run()
