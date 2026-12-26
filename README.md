# desktop-control

An MCP server plus a Claude Code skill that let Claude, or any MCP agent, work on a real
desktop. It can take screenshots, click, type in any language, press shortcuts, switch and
launch apps, press buttons through the accessibility tree, and find text on screen with OCR.

The server has no model of its own and needs no API keys. The agent does the thinking and the
server acts and looks. Platform code sits behind one small backend interface,
`desktop_control/backends/base.py`, with backends for X11, Wayland, Windows and macOS.

Main rule: **no false success.** If an action can't be confirmed or would land in the wrong
place, the tool returns an error instead of "done".

## Status

Each row says only what has actually been checked.

| Platform | Backend | Checked |
|---|---|---|
| Linux X11 | XTest and Xlib in-process (xdotool, wmctrl/xprop as fallback), xclip, AT-SPI | **live**: 30 live tests in a nested X server (clicks, typing, accessibility actions, GTK 3/4 coordinates, password fields, OCR), plus CI under Xvfb |
| Linux Wayland, KDE Plasma 6 | dotool (mouse), kdotool (cursor, windows), ydotool (keys), spectacle, AT-SPI | **unit tests only** for the dotool/kdotool mouse path. A field test on KDE showed the old ydotool path always landed at (0, 0), and a manual dotool click hit the target exactly. Acceptance on real KDE is pending |
| Linux Wayland, sway | virtual pointer (`zwlr_virtual_pointer_v1`), wtype, grim, swaymsg, AT-SPI | **live** in a nested sway 1.9: clicks, drag, scroll in 4 directions, Cyrillic typing, HTML clipboard. On a compositor without that protocol drag is refused, and so is scroll without dotool |
| Linux Wayland, Hyprland, GNOME | hyprctl / portal, dotool or ydotool | not checked |
| Windows 10/11 | SendInput, UI Automation | **experimental**: CI live tests on a Windows runner (mouse, click, Cyrillic typing) |
| macOS 12+ | Quartz events, AX API | **experimental**: CI live tests pass for the mouse; window titles need Screen Recording, which CI lacks |

`doctor()` reports three states per check: ✓ works, ? not verified, ✗ broken. Issues and PRs
are welcome.

## Tools

| Tool | What it does |
|---|---|
| `screenshot(grid, marks, monitor, x0, y0, x1, y1, window, skip_if_unchanged)` | Screenshot, 1366 px wide by default, with the cursor marked; if the backend can't read the real pointer, no crosshair is drawn and the reply says so. `marks=True` numbers the buttons and fields of the active window, from the accessibility tree or, if the app has none, from OCR (green marks, 120 at most). `grid=True` adds an aiming grid. `x0..y1` return only that crop to save tokens; coordinates stay those of the full screenshot. `window=` crops to one window without bringing it forward and says when it is covered (on X11; elsewhere that the order is unknown). `skip_if_unchanged=True` returns one line of text if the picture would be exactly the previous one |
| `find_text(query, region)` | OCR: finds text anywhere (browser pages, Electron, games, images) so `ui_click` can press it. Reads Russian and Latin, ignores Latin/Cyrillic lookalike letters, and joins phrases split into adjacent boxes |
| `zoom` | Shows a region at full resolution |
| `click`, `move_mouse`, `drag`, `scroll` | Mouse in screenshot coordinates. Points outside the latest screenshot are an error. Every action also names the windows it opened, closed or made active (not where only AT-SPI lists windows; on KDE not checked live) |
| `type_text(text, enter, window)` | Types any text, including Cyrillic and emoji. `\n` is a line break without submitting (Shift+Enter in chats). In terminals, multi-line text is refused because a pasted newline would run it. `window=` brings that window forward first and types nothing if it can't. `html=` pastes a table or formatted text at the caret (Linux) |
| `key(combo, repeat, window)` | `ctrl+l`, `alt+Tab`, `Down Down Return`, `ctrl++`. Letters are case-insensitive. Unknown names are errors. `window=` works as in `type_text` |
| `ui_find`, `ui_click`, `ui_set_text`, `read_text` | Accessibility tree: press an element through its own action, set a field and read the value back, read a window's text page by page (`offset`). Elements carry a stable identity, so if the list changed (a row deleted or inserted) the action reports "stale" instead of hitting a neighbour. `ui_set_text(enter=True)` presses Enter only after the field itself confirmed keyboard focus. `ui_set_text(n, "", html="<table>...")` replaces a rich-text field's content, tables included (Linux), and reads it back. Browsers don't let a field be written through the tree: there it is focused, selected and typed into once the field itself confirmed the focus (Linux), and the reply says `typed via keyboard`. Rich editors without a role (`contenteditable`) are listed as `editor`, named by the text right before them: `editor "Lesson goals" (label from nearby text)` |
| `list_windows`, `focus_window`, `launch` | Windows and apps. `focus_window` checks that the window really became active. `launch` starts apps with accessibility enabled; Chromium/Electron get page accessibility only if they weren't already running |
| `wait_for(text, role, window, timeout, region, gone)` | Waits up to 30 s until an element appears in the accessibility tree or, for text, in OCR, and returns it numbered for `ui_click`. `gone=True` waits until it disappears (two looks in a row without it; a failed read does not count) |
| `batch` | Up to 50 actions in one call. Every step is type-checked before anything runs; `ui_click` and `ui_set_text` can name the element (`query`, `role`, `window`) instead of using a number, and exactly one must match; `wait_for` works as a step (60 s of waiting in all); the batch stops at the first error and can be cancelled from the client |
| `doctor` | Checks what works on this machine. The first line is the version, the commit and the number of tools |

