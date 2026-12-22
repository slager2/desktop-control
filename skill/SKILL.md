---
name: desktop-control
description: Drive the user's Linux X11 desktop through the `desktop` MCP server — look at the screen, click, type (any language), use keyboard shortcuts, switch and launch apps, read and press UI elements through the accessibility tree. Use when the user asks to do something in a desktop app or "on my computer", to look at their screen, or to operate a program that has no API or CLI. For web pages in Chrome prefer the Claude in Chrome extension if it is connected.
---

# Desktop control

The `desktop` MCP server gives you eyes and hands on an X11 desktop. You are sharing the
machine with a human: be precise, be brief, and stop when they take over.

## Loop

1. **Look.** `screenshot()` first. Every x/y you pass later is in pixels of the latest screenshot.
   - `marks=True` numbers the clickable elements of the active window; act on them with `ui_click(n)`.
   - `grid=True` adds a 100 px grid when you must aim by pixels.
   - `zoom(x0, y0, x1, y1)` reads small text; click coordinates stay in the normal frame.
2. **Act** with the most robust tool that fits:
   | Goal | Tool |
   |---|---|
   | Press a button or menu item that has a name | `ui_find("Сохранить")` → `ui_click(n)` |
   | Fill a text field | `ui_find(role="entry")` → `ui_set_text(n, text)` (reads the value back) |
   | Anything without an accessibility tree (games, canvas, many Electron apps) | `click(x, y)` |
   | Type into whatever has focus | `type_text(text, enter=...)` |
   | Shortcuts | `key("ctrl+l")`, `key("Down Down Return")` |
   | Switch or start apps | `list_windows`, `focus_window`, `launch` |
   | Read a window without a screenshot | `read_text(window)` |
3. **Verify.** Pass `look=True` to get a screenshot back with the result. If a result says
   "экран не изменился", the action probably missed. Look again instead of repeating it blindly.
4. **Chain** only steps you are sure of with `batch([...])`. It stops at the first error.

Element numbers from `ui_find`/`marks` expire after any action. Ask for fresh ones instead of reusing them.

## Rules

- **Human takeover.** If a tool says the human moved the mouse or used the keyboard, stop. Tell
  them what you were doing and ask before calling `resume`.
- **Never** type passwords, card numbers or one-time codes, and never solve CAPTCHAs: ask the
  human to do that part. `ui_click`/`ui_set_text` refuse password fields on their own.
- **Confirm first** before anything that sends, posts, buys, deletes or can't be undone, unless
  the user's request already said exactly that.
- **Check the target window** before typing: `screenshot` shows the active window's title. Text
  typed into the wrong window can end up in a chat or a terminal.
- Don't move windows or close things the user did not ask about.

## Gotchas

- **Chrome/Chromium/Electron** expose no page elements to AT-SPI unless accessibility is on
  (`--force-renderer-accessibility`, or an active screen reader). Work by screenshot there, or use
  the Chrome extension.
- **Terminals:** `type_text` pastes with Ctrl+Shift+V (Shift+Insert in xterm/urxvt) automatically.
- **Keys** use xdotool names. Common aliases (`enter`, `esc`, `pgdn`, `cmd`) are translated.
  An unknown name is an error, not a silent no-op.
- **Multiple monitors:** `screenshot(monitor=n)` picks a screen (0 = all). By default you get the
  screen with the cursor, and coordinates follow the last screenshot.
- **Something broken?** Call `doctor()`.
- **Wayland is not supported.** On a Wayland session tell the user, and don't try workarounds.
