---
name: desktop-control
description: Drive the user's desktop (Linux X11/Wayland, Windows, macOS) through the `desktop` MCP server — look at the screen, click, type (any language), use keyboard shortcuts, switch and launch apps, press UI elements through the accessibility tree, find text on screen with OCR. Use when the user asks to do something in a desktop app or "on my computer", to look at their screen, or to operate a program that has no API or CLI. For web pages in Chrome prefer the Claude in Chrome extension if it is connected.
---

# Desktop control

The `desktop` MCP server gives you eyes and hands on the user's desktop. You are sharing the
machine with a human: be precise, be brief, and stop when they take over.

## Loop

1. **Look.** `screenshot()` first. Every x/y you pass later is in pixels of the latest screenshot.
   - `marks=True` numbers the clickable elements of the active window; act on them with `ui_click(n)`.
     Orange marks come from the accessibility tree; green ones from OCR (the app had no tree).
   - `grid=True` adds a 100 px grid when you must aim by pixels.
   - `zoom(x0, y0, x1, y1)` reads small text; click coordinates stay in the normal frame.
2. **Act** with the most robust tool that fits:
   | Goal | Tool |
   |---|---|
   | Press a button or menu item that has a name | `ui_find("Сохранить")` → `ui_click(n)` |
   | Fill a text field | `ui_find(role="entry")` → `ui_set_text(n, text)` (reads the value back) |
   | A visible label in an app without a tree (browser page, Electron, game, image) | `find_text("Войти")` → `ui_click(n)` |
   | Anything else without a tree | `click(x, y)` |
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

- **Chrome/Chromium/Electron** expose page elements only when started with accessibility on.
  `launch("chrome")` (also code, slack, discord...) does that; an already running instance does
  not change, so either ask the user to let you restart it, or use `find_text` (OCR) instead.
- **OCR** (`find_text`) takes ~0.3-1.5 s on a region and 2-4 s on the full screen; pass a region
  when you know where to look. It reads Russian and Latin by default.
- **Terminals:** `type_text` pastes with Ctrl+Shift+V (Shift+Insert in xterm/urxvt) automatically.
- **Keys** use xdotool names. Common aliases (`enter`, `esc`, `pgdn`, `cmd`) are translated.
  An unknown name is an error, not a silent no-op.
- **Multiple monitors:** `screenshot(monitor=n)` picks a screen (0 = all). By default you get the
  screen with the cursor, and coordinates follow the last screenshot.
- **Something broken?** Call `doctor()`.
- **Platform notes** (`doctor()` reports what is missing on this machine):
  - Wayland: needs ydotool/wtype/grim (wlroots, Hyprland, sway) or kdotool (KDE); GNOME Wayland
    has the weakest window control. The human-takeover check uses pointer position only.
  - macOS: the app running Claude Code needs Screen Recording and Accessibility permission.
  - Windows: an app running as administrator can't be driven unless Claude Code is elevated too.