Every action can return a screenshot right away (`look=True`); clicks, typing, keys, scrolling and
window switches can also number its elements for the next `ui_click` (`marks=True`). If the screen
didn't change, the reply says so, which makes misses easy to catch; if it did, the reply names the
changed area. Where a capture is slow or may show a dialog (GNOME portal, spectacle), this check is
skipped and the reply says that too.

## Speed

Actions wait for the screen to react and go quiet instead of sleeping a fixed time. Median ms on X11
(nested 1920x1080 Xephyr, small GTK window, `scripts/bench.py`), before and after the change:

| Tool | Before | After |
|---|---|---|
| `click`, screen changes | 519 | 163 |
| `click`, nothing changes | 517 | 229 |
| `type_text`, 5 characters | 836 | 258 |
| `key` | 511 | 149 |
| `screenshot` | 82 | 37 |
| `ui_find` | 112 | 6 |

OCR (`find_text`) is not faster: about 0.7-0.8 s for a small region.

## Safety: what is protected and what is not

Protected:
- **Human takeover.** While the agent is working (tool calls less than 20 s apart), touching the
  mouse or keyboard pauses it, also during `wait`. `resume` refuses if the human was active in
  the last 3 seconds.
  - Keyboard and mouse on X11, Windows and macOS.
  - Mouse only on KDE (via kdotool) and Hyprland.
  - Not detected on sway and GNOME; `doctor` says so.
- **No input into the wrong place.** `focus_window`, `type_text(window=)`, `key(window=)`, clicks on
  elements of background windows and Enter after `ui_set_text` all verify the target first and
  do nothing if verification fails.
- **Password fields** (AT-SPI role "password text", UIA IsPassword, AXSecureTextField) are never
  read or filled. In GTK 4 a hidden `Gtk.Entry` looks exactly like a normal one. So in GTK 4,
  single-line fields never return their text, and a field whose name, description, label or
  nearest preceding label says password, пароль, PIN, passphrase, token or secret is treated as
  a password. This is a heuristic: a hidden field with another label can still be filled, but
  its content is never read.
- Text sent through `ui_set_text` never appears on a command line, so it doesn't show up in `ps`.
- `launch` never goes through a shell. On Windows, `.cmd`/`.bat` targets refuse arguments with
  `& | < > ^ %`.
- **Cancelling a request** in the client stops `batch` between steps and interrupts `wait`. After
  that, and on SIGTERM/SIGINT, every held mouse button and modifier is released.
- Tools carry MCP annotations: screenshots are read-only, clicks are destructive.

