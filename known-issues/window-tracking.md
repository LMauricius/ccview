# Known issues: window tracking and focus

## 1. Retitle probe leaves the tag as the window title on timeout (medium)

In `x11_find`, the original title is restored only when the tag is found. If no window shows the tag within 0.6 s (the terminal ignores OSC 2, or a tab is in the background), the window keeps the title `ccview-<pid>-<pid>` until the program inside sets a new one.

The restore also writes back `_NET_WM_NAME`, which is often the terminal's decorated title (profile prefix, host name, and so on) rather than what the program set. Each focus can therefore nest decorations. On KWin the caption includes the terminal's suffix (for example ` — Konsole`), so a restore there always nests it. This only happens when one terminal process owns several windows.

## 2. Retitle probe races with other output on the same tty (low)

The OSC 2 sequence is written straight to the target tty while Claude Code (or, for `focus(*self.here)` from the `watch` thread, ccview's own curses UI) may be in the middle of writing an escape sequence. An interleaved write can corrupt that sequence on screen.

## 3. tmux: a detached session counts as open (low)

`tmux_client` picks the best client by `(same session, activity)`, but falls back to any client when none is attached to the pane's session. `has_window` then reports the pane as visible, and Enter runs `switch-client` on that unrelated client, taking it away from what it was showing. Return `()` when no client shows the pane's session, or document the switch as intended.

## 4. `watch` reacts to windows it did not open (low)

`known` starts empty, so the first pass adopts every existing `--run` wrapper, including ones from an earlier or a parallel ccview. When any of them closes, this ccview steals focus. With two instances running, both jump to the front.

## 5. Wayland fallback marks any local tty as open (low, by design)

When `WAYLAND_DISPLAY` is set and the backend cannot see every window (anything but KDE, or KDE without `gdbus`), `has_window` treats every non-SSH tty as visible. A session in a detached `screen`, or on a virtual console, shows as OPEN, and Enter then reports that Wayland prevents switching.

## 6. KWin backend relies on KRunner's window switcher (low)

`KWin` uses `/WindowsRunner` (`org.kde.krunner1`) and `getWindowInfo`, which are present in Plasma 6 but are not a documented public API. Match ids are taken as returned (`<n>_{uuid}`), and the uuid is split off after the first `_`. If KWin changes either, detection falls back to the Wayland heuristic and focus to the BEL fallback, without an error.
