# oc-sessions TUI polish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `oc-sessions` interactive-by-default, all-sessions/primary-only by default, with a pinned bold header, real paging, Home/End, a help overlay, and visually quieter subagent rows.

**Architecture:** All runtime changes stay inside the single `oc-sessions` script. `main()` computes mode/defaults and hands them to `interactive()`; `fetch()` tags each row with `sub`; `table()` emits richer style tokens (`hdr`, `*_sub`); the curses `draw()` splits pinned header/footer from a scrollable row window; a `HELP` table feeds both the hint bar and a modal overlay.

**Tech Stack:** Python 3 stdlib (`sqlite3`, `curses`, `argparse`), pytest/unittest, pty-driven tests.

**Spec:** `oc-sessions/docs/superpowers/specs/2026-11-11-tui-polish-design.md`

## Global Constraints

- Work in `/home/rkratky/git/gh/rkratky/ai-tools/.worktrees/oc-sessions-tui-polish` on branch `oc-sessions-tui-polish`.
- Do **not** commit unless the user explicitly asks. Leave changes uncommitted; ignore any "Commit" habit.
- Python 3 stdlib only; no new dependencies.
- Keep the existing style: 4-space indent, comments explain *why*, no unrelated refactors.
- Run tests from `oc-sessions/`: `python3 -m pytest -q`.
- The tool reads the DB read-only; actions go through `opencode api`.
- `--color auto|always|never` and `NO_COLOR` keep working in both modes.
- Piped stdout must never start curses.

## Review Focus

- Piped/`--watch` invocations must stay plain and exit normally.
- An empty result must print the table + hint, never hang in curses.
- A `BUSY` subagent must still read as busy (cyan) while being quieter than a bold primary `BUSY`.
- `Esc` must close help but still quit from the list.
- Paging at terminal heights smaller than the header+footer must not crash or move by zero.

---

### Task 1: New defaults and CLI

**Files:**
- Modify: `oc-sessions` (`main`, `interactive` state/refetch, `empty_hint`, `fetch` row dict)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `fetch(...)` rows gain `sub: bool`; `main()` resolves `minutes = None if args.all or args.minutes is None else args.minutes` and `primary_only = args.primary and not args.subagents`; `interactive(args, window)` where `window` is the minutes value used by the `A` toggle (default 15).

- [ ] **Step 1: Write the failing tests**

Add to `TestInteractive`:

```python
    def test_interactive_is_default_on_tty(self):
        out, alive, rc = run_pty([sys.executable, SCRIPT], keys=[0.8], root=self.root)
        self.assertTrue(alive)
        self.assertIn(b"q quit", plain(out))  # the TUI hint bar only exists in curses

    def test_plain_flag_prints_table_once(self):
        out, alive, rc = run_pty(
            [sys.executable, SCRIPT, "--plain"], keys=[0.8], root=self.root
        )
        self.assertFalse(alive)
        self.assertIn(b"shown", plain(out))
        self.assertNotIn(b"q quit", plain(out))

    def test_default_is_all_sessions(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "--plain", "--color", "never"],
            capture_output=True, text=True, env=make_env(self.root), timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("s_F5old", p.stdout)  # 2 h old: only visible in the all view

    def test_primary_is_default_and_subagents_flag_includes(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        p = subprocess.run(
            [sys.executable, SCRIPT, "--plain", "--color", "never"],
            capture_output=True, text=True, env=make_env(self.root), timeout=30,
        )
        self.assertNotIn("ses_B1busy", p.stdout)
        p = subprocess.run(
            [sys.executable, SCRIPT, "--plain", "--subagents", "--color", "never"],
            capture_output=True, text=True, env=make_env(self.root), timeout=30,
        )
        self.assertIn("ses_B1busy", p.stdout)

    def test_empty_view_does_not_enter_tui(self):
        import tempfile
        root = tempfile.mkdtemp(prefix="oc-sessions-none-", dir="/tmp/opencode")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        db = os.path.join(root, ".local/share/opencode/opencode.db")
        os.makedirs(os.path.dirname(db), exist_ok=True)
        con = sqlite3.connect(db)
        con.executescript(SCHEMA)
        con.close()
        out, alive, rc = run_pty([sys.executable, SCRIPT], keys=[0.8], root=root)
        self.assertFalse(alive, "an empty view must not wait in curses")
        self.assertIn(b"no sessions found", plain(out))
```

