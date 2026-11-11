# oc-sessions columns and borders Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Size table columns once from the data (frozen while refreshing, with `abandoned` and `challenger` guaranteed), show only the last DIR segment, and use UTF line drawing in the TUI while keeping plain output ASCII-only.

**Architecture:** `layout(cols, rows)` becomes data-driven and returns a widths dict including `cols`; callers freeze it (interactive state, `--watch` loop) and pass it through `render()` into `table()`. `dir_label()` trims the directory. `line_chars()` picks box glyphs from the output encoding; only the curses path uses it.

**Tech Stack:** Python 3 stdlib, pytest/unittest, pty-driven tests.

**Spec:** `oc-sessions/docs/superpowers/specs/2026-11-11-columns-and-borders-design.md`

## Global Constraints

- Work in `/home/rkratky/git/gh/rkratky/ai-tools/.worktrees/oc-sessions-tui-polish` on branch `oc-sessions-tui-polish`.
- Do **not** commit unless the user explicitly asks.
- Python 3 stdlib only; no new dependencies.
- Keep the existing style: 4-space indent, comments explain *why*.
- Run tests from `oc-sessions/`: `python3 -m pytest -q`.
- Plain (`--plain`, piped, `--watch`) output must remain pure ASCII.
- The tool reads the DB read-only; actions go through `opencode api`.

## Review Focus

- Widths must not change between auto-refresh frames.
- TITLE must survive a very long model at 100 columns.
- A terminal resize must re-lay-out without crashing.
- Plain output must contain no non-ASCII bytes even with a UTF-8 locale.
- A C locale in the TUI must fall back to `- | +` without crashing.

---

### Task 1: Data-driven, frozen column widths + DIR basename

**Files:**
- Modify: `oc-sessions` (`dir_label`, `layout`, `table`, `render`, `main` watch loop, interactive `draw`/state)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: `fetch()` rows (`state`, `agent`, `model`, `directory`, `title`).
- Produces: `dir_label(path: str) -> str`; `layout(cols: int, rows=()) -> dict` with keys `cols`, `state`, `agent`, `dir`, `model`, `title`; `table(..., widths=None)`, `render(..., widths=None)`.

- [ ] **Step 1: Write the failing tests**

Add to `TestTable`:

```python
    def test_dir_label(self):
        self.assertEqual(mod.dir_label("/a/b/proj/"), "proj")
        self.assertEqual(mod.dir_label("/"), "/")
        self.assertEqual(mod.dir_label(""), "-")

    def test_layout_fits_longest_values(self):
        rows = [{
            "state": "abandoned", "agent": "challenger",
            "model": "prov/" + "m" * 30, "directory": "/a/b/proj",
            "title": "a title",
        }]
        w = mod.layout(140, rows)
        self.assertEqual(w["state"], 10)
        self.assertEqual(w["agent"], 11)
        self.assertGreaterEqual(w["title"], 8)

    def test_title_floor_at_100_cols(self):
        rows = [{
            "state": "idle", "agent": "general",
            "model": "prov/" + "m" * 80, "directory": "/a/b/proj",
            "title": "a title",
        }]
        w = mod.layout(100, rows)
        self.assertGreaterEqual(w["title"], 8)
        self.assertLessEqual(w["model"], 40)

    def test_frozen_widths_ignore_new_long_values(self):
        rows, _ = mod.fetch(None, True, 100)
        w = mod.layout(140, rows)
        title_w = w["title"]
        grown = [dict(r) for r in rows]
        grown[0]["model"] = "x" * 200
        grown[0]["title"] = "z" * 200
        lines, _, _ = mod.table(grown, 0, 140, widths=w)
        self.assertEqual(len({len(line) for line in lines[2 : 2 + len(grown)]}), 1)
        self.assertEqual(w["title"], title_w)  # table() must not mutate widths
        self.assertGreaterEqual(w["title"], 8)

    def test_dir_column_has_last_segment_only(self):
        rows, _ = mod.fetch(None, True, 100)
        lines, _, _ = mod.table(rows, 0, 140)
        text = "\n".join(lines)
        self.assertIn("proj", text)
        self.assertNotIn("oc-sessions-test-", text)  # the temp root segment
```

Update `test_style_tokens`: the abandoned row now fits, so assert
`self.assertIn("abandoned ", lines[gone_idx])` instead of `"aban… "`.