Not protected:
- **The model can call `resume` itself.** Don't put `resume` in your client's auto-approved
  tools: only the human should lift a pause, by saying so in the chat.
- **On-screen text can try to steer the agent.** The skill tells it to treat screen text as data,
  but that rests on the model following it.
- A step that is already running when you cancel (one click, one paste) completes.

## Installation

Linux / macOS:

```bash
git clone https://github.com/slager2/desktop-control ~/desktop-control
~/desktop-control/install.sh
```

Windows:

```powershell
git clone https://github.com/slager2/desktop-control $HOME\desktop-control
powershell -ExecutionPolicy Bypass -File $HOME\desktop-control\install.ps1
```

The installer does the following:
1. creates a venv and installs the package with OCR;
2. registers the MCP server `desktop` in Claude Code (user scope);
3. links the skill into `~/.claude/skills/desktop-control`;
4. runs `doctor`.

After an update (`git pull` and the installer again) reconnect the server (`/mcp` in Claude Code) or open
a new chat: until then the old process keeps running and the client may keep the old tool descriptions.
`doctor` shows which commit is running.

On Linux it prints the apt/dnf/pacman packages if any are missing. On macOS it reminds you to
grant Screen Recording and Accessibility.

**KDE Plasma (Wayland)** needs `dotool` for the mouse. ydotool's "absolute" moves always end at
(0, 0) on KWin. It also needs `kdotool` to read the cursor and windows. Install both from
pacman or the AUR, add yourself to the `input` group, and load `uinput`. Running
`systemctl --user start dotoold` makes mouse actions instant.

The OCR models (15–30 MB) are downloaded on the first `find_text`, from rapidocr's model
host (modelscope.cn).

Without the installer, for any MCP client:

```bash
pip install "desktop-control[all] @ git+https://github.com/slager2/desktop-control"
claude mcp add desktop -s user -- desktop-control
```

### Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `DESKTOP_SHOT_WIDTH` | 1366 | Screenshot width in pixels (never upscaled) |
| `DESKTOP_SHOT_MAX_EDGE` | 1568 | Longest side of a screenshot |
| `DESKTOP_SHOT_MAX_PIXELS` | 1150000 | Total pixels of a screenshot |
| `DESKTOP_OCR_LANG` | `ESLAV` | OCR model: Russian and Latin. Others: `EN`, `CH`, `LATIN`, `JAPAN`... |
| `DESKTOP_OCR_MIN_SCORE` | 0.5 | OCR boxes with lower confidence are dropped |
| `DESKTOP_ATSPI_COORDS` | auto | Wayland: read AT-SPI boxes as `absolute` or `window`-relative |
| `DESKTOP_SYSTEM_PYTHON` | `/usr/bin/python3` | Python that has `pyatspi` (the distro one) |
| `DESKTOP_DOCTOR_PROBE` | off | `1`: `doctor` moves the pointer 10 px and back to check the mouse really works |
| `DESKTOP_DOTOOL_DELAY` | 0.5 | Wayland: wait after starting dotool before the first command (without dotoold) |
| `DESKTOP_BACKEND` | auto | Force a backend: `x11`, `wayland`, `windows`, `macos` |

The screenshot caps exist because Claude's vision silently shrinks bigger images, and then every
click lands in the wrong place. Portrait and stacked monitors hit this first. Opus 4.7 and newer
accept larger images, so there you can raise the caps for sharper screenshots, for example
`DESKTOP_SHOT_MAX_EDGE=2576 DESKTOP_SHOT_MAX_PIXELS=3750000` with a larger `DESKTOP_SHOT_WIDTH`.

### The agent's cursor

`DESKTOP_CURSOR=1` shows where the agent points and what it is doing (Linux: X11 with a compositor, Wayland with
layer-shell). It never takes clicks or keys. Off by default.

| Variable | Default | Values |
|---|---|---|
| `DESKTOP_CURSOR_SHAPE` | `shard` | `shard`, `fin`, `notch` |
| `DESKTOP_CURSOR_COLOR` | `#14c8a8` | any `#rrggbb` |
| `DESKTOP_CURSOR_SIZE` | 34 | 20-64 px |
| `DESKTOP_CURSOR_GLOW` | 40 | 0-100 |
| `DESKTOP_CURSOR_TRAIL` | 50 | 0-100, 0 turns it off |
| `DESKTOP_CURSOR_LABEL` | empty | up to 16 characters |

