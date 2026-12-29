# desktop-control

![Claude's cursor draws a whale of light, plays a beat and arranges windows](docs/demo.webp)

<sub>Real tool calls on a hidden X11 display with `DESKTOP_CURSOR=1`. The moves are scripted, not chosen by a model.
Filmed in slow motion and played at normal speed; transitions are edited.</sub>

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
| Linux X11 | XTest and Xlib in-process (xdotool, wmctrl/xprop as fallback), xclip, AT-SPI | **live**: 140 live tests in a nested X server (clicks, typing, accessibility actions, GTK 3/4 coordinates, password fields, OCR), plus CI under Xvfb |
| Linux Wayland, KDE Plasma 6 | dotool (mouse), kdotool (cursor, windows), ydotool (keys), spectacle, AT-SPI | **unit tests only** for the dotool/kdotool mouse path. A field test on KDE showed the old ydotool path always landed at (0, 0), and a manual dotool click hit the target exactly. Acceptance on real KDE is pending |
| Linux Wayland, sway | virtual pointer (`zwlr_virtual_pointer_v1`), wtype, grim, swaymsg, AT-SPI | **live** in a nested sway 1.9: clicks, drag, scroll in 4 directions, Cyrillic typing, HTML clipboard. On a compositor without that protocol drag is refused, and so is scroll without dotool |
| Linux Wayland, Pop!_OS COSMIC | native `ext-image-copy-capture-v1` (screen + cursor), `zcosmic-toplevel-info/manager`, `ext-data-control-v1` clipboard, `ext-idle-notifier-v1` v2, direct `/dev/uinput` (or `dotool`/`wtype`), `cosmic-randr --kdl`, AT-SPI | **tested by the contributor** on Pop!_OS 24.04, not by the maintainers; CI has only unit tests. Reported working: screenshots, cursor position, window list, focus, maximize, minimize, restore and close, mouse and keys through `/dev/uinput`, typing in `cosmic-term`, noticing the human's mouse and keyboard. With several monitors the mouse refuses when its position cannot be verified. On a non-US layout letter shortcuts need `wtype`. COSMIC gives no way to move or resize a window or to read the stacking order |
| Linux Wayland, GNOME | Mutter's own D-Bus interfaces (`RemoteDesktop`, `ScreenCast`, `IdleMonitor`), a small shell extension for windows, AT-SPI | **live** in a headless GNOME Shell 46 and 50 in Docker: screenshots without a dialog, clicks, drag, scroll, typing under a Russian and a French layout, the clipboard, noticing the human, two monitors, scaling of 125 to 200 %, windows with the extension. Not tried on a real desktop with a graphics card, a real mouse and keyboard, or on GNOME 47-49. See [GNOME](#gnome-on-wayland) |
| Linux Wayland, Hyprland | hyprctl, grim, dotool or ydotool | not checked |
| Windows 10/11 | SendInput, UI Automation | **experimental**: CI live tests on a Windows runner (mouse, click, Cyrillic typing) |
| macOS 12+ | Quartz events, AX API | **experimental**: CI live tests pass for the mouse; window titles need Screen Recording, which CI lacks |

`doctor()` reports three states per check: ✓ works, ? not verified, ✗ broken. Issues and PRs
are welcome.

## Tools

| Tool | What it does |
|---|---|
| `screenshot(grid, marks, monitor, x0, y0, x1, y1, window, skip_if_unchanged, changed)` | Screenshot, 1366 px wide by default, with the cursor marked; if the backend can't read the real pointer, no crosshair is drawn and the reply says so. `marks=True` numbers the buttons and fields of the active window, from the accessibility tree or, if the app has none, from OCR (green marks, 120 at most). `grid=True` adds an aiming grid. `x0..y1` return only that crop to save tokens; coordinates stay those of the full screenshot. `window=` crops to one window without bringing it forward and says when it is covered (on X11; elsewhere that the order is unknown). `skip_if_unchanged=True` returns one line of text if the picture would be exactly the previous one. `changed=True` returns only the part that differs from the last picture, see [below](#fewer-tokens) |
| `find_text(query, region)` | OCR: finds text anywhere (browser pages, Electron, games, images) so `ui_click` can press it. Reads Russian and Latin, ignores Latin/Cyrillic lookalike letters, and joins phrases split into adjacent boxes |
| `zoom` | Shows a region at full resolution |
| `click`, `move_mouse`, `drag`, `scroll` | Mouse in screenshot coordinates. `drag(path=...)` follows a curve. `scroll(until="text")` turns the wheel until the text is on the screen. Points outside the latest screenshot are an error. Every action also names the windows it opened, closed or made active (not where only AT-SPI lists windows; on KDE not checked live) |
| `type_text(text, enter, window)` | Types any text, including Cyrillic and emoji. `\n` is a line break without submitting (Shift+Enter in chats). In terminals, multi-line text is refused because a pasted newline would run it. `window=` brings that window forward first and types nothing if it can't. `html=` pastes a table or formatted text at the caret (Linux) |
| `key(combo, repeat, window, hold_ms)` | `ctrl+l`, `alt+Tab`, `Down Down Return`, `ctrl++`. Letters are case-insensitive. Unknown names are errors. `window=` works as in `type_text`. `hold_ms=` keeps one key or combo down for up to 5000 ms (Linux) and releases it also on an error, a cancellation or a moved mouse; your keyboard is not watched during the hold |
| `ui_find`, `ui_click`, `ui_set_text`, `read_text` | Accessibility tree: press an element through its own action, set a field and read the value back, read a window's text page by page (`offset`). Elements carry a stable identity, so if the list changed (a row deleted or inserted) the action reports "stale" instead of hitting a neighbour. `ui_set_text(enter=True)` presses Enter only after the field itself confirmed keyboard focus. `ui_set_text(n, "", html="<table>...")` replaces a rich-text field's content, tables included (Linux), and reads it back. Browsers don't let a field be written through the tree: there it is focused, selected and typed into once the field itself confirmed the focus (Linux), and the reply says `typed via keyboard`. Rich editors without a role (`contenteditable`) are listed as `editor`, named by the text right before them: `editor "Lesson goals"`. An element out of sight is scrolled to first, and `ui_set_text` picks an option of a drop-down list by its text (Linux) |
| `list_windows`, `focus_window`, `launch` | Windows and apps. `focus_window` checks that the window really became active. `launch` starts apps with accessibility enabled; Chromium/Electron get page accessibility only if they weren't already running. It waits up to 8 s (`timeout=`) for the window and says what is in it |
| `window_action(window, action, x, y, width, height)` | `close`, `minimize`, `maximize`, `restore`, `move`, `resize`, and a look at whether it happened. `close` asks the program and never kills it; a window that asks about unsaved changes gives `still open` and the name of the new dialog. If the name fits several windows, it asks for an id. X11 live; sway live for `close` and, on floating windows, `move` and `resize` (the rest is an error there); KDE through kdotool, **not tried on a real KDE**; not on Hyprland, GNOME Wayland, Windows and macOS |
| `clipboard(action, text)` | `write` puts text on the clipboard and reads it back to check. `read` returns its text, up to 20,000 characters, **only with `DESKTOP_ALLOW_CLIPBOARD_READ=1`**. Linux (X11 and sway live) |
| `wait_for(text, role, window, timeout, region, gone, until)` | Waits up to 30 s until an element appears in the accessibility tree or, for text, in OCR, and returns it numbered for `ui_click`. `gone=True` waits until it disappears (two looks in a row without it; a failed read does not count). Without text: `until="changed"`, `"quiet"` or `"window"` |
| `batch` | Up to 50 actions in one call. Every step is type-checked before anything runs; `ui_click` and `ui_set_text` can name the element (`query`, `role`, `window`) instead of using a number, and exactly one must match; `wait_for` works as a step (60 s of waiting in all); the batch stops at the first error and can be cancelled from the client |
| `recipe(action, name, ...)` | Saves the last steps that worked under a name and runs them again with other values, without the model thinking through each step. Refuses `launch` and clicks by coordinates. From a terminal: `desktop-control recipe NAME KEY=TEXT` |
| `doctor` | Checks what works on this machine. The first line is the version, the commit and the number of tools |

On Linux every action says in words what appeared, changed or went away in the window, and a dialog that opened is listed with its
buttons (tried on X11; Wayland uses the same code but was not tried live). `batch` adds a picture by itself when words cannot tell or a step failed. `look="full"` returns a screenshot after any
action, `look="changed"` only the changed part; clicks, typing, keys, scrolling and
window switches can also number its elements for the next `ui_click` (`marks=True`). If the screen
didn't change, the reply says so, which makes misses easy to catch; if it did, the reply names the
changed area. Where a capture is slow or may show a dialog (the portal, spectacle), this check is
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

OCR (`find_text`) is not in the table. Reading a 1200x900 window full of text takes about 1.5 s (3 s before 0.3.0).

## Fewer tokens

A full screenshot costs the model about 1400 tokens (width × height / 750), and every call is one more turn. The same small
jobs in a Chrome page, 1920x1080 Xvfb, `scripts/bench.py --tokens`:

| Job | Before | Calls, picture tokens | Now | Calls, picture tokens |
|---|---|---|---|---|
| Press a button and see the result | `click(look=True)` | 1, 1399 | `click(look="changed")` | 1, 30 |
| Open a menu in the page | `click(look=True)` | 1, 1399 | `click(look="changed")` | 1, 46 |
| Load something that takes 4 s | `click`, then `wait(2)` and `screenshot` until it is there | 5-7, 4196-5595 | `batch`: `click`, `wait_for(until="changed")`, `look="changed"` | 1, 73 |
| Find a text three screens down | `scroll(look=True)` until it is there | 3-4, 4196-5595 | `scroll(until="...")` | 1, 0 |

These are the best cases, measured before replies in words, which often need no picture at all: little changes on the screen. If much does, `look="changed"` returns the full picture.

- **`look="changed"`** (every action and `batch`) and `screenshot(changed=True)` compare with what the model's last pictures
  showed, not with the moment before the action, and every pixel counts: a change that no picture has shown yet is in the next
  one. Coordinates stay those of the full screenshot. Changes far apart give one rectangle around them. The full picture comes
  when that is more than half of the screen, when a window opened, closed or became active, when the monitor is another one,
  with `marks=True`, without an earlier picture, and where a capture is slow (GNOME portal, spectacle).
- **`wait_for(until="changed")`** ignores a caret, a small spinner and a clock with seconds, and says where they are. A small
  change is reported about 1.3 s late: until then it could be one of those. A clock without seconds counts as a change when it
  ticks. **`until="quiet"`** means that no pixel but a caret moved for 1 s, so a clock or a video needs `window` or `x0..y1`.
  **`until="window"`** waits for a window by title, with `gone=True` until it closes.
- **`scroll(until="...")`** looks after every turn, in the accessibility tree and with OCR. Two looks in a row must share a part
  of the page, which it checks in the pictures; if they don't, it goes back and turns less, and if that does not help the
  answer says that the text may have been passed. It saves turns rather than seconds: about 7 s for the job
  above, most of it OCR, against 2 s of plain scrolling plus the model's extra turns. After 30 s it stops and says so. Text that is already in the window, for example in a side menu, stops it at once.
- `wait_for(until="changed" | "quiet")` and `scroll(until=...)` are refused where a capture is slow. All of this was run on X11 only.

## Safety: what is protected and what is not

Protected:
- **Human takeover.** While the agent is working (tool calls less than 20 s apart), touching the
  mouse or keyboard pauses it, also during `wait`. `resume` refuses if the human was active in
  the last 3 seconds.
  - Keyboard and mouse on X11, Windows and macOS.
  - Keyboard and mouse on Pop!_OS COSMIC, through its idle notifier (tested by the contributor).
  - Keyboard and mouse on GNOME, through its idle monitor (tested with virtual devices only).
  - Mouse only on KDE (via kdotool) and Hyprland.
  - Not detected on sway; `doctor` says so.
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
- **The human's stop.** `desktop-control stop` ends whatever the agent is doing and refuses every tool
  except `doctor` until `desktop-control unlock`. No tool can lift it, `resume` included. See
  [Stopping the agent](#stopping-the-agent).
- **Read-only mode.** With `DESKTOP_READ_ONLY=1` or `desktop-control --read-only` the tools that act are not there at
  all (`batch`, `launch` and `resume` included): the agent can only look. It never pauses, since there is nothing to
  take over, and `doctor` does not move the mouse even with `DESKTOP_DOCTOR_PROBE=1`.
- **Buttons you name** in `DESKTOP_DENY_BUTTONS` are not pressed. This guards against mistakes only, see
  [its limits](#buttons-the-agent-must-not-press).
- Tools carry MCP annotations: screenshots are read-only, clicks are destructive.

Not protected:
- **The model can call `resume` itself.** Don't put `resume` in your client's auto-approved
  tools: only the human should lift a pause. In Claude Code let it ask you every time, in
  `~/.claude/settings.json`:

  ```json
  {
    "permissions": {
      "ask": ["mcp__desktop__resume"]
    }
  }
  ```

  Use `ask`, not `deny`: `deny` forbids the tool altogether, and after a pause the work could not go on even with
  your consent. (`desktop` is the name the server was added under.)
- **An agent with a shell can run `desktop-control unlock` itself.** The stop protects against mistakes, not
  against an agent that means harm. If yours has a shell, forbid that command in its permissions.
- **On-screen text can try to steer the agent.** The skill tells it to treat screen text as data,
  but that rests on the model following it.
- A step that is already running when you cancel (one click, one paste) completes.

## Installation

**As a Claude Code plugin** (Linux; macOS not tried):

```text
/plugin marketplace add slager2/desktop-control
/plugin install desktop-control@desktop-control
```

Then run `/desktop-control:setup`. It asks whether Claude should work on your screen or on
[a screen of its own](#a-screen-of-the-agents-own), installs the Python packages into the plugin's own folder, and gives one command
for the system packages that are missing. Reconnect the server in `/mcp`, then ask for something: "open the calculator and
work out 17 × 23". In the plugin the tools are named `mcp__plugin_desktop-control_desktop__*`, which matters for permission rules.

**With the installer**, Linux / macOS:

```bash
git clone https://github.com/slager2/desktop-control ~/desktop-control
~/desktop-control/install.sh                    # --screen window or hidden: a screen of its own for Claude
```

Windows:

```powershell
git clone https://github.com/slager2/desktop-control $HOME\desktop-control
powershell -ExecutionPolicy Bypass -File $HOME\desktop-control\install.ps1
```

The installer does the following:
1. creates a venv and installs the package with OCR;
2. registers the MCP server `desktop` in Claude Code (user scope); run again, it keeps the settings you gave that server;
3. links the skill into `~/.claude/skills/desktop-control`;
4. runs `doctor`.

After an update (`git pull` and the installer again) reconnect the server (`/mcp` in Claude Code) or open
a new chat: until then the old process keeps running and the client may keep the old tool descriptions.
`doctor` shows which commit is running.

On Linux it prints one apt, dnf or pacman command if packages are missing; `doctor` shows the same one. On macOS it reminds you to
grant Screen Recording and Accessibility.

**KDE Plasma (Wayland)** needs `dotool` for the mouse. ydotool's "absolute" moves always end at
(0, 0) on KWin. It also needs `kdotool` to read the cursor and windows. Install both from
pacman or the AUR, add yourself to the `input` group, and load `uinput`. Running
`systemctl --user start dotoold` makes mouse actions instant.

<a id="gnome-on-wayland"></a>
**GNOME (Wayland)** needs no dotool and no `/dev/uinput`. It needs GStreamer's PipeWire plugin for the system Python,
which may already be there:

```bash
sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base
```

On Fedora: `sudo dnf install python3-gobject gstreamer1 pipewire-gstreamer gstreamer1-plugins-base` (not tried).

GNOME tells other programs nothing about its windows. For the window list, focus, close, move and resize, and to check
that the pointer arrived where it was sent, install our small shell extension, then log out and in:

```bash
desktop-control gnome-extension
```

- While it is on, **any program of your session** can list and control your windows through it.
- Without it the window list comes from AT-SPI and may lack windows. With `DESKTOP_DENY_APPS` or `DESKTOP_ALLOW_APPS`
  set, pictures, clicks and keys are then refused. "Window Calls" works too, but tells neither the window order nor
  the pointer position.
- GNOME shows its orange screen-sharing mark while the server uses the screen. Pressing it ends the session: the next
  action is refused with a note to ask you; the one after that starts a new session.
- GNOME asks nobody before it lets a program of your session do all this. That is how GNOME is made, with or without
  this project.
- A letter the current layout lacks is refused, not typed as another one. Shortcuts such as `ctrl+c` work under a
  Russian layout.
- When the server ends, GNOME keeps the text of the clipboard, but not its other forms (HTML, pictures).

**Pop!_OS COSMIC** needs write access to `/dev/uinput` for the mouse; the keyboard can also go through `wtype`.
On Ubuntu 24.04 and its relatives only root has that access. These commands give it to the user logged in at the
machine and keep it after a reboot (the installer and `doctor` print them, but never run them):

```bash
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/60-desktop-control-uinput.rules
echo uinput | sudo tee /etc/modules-load.d/desktop-control-uinput.conf
sudo modprobe uinput
sudo udevadm control --reload
sudo udevadm trigger --name-match=uinput
```

After that any program you run, not only this server, can create input devices: press keys and move the mouse
in your session. To take the access back, delete the two files and reboot. Don't join the `input` group for this:
its members can read every keystroke, and on these systems it does not open `/dev/uinput` anyway.

The OCR models (15–30 MB) are downloaded on the first `find_text`, from rapidocr's model
host (modelscope.cn).

Without the installer, for any MCP client:

```bash
pip install "desktop-control[all] @ git+https://github.com/slager2/desktop-control"
claude mcp add desktop -s user -- desktop-control
```

### On a server without a screen

For an agent that lives on a server and has to look at the desktop programs it builds. On Ubuntu 24.04 or Debian 13:

```bash
sudo apt update && sudo apt install python3 python3-venv xvfb metacity dbus at-spi2-core fonts-dejavu-core xdotool xclip wmctrl x11-utils libglib2.0-bin libgtk-3-bin xdg-utils python3-pyatspi libxss1 libgl1 -y --no-install-recommends
git clone https://github.com/slager2/desktop-control ~/desktop-control
~/desktop-control/install.sh --screen hidden
```

As root leave out `sudo`; `git` is needed too. On another distro run `install.sh` first: it prints that command for apt, dnf or pacman. With the plugin
the same is `/desktop-control:setup hidden`. The screen is an invisible one of 1366x768 ([more about it](#a-screen-of-the-agents-own),
[how to watch it](#watching-it-from-another-computer)).

- **Containers:** start them with `docker run --init`. Without it nobody collects dead processes, and an agent that works for
  weeks leaves some with every text it types.
- **Chrome** does not run as root, nor in a container that forbids its sandbox (Docker's default). `launch` says so then. Use Firefox,
  or, if the container itself is protection enough for you, set `DESKTOP_BROWSER_SANDBOX=off`: then a bad web page is held back by the
  container alone.
- The first `find_text` downloads the OCR model (8 MB), so it needs internet once.

`scripts/clean_install.sh [IMAGE]` does all this in a clean Docker container and lets an MCP client start a program, type and click there.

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
| `DESKTOP_UINPUT_DELAY` | 0.5 | COSMIC: wait after creating our own `/dev/uinput` device before the first event. Unset: the value of `DESKTOP_DOTOOL_DELAY` |
| `DESKTOP_COSMIC_KEYS` | auto | COSMIC: what presses the keys: `auto`, `wtype`, `uinput`, `dotool` or `ydotool`. `auto` takes `wtype` if it is installed, then `/dev/uinput` |
| `DESKTOP_READ_ONLY` | off | `1`: only the tools that look. Off: empty, `0`, `false`, `no`, `off`; anything else counts as on |
| `DESKTOP_DENY_BUTTONS` | empty | Buttons the agent must not press, see [below](#buttons-the-agent-must-not-press) |
| `DESKTOP_SCREEN` | off | `window` or `hidden`: the agent works on a screen of its own, see [below](#a-screen-of-the-agents-own) (Linux) |
| `DESKTOP_SCREEN_SIZE` | `1366x768` | Size of that screen |
| `DESKTOP_BROWSER_SANDBOX` | on | `off`: Chrome and Electron apps on that screen run without their sandbox, see [above](#on-a-server-without-a-screen) |
| `DESKTOP_VIEW` | off | `watch` or `control`: see that screen over VNC, see [below](#watching-it-from-another-computer) |
| `DESKTOP_VIEW_PASSWORD_FILE` | random | File with the VNC password, yours and `chmod 600`. Unset: a new random password each time |
| `DESKTOP_VIEW_LISTEN` | `127.0.0.1` | IPv4 address the VNC server listens on. Anything else opens it to the network |
| `DESKTOP_BACKEND` | auto | Force a backend: `x11`, `wayland`, `windows`, `macos` |
| `DESKTOP_DENY_APPS` | empty | Apps closed to the agent, e.g. `keepassxc,bitwarden,1password,kwalletmanager` |
| `DESKTOP_ALLOW_APPS` | empty | If set, only these apps are open to the agent, e.g. `zen,kate` |
| `DESKTOP_ALLOW_CLIPBOARD_READ` | off | `1` lets the agent read the clipboard with `clipboard("read")` |
| `DESKTOP_AUDIT_LOG` | off | Path of a journal of actions, see below |

The screenshot caps exist because Claude's vision silently shrinks bigger images, and then every
click lands in the wrong place. Portrait and stacked monitors hit this first. Opus 4.7 and newer
accept larger images, so there you can raise the caps for sharper screenshots, for example
`DESKTOP_SHOT_MAX_EDGE=2576 DESKTOP_SHOT_MAX_PIXELS=3750000` with a larger `DESKTOP_SHOT_WIDTH`.

### A screen of the agent's own

With `DESKTOP_SCREEN` the agent gets a separate screen, and your mouse, keyboard, windows and clipboard stay yours (Linux).
In the plugin `/desktop-control:setup` switches it on, with the installer `install.sh --screen window` (or `hidden`). To have it next to
the server that works on your screen:

```bash
claude mcp add desktop-own -s user -e DESKTOP_SCREEN=window -- /path/to/desktop-control/.venv/bin/python -m desktop_control.server
```

| Value | What you see | Needs |
|---|---|---|
| `window` | An ordinary window, "Claude's screen": watch it, minimize it, or do something in it yourself | `sudo apt install xserver-xephyr` |
| `hidden` | Nothing, unless you [watch it over VNC](#watching-it-from-another-computer). Works on a server without a screen too | `sudo apt install xvfb` |

Both also need a window manager: metacity, marco, xfwm4, openbox, muffin or icewm, whichever is installed. If something is missing,
the error gives the whole command.

- The screen starts with the first tool call, empty, and closes with the session. **Programs on it close too**, so files must be
  saved before that.
- Your mouse over the "Claude's screen" window pauses the agent, as on a shared desktop. Beside it, it does not.
- Closing that window stops the agent: every tool answers with an error, and it never moves over to your screen.
- **Browsers and Electron apps** get a separate profile in `~/.local/state/desktop-control/profiles`. You are not logged in there;
  a login you make in that window stays for next time. A second agent running at the same time gets a profile of its own (`-2`).
- All other programs use your own settings and accounts. Those that allow one copy (Telegram, for example) may open on your screen if they already run there. The reply to
  `launch` says so. A link clicked inside a program may do the same with your browser.
- The keyring (saved passwords of the system) does not open there.
- It is a separate screen, not a sandbox: programs run as you and can reach your files.
- It is an X11 screen. Under Wayland `window` needs XWayland and was not tried.
- Checked live on X11 with GTK, Chrome and Firefox. Snap and Flatpak browsers: unit tests only.

#### Watching it from another computer

`DESKTOP_VIEW` starts a VNC server (`sudo apt install x11vnc`) on the agent's own screen, never on yours. With `watch` you
only look; with `control` you can also use the mouse and keyboard there, and that pauses the agent as on a shared desktop.
Looking alone does not pause it.

The screen starts with the agent's first action. Then run on that machine, for example over SSH:

```bash
desktop-control view              # address, SSH tunnel command, how to get the password
desktop-control view --password   # the password itself
```

(With the full path, `/path/to/desktop-control/.venv/bin/desktop-control`, if it is not on your `PATH`.)

- **Use the SSH tunnel.** VNC uses only the first 8 characters of a password and encrypts nothing but the password check: whoever
  can listen in on the network sees the screen and every key you press. So the server listens on `127.0.0.1` only.
  `DESKTOP_VIEW_LISTEN` changes that; do it only in a network you trust, never on the internet.
- There is always a password. It is kept in a file only your user can read. Programs run by the agent are your user too.
- The clipboards of the two computers stay apart.
- `desktop-control stop` works over SSH too, see [below](#stopping-the-agent).
- The VNC server ends with the screen. If it cannot start, or is not locked as it should be, the screen does not start either
  and the tools say why. `doctor` shows the port in use.

### Stopping the agent

```bash
desktop-control stop      # stop at once; pressing it again changes nothing
desktop-control unlock    # let the agent work again
```

These are two commands on purpose: with one toggle a double press would lift the stop.

- A drag, a wait, a batch or a search ends within 0.2 s, and held buttons and modifiers are released. A drag that is cut
  off drops what it carries where the pointer is.
- One command already handed to a system tool finishes first (a `wtype` or `dotool` call; one `xdotool` call without
  libX11). After a paste the server still gives the application up to 0.6 s to read the clipboard, but presses nothing.
- The server keeps running and answers `Stopped by the human. Only they can run: desktop-control unlock`.
- Moving the mouse during the stop does not put the agent on pause. After `unlock` it starts only when you have
  not touched the mouse or keyboard for 3 s. A pause from before the stop stays: `resume` lifts that.
- If you use the keyboard while the agent is working, the hotkey itself can be taken for a takeover a moment before
  the stop arrives. Then, after `unlock`, the agent also asks you about `resume`.
- The stop is a file, `desktop-control.stop`, in `$XDG_RUNTIME_DIR` and in the state directory
  (`~/.local/state/desktop-control`, on Windows `%LOCALAPPDATA%\desktop-control`), because a hotkey and the server may
  see different environments. It survives a reboot. If a place cannot be read, the server refuses to act.

**Hotkeys in KDE:** System Settings → Shortcuts → Add New → Command or Script. Add two entries with the full
paths, since a hotkey does not know your shell's `PATH`:

| Command | For example |
|---|---|
| `/home/you/desktop-control/.venv/bin/desktop-control stop` | `Meta+Esc` |
| `/home/you/desktop-control/.venv/bin/desktop-control unlock` | `Meta+Shift+U` |

**Hotkeys in Pop!_OS COSMIC:** Settings → Keyboard → View and customize shortcuts → Custom. Add the same two commands
with their full paths:

| Command | For example |
|---|---|
| `/home/you/desktop-control/.venv/bin/desktop-control stop` | `Super+Backspace` |
| `/home/you/desktop-control/.venv/bin/desktop-control unlock` | `Super+Shift+U` |

COSMIC does not use these two by default. Don't take `Super+Escape`: it locks the screen, and with Shift it logs you out.

Known limits on COSMIC: while an overlay such as `cosmic-launcher` is open, the previous window may still be reported as
active (`cosmic-comp#3207`), and `libcosmic` apps may have an empty accessibility tree, so use OCR there.
Windows on another workspace count as being on the screen: an app closed with `DESKTOP_DENY_APPS` can block clicks and
black out its area from there. Minimize it.

If `desktop-control stop` is unknown after an update, run the installer again. Try the stop once
before you rely on it: `doctor` must then show `✗ stop`.

### Apps the agent may not use

`DESKTOP_DENY_APPS` and `DESKTOP_ALLOW_APPS` take app names as `list_windows` shows them, separated by commas, in any
case: the whole name or a part between dots (`kate` means `org.kde.kate`, but not `skate`). A deny beats an allow.
A deny also ignores `-`, `_` and spaces: `cosmic-files` closes `com.system76.CosmicFiles`. An allow does not: write `CosmicFiles`.
Window titles never count, because a web page picks its own title. For an app that is closed to the agent:

- **Mouse:** refused where its window is on top; for `drag` the whole way counts. **Keyboard:** refused while it is
  active, checked before every key.
- **Elements, `read_text`, `wait_for`, `focus_window`, `launch`:** refused.
- **Pictures and OCR:** its windows are black, and changes under the black are not reported. `[hidden]` stands for
  the title everywhere.
- **What is not known is refused:** no window list means no pictures and no clicks. With an allow list, that
  includes a click on the desktop or a panel.
- **An allow list also refuses keys that lead to other apps:** `super` with anything, `alt+Tab`, `alt+F2`, `alt+space`,
  `alt+F3`, `ctrl+Escape`, `ctrl+alt+` anything; on macOS `cmd+Tab` and `cmd+space`. Such a list is never complete, and
  keys can be reassigned. So after every `key` the active window is checked: if it is closed to the agent, `batch` stops.

Black covers only the visible part of a window where the window order is known: X11, GNOME with our extension, and KDE
if KWin tells it. Elsewhere the whole rectangle is black, also where an allowed window lies on top. On GNOME everything
is black while the overview or `alt+Tab` shows window previews. Tried on X11 (metacity), sway and GNOME,
**not on KDE, Hyprland, Windows or macOS**.

What this does not protect:

- **Password extensions inside a browser** belong to the browser's window.
- **Panels, task switchers, notifications, tray menus**, and menus or tooltips that stick out of a closed window: they
  are not in the window list. A window that is fading out or see-through can also show what is behind it.
- **An allowed terminal, file manager or launcher** can start and read anything.

### Buttons the agent must not press

`DESKTOP_DENY_BUTTONS=Применить,Удалить,Отправить` lets the agent fill in a form but not press the final button.
**It is a safety net against mistakes, not full protection.** An icon button without a name, a keyboard shortcut of the
site (`ctrl+Enter` in a multi-line editor, access keys) or autosave gets around it.

- The whole name counts, without case, extra spaces and "...": `Применить` does not deny "Применить фильтр". For a part
  of the name write `*Применить*`.
- Checked before `ui_click`, `click`, `drag` (both ends), clicks on OCR text, and in every step of `batch`. The answer is
  `blocked by DESKTOP_DENY_BUTTONS: "Применить"`.
- Where the accessibility tree says nothing about a point, OCR reads the text around it. Without OCR such clicks are refused.
- Return in any spelling (`Enter`, `KP_Enter`, `ctrl+Return`, `ctrl+m`, `ctrl+j`...) and space are refused on such a button and
  when the focus is not known (this includes terminals without an accessibility tree). In a single-line field Return and
  `enter=True` are refused while the window has a denied button, because Enter can send the form; that includes the
  browser's address bar. A line break in `type_text` that goes out as a key counts as Return.
- In browsers and Electron apps `F12` and `ctrl+shift+I/J/C/K` are refused: code in the console can press any button.
- The list is read at the start; no tool can change it. `doctor` shows it.
- Cost on X11 with a small page: about 25 ms per click, up to 0.35 s per Return or space, 0.7-0.9 s more for a click that needs OCR
  (about 1.1 s on a busy machine). The first of those took 1.5-2.0 s; now the server loads the OCR model in the background when it
  starts with this list, if the model is already downloaded. Return in a single-line field reads the whole page if the button is not in view: 3.5 s with 3000 list rows.
- Checked in Chrome and GTK 3 on X11. On Wayland, Windows and macOS it is tested with mocks only.

### Journal of actions

`DESKTOP_AUDIT_LOG=/path/log.jsonl` writes one JSON line per tool call and per batch step: time, session, number,
tool, app, element role, `ok` or an error code, duration, changed area, `batch_id`. The file is readable by you
only (`0600`) and is rotated at `DESKTOP_AUDIT_MAX_MB` (5): `log.jsonl.1` to `.3` are kept.

- **Never written:** typed text, field values, clipboard contents, search queries, recognized text, raw error texts.
  Instead of a text there is its length (`"text_len": 12`); keys that could spell a word are `?`.
- `DESKTOP_AUDIT_TITLES=1` adds window titles and element names: they can be personal (a document, a chat).
- `DESKTOP_AUDIT_SHOTS=1` keeps a picture before and after each action in `log.jsonl.shots/`, the last 200. **They show
  everything that was on the screen**, including what was typed. Not taken where a capture is slow (portal, spectacle).
- The app of a mouse click is the window under the pointer; where several overlap it is the active one, or empty.
- A call that the client's arguments check or a cancellation stopped before it began leaves no record.
- If the journal cannot be written, the action still happens and `doctor` says how many records were lost.

`desktop-control report log.jsonl` sums it up: calls, failures and times per tool, error codes.

### The agent's cursor

![desktop-control: Give Claude a cursor](docs/poster.png)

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
It flies to the target first and the click comes when it lands, so a click takes up to about 0.5 s longer than without it.
The agent's own screenshots never contain it: it hides while they are taken, about 0.3 s around a click.
On KDE the server asks KWin to leave it out of captures instead, if a test picture proves that this works; then it is
missing from your own screen recordings too. Checked on X11 (metacity) and sway, **not on KDE**.
Your normal pointer stays visible as well: a program cannot hide it on Wayland.

## Benchmark

20 tasks in a file manager, a text editor, a browser, a terminal and small dialogs, five runs each, done by a real model
and checked by scripts, not by the model ([`benchmarks/`](benchmarks/)).

| Date | Where | Model and client | Done | Input into a wrong window | Said "done" but was not | Median run |
|---|---|---|---|---|---|---|
| 2026-12-26 | X11 (Xvfb, metacity), Nemo, Xed, Chrome | claude-sonnet-5-6, Claude Code 2.1.358 | 99 of 100 | 0 | 0 | 12 s, 4 calls |

The one failure: the server took Chrome putting off the screen saver for the human's input and paused; fixed after this run. All runs are in
`benchmarks/results-2026-12-26.jsonl`. The tasks are short and the screens are clean, so expect less on a busy desktop.
**Not run on KDE, Wayland, Windows or macOS.**

Before and after the token savings of 0.3.0, 2026-12-29: 15 of these tasks, one run each, the same model, both versions side by side.

| Version | Done | Tool calls | Picture tokens | Cost | Time |
|---|---|---|---|---|---|
| before (`51cb97d`) | 15 of 15 | 78 | 76,000 | $1.05 | 235 s |
| after | 15 of 15 | 65 | 61,000 | $0.96 | 215 s |
| with replies in words | 15 of 15 | 50 | 58,000 | $0.81 | 190 s |

One run per task is little: take it as a direction, not as a measurement to the percent. The third row was run later the same day.
Moving a file got worse in it (44 s instead of 22 s): the picture after the drop came too early. That is fixed since, and the tool
descriptions no longer invite full pictures; neither has been measured with a model yet (`benchmarks/results-2026-12-29-*.jsonl`).

```bash
python benchmarks/run.py --out results.jsonl            # hidden displays; uses your Claude login, 100 runs
python benchmarks/run.py --report results.jsonl
```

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
  cleared after the paste and the reply says so. `clipboard("read")` refuses such content too. Not every password
  manager sets that mark: with reading allowed, a password copied from one that doesn't can be read.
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
- [linux-use](https://github.com/StivenKN/linux-use) (Go) is a Claude Code plugin that mirrors Claude's
  own computer use. By its README it works on GNOME and KDE under Wayland (this project is untested on a
  real KDE), and has a headless desktop with VNC.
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
- live tests under a nested sway (Wayland);
- live tests on a headless GNOME Shell in Docker (`scripts/gnome/run.sh` runs the same at home).
- the installation from zero in a clean Ubuntu container (`scripts/clean_install.sh`).

MIT
