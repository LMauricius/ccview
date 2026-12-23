# Known issues: window tracking and focus

## 1. `launched()` never matches when the file is named `ccview.py` (high)

`open_window` starts the wrapper as `python3 /abs/path/ccview.py --run <key> ...`, but `launched()` searches for `ccview --run (\S+) `. The text `ccview.py --run` does not match, so `launched()` returns nothing unless the script is installed under the exact name `ccview`.

Consequences:
- `App.watch` never sees a launched window, so ccview does not come back to the front when one closes.
- `opening` entries are never cleared early. A second Enter on a freshly opened session reports "Still opening..." for the full `OPENING` (10 s), even after the window is up.
- Open detection still works, but only by luck: the `claude ... --resume|attach <id>` regex in `terminals()` matches the wrapper's command line too.

Fix: match the script's own basename, e.g. `re.escape(os.path.basename(__file__)) + r" --run (\S+) "`, or pass a fixed marker argument.

## 2. Retitle probe leaves the tag as the window title on timeout (medium)

In `x11_find`, the original title is restored only when the tag is found. If no window shows the tag within 0.6 s (the terminal ignores OSC 2, or a tab is in the background), the window keeps the title `ccview-<pid>-<pid>` until the program inside sets a new one.

The restore also writes back `_NET_WM_NAME`, which is often the terminal's decorated title (profile prefix, host name, and so on) rather than what the program set. Each focus can therefore nest decorations.

## 3. Retitle probe races with other output on the same tty (low)

The OSC 2 sequence is written straight to the target tty while Claude Code (or, for `focus(*self.here)` from the `watch` thread, ccview's own curses UI) may be in the middle of writing an escape sequence. An interleaved write can corrupt that sequence on screen.

## 4. tmux: a detached session counts as open (low)

`tmux_client` picks the best client by `(same session, activity)`, but falls back to any client when none is attached to the pane's session. `has_window` then reports the pane as visible, and Enter runs `switch-client` on that unrelated client, taking it away from what it was showing. Return `()` when no client shows the pane's session, or document the switch as intended.

## 5. `watch` reacts to windows it did not open (low)

`known` starts empty, so the first pass adopts every existing `--run` wrapper, including ones from an earlier or a parallel ccview. When any of them closes, this ccview steals focus. With two instances running, both jump to the front.

## 6. Wayland fallback marks any local tty as open (low, by design)

When `WAYLAND_DISPLAY` is set, `has_window` treats every non-SSH tty as visible. A session in a detached `screen`, or on a virtual console, shows as OPEN, and Enter then reports that Wayland prevents switching.
