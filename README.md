# utm-moodle-watch

Get a Telegram message when something changes on **UTM eLearning** (Moodle), and
download course files into tidy folders. It is **read-only** and never submits
or posts anything.

- **Alerts:** new or updated files and activities, new and edited notes or
  announcements (with their Google Drive and YouTube links), new assignments,
  changed deadlines, and work due within 48 h.
- **Downloads:** files go into `~/UTM/<course>/<section>/`. Existing files are
  never overwritten.
- **Commands:** check deadlines and whether you submitted each assignment.
- **AI agents:** an optional MCP server lets Claude Code or another MCP client
  answer "what's new?", "what's due this week?" and "did I submit Lab 2?".

> Unofficial. Not affiliated with or endorsed by Universiti Teknologi Malaysia.
> It uses your own account, through Moodle's mobile-app web service. Use it in
> line with UTM's rules. It should work with other Moodle sites that have the
> mobile service enabled, but it is tested only on UTM.

## Requirements

- Python 3.11+
- Linux with systemd for automatic checks. On macOS or Windows, everything else
  works; schedule `utm-moodle check --quiet` with cron or Task Scheduler.
- A Telegram account (optional, for alerts)

## Install

```sh
pipx install git+https://github.com/dingzy53/utm-moodle-watch
# or: uv tool install git+https://github.com/dingzy53/utm-moodle-watch
```

## First-time setup (about 5 minutes)

**1. Log in and connect Telegram.** Do this in your own terminal, so your
password never passes through an AI chat:

```sh
utm-moodle setup
```

1. **Site URL:** open eLearning in your browser, pick this semester, and paste
   the address. Any page of it works, e.g. `https://elearning.utm.my/26271/my/`.
2. **Username and password:** your password is used once to get a token, then
   discarded. The token is stored in `~/.config/utm-moodle/` with mode 0600.
3. **Telegram:** in Telegram, open **@BotFather**, send `/newbot`, and paste the
   token it gives you (pasting its whole message is fine). Then send your new
   bot any message. Setup finds your chat and sends a test message.

**2. Record the baseline.** The first run sends one "watcher is on" message.
After that you're alerted only about changes.

```sh
utm-moodle check
```

**3. Turn on automatic checks.** This installs a systemd user timer. By default
it checks every 3 hours from 08:00 to 23:00.

```sh
utm-moodle schedule --install
loginctl enable-linger   # optional: keep checking while you're logged out
```

That's it. Check that everything is in order with `utm-moodle doctor`.

## Everyday use

| Command | What it does |
|---|---|
| `utm-moodle check` | check now and send any alerts |
| `utm-moodle deadlines` | what still needs doing, including overdue items |
| `utm-moodle assignments --pending` | assignments you haven't submitted (✗) |
| `utm-moodle files` | files per course and section; `--detail` lists them with ids |
| `utm-moodle download --new` | download everything new or updated |
| `utm-moodle download --course SECJ2013` | one course; or `--ids 12 15`, `--all`, `--dry-run` |
| `utm-moodle dismiss` | stop counting waiting files you won't download |
| `utm-moodle mute "Group Assignment 2" --reason "groupmate submits"` | hide an item handled elsewhere (`unmute`, `muted`) |
| `utm-moodle status` | site, courses and counts |

Run any command with `-h` for its options. Most commands accept `--json`.

### Choose when it checks

```sh
utm-moodle schedule                    # current schedule and the next checks
utm-moodle schedule --list             # presets
utm-moodle schedule class-days         # Mon–Thu 07–17 every 2 h + 21:00; Fri–Sun 09, 14, 21
utm-moodle schedule --custom "Mon..Fri 7-17/2,21; Sat,Sun 10,20"
utm-moodle schedule --reset            # back to the default
```

### Each new semester

The site address changes every semester (e.g. `/26271` is 2026/2027 Sem 1).
You'll get a Telegram warning; then run:

```sh
utm-moodle setup --moodle-only
```

### Group assignments

Some "group" assignments are set up in Moodle as individual submissions, so a
groupmate's upload still shows as ✗ for you. If someone else handles it,
`mute` it. You'll still be told if its deadline changes.

## Use with an AI agent (MCP)

Register the server. For Claude Code:

```sh
claude mcp add --scope user utm-moodle -- utm-moodle-mcp
```

For other clients, the command is `utm-moodle-mcp` and the transport is stdio.
Then ask things like "what's new?", "what's due this week?", "did I submit
Lab 2?" or "download the new SECJ2013 files". After updating this tool, restart
the client to load the new code.

The MCP tools can only read Moodle. Downloading, muting and dismissing are the
only things they change, and only on your computer.

**Make sure the agent can't get around that.** An agent with a shell could read
the token and call Moodle itself. To prevent that:

1. Run the agent in a sandbox that blocks `elearning.utm.my` from shell commands
   (Claude Code: `/sandbox`). The MCP server runs outside the sandbox and keeps
   its access.
2. Deny the agent reads of `~/.config/utm-moodle/`. For Claude Code, add these
   to `permissions.deny` in `~/.claude/settings.json`:
   `"Read(~/.config/utm-moodle/**)"`, `"Bash(*.config/utm-moodle/*)"`,
   `"Bash(*utm-moodle *)"`, `"Bash(*utm_moodle*)"`.
3. Don't give a browser tool access to eLearning. A logged-in browser can press
   Submit.

`utm-moodle doctor` reports on each of these.

## Configuration

Settings live in `~/.config/utm-moodle/config.toml`, which `setup` writes.
Optional keys:

| Key | Default | Meaning |
|---|---|---|
| `download_root` | `~/UTM` | where downloads go |
| `max_file_mb` | 200 | skip bigger files (override with `--max-mb`) |
| `due_soon_hours` | 48 | reminder window |
| `digest_hour` | unset | e.g. `7`: one morning message (overdue, today, tomorrow) instead of separate reminders |
| `overdue_days` | 30 | how far back `deadlines` and `assignments` look |
| `number_sections` | false | folders like `03 Week 3`, in Moodle's order |
| `group_hint` | false | flag "group" assignments that Moodle takes individually |
| `[course_names]` | | nicknames, e.g. `"SECJ2013-01" = "DS"` |
| `[course_folders]` | | download folder per course id |

State is kept in `~/.local/share/utm-moodle/state.db`.

## Troubleshooting

- **No alerts arriving:**
  - `systemctl --user list-timers utm-moodle-check.timer` shows the next run.
  - `journalctl --user -u utm-moodle-check` shows the logs.
- **"token no longer works" or a redirect:** run `utm-moodle setup --moodle-only`.
- **Exit codes:**

  | Code | Meaning |
  |---|---|
  | 0 | ok |
  | 1 | network or Moodle error |
  | 2 | authentication: run `setup` |
  | 3 | not configured |
  | 4 | Telegram unreachable; messages are retried next run |

- **Revoke access:** on Moodle, open Preferences → Security keys and reset the
  key. Then run `setup` again.

## Uninstall

```sh
utm-moodle schedule --uninstall
pipx uninstall utm-moodle-watch
rm -r ~/.config/utm-moodle ~/.local/share/utm-moodle   # token, settings, state
```

Downloaded files in `~/UTM` are left alone.

## Development

```sh
git clone https://github.com/dingzy53/utm-moodle-watch && cd utm-moodle-watch
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/python -m pytest -q
```

See [AGENTS.md](AGENTS.md) for the read-only rules and the code layout. Read
them before adding any Moodle call.

## License

[GPL-3.0-or-later](LICENSE).
