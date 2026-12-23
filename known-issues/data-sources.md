# Known issues: transcripts and agent data

## 1. Unexpected `claude agents --json` shapes are not validated (medium)

`load_agents` returns whatever `json.loads` produces. A top-level object instead of a list, a non-dict entry, or a `startedAt` that is not a number (e.g. an ISO string) raises in `load`. The TUI survives this through the `poll` catch-all, but the whole list disappears behind "refresh failed". `ccview --list` crashes with a traceback. Since this output format is not under our control, `load_agents` should check that it got a list of dicts and coerce the fields it reads.

## 2. Sessions without a detected title are hidden (low)

`read_transcript` returns no row when it finds no custom title, AI title, summary or plain user prompt. `user_text` skips any prompt that starts with `<` (slash commands, and also pasted HTML or XML). A session that only ran slash commands, or whose first real prompt lies beyond the first 128 KiB, never appears in the history view. Show these sessions with a placeholder name instead.

## 3. Agents without `id` and `sessionId` share one key (low)

`key_of` returns `None` for such rows. Selection tracking, `opening` and `terminals()` then treat all of them as the same session.

## 4. `_cache` never drops deleted transcripts (low)

Entries for removed `.jsonl` files stay in `_cache` for the life of the process. The growth is small, but it is unbounded. Rebuild the cache from the paths seen in each `load` pass.

## 5. Agents with no `startedAt` and no transcript show a huge age (cosmetic)

`ts` falls back to `0`, so `age()` prints roughly `20000d`.
