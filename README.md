# ai-usage

Check your Claude Code and Codex usage limits from the terminal.

`ai-usage` reads the same data Claude Code's `/usage` and Codex's `/status` show, prints it, caches it as JSON for other tools (a taskbar widget, a status bar), and keeps a local history so you can see how fast you spend your quota.

```
$ ai-usage status --details
Claude  16% left  ·  max
  Checked Sun Dec 20 10:49 -03 (1m ago)
  5h                16% left   84% used  ·  Sun Dec 20 12:00 -03 (in 1h 11m)
  weekly           100% left    0% used  ·  Wed Dec 23 23:00 -03 (in 3d 12h 11m)
Codex  91% left  ·  plus
  Checked Sun Dec 20 10:49 -03 (1m ago)
  week              91% left    9% used  ·  Sat Dec 26 19:12 -03 (in 6d 8h 23m)
```

## Install

Requires Python 3.10+ on Linux or macOS, and the `claude` and/or `codex` CLI signed in.

```sh
pipx install git+https://github.com/luisagd/ai-usage
```

Or from a clone: `pipx install .`

On Arch Linux, build the package from `packaging/arch`:

```sh
cd packaging/arch && makepkg -si
```

## Usage

| Command | What it does |
| --- | --- |
| `ai-usage` | Refresh the cache and history, and update the keyboard light if configured |
| `ai-usage status [-v]` | Fetch and print current limits (`-v` adds plans and reset countdowns) |
| `ai-usage status --cached` | Read the last cached result without touching the network |
| `ai-usage history` | Summarize saved readings (`--by day\|hour\|range\|sample`, `--chart`, `--csv`, `--json`) |
| `ai-usage tokens` | Estimate token use from local session logs (`--by model\|day\|hour`) |
| `ai-usage stats` | Browse token use as charts: a year of activity, streaks, and tokens per day by model |
| `ai-usage kbd 37` | Preview the keyboard colour for 37% left |

Most commands accept `-a ID` to pick one account, `--since 30m|24h|7d|4w|YYYY-MM-DD` and `--until YYYY-MM-DD`.

```sh
ai-usage history --since 4w --chart
ai-usage tokens --since 7d --by model
ai-usage history -a claude --window week --since 4w --csv
```

Reports never spend a free reset and never change the keyboard.

### Stats

`ai-usage stats` opens a full-screen view like Claude Code's `/stats`, across all your accounts. `←/→` switches between Overview and Models, `a` picks an account, `r` changes the dates, `↑/↓` and `PgUp/PgDn` scroll, `R` reads new logs and `q` closes it.

```sh
ai-usage stats -a codex --view models --range 30d   # start somewhere else
ai-usage stats --print                              # print a view and exit
ai-usage stats --json                               # the same numbers for scripts
```

The first run reads every session log and can take a while. Later runs only read what changed.

Claude Code deletes session logs after about 30 days, so a plain `ai-usage` run also copies new token counts once a day. With the timer below, they are kept even if you never open `stats`.

## Configuration

Optional. Without a config file, `ai-usage` checks `~/.claude` and `~/.codex`. To add profiles or a keyboard light, create `~/.config/ai-usage/config.json`:

```json
{
  "accounts": [
    { "id": "claude", "provider": "claude", "label": "Claude (work)", "short": "W", "home": "~/.claude" },
    { "id": "personal", "provider": "claude", "label": "Claude (personal)", "short": "P", "home": "~/.claude-personal" },
    { "id": "codex", "provider": "codex" }
  ],
  "keyboard": {
    "account": "claude",
    "command": ["vrgb", "set", "{hex}"]
  }
}
```

- `provider` is `claude` or `codex`. `home` is the CLI's config directory and defaults to `~/.claude` or `~/.codex`.
- `keyboard.command` runs after each refresh with `{hex}` replaced by a colour from green (100% left) through yellow to red (0%). Leave `keyboard` out to disable it.

## Run on a timer

A systemd user timer keeps the cache and history current:

```ini
# ~/.config/systemd/user/ai-usage.service
[Service]
Type=oneshot
ExecStart=%h/.local/bin/ai-usage

# ~/.config/systemd/user/ai-usage.timer
[Timer]
OnBootSec=1min
OnUnitActiveSec=3min

[Install]
WantedBy=timers.target
```

```sh
systemctl --user enable --now ai-usage.timer
```

## Files

| Path | Contents |
| --- | --- |
| `~/.cache/ai-usage.json` | Latest reading per account, for widgets and scripts |
| `~/.local/state/ai-usage/YYYY-MM.jsonl` | Append-only history of quota percentages |
| `~/.local/state/ai-usage/tokens.sqlite` | Token counts for `ai-usage stats`, kept after the CLIs delete old logs |
| `~/.config/ai-usage/config.json` | Optional configuration |

The paths follow `XDG_CACHE_HOME`, `XDG_STATE_HOME` and `XDG_CONFIG_HOME`. History holds only quota percentages and reset times. The token database holds log paths and, for each call, a time, model name, token counts and hashed ids. Neither holds credentials or conversation content.

## Notes

- It uses the OAuth tokens that Claude Code and Codex already store on your machine and sends them only to Anthropic and OpenAI.
- The usage endpoints are undocumented and can change without notice.
- When Claude's token has expired, `ai-usage` asks the `claude` CLI to renew it rather than rotating the token itself.
- After a rate-limit or sign-in error it backs off for 5 to 60 minutes and keeps showing the last good value.
- Token counts are estimates parsed from local session logs on this machine. `stats` also uses the daily totals Claude Code keeps in `stats-cache.json` for days whose logs are gone; those have no input/output split and show as "No breakdown".
- Codex compresses old session logs. Reading them needs Python 3.14 or the `zstd` command.

## Development

```sh
pip install -e ".[dev]"
ruff check .
pytest
```

## License

[MIT](LICENSE)
