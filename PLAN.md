# PLAN.md

Notes on how this tool is installed on the owner's machines.

## Fedora 44 install (since 2026-12-18)

The tool runs from its own venv, not from a clone. Deleting a clone must not
break the timer or the MCP server.

| What | Path |
|---|---|
| venv | `~/.local/share/utm-moodle-watch/venv/` |
| Commands | `~/.local/bin/utm-moodle`, `~/.local/bin/utm-moodle-mcp` (symlinks into the venv) |
| Config and token | `~/.config/utm-moodle/` |
| State (SQLite) | `~/.local/share/utm-moodle/` |
| systemd units | `~/.config/systemd/user/utm-moodle-check.{service,timer}`, schedule drop-in in `utm-moodle-check.timer.d/` |
| Claude Code MCP | `~/.claude.json` → `mcpServers.utm-moodle.command` = the venv's `utm-moodle-mcp` |

Same pattern as utmwifi-autologin, which lives in
`~/.local/share/utmwifi-autologin/`.

### Why

The first install was an editable venv inside `~/GitHub/utm-moodle-watch/.venv`.
When that folder was deleted, the timer failed with `203/EXEC` and the MCP
server broke.

### Update

```sh
~/.local/share/utm-moodle-watch/venv/bin/pip install -U git+https://github.com/dingzy53/utm-moodle-watch.git
```

The unit files point at the venv, so no reinstall of the timer is needed.

### Reinstall from scratch

```sh
python3 -m venv ~/.local/share/utm-moodle-watch/venv
~/.local/share/utm-moodle-watch/venv/bin/pip install git+https://github.com/dingzy53/utm-moodle-watch.git
ln -sf ~/.local/share/utm-moodle-watch/venv/bin/utm-moodle ~/.local/bin/utm-moodle
ln -sf ~/.local/share/utm-moodle-watch/venv/bin/utm-moodle-mcp ~/.local/bin/utm-moodle-mcp
utm-moodle schedule --install
```

`schedule --install` writes `ExecStart` from the running executable, so run it
from the venv's `utm-moodle`.

### Development

Clone anywhere and use a separate `.venv` (see README). Never point the systemd
units or the MCP config at a clone.

### Known issue

On some networks IPv6 to PyPI times out, so `pip install` can take ~10 minutes.
It still finishes.
