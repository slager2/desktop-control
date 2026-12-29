---
name: setup
description: Set up desktop-control (computer use on Linux) after installing or updating the plugin, choose whether Claude works on the user's screen or on a screen of its own, and check what is missing.
argument-hint: "[mine|window|hidden]"
disable-model-invocation: true
---

# Set up desktop-control

1. On Linux ask where Claude should work, unless they already said ("$ARGUMENTS") or this is an update:
   - `mine`, **on their screen** (default): in the apps they have open;
   - `window`, **on a screen of its own, in a window they can watch**: their mouse stays free;
   - `hidden`, **on a hidden screen**: for servers, also without a monitor.
2. Run this with a timeout of 10 minutes, with their choice at the end (leave `--screen` out for an update and on macOS). It creates
   a Python environment in the plugin's own folder, remembers the choice, and prints a check of this machine:

   ```bash
   bash "${CLAUDE_PLUGIN_ROOT}/scripts/plugin.sh" setup "${CLAUDE_PLUGIN_DATA}" --screen mine
   ```

3. If packages are missing, the output has one command for all of them. Show the user exactly that command and let them run it
   (`! sudo apt install ...`); never run sudo yourself. Then run step 2 again. Other rows with ✗ say what to do. `?` means not
   checked, which is fine.
4. If `env` in `~/.claude/settings.json` has a `DESKTOP_SCREEN` from an earlier setup, it wins over the choice made here: offer to
   remove that key, and keep everything else in the file.
5. If `claude mcp list` also shows a server `desktop` from an earlier `install.sh`, say that both would run side by side and
   offer to remove it with `claude mcp remove desktop -s user`.
6. Tell them to reconnect the server in `/mcp`, and give one thing to try, such as "open the calculator and work out 17 × 23".