Add to `TestFetch`:

```python
    def test_sub_flag_marks_children(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        rows, _ = mod.fetch(None, True, 100, False)
        by_sid = {r["sid"]: r for r in rows}
        self.assertTrue(by_sid["ses_B1busy"]["sub"])
        self.assertFalse(by_sid["ses_A0idle"]["sub"])
```

Update `TestEmptyState.test_empty_hint_primary_cli` expected text:

```python
        self.assertEqual(
            mod.empty_hint(15, primary_only=True),
            "no primary sessions in the last 15 min — try --subagents",
        )
```

Rewrite `TestInteractive.test_interactive_all_toggle` and `test_interactive_primary_toggle`:

```python
    def test_interactive_all_toggle(self):
        # all is now the default; A switches to the last-15-min window
        out, alive, rc = run_pty(self.iargs(), keys=[b"A", repaint, 1.2], root=self.root)
        plain_out = plain(out)
        self.assertIn(b"showing last 15 min", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertNotIn(b"s_F5old", last_frame)
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"A", repaint, 0.4, b"A", repaint, 1.2], root=self.root
        )
        self.assertIn(b"showing all sessions", plain(out))

    def test_interactive_primary_toggle(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(self.iargs(), keys=[b"p", repaint, 1.2], root=self.root)
        plain_out = plain(out)
        self.assertIn(b"including subagents", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertIn(b"ses_B1busy", last_frame)
```

- [ ] **Step 2: Run the new tests to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "default or plain or sub_flag or empty_view or all_toggle or primary_toggle or empty_hint_primary_cli"`

Expected: FAIL — no `--plain`/`--subagents`, all is not the default, empty view enters curses.

- [ ] **Step 3: Implement**

In `fetch()`, add `sub=parent is not None` to the row dict.

In `main()`:
- `-n/--minutes` default becomes `None`; help: `"only sessions active in the last N minutes (default: all)"`.
- `-a/--all` help: `"show all sessions (default)"`.
- `-p/--primary` gets `default=True`; help: `"primary sessions only (default)"`.
- Add `-s/--subagents`, `action="store_true"`, help `"also show subagent sessions (dimmed)"`.
- Add `-b/--plain`, `action="store_true"`, help `"one-shot plain table (no TUI)"`.
- Resolve:

```python
    minutes = None if args.all or args.minutes is None else args.minutes
    primary_only = args.primary and not args.subagents
    window = args.minutes if args.minutes is not None else 15
```

- Compute `tty = sys.stdout.isatty()`; `if args.interactive and not sys.stdin.isatty(): sys.exit(...)`.
- `if args.watch is None and tty and not args.plain:` fetch once (same try/except as the one-shot path). If `rows` is empty, `print(render(...))` and `return`; otherwise `interactive(args, window)` and return.
- Pass `primary_only` to `fetch()` in the one-shot and `--watch` paths.

In `interactive(args, window)`:
- `state` gains `"window": window`, and `"all": minutes is None` (single source: the `minutes` local computed above, or recompute the same way).
- `refetch()` uses `None if state["all"] else state["window"]`.
- `A` handler toggles `state["all"]` and reports `"showing all sessions"` / `f"showing last {state['window']:g} min"`.
- `p` handler uses the new `primary_only` semantics (`"primary only"` / `"including subagents"`).

In `empty_hint()`, change the CLI primary remedy from `"drop -p"` to `"try --subagents"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "default or plain or sub_flag or empty_view or all_toggle or primary_toggle or empty_hint"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass (update any assertion that still encodes the old default text).

---

### Task 2: Bold header and subagent styling

**Files:**
- Modify: `oc-sessions` (`table`, style constants, `render`, interactive `draw`)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: `sub` from Task 1.
- Produces: style tokens `hdr`, `busy`, `busy_sub`, `stale`, `stale_sub`, `abandoned`, `abandoned_sub`, `chrome`, or `None`. `table()` emits `hdr` for line 0. New constants `WHITE_BOLD` (`\x1b[1;37m`) and `CYAN` (`\x1b[36m`).

