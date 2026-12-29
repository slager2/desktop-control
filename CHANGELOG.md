# Changelog

## 0.3.0 (2026-12-30)

The first tagged release. Before it, everybody installed whatever was in `main`.

What is in it, for those who took an early copy:

- **A screen of the agent's own** on X11: in a window you can watch, or hidden (`DESKTOP_SCREEN`).
- **A Claude Code plugin**: two commands and `/desktop-control:setup`.
- **Pop!_OS COSMIC** support, contributed by @disortus.
- Tables and formatted text can be pasted (`html=`); browser fields are filled and read back.
- `window_action`, `clipboard`, `wait_for(gone=True)`, `key(hold_ms=)`, `drag(path=)`, and elements by name inside `batch`.
- **Servers without a screen**: `install.sh --screen hidden`, one command for all missing system packages, and Chrome that cannot start is
  an error instead of "launched" (`DESKTOP_BROWSER_SANDBOX`). Running the installer again keeps the settings of the server.
- **Watch the hidden screen** over VNC and step in: `DESKTOP_VIEW=watch` or `control`, then `desktop-control view`.
- **GNOME on Wayland** without permission dialogs, GNOME 46 and 50. Checked in containers only, not yet on a real desktop. Windows
  need our shell extension: `desktop-control gnome-extension`.
- **Fewer tokens and turns**: `look="changed"`, `wait_for(until=...)`, `scroll(until="text")`, shorter tool descriptions.
- **Replies in words** (Linux): after an action the agent is told what appeared, changed or went away, and what a new dialog asks, so
  it seldom needs a picture. `launch` waits for the window and says what is in it.
- **Lists and elements out of sight** in one step: `ui_set_text` picks an option by its text, `ui_click` scrolls to its element (Linux).
- **Recipes**: a task that worked can be saved and run again with other values, by the agent or with `desktop-control recipe`.
- After a drag the reply waits until the file has really left its old place.
- Reading the screen (OCR) is about twice as fast.
- The plugin now updates with releases, not with every commit.
- Keys and drags wait longer for slow programs, and "no visible change" no longer sounds like a failure: file managers answered late,
  and the agent repeated what had already worked.
- `read_text` really reads long texts page by page. On Windows a button whose answer got lost is not pressed a second time.
- What the agent types on X11 is marked for clipboard managers as not to be kept.
- Limits you can switch on: apps and buttons closed to the agent, read-only mode, a journal, `desktop-control stop`.
- Clicks on X11 take about 0.16 s instead of 0.52 s.
