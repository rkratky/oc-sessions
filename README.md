# oc-sessions

Live view of your OpenCode sessions: which (sub)agent is running, on which pinned model, doing what -- right now.

Reads the local OpenCode database **read-only**; destructive actions (delete/interrupt/model switch) go through the official `opencode api` CLI.

## Install

```sh
git clone https://github.com/rkratky/oc-sessions.git
cd oc-sessions
ln -s "$PWD/oc-sessions" ~/.local/bin/oc-sessions   # ~/.local/bin must be on PATH
```

Requires `python3` (stdlib only) and the `opencode` CLI (for actions).

## Use

```sh
oc-sessions              # interactive: all sessions (no row limit), primary only
oc-sessions -n 120       # interactive: sessions active in the last 2 hours
oc-sessions --subagents  # interactive: include subagent sessions (dimmed)
oc-sessions --plain      # one-shot plain table
oc-sessions --watch      # plain auto-refresh (non-interactive)
```

Interactive mode has no row limit by default. Non-interactive views (`--plain`, `--watch`, or piped/redirected output) cap the table at 40 rows; pass `-l 0` to remove the row limit.

## Options

| Option                        | Description                                                                                |
| ----------------------------- | ------------------------------------------------------------------------------------------ |
| `-b, --plain`                 | one-shot plain table (no TUI)                                                              |
| `-i, --interactive`           | force interactive (requires a terminal)                                                    |
| `-n, --minutes N`             | only sessions active in the last N minutes (default: all)                                  |
| `-a, --all`                   | show all sessions: live/stalled ones first, then by date (default; kept for compatibility) |
| `-l, --limit N`               | max rows to display (`0` = no limit; default: no limit in interactive mode, 40 otherwise)  |
| `--empty`                     | also show sessions with no model pinned (fixtures/noise)                                   |
| `-p, --primary`               | only show primary sessions (default; kept for compatibility)                               |
| `-s, --subagents`             | also show subagent sessions (dimmed)                                                       |
| `--color auto\|always\|never` | colorize output (default: auto = when on a terminal)                                       |
| `--theme auto\|dark\|light`   | terminal theme (default: auto = query the background color)                                |
| `--watch [SEC]`               | plain auto-refresh every SEC seconds (default 2, min 0.5)                                  |

## Theming

`oc-sessions` queries the terminal background with OSC 11 and picks a dark or
light palette. If the terminal does not answer, it uses `COLORFGBG`; if that
is absent too, it uses monochrome bold/italic text with reverse video for the
cursor row. Terminals with fewer than 256 colors always get the monochrome
fallback.

Primary sessions carry the semantic state colors: `BUSY` accent, `busy?`
warning, `abandoned` danger. Subagent rows are uniformly muted, so the
primary/subagent hierarchy is visible at a glance.

Set `--theme dark` or `--theme light` to skip detection, or export
`OC_THEME=dark|light` for both `oc-sessions` and `oc-agents`. `NO_COLOR` and
`--color never` disable color; `FORCE_COLOR=0` also disables it, while a
non-zero `FORCE_COLOR` forces color on.

## Interactive keys

| Key                     | Action                                                                                                |
| ----------------------- | ----------------------------------------------------------------------------------------------------- |
| `Enter`                 | open the session in `opencode`                                                                        |
| `/`                     | filter by session title (Esc clears, Enter opens)                                                     |
| `d`                     | delete (asks y/n; also deletes child sessions)                                                        |
| `i`                     | interrupt                                                                                             |
| `m`                     | switch model (empty input cancels)                                                                    |
| `p`                     | primary only / include subagents                                                                      |
| `r`                     | refresh                                                                                               |
| `a`                     | toggle 2s auto-refresh                                                                                |
| `A`                     | all sessions / last N minutes                                                                         |
| `D`                     | discard all abandoned sessions in view (asks y/n; deleted transcripts cannot be resumed or restarted) |
| `?` or `h`              | help overlay (Esc closes it)                                                                          |
| `q` or `Esc`            | quit                                                                                                  |
| `↑`/`↓` or `j`/`k`      | select session                                                                                        |
| `Home`/`End` or `g`/`G` | first / last session                                                                                  |
| PgUp/PgDn or `K`/`J`    | move one full page (the number of visible rows)                                                       |

Press `/` to filter the list by session title. The status line becomes the
input field and the list narrows as you type; auto-refresh pauses so rows do
not move under you. `Esc` clears the filter and returns to live view, `Enter`
opens the selected session. Up/Down arrow keys and PgUp/PgDn still move the
selection, and Home/End jump to the ends.

## Bulk cleanup

`D` discards every `abandoned` session in the current view after a y/n confirmation. Deleting a session also deletes its child sessions, and a deleted transcript can never be resumed or restarted -- the confirmation says so. Before each delete, the tool re-checks the claim and skips sessions that have gained one (they became auto-resumable).

Abandoned sessions without a pinned model are only visible -- and only discardable -- with `--empty`.

## Columns

| Column  | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| LAST    | time of the session's last activity                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| AGE     | how long ago that was                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| STATE   | `BUSY` = turn in progress; `busy?` = a turn started but never finished -- its `idle` end-marker never landed -- and it has been silent for 5+ min (interrupted, crashed, or hung); opencode holds its execution claim and tries to auto-resume it at the next service restart (bounded attempts, then the turn is marked failed); `abandoned` = stalled like `busy?` but with **no execution claim**: nothing will ever finish or auto-resume it (only a manual resume can continue the work); `idle` = between turns; `new` = no turn activity yet |
| AGENT   | (sub)agent running the session                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| MODEL   | current model pin -- switch with `m`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| DIR     | project directory (last path segment)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| PARENT  | spawning session; `-` = primary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| TITLE   | session title                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| SESSION | session id                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

With the all-sessions view (the default; `A` toggles back to it), sessions with an in-progress or stalled turn (`BUSY`/`busy?`) float to the top; everything else follows newest-first. The last-N-minutes view stays strictly newest-first.

## Development

Run the test suite from the repository root:

```sh
python3 tests/test_oc_sessions.py
```

## License

GPL-3.0-only. See [LICENSE](LICENSE).
