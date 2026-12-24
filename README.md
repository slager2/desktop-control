# desktop-control

An MCP server plus a Claude Code skill that let Claude (or any MCP agent) work on a real
desktop. It can take screenshots, click, type in any language, press shortcuts, switch and
launch apps, press buttons through the accessibility tree, and find text on screen with OCR.

The server has no model of its own and needs no API keys. The agent does the thinking; the
server only acts and looks. Platform code sits behind one small backend interface
(`desktop_control/backends/base.py`): X11, Wayland, Windows and macOS.

## Status

| Platform | Backend | State |
|---|---|---|
| Linux X11 | xdotool, xclip, wmctrl, AT-SPI | **used daily**, tested by hand and in CI under Xvfb |
| Windows 10/11 | SendInput, UI Automation (comtypes) | new, CI runs it on a real Windows runner |
| macOS 12+ | Quartz events, AX API (pyobjc) | new, untested on real hardware (CI runners lack the permissions) |
| Linux Wayland | grim/portal, wtype/ydotool, compositor IPC, AT-SPI | new, untested; Hyprland and sway first, KDE good, GNOME weakest |

If something breaks on your setup, `doctor()` tells you what is missing. Issues and PRs are welcome.

## Tools

| Tool | What it does |
|---|---|
| `screenshot(grid, marks, monitor, x0, y0, x1, y1)` | Screenshot 1366 px wide with the cursor marked. `marks=True` numbers the buttons and fields of the active window, using the accessibility tree, or OCR text when the app has no tree. In Chrome/Electron started without page accessibility the tree holds only the browser frame, so the page below the address bar is marked by OCR too (green marks, at most 120 marks in all). Overlapping number labels move to another corner or are left out. `grid=True` adds a grid for aiming. `x0..y1` return only that part of the screenshot at the same scale, to save tokens while watching one area; coordinates stay those of the full screenshot |
| `find_text(query, region)` | OCR: finds text anywhere (browser pages, Electron, games, images) so `ui_click` can press it. Reads Russian and Latin |
| `zoom` | Shows a region at full resolution |
| `click`, `move_mouse`, `drag`, `scroll` | Mouse actions in screenshot coordinates, converted to real pixels |
| `type_text` | Types any text: Cyrillic, emoji. Native Unicode input on Windows and macOS; clipboard paste on Linux, with the old clipboard restored afterwards |
| `key` | `ctrl+l`, `alt+Tab`, `Down Down Return`, `ctrl++` / `ctrl+plus` (zoom in), `ctrl+minus`. Letters are case-insensitive (`ctrl+L` is `ctrl+l`; add `shift` for capitals). An unknown key name is an error, not a silent no-op |
| `ui_find`, `ui_click`, `ui_set_text`, `read_text` | Accessibility tree: press an element by its own action, set a field and read it back, read a window's text. `ui_set_text(enter=True)` brings a background window forward before pressing Enter, and skips Enter if it can't. `read_text(window, offset, limit)` pages long text and says how to get the rest; backends return at most ~6000 characters |
| `list_windows`, `focus_window`, `launch` | Windows and apps. With several monitors each window is tagged `[мон. N]`. `launch` starts Chrome, Edge, VS Code, Slack and Discord with web accessibility on, so their pages show up in `ui_find` |
| `batch` | Several actions in one call. Stops at the first error |
| `doctor` | Checks dependencies and permissions on this machine |

Every action can return a screenshot right away (`look=True`). If the screen didn't change,
the reply says so, which makes misses easy to catch.

Typical latencies on a laptop (X11, 1920×1080): screenshot 0.2 s, `ui_find` 0.2 s,
`list_windows` 0.1 s, OCR of a region 0.3–1.5 s, OCR of the full screen 2–4 s.

## Safety

- **The human can take over.** If you touch the mouse or keyboard while the agent is working,
  it pauses until you allow it to go on. On X11, Windows and macOS this uses the OS idle timer,
  so keyboard input counts too (Wayland: Hyprland mouse only).
- `ui_click` and `ui_set_text` refuse password fields. The skill tells the agent not to type
  passwords, card numbers or codes, not to solve captchas, and to ask before sending or
  deleting anything.
