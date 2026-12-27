---
name: setup
description: Set up desktop-control (computer use on Linux) after installing or updating the plugin, choose whether Claude works on the user's screen or on a screen of its own, and check what is missing.
disable-model-invocation: true
---

# Set up desktop-control

1. Run this with a timeout of 10 minutes. It creates a Python environment in the plugin's own folder and prints a check
   of this machine:

   ```bash
   bash "${CLAUDE_PLUGIN_ROOT}/scripts/plugin.sh" setup "${CLAUDE_PLUGIN_DATA}"
   ```

2. Rows with ✗ name what is missing. Show the user one `sudo` command with all missing packages and let them run it
   (`! sudo apt install ...`); never run sudo yourself. `?` means not checked, which is fine.
3. On Linux ask where Claude should work, unless they already said:
   - **on their screen** (default): in the apps they have open;
   - **on a screen of its own, in a window they can watch**: their mouse stays free. Needs `xserver-xephyr`;
   - **on a hidden screen**: for servers. Needs `xvfb`.

   For the last two add `"DESKTOP_SCREEN": "window"` (or `"hidden"`) to `env` in `~/.claude/settings.json`, keeping everything
   else in the file. For the first, remove that key if it is there.
4. If `claude mcp list` also shows a server `desktop` from an earlier `install.sh`, say that both would run side by side and
   offer to remove it with `claude mcp remove desktop -s user`.
5. Tell them to restart Claude Code (or reconnect the server in `/mcp`), and give one thing to try, such as
   "open the calculator and work out 17 × 23".
