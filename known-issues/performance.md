# Known issues: background cost

None of these are bugs on their own, but together they keep ccview busy while it sits idle.

## 1. `ps` over all processes twice per second

`App.watch` runs `ps -axww` every 0.5 s, and `load` and `App.open` run it again. On a busy machine each call costs tens of milliseconds of CPU. On Linux, reading `/proc/<pid>/stat` only for the known wrapper pids would be far cheaper. Alternatively, the wrapper could hold a pipe or a lock file whose closing signals that it exited.

## 2. `claude agents` every 4 seconds

Each refresh starts a Node.js process. That is the dominant idle cost, and it runs even when nothing has changed.

## 3. tmux queried once per open row

`has_window` calls `tmux_client` for each terminal found, and every call runs `tmux list-panes -a` (plus `list-clients` on a match). Query both once per refresh and look panes up in a dict.

## 4. Focus probing blocks the UI

`x11_find` can sleep up to 0.6 s per multi-window terminal while holding the `X11` lock, on the UI thread (Enter) or the `watch` thread. The key press feels frozen for that time, and the `poll` thread waits on the lock.
