# Known issues: terminal and escape-sequence safety

## 1. Restored window title is written to the tty unfiltered (low)

`x11_find` restores the previous title with `b"\033]2;" + old[w] + b"\007"`. `old[w]` comes from the X window name, which any program inside the terminal (including one on a remote host over SSH) can set. A title containing `BEL` or `ESC` ends the OSC string early, and the following bytes are interpreted as terminal control sequences.

Modern terminals disable the dangerous reports (such as title reporting), so the practical risk is low. Still, the title should be filtered with the same rule as `clean()` (drop non-printable characters) before it is written back.

Row text shown in the TUI is already filtered by `clean()`, so transcript content cannot inject escape sequences into ccview's own screen.

## 2. `curses.use_default_colors()` fails on terminals without colour (low)

On a monochrome `TERM` (e.g. `vt100`), `use_default_colors()` raises `curses.error`, and ccview exits with a traceback. Guard the colour setup with `curses.has_colors()`.

## 3. Malformed `$TERMINAL` crashes the UI on Enter (low)

`terminal_argv` calls `shlex.split` on `$TERMINAL` and the GNOME setting without catching `ValueError`. An unbalanced quote raises inside `App.open`, which ends the curses session.
