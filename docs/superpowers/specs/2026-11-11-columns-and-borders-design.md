# oc-sessions columns and borders — design

Date: 2026-11-11
Status: approved in conversation (follow-up to the TUI polish)
Depends on: `2026-11-11-tui-polish-design.md`

## Intent

Make the table read well without hand-tuned column widths: size the columns
from the data once, keep them stable while the view refreshes, always show
`abandoned` and `challenger` in full, keep a usable TITLE, and use proper
line-drawing glyphs in the TUI.

## Goals

1. Widths come from the rows on screen: each column gets its longest value
   plus a one-space gutter, capped. STATE is fixed at 10 because
   `abandoned` (its longest possible value) must always fit.
2. Widths are computed once (first frame) and **frozen** for the session;
   auto-refresh must not reflow the table. A terminal resize recomputes.
3. TITLE keeps a floor of 8 columns before MODEL/DIR/AGENT are given room,
   so a long model cannot squeeze it out.
4. DIR shows only the last path segment (`/a/b/proj` → `proj`).
5. The TUI draws its rules and the help box with `─ │ ┌ ┐ └ ┘` when the
   output encoding supports them, and with `- | +` otherwise.
   Plain (non-interactive) output stays ASCII-only, always.

## Non-goals

- Per-terminal capability probing beyond the output encoding.
- User-configurable widths.
- Changing which columns exist or what they mean.

## Decisions

### Fixed vs data-driven

| Column | Width |
| --- | --- |
| LAST | 9 |
| AGE | 5 |
| STATE | 10 (or `cols - 56`, min 6, below 66 columns) |
| AGENT | `max(longest+1, 11)`, capped 12; needs 8 to appear |
| DIR | `longest+1` (last segment), capped 24; needs 4 to appear |
| MODEL | `longest+1`, capped 40; needs 8 to appear |
| PARENT | 8 |
| TITLE | floor 8, then all leftover space; hidden below 3 |
| SESSION | 30 |

- Allocation order after STATE: TITLE floor, AGENT, DIR, MODEL, then leftover
  back to TITLE. At narrow widths AGENT is dropped before TITLE is.
- `layout(cols, rows)` returns `{cols, state, agent, dir, model, title}`.
- Callers freeze the result: interactive stores it in state and only
  recomputes on `KEY_RESIZE`; `--watch` recomputes only when the terminal
  width changes; one-shot computes it for its single render.
- `table()` accepts `widths`; when absent it computes them from the rows
  (keeps direct callers and tests simple).

### DIR

`dir_label(path)`: strip trailing slashes, take the basename; empty path →
`-`, `/` → `/`.

### Glyphs

- `line_chars(codec=None)` returns the box/rule set based on the output
  encoding (default `sys.stdout.encoding`), falling back to ASCII on
  `LookupError`/`UnicodeEncodeError`.
- The TUI passes `line_chars()["h"]` as the table rule character and uses
  the full set in `draw_help`.
- `render()` (plain) always uses `-`; no UTF is ever emitted there.

## Cost if wrong

- Frozen widths can truncate an agent/model that appears after startup.
  Accepted: it keeps the table stable, and STATE (the value that motivated
  this) is fixed wide.
- Encoding-based fallback misses a UTF-8 locale on a terminal that cannot
  draw lines. Accepted for testability; the plain path is unaffected.