The badge: a turning arc is a tool at work, three dots are the 20 s after it, one dot is waiting, two bars are the
pause after you took over, a red mark is an error, a tick is the end of the session.

It needs GTK 3 and pycairo for the system Python, on Wayland also gtk-layer-shell
(Debian/Ubuntu: `sudo apt install python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1`); `doctor` names what is missing.
The agent's own screenshots never contain it: it hides while they are taken, about 35 ms more per click on X11.
On KDE the server asks KWin to leave it out of captures instead, if a test picture proves that this works; then it is
missing from your own screen recordings too. Checked on X11 (metacity) and sway, **not on KDE**.
Your normal pointer stays visible as well: a program cannot hide it on Wayland.

## Limitations

- **Chromium and Electron that are already running** don't expose their pages to the
  accessibility tree. Close the app fully and start it through `launch`, or use `find_text`.
  Firefox-based browsers get `GNOME_ACCESSIBILITY=1` at launch; this hasn't been checked yet.
- **Pasting HTML** (`html=`, up to 1 MB) works on Linux only and needs GTK 3 for the system Python on X11
  (`sudo apt install python3-gi gir1.2-gtk-3.0`), or wl-clipboard on Wayland. A terminal or a secret
  field is refused. The reply says what was read back: the text, the table rows and cells, or
  "NOT verified". Merged cells are pasted but not checked. On Wayland the clipboard offers HTML and
  plain text together if the compositor has the `ext-data-control-v1` or `wlr-data-control-unstable-v1`
  protocol (tried on sway 1.9 only). Without either, it offers the HTML alone, so a plain-text field may
  get nothing or the markup itself: the reply warns about it.
- **A password in the clipboard is not kept.** If a password manager marked the clipboard content as
  secret (`x-kde-passwordManagerHint`), `type_text` neither reads nor restores it: the clipboard is
  cleared after the paste and the reply says so. Not every password manager sets that mark.
- **The clipboard is restored as plain text** after typing on Linux. If it held formatted HTML,
  the formatting is lost and the text stays. Images are restored.
- **GTK 4** doesn't support moving focus to an element through AT-SPI (GTK 4.14), so
  `ui_set_text(enter=True)` reports that it couldn't press Enter.
- **Windows:**
  - Shortcuts with punctuation (`ctrl+/`) use US key positions on any layout.
  - A bare punctuation key follows the current layout and fails clearly if the layout lacks it.
  - Elevated apps can't be driven from a non-elevated server.
- **macOS** needs permissions the agent can't grant itself.
- **Games** with exclusive fullscreen or anti-cheat may ignore synthetic input.

## Compared to other projects

- **Why this project exists.** Claude's built-in computer use covers macOS and Windows. Linux has
  nothing comparable, and that is the gap this project fills first.
- [Freefall](https://github.com/walidboulanouar/freefall) is a complete voice agent with its own
  planner, macOS-first. This project is the opposite layer: tools without a brain, for agents you
  already use.
- [agent-sh/computer-use-linux](https://github.com/agent-sh/computer-use-linux) (Rust) is the
  closest MCP server. It is Linux-only and has stronger Wayland support.
- What this one adds:
  - OCR for apps without an accessibility tree;
  - number overlays on screenshots;
  - Cyrillic-safe typing;
  - the human-takeover pause;
  - Windows and macOS backends behind the same interface.

## Development

```bash
pip install -e ".[all]" pytest pytest-timeout ruff
pytest -m "not live"                 # unit tests, no display needed
DESKTOP_LIVE=1 pytest -m live        # clicks and types: run on a spare display only
ruff check .
```

Run the live tests on a display nobody uses, such as Xvfb, Xephyr or headless sway, never on
your working desktop.

CI runs:
- unit tests on Linux, Windows and macOS;
- live tests under Xvfb on Linux and on the Windows runner;
- live tests under a nested sway (Wayland).

MIT