Replace `test_layout_agent_wider` with the three layout tests above (delete the
old fixed-width expectations).

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "dir_label or layout_fits or title_floor or frozen_widths or dir_column or style_tokens"`

Expected: FAIL — no `dir_label`, `layout` takes only `cols`, `table` has no `widths`, the abandoned state still truncates.

- [ ] **Step 3: Implement**

- Add `dir_label(path)` (strip trailing `/`, basename; empty → `-`; `/` → `/`).
- Rewrite `layout(cols, rows=())` per the spec: STATE = 10 when `cols >= 66` else `max(6, cols - 56)`; reserve TITLE floor 8+gap; then AGENT (`max(longest+1, 11)` capped 12, needs 8), DIR (capped 24, needs 4), MODEL (capped 40, needs 8); leftover to TITLE; return the `cols` key too.
- `table(rows, more, cols, hint=None, widths=None)`: use `widths or layout(cols, rows)`; truncate STATE with `tr(state, w["state"] - 1)` padded to `w["state"]`; render DIR with `dir_label`.
- `render(..., widths=None)` passes it to `table`.
- `--watch`: compute `widths` from the first successful fetch and reuse; recompute only when `shutil.get_terminal_size().columns` changes.
- Interactive: `state["widths"] = None`; in `draw()` compute `layout(c, rows)` when missing or `cols` differs; pass `widths=` to `table`; on `KEY_RESIZE` set `state["widths"] = None`.
- One-shot keeps calling `render` without widths.

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "dir_label or layout or title_floor or frozen_widths or dir_column or style_tokens or table"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass.

---

### Task 2: UTF line drawing in the TUI, ASCII plain

**Files:**
- Modify: `oc-sessions` (`line_chars`, `table` rule parameter, `draw_help`, interactive `draw`)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: `table()`/`draw_help` from Task 1.
- Produces: `line_chars(codec=None) -> dict` with `h`, `v`, `tl`, `tr`, `bl`, `br`; `table(..., rule="-")`.

- [ ] **Step 1: Write the failing tests**

Add to `TestTable`:

```python
    def test_line_chars_fallback(self):
        ch = mod.line_chars("ascii")
        self.assertEqual((ch["h"], ch["v"], ch["tl"], ch["tr"]), ("-", "|", "+", "+"))
        ch = mod.line_chars("utf-8")
        self.assertEqual((ch["h"], ch["v"], ch["tl"]), ("─", "│", "┌"))
```

Add to `TestColor`:

```python
    def test_plain_output_is_ascii_only(self):
        p = self.run_cli("--plain", "--color", "never")
        self.assertEqual(p.returncode, 0, p.stderr)
        p.stdout.decode("ascii")  # raises if any UTF-8 slipped into plain output
```

Add to `TestInteractive`:

```python
    def test_interactive_uses_unicode_rules(self):
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root)
        self.assertIn("─".encode(), out)

    def test_interactive_help_box_uses_unicode(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"?", 0.8], root=self.root)
        self.assertIn("┌".encode(), out)

    def test_interactive_ascii_fallback_in_c_locale(self):
        out, alive, rc = run_pty(
            self.iargs("--color", "never"),
            keys=[b"?", 0.8],
            root=self.root,
            extra_env={"LC_ALL": "C", "LANG": "C"},
        )
        self.assertNotIn("─".encode(), out)
        self.assertNotIn("┌".encode(), out)
        self.assertIn(b"Home", plain(out))
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "line_chars or ascii_only or unicode_rules or help_box_uses or ascii_fallback"`

Expected: FAIL — no `line_chars`; rules are `-`; the help box is `+ - |`.

- [ ] **Step 3: Implement**

- Add `line_chars(codec=None)`: try encoding `─ │ ┌ ┐ └ ┘` with `codec or sys.stdout.encoding or "ascii"`; return the UTF set, else `{"h": "-", "v": "|", "tl": "+", "tr": "+", "bl": "+", "br": "+"}`.
- `table(..., rule="-")`: build both rules with `rule`.
- Interactive `draw()`: pass `rule=line_chars()["h"]` to `table`.
- `draw_help()`: build the top/bottom borders from `tl/h/tr` and `bl/h/br`, sides from `v`.
- `render()` keeps the default `-` (plain output stays ASCII).

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "line_chars or ascii_only or unicode_rules or help_box or ascii_fallback or help_overlay or non_utf8"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass.

---

### Task 3: Documentation

**Files:**
- Modify: `README.md` (Columns, interactive/color notes)

- [ ] **Step 1: Update the README**

- DIR: "last path segment".
- Note that column widths are sized from the sessions on screen and stay
  fixed while the view refreshes (a terminal resize re-lays them out), with
  `abandoned` and `challenger` always fully visible and TITLE keeping a floor.
- Note that the TUI uses box-drawing characters when the locale supports
  them and falls back to `- | +`; plain output is always ASCII.

- [ ] **Step 2: Verify**

Run: `python3 oc-sessions --help` and `python3 -m pytest -q`

Expected: help output unchanged for flags; all tests pass; `git status --short`
shows only intended files, uncommitted.

---

## Self-Review

- **Spec coverage:** widths/freeze/DIR (Task 1), glyphs (Task 2), docs (Task 3).
- **Step scan:** each step names the exact test or signature; no placeholders.
- **Type consistency:** `layout()` returns `cols`; `table(..., widths=, rule=)`; `render(..., widths=)`; `line_chars()["h"]` used by both rule call sites.
- **Review Focus tests:** frozen widths (`test_frozen_widths_ignore_new_long_values`), TITLE floor (`test_title_floor_at_100_cols`), resize (existing pty resize tests + `widths=None` on `KEY_RESIZE`), plain ASCII (`test_plain_output_is_ascii_only`), C-locale fallback (`test_interactive_ascii_fallback_in_c_locale`).
- **Proportion:** code blocks are test assertions; the builder writes the bodies.