- [ ] **Step 1: Write the failing tests**

Add to `TestTable`:

```python
    def test_header_token_is_hdr(self):
        rows, _ = mod.fetch(None, True, 10)
        _, styles, _ = mod.table(rows, 0, 140)
        self.assertEqual(styles[0], "hdr")
        self.assertEqual(styles[1], "chrome")

    def test_subagent_rows_get_sub_tokens(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        rows, _ = mod.fetch(None, True, 100)
        _, styles, _ = mod.table(rows, 0, 140)
        idx = 2 + [r["sid"] for r in rows].index("ses_B1busy")
        self.assertEqual(styles[idx], "busy_sub")
```

Update `test_style_tokens`: `self.assertEqual(styles[0], "hdr")`.

Add to `TestColor`:

```python
    def test_header_is_bold_white(self):
        p = self.run_cli("--plain", "--color", "always")
        self.assertIn(b"\x1b[1;37m", p.stdout)

    def test_subagent_rows_are_dimmed(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_G05pad"),
        )
        con.commit()
        con.close()
        p = self.run_cli("--plain", "--subagents", "--color", "always")
        self.assertIn(b"\x1b[2m", p.stdout)

    def test_busy_subagent_is_cyan_not_bold(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        p = self.run_cli("--plain", "--subagents", "--color", "always")
        self.assertIn(b"\x1b[36m", p.stdout)
        self.assertNotIn(b"\x1b[1;36m", p.stdout)  # no primary BUSY row is left
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "header_token or subagent_rows or header_is_bold or busy_subagent"`

Expected: FAIL — header token is `chrome`, no `*_sub` tokens, no bold header.

- [ ] **Step 3: Implement**

- Add `WHITE_BOLD = "\x1b[1;37m"` and `CYAN = "\x1b[36m"` next to the other constants.
- In `table()`, set the header style to `"hdr"`; compute each row's token with a helper that maps `(state, sub)`:

```python
def style_of(state, sub):
    tok = {
        "BUSY": "busy",
        "busy?": "stale",
        "abandoned": "abandoned",
        "new": "chrome",
    }.get(state)
    if sub and tok is not None:
        tok += "_sub"
    return tok
```

  (`None` for idle primary rows; `new` remains `chrome`/`new_sub`.)
- `render()`: `hdr` → `WHITE_BOLD`; `busy` → `CYAN_BOLD`; `busy_sub` → `CYAN`; `stale` → `YELLOW`; `stale_sub`/`abandoned`/`abandoned_sub` → `DIM_YELLOW`; `new_sub` → `DIM`; mono fallbacks keep `BOLD`/`DIM`.
- Interactive `draw()`: map `hdr` → `curses.A_BOLD`; `busy` → `A_BOLD | pair1`; `busy_sub` → `pair1`; `stale` → `pair2`; `stale_sub` → `pair2 | A_DIM`; `abandoned*` → `pair2 | A_DIM`; `new_sub` → `A_DIM`; else `A_NORMAL`.

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "header_token or subagent_rows or header_is_bold or busy_subagent or style_tokens or color"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass.

---

### Task 3: Sticky header, real paging, Home/End

**Files:**
- Modify: `oc-sessions` (`body_height` helper, interactive `draw`, key handlers)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: style tokens from Task 2.
- Produces: `body_height(h: int, footer_lines: int) -> int` (`max(1, h - 4 - footer_lines)`); scroll window over data rows only.

- [ ] **Step 1: Write the failing tests**

Add to `TestInteractive`:

```python
    def test_body_height(self):
        self.assertEqual(mod.body_height(30, 2), 24)
        self.assertEqual(mod.body_height(8, 2), 2)
        self.assertEqual(mod.body_height(4, 2), 1)

    def test_header_stays_after_scrolling_to_end(self):
        # regression: the header used to scroll away and never come back
        out, alive, rc = run_pty(
            self.iargs("--empty"),
            keys=[b"G", repaint, 0.6, b"g", repaint, 0.8],
            root=self.root,
        )
        last_frame = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"LAST", last_frame)
        self.assertIn(b"STATE", last_frame)
        self.assertNotIn(b"Traceback", out)

    def test_end_then_enter_launches_last_row(self):
        out, alive, rc = run_pty(
            self.iargs("--empty"), keys=[b"G", 0.4, b"\n", 1.2], root=self.root
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_F5old")  # oldest row is last in --all

    def test_home_then_enter_launches_first_row(self):
        out, alive, rc = run_pty(
            self.iargs("--empty"), keys=[b"G", 0.4, b"g", 0.4, b"\n", 1.2],
            root=self.root,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_B1busy")  # live row floats first in --all

    def test_pagedown_moves_one_page_of_rows(self):
        # at 12 terminal rows with 16 sessions: body = 12 - 4 - 2 = 6
        out, alive, rc = run_pty(
            self.iargs("--empty"),
            keys=[b"\x1b[6~", 0.4, b"\n", 1.2],
            root=self.root,
            rows=12,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_G07pad")  # 6 rows down from index 0
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "body_height or header_stays or end_then or home_then or pagedown"`

Expected: FAIL — `body_height` missing; PgDn moves 10; header scrolls away; no Home/End/`g`/`G`.

- [ ] **Step 3: Implement**

Add module-level:

```python
def body_height(h, footer_lines):
    # Rows available for session data: minus the pinned header (2), the
    # pinned footer (rule + summary) and the status + hint bar (2).
    return max(1, h - 4 - footer_lines)
```

In `draw()`:
- Keep `lines, styles, _ = table(...)`.
- Split: `top = lines[:2]`, `data = lines[2 : 2 + len(rows)]`, `footer = lines[2 + len(rows) :]`.
- `visible = body_height(h, len(footer))`.
- Clamp scroll over data rows: `sel < scroll` → `scroll = sel`; `sel >= scroll + visible` → `scroll = sel - visible + 1`; then `scroll = min(scroll, max(0, len(rows) - visible))` and `max(0, ...)`.
- Draw `top` at screen rows 0–1; data rows `scroll .. scroll + visible - 1` at `2 + (i - scroll)`; `footer` at `h - 2 - len(footer) ... h - 3`; status at `h - 2`; hint at `h - 1`.
- When `len(rows) == 0`, draw `data` (the hint line) directly at row 2.
- Selection highlight: only for visible data indices (`i - 2 == sel` check becomes `scroll <= i < scroll + visible and i == sel`).
- For the `more` line, keep it in `footer` (it is part of `lines` after the rows), so it stays visible above the summary.
- Raise the small-terminal guard to `if h < 8 or c < 20:`.

Key handlers:
- `KEY_HOME`/`ord("g")`: `sel = 0; scroll = 0` (when `n`).
- `KEY_END`/`ord("G")`: `sel = n - 1` (scroll clamps on next draw).
- `KEY_NPAGE`/`ord("J")`: `sel = min(sel + page, n - 1)`; `KEY_PPAGE`/`ord("K")`: `sel = max(sel - page, 0)`, where `page` is the same `visible` value used by `draw()` — compute it in the loop via the helper and current footer length (default to `body_height(h, 2)` when no rows).

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "body_height or header_stays or end_then or home_then or pagedown or tiny_terminal"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass.

---

### Task 4: Help overlay and updated hint bar

**Files:**
- Modify: `oc-sessions` (`HELP`, `HINT_SEGS`, interactive `draw`, main loop)
- Test: `tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: interactive state from Tasks 1–3.
- Produces: `HELP: tuple[tuple[str, str], ...]` (key, description); `state["help"]: bool`; `?`/`h` open, `Esc`/`?`/`h`/`q`/`Enter` close.

- [ ] **Step 1: Write the failing tests**

Add to `TestInteractive`:

```python
    def test_help_overlay_opens_and_closes(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"?", repaint, 0.6, b"\x1b", repaint, 0.8],
            root=self.root,
        )
        plain_out = plain(out)
        self.assertIn(b"PgUp", plain_out)
        self.assertIn(b"Home", plain_out)
        self.assertTrue(alive, "Esc from help must return to the list, not quit")
        self.assertIn(b"q quit", plain_out)  # hint bar is back
        self.assertNotIn(b"Traceback", out)

    def test_h_opens_help_too(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"h", repaint, 0.6, b"\x1b", 0.8], root=self.root
        )
        plain_out = plain(out)
        self.assertIn(b"PgUp", plain_out)
        self.assertTrue(alive)

    def test_esc_on_list_quits(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"\x1b", 0.8], root=self.root)
        self.assertFalse(alive)
