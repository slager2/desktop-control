# Changelog

## 0.3.0 (unreleased)

The first tagged release. Before it, everybody installed whatever was in `main`.

What is in it, for those who took an early copy:

- **A screen of the agent's own** on X11: in a window you can watch, or hidden (`DESKTOP_SCREEN`).
- **A Claude Code plugin**: two commands and `/desktop-control:setup`.
- **Pop!_OS COSMIC** support, contributed by @disortus.
- Tables and formatted text can be pasted (`html=`); browser fields are filled and read back.
- `window_action`, `clipboard`, `wait_for(gone=True)`, `key(hold_ms=)`, `drag(path=)`, and elements by name inside `batch`.
- **Servers without a screen**: `install.sh --screen hidden`, one command for all missing system packages, and Chrome that cannot start is
  an error instead of "launched" (`DESKTOP_BROWSER_SANDBOX`). Running the installer again keeps the settings of the server.
- Limits you can switch on: apps and buttons closed to the agent, read-only mode, a journal, `desktop-control stop`.
- Clicks on X11 take about 0.16 s instead of 0.52 s.
