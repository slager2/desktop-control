# desktop-control

An MCP server and Claude Code skill that let Claude work on a Linux desktop. It takes
screenshots, clicks, types in any language, presses shortcuts, switches windows, and
finds buttons and fields through the accessibility tree (AT-SPI).

The server has no model of its own and needs no API keys. The thinking happens in Claude
Code; the server only carries out actions and takes screenshots. It is about 1,100 lines
of Python on top of `xdotool`, `xclip`, `wmctrl` and `pyatspi`.

Supported: X11 only (tested on Linux Mint / Cinnamon). Wayland is not supported.

## What Claude can do with it

| Tool | What it does |
|---|---|
| `screenshot(grid, marks, monitor)` | Screenshot 1366 px wide with the cursor marked. `marks=True` puts numbers on the buttons and fields of the active window. `grid=True` adds a grid for aiming |
| `zoom` | Shows a region at full resolution, to read small text |
| `click`, `move_mouse`, `drag`, `scroll` | Mouse actions in screenshot coordinates. The server converts them to real ones |
| `type_text` | Types any text (Cyrillic included) by pasting it through the clipboard. Afterwards the clipboard gets back what was in it before, images too. In terminals it pastes with Ctrl+Shift+V |
| `key` | Key combinations: `ctrl+l`, `alt+Tab`, `Down Down Return`. An unknown key name gives an error instead of being silently skipped |
| `ui_find`, `ui_click` | Find an element by name or role and press it through the element's own accessibility action, without aiming at pixels |
| `ui_set_text` | Write text into a field and read it back to check it |
| `read_text` | The text of a window without a screenshot |
| `list_windows`, `focus_window`, `launch` | Windows and apps: `.desktop` files, commands, links |
| `batch` | Several actions in one call. It stops at the first error |
| `doctor` | Checks that everything needed is installed |

Every action can return a screenshot right away (`look=True`). If the screen did not
change after an action, the reply says so, which makes misses easy to catch.

## Safety

- **You can take over.** If you touch the mouse or keyboard while Claude is working, it
  pauses and waits for your permission. Detection uses X idle time, so keyboard input
  counts too. Moving the mouse between Claude's replies does not trigger it.
- Password fields are refused by `ui_click` and `ui_set_text`. The skill tells Claude not to
  type passwords, card numbers or codes, not to solve captchas, and to ask before sending
  or deleting anything.
- `launch` never goes through a shell, so text from a web page cannot turn into a command.
- Screenshots and clicks are labelled read-only or destructive (MCP tool annotations), so in
  Claude Code you can allow screenshots without a prompt and keep confirmations for clicks.

## Installation

```bash
sudo apt install xdotool xclip wmctrl x11-utils libgtk-3-bin python3-pyatspi python3-venv
git clone git@github.com:slager2/desktop-control.git ~/desktop-control
~/desktop-control/install.sh
```

The script creates a venv, registers the MCP server `desktop` in Claude Code (user scope),
links the skill into `~/.claude/skills/desktop-control` and runs `doctor`. Restart Claude
Code afterwards.

If you'd rather do it by hand:

```bash
python3 -m venv --system-site-packages .venv   # pyatspi comes from the distro
.venv/bin/pip install -r requirements.txt
claude mcp add desktop -s user -- "$PWD/.venv/bin/python" "$PWD/server.py"
```

Settings (environment variables): `DESKTOP_SHOT_WIDTH` sets the screenshot width (default
1366), `DESKTOP_SYSTEM_PYTHON` sets the Python that has pyatspi.

## Limitations

- **Chrome, Chromium and Electron apps** don't expose page elements to AT-SPI by default, so
  `marks` and `ui_find` see nothing there. Inside such apps Claude works from screenshots. For
  websites it is easier to use the Claude in Chrome extension, or to start Chrome with
  `--force-renderer-accessibility`.
- **No OCR.** Text is read from screenshots by the model itself or through AT-SPI.
- **Wayland:** look at [agent-sh/computer-use-linux](https://github.com/agent-sh/computer-use-linux)
  (GNOME, KDE, Hyprland, Sway) or [kwin-mcp](https://github.com/isac322/kwin-mcp).
- **Games and canvas apps:** pixel clicks only.

## How it compares

[agent-sh/computer-use-linux](https://github.com/agent-sh/computer-use-linux) (Rust) is the
closest project. It is bigger, supports Wayland and has a mature AT-SPI layer. This project
is smaller: one Python file that is easy to read and change. It handles Cyrillic properly,
pauses when a person takes over the mouse, and has number overlays on screenshots. Anthropic's
reference computer-use setup runs in a Docker container with a virtual display. This server
controls your real desktop.

## Origin

The xdotool clicks, Cyrillic input through the clipboard and the AT-SPI helper (`atspi.py`)
come from the author's earlier agent. The idea of a "hands and eyes without a model" layer
comes from [Freefall](https://github.com/walidboulanouar/freefall). The rest was written and
then reviewed by separate agents, which found real bugs: hung input, shell injection, clicks
at stale coordinates.

MIT
