# oc-sessions

Live view of your OpenCode sessions: which (sub)agent is running, on which pinned model, doing what — right now.

Reads the local OpenCode database **read-only**; destructive actions (delete/interrupt/model switch) go through the official `opencode api` CLI.

## Install

```sh
git clone <this repo>
cd <clone-dir>/oc-sessions
ln -s "$PWD/oc-sessions" ~/.local/bin/oc-sessions   # ~/.local/bin must be on PATH
```

Requires `python3` (stdlib only) and the `opencode` CLI (for actions).

## Use

```sh
oc-sessions            # sessions active in the last 15 min
oc-sessions -n 120     # last 2 hours · --all for everything
oc-sessions --watch    # plain auto-refresh (non-interactive)
oc-sessions -i         # interactive
```

## Options

| Option | Description |
| --- | --- |
| `-n, --minutes N` | show sessions active in the last N minutes (default 15) |
| `-a, --all` | show all sessions: live/stalled ones first, then by date |
| `-l, --limit N` | max rows to display (default 40) |
| `--empty` | also show sessions with no model pinned (fixtures/noise) |
| `--color auto\|always\|never` | colorize output (default: auto = when on a terminal) |
| `--watch [SEC]` | auto-refresh every SEC seconds (default 2, min 0.5) |
| `-i, --interactive` | interactive mode: arrow keys + d/i/m actions |

## Interactive keys

| Key | Action |
| --- | --- |
| `↑`/`↓` or `j`/`k` | select session |
| PgUp/PgDn or `J`/`K` | page |
| `d` | delete (asks y/n; also deletes child sessions) |
| `i` | interrupt |
| `m` | switch model (empty input cancels) |
| `r` | refresh |
| `a` | toggle 2s auto-refresh |
| `A` | show/hide all sessions |
| `D` | discard all abandoned sessions in view (asks y/n; deleted transcripts cannot be resumed or restarted) |
| `q` | quit |

## Columns

| Column | Meaning |
| --- | --- |
| LAST | time of the session's last activity |
| AGE | how long ago that was |
| STATE | `BUSY` = turn in progress · `busy?` = a turn started but never finished — its `idle` end-marker never landed — and it has been silent for 5+ min (interrupted, crashed, or hung); opencode holds its execution claim and tries to auto-resume it at the next service restart (bounded attempts, then the turn is marked failed) · `abandoned` = stalled like `busy?` but with **no execution claim**: nothing will ever finish or auto-resume it (only a manual resume can continue the work) · `idle` = between turns · `new` = no turn activity yet |
| AGENT | (sub)agent running the session |
| MODEL | current model pin — switch with `m` |
| DIR | project directory (last two path segments) |
| PARENT | spawning session; `-` = primary |
| TITLE | session title |
| SESSION | session id (last 8 characters) |

With `--all` (or `A` in the UI), sessions with an in-progress or stalled turn (`BUSY`/`busy?`) float to the top; everything else follows newest-first.

Colors: `--color auto|always|never` (default `auto` — colors on a real terminal, `NO_COLOR` respected). Palette-relative ANSI, so your terminal's dark or light theme picks readable shades: `BUSY` bold cyan, `busy?` yellow (subdued — it's a maybe, not an alert), `abandoned` dim yellow, chrome white, cursor row white on blue.

Bulk cleanup: `D` discards every `abandoned` session in the current view after a y/n confirmation. Deleting a session also deletes its child sessions, and a deleted transcript can never be resumed or restarted — the confirmation says so. Before each delete the tool re-checks the claim and skips sessions that have gained one (they became auto-resumable). Abandoned sessions without a pinned model are only visible — and only discardable — with `--empty`.
