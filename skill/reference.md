# Desktop control: details

Read this when something does not go as `SKILL.md` says.

## Pictures

- `screenshot(marks=True)` numbers the elements of the active window: orange from the accessibility tree, green from OCR.
  `grid=True` adds a 100 px grid for aiming by pixels.
- A full picture costs about 1400 tokens. `screenshot(changed=True)` and `look="changed"` send only what differs from your
  last picture; `x0..y1` and `window="active"` a part, in the coordinates of the full one.
- `look="auto"`: words if the window can tell them, else the changed part. `look="full"`: always the whole picture.
- Numbers from `ui_find`, `find_text` and marks expire after any action. In a batch they mean the list from before it.

## Fields

- Tables and formatted text (Linux): `ui_set_text(query=..., text="", html="<table>...</table>")` replaces a field's content,
  `type_text("", html=...)` inserts at the caret. "NOT verified" or "WARNING" means look yourself.
- `clipboard("write", text)` replaces what the user had copied; `clipboard("read")` works only if they allowed it.
- If a list cannot be chosen from directly, the error says so: `ui_click` the list, then the option.

## Waiting and scrolling

- "no change within" and "not quiet within" are a plain no; if a clock or a video is in the way, limit it with `window` or `x0..y1`.
- `scroll(until=...)` stops at once if the text is on the screen already (a menu at the side). "stopped after 30 s": call it again.

## Recipes

- `recipe("save", "report", values={"title": "Algebra"}, last=4)` keeps the last 4 steps; wherever they had "Algebra", the next run
  puts its own `title`. Without `last` the error lists the steps there are. `steps=[...]` keeps steps you write yourself.
- Begin with `focus_window`, and name elements by query: clicks by pixels cannot be kept. `launch` the program before the run.
- A run stops at the first step that fails or is not confirmed and shows the window: go on from there by yourself.
- The texts of the steps are stored on the user's disk: never save a recipe with private data that is not in `values`.

## Gotchas

- **Chrome and Electron (VS Code, Slack, Discord) started normally** show only their toolbar to
  the accessibility tree, not the page. `screenshot(marks=True)` then adds OCR marks for the page.
  Use `find_text` for page content, or restart the app with `launch("chrome")`, which turns page
  accessibility on. Ask the user before restarting their app. On macOS the server can usually
  switch it on without a restart.
- **A screen of your own** (the server's instructions say so when you have one). It starts empty: `launch` what you need. The
  human's windows, clipboard and logins are not there; for a login ask them to do it in the "Claude's screen" window. If `launch`
  brings no window, that app is probably running on the human's screen: say so instead of starting it again. Save files
  before you finish. "was closed" means the human closed the screen: stop and tell them.
- **OCR:** search for one or two distinctive words. OCR may split longer phrases into several
  boxes. A region takes under 1 s, the full screen 1–3 s. Russian and Latin by default.
- **Keys:**
  - xdotool-style names, with aliases (`enter`, `esc`, `pgdn`, `cmd`, `win`).
  - Letters are case-insensitive (`ctrl+L` = `ctrl+l`). Use `shift+` for an uppercase letter, or `type_text`.
  - An unknown name is an error, never a silent no-op.
  - On **macOS** the app shortcuts use `cmd`: `cmd+l`, `cmd+c`, `cmd+Tab`.
- **New lines:** in `type_text`, `\n` inserts a line break without submitting (Shift+Enter in
  chats) on every platform. In a terminal, multi-line text is refused: send one line with
  `type_text(line, enter=True)`. To submit anywhere, use `enter=True` or `key("Return")`.
- `ui_set_text(n, text, enter=True)` brings the element's window to the front before pressing
  Return, and doesn't press it if that fails.
- **Multiple monitors:** `screenshot(monitor=n)` picks a screen (0 = all). By default you get the
  screen with the cursor, and `focus_window` follows the window to its screen.
- **Something broken?** Call `doctor()`. It reports what is missing on this machine.
- **Platforms:**
  - Wayland needs grim/wtype/ydotool, or kdotool on KDE; GNOME needs none of them. COSMIC needs access to `/dev/uinput` for the mouse:
    `doctor()` prints the commands, the human runs them (never you). With several monitors on COSMIC the mouse
    refuses when its position can't be verified, and letter shortcuts on a non-US layout need wtype. On GNOME windows
    can be listed and controlled only with the shell extension (`desktop-control gnome-extension`, the human runs it).
    The takeover check works on GNOME and COSMIC, and on Hyprland and KDE (with kdotool) only for the mouse; elsewhere the
    first action's reply says it is off.
  - macOS: the app running Claude Code needs Screen Recording and Accessibility permission.
  - Windows: apps running as administrator can't be driven unless Claude Code is elevated too.