- `launch` never goes through a shell, so text from a web page can't turn into a command.
- Tools carry MCP annotations: screenshots are read-only, clicks are destructive. In Claude
  Code you can allow looking without prompts and keep confirmations for actions.

## Installation

Linux / macOS:

```bash
git clone https://github.com/slager2/desktop-control ~/desktop-control
~/desktop-control/install.sh
```

Windows (PowerShell):

```powershell
git clone https://github.com/slager2/desktop-control $HOME\desktop-control
& $HOME\desktop-control\install.ps1
```

The installer creates a venv, installs the package with OCR, registers the MCP server `desktop`
in Claude Code (user scope), links the skill into `~/.claude/skills/desktop-control` and runs
`doctor`. On Linux it prints the system packages for apt/dnf/pacman if any are missing. On macOS
it reminds you to grant Screen Recording and Accessibility to your terminal.

Without the installer, for any MCP client:

```bash
pip install "desktop-control[all] @ git+https://github.com/slager2/desktop-control"
claude mcp add desktop -s user -- desktop-control
```

Settings (environment variables):

| Variable | Default | Meaning |
|---|---|---|
| `DESKTOP_SHOT_WIDTH` | 1366 | Screenshot width in pixels (never upscaled) |
| `DESKTOP_SHOT_MAX_EDGE` | 1568 | Longest side of a screenshot |
| `DESKTOP_SHOT_MAX_PIXELS` | 1150000 | Total pixels of a screenshot |
| `DESKTOP_OCR_LANG` | `ESLAV` | OCR model: Russian + Latin; also `EN`, `CH`, `LATIN`, `JAPAN`... |
| `DESKTOP_OCR_MIN_SCORE` | 0.5 | OCR boxes recognised with lower confidence are dropped as junk |
| `DESKTOP_ATSPI_COORDS` | auto | Wayland: force AT-SPI element boxes to be read as `absolute` or `window`-relative |
| `DESKTOP_BACKEND` | auto | Force a backend: `x11`, `wayland`, `windows`, `macos` |

The two screenshot caps exist because Claude's vision silently shrinks bigger images, and
then every click lands in the wrong place (portrait monitors and stacked screens hit this
first). Opus 4.7 and newer accept larger images: there you can raise them, e.g.
`DESKTOP_SHOT_MAX_EDGE=2576 DESKTOP_SHOT_MAX_PIXELS=3750000` together with a larger
`DESKTOP_SHOT_WIDTH`, for sharper screenshots.

## Limitations

- Chrome and Electron apps that are **already running** don't expose their pages to the
  accessibility tree. Restart them through `launch`, or use `find_text`.
- Wayland has no portable way to read the cursor or the idle time: the takeover check works
  only on Hyprland and only for the mouse. Elsewhere the agent is told it is off.
- macOS needs permissions the agent can't grant itself. Windows can't drive elevated apps
  from a non-elevated server.
- Games with exclusive fullscreen or anti-cheat may ignore synthetic input.

## Compared to other projects

- [Freefall](https://github.com/walidboulanouar/freefall) is a complete voice agent with its
  own planner, macOS-first. This project is the opposite layer: tools without a brain, for
  agents you already use.
- [agent-sh/computer-use-linux](https://github.com/agent-sh/computer-use-linux) (Rust) is the
  closest MCP server: Linux-only, with stronger Wayland support.
- What this one adds:
  - Windows and macOS backends behind one interface;
  - OCR for apps without an accessibility tree;
  - number overlays on screenshots;
  - Cyrillic-safe typing;
  - the human-takeover pause.
- Anthropic's reference computer-use setup drives a virtual display in Docker. This server
  drives your real desktop.

## Development

```bash
pip install -e ".[all]" pytest ruff
pytest -m "not live"                 # unit tests, no display needed
DESKTOP_LIVE=1 pytest -m live        # moves the mouse and types: run on a spare display
ruff check .
```

CI runs unit tests on Linux, Windows and macOS. It also runs live tests under Xvfb on Linux and
on the Windows runner.

MIT
