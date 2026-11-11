# oc-sessions TUI polish — design

Date: 2026-11-11
Status: approved in conversation (8 requested items + 2 follow-up amendments)

## Intent

Make `oc-sessions` pleasant to live in: open the interactive view by default,
show the useful set of sessions by default (all, primary only), keep the table
header readable while scrolling, and make navigation/help behave the way a
pager-trained user expects.

## Goals

1. The header row (and its rule) stays pinned at the top; scrolling data rows
   never hides it. This also fixes the "header never comes back" bug.
2. Header column labels are bold.
3. Interactive is the default for a TTY; a plain one-shot mode remains.
4. Default view is all sessions, primary sessions only.
5. Subagent rows are visually less prominent; `BUSY` subagents stay
   recognisable but are less prominent than `BUSY` primary rows.
6. `Home`/`End` (and `g`/`G`) jump to the first/last row.
7. `PgUp`/`PgDn` (and `J`/`K`) move by the real number of visible data rows.
8. `?` or `h` opens a help overlay listing every key; `Esc` closes it. `Esc`
   on the list still quits.

## Non-goals

- Mouse support, column resizing, sorting/filtering beyond what exists.
- Any new dependency; the script stays Python 3 stdlib only.
- Changing the DB schema or the `opencode api` action layer.

## Anti-goals

- A TUI that traps a non-interactive caller (pipes, cron, `--watch` scripts).
- Losing the plain-text table, which is scriptable and testable.
- A help overlay that can leave the screen in a broken state after resize.

## Constraints

- Single script (`oc-sessions`) plus its unittest suite; no new files needed at
  runtime.
- Read-only DB access; destructive actions still go through `opencode api`.
- `--color auto|always|never` and `NO_COLOR` continue to work in both modes.
- Existing CLI flags remain accepted where their meaning is unchanged.

## Approaches considered

### Sticky header vs. scroll-into-view repair

Repairing the scroll arithmetic (allow `scroll` back to 0) would keep the
header as an ordinary body line. It would also consume two rows of body and
still let the header disappear while browsing. Pinning the header and the
trailing rule/summary outside the scroll window is simpler to reason about and
matches the request directly. **Chosen: pinning.**

### Help: overlay vs. separate screen

A separate screen needs its own state machine and a return path. The table is
already fully redrawn each frame, so an overlay drawn on top costs one function
and one modal `getch()` loop. **Chosen: overlay** (falls back to a full-window
box when the terminal is too small for a decorative border).

### Subagent prominence

Options: a `SUB` tag in the STATE column, a dim SGR on the whole row, or hiding
subagents by default (already the default filter). A tag costs column width;
dimming is what was asked and composes with the existing per-state styles.
**Chosen: dim attribute.** `BUSY` subagents get cyan without bold (still
cyan/BUSY, less loud than the bold-cyan primary `BUSY`).

## Decisions

### CLI

| Flag | Meaning |
| --- | --- |
| (none) | interactive TUI on a TTY; plain table otherwise |
| `-b`, `--plain` | one-shot plain table (old default behaviour) |
| `-i`, `--interactive` | force interactive (still requires a TTY) |
| `-a`, `--all` | all sessions (now the default; kept as a no-op for compatibility) |
| `-n`, `--minutes N` | restrict to sessions active in the last N minutes |
| `-p`, `--primary` | primary sessions only (now the default; kept for compatibility) |
| `-s`, `--subagents` | also show subagent sessions (dimmed) |
| `--watch [SEC]` | plain auto-refresh loop; never interactive |

- Piped stdout is never interactive.
- If the initial fetch returns no sessions, print the plain table (header + empty
  hint) and exit instead of entering curses.
- `A` in the TUI toggles all ↔ the `-n` window (default window 15 min when `-n`
  is not given).
- `p` in the TUI toggles primary-only ↔ include subagents.

### Table / styles

- `table()` keeps its current line order and indexes (`0` header, `1` rule,
  `2...` rows, trailing `-n more` line, rule, summary). The TUI splits those
  lines into pinned top (2), scrollable rows (`2 : 2 + len(rows)`), optional
  "more" line, and pinned bottom (rule + summary).
- New style token `hdr` for the bold header line; rule stays `chrome`.
- Subagent rows carry `sub=True` in the row dict (derived from `parent`) and
  get `A_DIM` in curses / `\x1b[2m` in ANSI, layered on their state style.
  Exception per amendment: a `BUSY` subagent renders cyan **without** bold
  (not dimmed) so it reads as busy but is quieter than a primary `BUSY`.
- The header labels themselves are bold in both renderers.

### Interactive keys

| Key | Action |
| --- | --- |
| `↑`/`↓`, `j`/`k` | move selection |
| `Home`/`End`, `g`/`G` | first/last row |
| `PgUp`/`PgDn`, `K`/`J` | move by one visible page |
| `?`/`h` | help overlay |
| `Esc` | close help overlay; quit from the list |
| existing keys | unchanged (`Enter`, `d`, `i`, `m`, `p`, `r`, `a`, `A`, `D`, `q`) |

- Page size = number of data rows the viewport can show, computed after the
  pinned header and footer/hint rows are subtracted (minimum 1).
- Help overlay: bordered box, centred; lists key/description pairs in two
  columns if they fit, else one. `Esc`, `?`, `h`, `q`, `Enter` close it. A
  resize while open redraws the box. Closing always returns to the list with
  selection/scroll intact.
- The status/hint bar gains `? help` (and the existing segments shrink/are
  dropped whole when the terminal is narrow).

## Left to the builder

- Exact help-box layout and wrapping.
- Whether `more` line is pinned with the footer (recommended) or scrolls.
- Test shape for the overlay (pty-driven, substring assertions on key names).
