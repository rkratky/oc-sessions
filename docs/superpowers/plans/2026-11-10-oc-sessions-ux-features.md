# oc-sessions UX Features Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add four UX features to `oc-sessions`: `-l 0` means no limit, the SESSION column shows the full `ses_...` identifier, Enter launches `opencode` on the selected session, and a primary-only filter (`-p/--primary`, interactive `p`).

**Architecture:** All changes are localized to the single `oc-sessions` Python script and its unittest suite. `fetch()` gains a `primary_only` flag and a `limit=0` no-limit path; `layout()`/`table()` widen the SESSION column to 30 chars; `interactive()` returns the selected row from `curses.wrapper()` and `exec`s `opencode` after the terminal is restored.

**Tech Stack:** Python 3 stdlib (`sqlite3`, `curses`, `argparse`, `subprocess`), unittest/pytest.

**Spec:** Approved design in the conversation (2026-11-10): `-l 0` = no limit; full SESSION ID (approach A: always full, hide columns as the terminal narrows); Enter launches `opencode` (approach A: `exec` after curses exits); `-p/--primary` + interactive `p` filter on `parent_id IS NULL`.

## Global Constraints

- Work in `/home/rkratky/git/gh/rkratky/ai-tools/.worktrees/oc-sessions-empty-hint` on branch `oc-sessions-empty-hint`.
- Do **not** commit unless the user explicitly asks (standing instruction). Leave changes uncommitted.
- Python 3 stdlib only; no new dependencies.
- Keep the existing style: 4-space indent, comments explain *why*, no unrelated refactors.
- Run tests from `oc-sessions/`: `python3 -m pytest -q`.
- The tool reads the DB read-only; actions go through `opencode api`.
- Session IDs are 30 chars (`ses_` + 26). The fixture uses short IDs (`ses_A0idle`), which is fine for substring assertions.

## Review Focus

- `-l 0` with `--all` and the `more` count (must show every row, no "and N more").
- Full ID at 80 and 62 columns (columns hide, no crash; below 62 the line may overflow).
- Enter on a session whose directory no longer exists (clean error, process exits).
- Enter when `opencode` is not on `PATH` (clean error, process exits).
- Enter on a child launches the **parent** in the **parent's** directory (children can live in a different worktree).
- Primary-only with `--all` live-first ordering (filter before sort).
- Interactive `p` combined with `A` (all) toggle (both compose).

---

### Task 1: `-l 0` means no limit