```

Update `test_help_bar_fits_at_130_cols` to assert `b"? help"` and keep the existing key assertions.

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "help_overlay or h_opens_help or esc_on_list or help_bar"`

Expected: FAIL — `?` and `h` are unbound; no overlay.

- [ ] **Step 3: Implement**

- Add a module-level `HELP` table listing every key pair (select, page, Home/End, help, open, del, int, model, primary, refr, auto, all, del abandoned, quit).
- In `interactive()`, add `"help": False` to `state`.
- Main loop: after `draw()`, `stdscr.timeout(-1 if state["help"] else (2000 if state["auto"] else -1))`. If `state["help"]` and `k` in `(27, ord("?"), ord("h"), ord("q"), 10, 13)`, set `state["help"] = False`; always `continue` otherwise (resize just redraws). Before the `n == 0` branch, add `elif k in (ord("?"), ord("h")): state["help"] = True`.
- In `draw()`, after drawing table/status/hint, if `state["help"]` call `draw_help(stdscr, pairs_ok)`: a centred bordered box (fall back to a plain full-width list when `h < len(HELP) + 4` or `c < 40`) whose lines are `key` (bold) + `description` (dim). Clip with `addnstr` and swallow `curses.error`.
- Add `(("?",), " help · ")` to `HINT_SEGS` (before the `A` segment so narrow terminals keep it) and keep the whole-pair skip rule.

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m pytest tests/test_oc_sessions.py -q -k "help or esc_on_list or hint or help_bar"`

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run: `python3 -m pytest -q`

Expected: all tests pass.

---

### Task 5: Documentation

**Files:**
- Modify: `README.md` (Use, Options, Interactive keys, Columns)

**Interfaces:**
- Consumes: the final CLI and key set from Tasks 1–4.
- Produces: user-facing docs matching the code.

- [ ] **Step 1: Update the README**

- Use examples: interactive by default, `--plain` for the old one-shot output, `-n` for a window.
- Options table: add `-b/--plain`, `-s/--subagents`; mark `-a/--all` and `-p/--primary` as defaults; `-n` as opt-in.
- Keys table: add Home/End, `g`/`G`, real page, `?`/`h`, Esc behaviour.
- Note that subagent rows are dimmed (BUSY subagents cyan without bold).

- [ ] **Step 2: Verify docs match the code**

Run: `python3 oc-sessions --help`

Expected: every flag in the README table appears in the help output with the same meaning; `?`/`h`/Home/End appear in `HINT_SEGS`/`HELP`.

- [ ] **Step 3: Final verification**

Run: `python3 -m pytest -q`

Expected: all tests pass; `git status --short` shows only intended files, uncommitted.

---

## Self-Review

- **Spec coverage:** defaults/CLI (Task 1), bold header + sub styling incl. BUSY-sub amendment (Task 2), sticky header + real paging + Home/End (Task 3), help overlay with `?`/`h` + Esc (Task 4), docs (Task 5). The header-back bug is pinned by `test_header_stays_after_scrolling_to_end`.
- **Step scan:** each step names one test or one signature/rule; overlay internals are left to the builder as the spec allows.
- **Type consistency:** `body_height(h, footer_lines)`, `state["window"]`, `state["help"]`, `style_of(state, sub)`, and the `*_sub` tokens are used identically across tasks.
- **Review Focus tests:** piped/`--watch` (Task 1 `test_plain_flag_prints_table_once`, existing watch tests), empty view (Task 1 `test_empty_view_does_not_enter_tui`), busy subagent (Task 2 `test_busy_subagent_is_cyan_not_bold`), Esc semantics (Task 4 `test_help_overlay_opens_and_closes` + `test_esc_on_list_quits`), tiny terminal paging (Task 3 `test_body_height` + `test_tiny_terminal_does_not_crash`).
- **Proportion:** code blocks are test assertions and one small helper; the builder writes the rest.