**Files:**
- Modify: `oc-sessions/oc-sessions` (`pos_int`, `-l` argument, `fetch` return)
- Test: `oc-sessions/tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `nonneg_int(text: str) -> int` (accepts 0, rejects negatives); `fetch(minutes, include_empty, limit)` where `limit=0` returns all rows and `more=0`.

- [ ] **Step 1: Write the failing test**

Add to `TestArgValidation`:

```python
    def test_zero_limit_means_all(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "--all", "--empty", "-l", "0", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("16 shown", p.stdout)
        self.assertNotIn("more (raise", p.stdout)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestArgValidation::test_zero_limit_means_all -q`
Expected: FAIL — argparse rejects `-l 0` with rc=2.

- [ ] **Step 3: Implement**

In `oc-sessions/oc-sessions`:
- Rename `pos_int` to `nonneg_int`; change `if v < 1` to `if v < 0`.
- Change the `-l` argument to `type=nonneg_int` and help to `"max rows to display (0 = no limit)"`.
- In `fetch()`, replace the final return with:

```python
    if limit == 0:
        return out, 0
    return out[:limit], max(0, len(out) - limit)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestArgValidation::test_zero_limit_means_all -q`
Expected: PASS.

- [ ] **Step 5: Update the old rejection test and limit semantics**

Replace `test_zero_limit_rejected` with:

```python
    def test_zero_limit_accepted(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "-l", "0", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
```

Add to `TestFetch.test_limit_semantics`:

```python
        _, rows, more = self.rows_by_sid(None, True, 0)
        self.assertEqual(len(rows), 16)
        self.assertEqual(more, 0)
```

- [ ] **Step 6: Run the full suite**

Run: `python3 -m pytest -q`
Expected: all tests pass.

---

### Task 2: Full SESSION identifier

**Files:**
- Modify: `oc-sessions/oc-sessions` (`layout`, `table`, `assemble`)
- Test: `oc-sessions/tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: `fetch()` from Task 1.
- Produces: `layout(cols: int) -> dict` with `base = 62` and fallbacks `(10, 0, 0)` and `(0, 0, 0)`; `table(rows, more, cols, hint=None)` renders the full `sid` in a 30-char SESSION column.

- [ ] **Step 1: Write the failing test**

Add to `TestTable`:

```python
    def test_full_session_id_in_table(self):
        rows, _ = mod.fetch(None, True, 100)
        lines, _, _ = mod.table(rows, 0, 140)
        data = lines[2 : 2 + len(rows)]
        self.assertTrue(data)
        self.assertEqual(len({len(line) for line in data}), 1)
        self.assertIn("ses_A0idle", "\n".join(data))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestTable::test_full_session_id_in_table -q`
Expected: FAIL — the table shows the 8-char suffix `s_A0idle`, not `ses_A0idle`.

- [ ] **Step 3: Implement**

In `oc-sessions/oc-sessions`:
- In `table()`, change `sess=short(r["sid"])` to `sess=r["sid"]`.
- In `assemble()`, pad the last field to 30: `...{sess:<30}`.
- In `layout()`, change `base = 40` to `base = 62`; extend the loop tuple with `(10, 0, 0)` and `(0, 0, 0)`; change the final fallback to `dict(agent=0, model=0, dir=0, title=0)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestTable::test_full_session_id_in_table -q`
Expected: PASS.

- [ ] **Step 5: Update the layout characterization test**

Replace `test_layout_agent_wider` with:

```python
    def test_layout_agent_wider(self):
        self.assertEqual(mod.layout(140)["agent"], 20)
        self.assertEqual(mod.layout(80)["agent"], 10)
        self.assertEqual(mod.layout(80)["title"], 7)
        self.assertEqual(mod.layout(100)["title"], 3)
```

- [ ] **Step 6: Run the full suite**

Run: `python3 -m pytest -q`
Expected: all tests pass.

---

### Task 3: Primary-only filter

**Files:**
- Modify: `oc-sessions/oc-sessions` (`fetch`, `main`, `interactive`)
- Test: `oc-sessions/tests/test_oc_sessions.py`

**Interfaces:**
- Consumes: `fetch()` from Tasks 1–2.
- Produces: `fetch(minutes, include_empty, limit, primary_only=False)`; CLI `-p/--primary`; interactive `p` toggles `state["primary"]`.

- [ ] **Step 1: Write the failing test**

Add to `TestFetch`:

```python
    def test_primary_only_filter(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        rows, _ = mod.fetch(None, True, 100, primary_only=True)
        self.assertNotIn("ses_B1busy", {r["sid"] for r in rows})
        rows, _ = mod.fetch(None, True, 100, primary_only=False)
        self.assertIn("ses_B1busy", {r["sid"] for r in rows})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestFetch::test_primary_only_filter -q`
Expected: FAIL — `fetch()` does not accept `primary_only`.

- [ ] **Step 3: Implement**

In `oc-sessions/oc-sessions`:
- Add `primary_only=False` to `fetch()`.
- Build the WHERE clause from a list: append `"COALESCE(m.time_created, s.time_created) >= ?"` when `minutes is not None`, append `"s.parent_id IS NULL"` when `primary_only`, then `q += " WHERE " + " AND ".join(where)` if non-empty.
- Add `-p/--primary` to argparse (`action="store_true"`, help `"only show primary sessions (no subagents)"`).
- Pass `args.primary` to `fetch()` in `main()` and the `--watch` loop.
- In `interactive()`, add `"primary": bool(args.primary)` to `state`; pass `state["primary"]` in `refetch()`; add the `p` key handler before the `n == 0` branch:

```python
            elif k == ord("p"):
                state["primary"] = not state["primary"]
                state["status"] = (
                    "primary only" if state["primary"] else "including subagents"
                )
                refetch()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestFetch::test_primary_only_filter -q`
Expected: PASS.

- [ ] **Step 5: Add CLI and interactive tests**

Add to `TestArgValidation`:

```python
    def test_primary_flag_hides_children(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        p = subprocess.run(
            [sys.executable, SCRIPT, "--all", "--primary", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("ses_B1busy", p.stdout)
        self.assertIn("ses_A0idle", p.stdout)
```

Add to `TestInteractive`:

```python
    def test_interactive_primary_toggle(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(self.iargs(), keys=[b"p", 1.2], root=self.root)
        plain_out = plain(out)
        self.assertIn(b"primary only", plain_out)
        self.assertNotIn(b"ses_B1busy", plain_out)
```

- [ ] **Step 6: Run the full suite**

Run: `python3 -m pytest -q`
Expected: all tests pass.

---

### Task 4: Enter launches opencode

**Files:**
- Modify: `oc-sessions/oc-sessions` (`launch`, `interactive`, `HINT_SEGS`)
- Test: `oc-sessions/tests/test_oc_sessions.py` (`build_fixture`, new tests, hint bar tests)

**Interfaces:**
- Consumes: `fetch()` and the interactive state from Tasks 1–3.
- Produces: `launch(row: dict) -> None`; `parent_directory(sid: str) -> str | None`; `interactive(args)` calls `launch()` with the row returned by `curses.wrapper(main)`; `main(stdscr)` returns the selected row on Enter and `None` on quit.

**Behavior note (child sessions):** For a primary row, `launch()` opens that session. For a child row, it opens the **parent** session in the **parent's** directory; the user then presses Down in the TUI to open the Subagents picker and selects the child. Children can live in a different directory from their parent (e.g., a worktree), so the parent's directory must be looked up, not reused from the child row.

- [ ] **Step 1: Update the fixture to create a real project directory**

In `build_fixture(root)`, add `proj = os.path.join(root, "proj")` and `os.makedirs(proj, exist_ok=True)`; use `proj` instead of `"/tmp/proj"` in the `sess()` INSERT.

- [ ] **Step 2: Write the failing test**

Add to `TestInteractive`:

```python
    def test_enter_launches_opencode(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"\n", 1.2], root=self.root)
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        argv = log[0]
        self.assertEqual(argv[0], "-s")
        self.assertTrue(argv[1].startswith("ses_"))
        self.assertEqual(argv[2], os.path.join(self.root, "proj"))
        self.assertFalse(alive, "oc-sessions should exit after launching opencode")
```

- [ ] **Step 3: Run test to verify it fails**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestInteractive::test_enter_launches_opencode -q`
Expected: FAIL — Enter does nothing and the process stays alive.

- [ ] **Step 4: Implement**

In `oc-sessions/oc-sessions`:
- Add a module-level `parent_directory(sid)` (same read-only pattern as `claim_exists`):

```python
def parent_directory(sid):
    if not os.path.exists(DB):
        return None
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return None
    try:
        row = con.execute(
            "SELECT directory FROM session_v2 WHERE id = ?", (sid,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    return row[0] if row else None
```

- Add a module-level `launch(row)`:

```python
def launch(row):
    # Replace this process with opencode so nothing lingers in the background.
    # A child opens its parent; the user navigates to the subagent in the TUI.
    sid = row["sid"]
    directory = row["directory"]
    if row["parent"]:
        sid = row["parent"]
        directory = parent_directory(sid) or directory
    try:
        os.chdir(directory)
    except OSError as e:
        print(f"oc-sessions: cannot enter {directory}: {e}", file=sys.stderr)
        return
    try:
        os.execvp("opencode", ["opencode", "-s", sid, directory])
    except OSError as e:
        print(f"oc-sessions: cannot launch opencode: {e}", file=sys.stderr)
```

- In `interactive()`, replace `curses.wrapper(main)` with:

```python
    row = curses.wrapper(main)
    if row:
        launch(row)
```

- In `main()`, add the Enter branch before the `n == 0` branch:

```python
            elif k in (curses.KEY_ENTER, 10, 13) and n:
                return state["rows"][state["sel"]]
```

- Add `return None` after the `while True` loop.
- Replace `HINT_SEGS` with the compact bar (129 chars, fits at 130 columns):

```python
HINT_SEGS = (
    ("↑↓", True),
    ("/", False),
    ("jk", True),
    (" select · ", False),
    ("PgUp", True),
    ("/", False),
    ("PgDn", True),
    (" page · ", False),
    ("Enter", True),
    (" open · ", False),
    ("d", True),
    (" del · ", False),
    ("i", True),
    (" int · ", False),
    ("m", True),
    (" model · ", False),
    ("p", True),
    (" primary · ", False),
    ("r", True),
    (" refr · ", False),
    ("a", True),
    (" auto · ", False),
    ("A", True),
    (" all · ", False),
    ("D", True),
    (" del aband · ", False),
    ("q", True),
    (" quit", False),
)
```

- [ ] **Step 5: Run test to verify it passes**

Run: `python3 -m pytest tests/test_oc_sessions.py::TestInteractive::test_enter_launches_opencode -q`
Expected: PASS.

- [ ] **Step 6: Add error-path and hint-bar tests**

Add to `TestInteractive`:

```python
    def test_enter_missing_directory_errors(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET directory = ? WHERE id = ?",
            ("/nonexistent/xyz", "ses_E4nomsg"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(self.iargs(), keys=[b"\n", 1.2], root=self.root)
        self.assertIn(b"cannot enter", plain(out))
        self.assertFalse(alive)

    def test_enter_missing_opencode_errors(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"\n", 1.2],
            root=self.root,
            extra_env={"PATH": "/usr/bin:/bin"},
        )
        self.assertIn(b"cannot launch opencode", plain(out))
        self.assertFalse(alive)

    def test_enter_on_child_launches_parent(self):
        parent_dir = os.path.join(self.root, "parent-proj")
        os.makedirs(parent_dir, exist_ok=True)
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_E4nomsg"),
        )
        con.execute(
            "UPDATE session_v2 SET directory = ? WHERE id = ?",
            (parent_dir, "ses_A0idle"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(self.iargs(), keys=[b"\n", 1.2], root=self.root)
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        argv = log[0]
        self.assertEqual(argv[0], "-s")
        self.assertEqual(argv[1], "ses_A0idle")
        self.assertEqual(argv[2], parent_dir)
        self.assertFalse(alive)
```

Replace `test_help_bar_whole_words_fit_at_130_cols` with:

```python
    def test_help_bar_fits_at_130_cols(self):
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=130)
        plain_out = plain(out)
        self.assertIn(b"q quit", plain_out)
        self.assertIn(b"A all", plain_out)
        self.assertIn(b"Enter open", plain_out)
        self.assertIn(b"p primary", plain_out)
        self.assertIn(b"int", plain_out)
        self.assertIn(b"del aband", plain_out)
```

Replace `test_help_bar_never_clips_a_segment` with:

```python
    def test_help_bar_never_clips_a_segment(self):
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=120)
        plain_out = plain(out)
        self.assertIn(b"A all", plain_out)
        self.assertNotIn(b"del aband", plain_out)
        self.assertNotIn(b"q q", plain_out)
```

- [ ] **Step 7: Run the full suite**

Run: `python3 -m pytest -q`
Expected: all tests pass.

---

## Self-Review

- **Spec coverage:** Task 1 covers `-l 0`; Task 2 covers the full SESSION ID (approach A); Task 3 covers `-p/--primary` + `p`; Task 4 covers Enter launch (approach B: a child opens its parent) and the hint bar.
- **Step scan:** Each step names the exact test or code change; no "handle edge cases" placeholders.
- **Type consistency:** `fetch(minutes, include_empty, limit, primary_only=False)` is used consistently in `main`, `--watch`, and `interactive`; `launch(row)` uses `row["sid"]`, `row["parent"]`, and `row["directory"]`, which `fetch()` produces; `parent_directory(sid)` returns the parent's directory or `None`.
- **Review Focus:** Each line has a test in the owning task (Task 1: `test_zero_limit_means_all`; Task 2: `test_full_session_id_in_table`; Task 3: `test_primary_only_filter`, `test_primary_flag_hides_children`, `test_interactive_primary_toggle`; Task 4: `test_enter_launches_opencode`, `test_enter_on_child_launches_parent`, `test_enter_missing_directory_errors`, `test_enter_missing_opencode_errors`).
- **Proportion:** The plan is longer than the diff because it pins exact test names and signatures; no function bodies beyond the two small helpers.
