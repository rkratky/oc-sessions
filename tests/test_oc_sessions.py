#!/usr/bin/env python3
"""Tests for the oc-sessions script.

Run from the repo root:
    python3 oc-sessions/tests/test_oc_sessions.py

The suite builds a synthetic OpenCode database (the schema subset the tool
reads), a stub `opencode` CLI that only logs its argv, and drives the script
through a pty for interactive/curses behaviour. Nothing here touches the live
OpenCode database or issues real API calls.
"""

import ast
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import pty
import re
import select
import signal
import sqlite3
import struct
import subprocess
import sys
import termios
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.abspath(os.path.join(HERE, "..", "oc-sessions"))

_loader = importlib.machinery.SourceFileLoader("oc_sessions", SCRIPT)
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
mod = importlib.util.module_from_spec(_spec)
_loader.exec_module(mod)

SCHEMA = """
CREATE TABLE `session_v2` (
  `id` text PRIMARY KEY, `project_id` text NOT NULL, `workspace_id` text,
  `parent_id` text, `fork_session_id` text, `fork_boundary` text,
  `slug` text NOT NULL, `directory` text NOT NULL, `path` text,
  `title` text, `version` text NOT NULL, `share_url` text,
  `summary_additions` integer, `summary_deletions` integer,
  `summary_files` integer, `summary_diffs` text, `metadata` text,
  `cost` real DEFAULT 0 NOT NULL, `tokens_input` integer DEFAULT 0 NOT NULL,
  `tokens_output` integer DEFAULT 0 NOT NULL, `tokens_reasoning` integer DEFAULT 0 NOT NULL,
  `tokens_cache_read` integer DEFAULT 0 NOT NULL, `tokens_cache_write` integer DEFAULT 0 NOT NULL,
  `revert` text, `permission` text, `agent` text, `model` text,
  `time_created` integer NOT NULL, `time_updated` integer NOT NULL,
  `time_compacting` integer, `time_archived` integer, `time_suspended` integer,
  `resume_attempts` integer DEFAULT 0 NOT NULL, `time_idle` integer,
  `time_viewed` integer, `idle_outcome` text
);
CREATE TABLE `session_message` (
  `id` text PRIMARY KEY, `session_id` text NOT NULL, `type` text NOT NULL,
  `seq` integer NOT NULL, `time_created` integer NOT NULL,
  `time_updated` integer NOT NULL, `data` text NOT NULL
);
"""

MODEL = json.dumps(
    {"id": "z-ai/glm-5.3-flash", "providerID": "openrouter", "variant": "default"}
)

STUB = """#!/usr/bin/env python3
import os, sys
with open(os.environ["OC_STUB_LOG"], "a") as f:
    f.write(repr(sys.argv[1:]) + "\\n")
sys.exit(int(os.environ.get("OC_STUB_RC", "0")))
"""


def build_fixture(root):
    """Create <root>/.local/share/opencode/opencode.db with known sessions."""
    db_dir = os.path.join(root, ".local/share/opencode")
    os.makedirs(db_dir, exist_ok=True)
    proj = os.path.join(root, "proj")
    os.makedirs(proj, exist_ok=True)
    db = os.path.join(db_dir, "opencode.db")
    con = __import__("sqlite3").connect(db)
    con.executescript(SCHEMA)
    now = int(time.time() * 1000)

    def sess(sid, model, title, created=None):
        con.execute(
            "INSERT INTO session_v2 (id, project_id, slug, directory, title,"
            " version, agent, model, time_created, time_updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                "proj_test",
                "slug-" + sid[-6:],
                proj,
                title,
                "1",
                "general",
                model,
                created or now,
                created or now,
            ),
        )

    def msg(sid, seq, typ, ts):
        con.execute(
            "INSERT INTO session_message (id, session_id, type, seq,"
            " time_created, time_updated, data) VALUES (?,?,?,?,?,?,?)",
            (f"msg_{sid}_{seq}", sid, typ, seq, ts, ts, "{}"),
        )

    # idle: last turn-relevant row is 'idle'
    sess("ses_A0idle", MODEL, "idle fixture")
    msg("ses_A0idle", 1, "user", now - 60000)
    msg("ses_A0idle", 2, "assistant", now - 59000)
    msg("ses_A0idle", 3, "idle", now - 58000)
    # busy: turn in progress right now
    sess("ses_B1busy", MODEL, "busy fixture")
    msg("ses_B1busy", 1, "user", now - 5000)
    msg("ses_B1busy", 2, "assistant", now - 4000)
    # non-turn row ('model-switched') after 'idle': must NOT look busy
    sess("ses_C2msw", MODEL, "model-switched fixture")
    msg("ses_C2msw", 1, "user", now - 400000)
    msg("ses_C2msw", 2, "assistant", now - 390000)
    msg("ses_C2msw", 3, "idle", now - 380000)
    msg("ses_C2msw", 4, "model-switched", now - 360000)
    # no model pinned: only visible with include_empty
    sess("ses_D3nomo", None, "no model fixture")
    msg("ses_D3nomo", 1, "user", now - 30000)
    # message-less session: exists per schema, must be visible with state 'new'
    sess("ses_E4nomsg", MODEL, "NO MESSAGES fixture")
    # old session: outside the default 15-minute window
    sess("ses_F5old", MODEL, "old fixture")
    msg("ses_F5old", 1, "idle", now - 2 * 3600 * 1000)
    # filler rows for limit/footer behaviour
    for i in range(5, 13):
        s = f"ses_G{i:02d}pad"
        sess(s, MODEL, f"pad {i}")
        msg(s, 1, "idle", now - i * 1000)
    # stale cut-off turn: last turn-relevant row is 'assistant', never idle;
    # unclaimed (time_suspended NULL) -> abandoned
    sess("ses_H6cut", MODEL, "stale cut-off fixture")
    msg("ses_H6cut", 1, "user", now - 400000)
    msg("ses_H6cut", 2, "assistant", now - 390000)
    # same shape but CLAIMED (time_suspended set): opencode will auto-resume
    # it at the next service restart -> stays busy?
    sess("ses_I7clm", MODEL, "claimed stalled fixture")
    msg("ses_I7clm", 1, "user", now - 410000)
    msg("ses_I7clm", 2, "assistant", now - 400000)
    con.execute(
        "UPDATE session_v2 SET time_suspended = ? WHERE id = ?",
        (now - 410000, "ses_I7clm"),
    )

    con.commit()
    con.close()
    return db


def make_env(root, extra=None):
    env = dict(os.environ)
    env["HOME"] = root
    env["PATH"] = os.path.join(root, "bin") + os.pathsep + env.get("PATH", "")
    env["OC_STUB_LOG"] = os.path.join(root, "stub.log")
    env["TERM"] = "xterm-256color"
    env.pop("LINES", None)
    env.pop("COLUMNS", None)
    env.update(extra or {})
    return env


def read_stub_log(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [ast.literal_eval(line) for line in f if line.strip()]


ESC = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[()][A-Z0-9]|\x1b[=>]")


def plain(out):
    """Best-effort strip of terminal escape sequences for substring asserts."""
    return ESC.sub(b"", out)


def repaint(master, proc, rows=31, cols=100):
    """Resize the pty and deliver SIGWINCH directly (the harness runs the
    app with setsid, so the tty will not deliver it): ncurses then rewrites
    every line whole and full status strings appear contiguously."""
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    if proc.poll() is None:
        os.kill(proc.pid, signal.SIGWINCH)


def run_pty(args, keys, root, extra_env=None, rows=30, cols=100, settle=0.7, final=0.9):
    """Run args in a pty; keys: bytes to send, numbers = seconds to pump,
    callables = run then pump 0.3s. Returns (output, alive, returncode)."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    p = subprocess.Popen(
        args,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=make_env(root, extra_env),
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)
    buf = bytearray()

    def pump(t):
        end = time.time() + t
        while time.time() < end:
            r, _, _ = select.select([master], [], [], 0.05)
            if r:
                try:
                    d = os.read(master, 65536)
                except OSError:
                    return
                if not d:
                    return
                buf.extend(d)

    try:
        pump(settle)
        for item in keys:
            if isinstance(item, (int, float)):
                pump(float(item))
            elif callable(item):
                item(master, p)  # may resize + deliver SIGWINCH
                pump(0.3)
            else:
                os.write(master, item)
                pump(0.3)
        pump(final)
        alive = p.poll() is None  # captured BEFORE any termination
        if alive:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(2)
    finally:
        os.close(master)
    return bytes(buf), alive, p.returncode


class FixtureTest(unittest.TestCase):
    """Base: fresh fixture DB + stub CLI per test."""

    def setUp(self):
        import tempfile

        self.root = tempfile.mkdtemp(prefix="oc-sessions-test-", dir="/tmp/opencode")
        self.db = build_fixture(self.root)
        stub = os.path.join(self.root, "bin", "opencode")
        os.makedirs(os.path.dirname(stub), exist_ok=True)
        with open(stub, "w") as f:
            f.write(STUB)
        os.chmod(stub, 0o755)
        self.stub_log = os.path.join(self.root, "stub.log")
        self._old_db = mod.DB
        mod.DB = self.db
        self.addCleanup(setattr, mod, "DB", self._old_db)


class TestPureFunctions(FixtureTest):
    def test_parse_model_input_provider_model(self):
        # RED reason pre-fix: parse_model_input does not exist at all.
        self.assertEqual(
            mod.parse_model_input("prov/mdl#v2"),
            {"providerID": "prov", "id": "mdl", "variant": "v2"},
        )

    def test_parse_model_input_slashed_id(self):
        self.assertEqual(
            mod.parse_model_input("prov/a/b"), {"providerID": "prov", "id": "a/b"}
        )

    def test_parse_model_input_rejects_garbage(self):
        self.assertIsNone(mod.parse_model_input("nonsense"))
        self.assertIsNone(mod.parse_model_input(""))
        self.assertIsNone(mod.parse_model_input("prov/"))
        self.assertIsNone(mod.parse_model_input("prov/#v2"))

    def test_state_of_turn_rows(self):
        now = time.time() * 1000
        self.assertEqual(mod.state_of(None, None, now, False), "new")
        self.assertEqual(mod.state_of("idle", now - 1000, now, False), "idle")
        self.assertEqual(mod.state_of("assistant", now - 1000, now, False), "BUSY")
        self.assertEqual(mod.state_of("user", now - 400000, now, True), "busy?")
        self.assertEqual(mod.state_of("user", now - 400000, now, False), "abandoned")
        self.assertEqual(mod.state_of(None, None, now, True), "busy?")

    def test_run_action_returns_tuple(self):
        # regression: a mis-spliced helper once left run_action returning
        # None on success, crashing every action call site after the API
        # call had already fired
        saved_path, saved_log = os.environ["PATH"], os.environ.get("OC_STUB_LOG")
        os.environ["PATH"] = os.path.join(self.root, "bin") + os.pathsep + saved_path
        os.environ["OC_STUB_LOG"] = self.stub_log
        try:
            ok, msg = mod.run_action("delete", "ses_x")
        finally:
            os.environ["PATH"] = saved_path
            if saved_log is None:
                os.environ.pop("OC_STUB_LOG", None)
            else:
                os.environ["OC_STUB_LOG"] = saved_log
        self.assertTrue(ok)
        self.assertIn("ses_x", msg)

    def test_model_str_variant(self):
        self.assertEqual(mod.model_str(MODEL), "openrouter/z-ai/glm-5.3-flash#default")


class TestFetch(FixtureTest):
    def rows_by_sid(self, *args):
        rows, more = mod.fetch(*args)
        return {r["sid"]: r for r in rows}, rows, more

    def test_messageless_session_visible_as_new(self):
        by_sid, _, _ = self.rows_by_sid(None, True, 100)
        self.assertIn("ses_E4nomsg", by_sid)
        self.assertEqual(by_sid["ses_E4nomsg"]["state"], "new")

    def test_model_switched_row_is_not_busy(self):
        by_sid, _, _ = self.rows_by_sid(None, True, 100)
        # last turn-relevant row is 'idle'; the later 'model-switched' row
        # must not flip the session into BUSY/busy?
        self.assertEqual(by_sid["ses_C2msw"]["state"], "idle")

    def test_busy_and_idle_states(self):
        by_sid, _, _ = self.rows_by_sid(None, True, 100)
        self.assertEqual(by_sid["ses_B1busy"]["state"], "BUSY")
        self.assertEqual(by_sid["ses_A0idle"]["state"], "idle")

    def test_minutes_window(self):
        by_sid, _, _ = self.rows_by_sid(15, True, 100)
        self.assertNotIn("ses_F5old", by_sid)
        self.assertIn("ses_E4nomsg", by_sid)  # created just now

    def test_include_empty_filter(self):
        _, rows, _ = self.rows_by_sid(None, False, 100)
        self.assertNotIn("ses_D3nomo", {r["sid"] for r in rows})
        _, rows, _ = self.rows_by_sid(None, True, 100)
        self.assertIn("ses_D3nomo", {r["sid"] for r in rows})

    def test_limit_semantics(self):
        _, rows, more = self.rows_by_sid(None, True, 3)
        self.assertEqual(len(rows), 3)
        _, rows, more = self.rows_by_sid(None, True, 1000)
        self.assertEqual(more, 0)
        _, rows, more = self.rows_by_sid(None, True, 0)
        self.assertEqual(len(rows), 16)
        self.assertEqual(more, 0)

    def test_stale_claimed_vs_abandoned(self):
        # a stalled turn with a live claim will be auto-resumed by opencode
        # at the next service restart (busy?); without a claim nothing will
        # ever finish it (abandoned)
        by_sid, _, _ = self.rows_by_sid(None, True, 100)
        self.assertEqual(by_sid["ses_H6cut"]["state"], "abandoned")
        self.assertEqual(by_sid["ses_I7clm"]["state"], "busy?")

    def test_missing_db_one_shot_clean_error(self):
        # one-shot mode must still exit with a clean message when the DB
        # file does not exist (no traceback)
        import tempfile

        empty = tempfile.mkdtemp(prefix="oc-sessions-empty-", dir="/tmp/opencode")
        self.addCleanup(lambda: __import__("shutil").rmtree(empty, True))
        p = subprocess.run(
            [sys.executable, SCRIPT],
            capture_output=True,
            text=True,
            env=make_env(empty),
            timeout=30,
        )
        self.assertEqual(p.returncode, 1)
        self.assertIn("database not found at", p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stdout + p.stderr)

    def test_all_live_first_ordering(self):
        # --all view: live sessions (BUSY or stalled busy?) float to the
        # top, date-descending among themselves; the rest stays date-desc.
        # ses_D3nomo is live too: a 30 s old unanswered user turn.
        rows, _ = mod.fetch(None, True, 100)
        sids = [r["sid"] for r in rows]
        self.assertEqual(
            sids,
            [
                "ses_B1busy",
                "ses_D3nomo",
                "ses_I7clm",  # live bucket: BUSY/busy? (claimed stall)
                "ses_E4nomsg",
                "ses_G05pad",
                "ses_G06pad",
                "ses_G07pad",
                "ses_G08pad",
                "ses_G09pad",
                "ses_G10pad",
                "ses_G11pad",
                "ses_G12pad",
                "ses_A0idle",
                "ses_C2msw",
                "ses_H6cut",  # abandoned: dates with the rest, not live
                "ses_F5old",
            ],
        )

    def test_window_mode_keeps_date_order(self):
        # characterization: the default time-window view stays pure
        # date-descending (live-first only applies to the --all view)
        rows, _ = mod.fetch(15, True, 100)
        ts = [r["last_ts"] for r in rows]
        self.assertEqual(ts, sorted(ts, reverse=True))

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


class TestArgValidation(FixtureTest):
    def assert_rejected(self, *argv):
        p = subprocess.run(
            [sys.executable, SCRIPT, *argv],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(
            p.returncode,
            2,
            f"{argv}: expected argparse rejection, got rc="
            f"{p.returncode} out={p.stdout!r} err={p.stderr!r}",
        )

    def test_negative_limit_rejected(self):
        self.assert_rejected("-l", "-5")

    def test_zero_limit_accepted(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "-l", "0", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)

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

    def test_negative_minutes_rejected(self):
        self.assert_rejected("-n", "-5")

    def test_negative_watch_rejected(self):
        self.assert_rejected("--watch", "-1")

    def test_nan_and_inf_rejected(self):
        # non-finite floats must be usage errors, not late crashes
        self.assert_rejected("-n", "nan")
        self.assert_rejected("-n", "inf")
        self.assert_rejected("--watch", "nan")

    def test_color_flag_validated(self):
        self.assert_rejected("--color", "bogus")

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


class TestTable(FixtureTest):
    def test_layout_agent_wider(self):
        # the full 30-char SESSION column costs 22 columns; at 80 cols
        # AGENT=10 with MODEL/DIR hidden and TITLE=7; at 100 cols
        # AGENT=16, MODEL=18, TITLE=3
        self.assertEqual(mod.layout(140)["agent"], 20)
        self.assertEqual(mod.layout(80)["agent"], 10)
        self.assertEqual(mod.layout(80)["title"], 7)
        self.assertEqual(mod.layout(100)["title"], 3)

    def test_tr_zero_width(self):
        self.assertEqual(mod.tr("abc", 0), "")
        self.assertEqual(mod.tr("abc", 1), "…")

    def test_rule_line_before_summary(self):
        rows, more = mod.fetch(15, True, 10)
        lines, _, _ = mod.table(rows, more, 140)
        self.assertIn("shown", lines[-1])  # summary stays last
        self.assertTrue(len(lines[-2]) > 10 and lines[-2].strip("-") == "")

    def test_style_tokens(self):
        # pins table()'s style-token contract (None/"chrome"/"busy"/"stale"/"abandoned")
        # -- the shared vocabulary of both renderers
        rows, _ = mod.fetch(None, True, 100)
        lines, styles, _ = mod.table(rows, 0, 140)
        sids = [r["sid"] for r in rows]
        busy_idx = 2 + sids.index("ses_B1busy")
        stale_idx = 2 + sids.index("ses_I7clm")
        gone_idx = 2 + sids.index("ses_H6cut")
        self.assertEqual(styles[busy_idx], "busy")
        self.assertEqual(styles[stale_idx], "stale")
        self.assertEqual(styles[gone_idx], "abandoned")
        # the STATE field is 6 wide: a 9-char state must truncate with the
        # table's ellipsis-and-gutter convention, not abut the AGENT column
        self.assertIn("aban… ", lines[gone_idx])
        self.assertEqual(styles[0], "chrome")  # header
        self.assertEqual(styles[1], "chrome")  # header rule
        self.assertEqual(styles[-1], "chrome")  # summary

    def test_cell_gutter_after_ellipsis(self):
        # a truncated cell keeps a one-space gutter before the next column
        rows, _ = mod.fetch(None, True, 100)
        for r in rows:
            r["agent"] = "verylongagentname-" + r["agent"]
        lines, _, _ = mod.table(rows, 0, 140)
        truncated = [line for line in lines[2:] if "…" in line]
        self.assertTrue(truncated, "expected truncated cells in fixture output")
        for line in truncated:
            self.assertIn("… ", line)

    def test_full_session_id_in_table(self):
        rows, _ = mod.fetch(None, True, 100)
        lines, _, _ = mod.table(rows, 0, 140)
        data = lines[2 : 2 + len(rows)]
        self.assertTrue(data)
        self.assertEqual(len({len(line) for line in data}), 1)
        self.assertIn("ses_A0idle", "\n".join(data))

    def test_long_session_id_is_truncated(self):
        rows, _ = mod.fetch(None, True, 100)
        rows[0]["sid"] = "ses_" + "x" * 40
        lines, _, _ = mod.table(rows, 0, 140)
        data = lines[2 : 2 + len(rows)]
        self.assertEqual(len({len(line) for line in data}), 1)


class TestEmptyState(FixtureTest):
    def test_empty_hint_window(self):
        # the default window with no activity must explain itself instead of
        # looking like a broken/empty tool
        self.assertEqual(
            mod.empty_hint(15),
            "no sessions in the last 15 min — try --all or -n 120",
        )

    def test_empty_hint_all(self):
        self.assertEqual(mod.empty_hint(None), "no sessions found")

    def test_empty_hint_wide_window(self):
        # already at/over the suggested window: only --all can widen further
        self.assertEqual(
            mod.empty_hint(120),
            "no sessions in the last 120 min — try --all",
        )

    def test_empty_hint_primary_cli(self):
        # -p narrows the view; widening the window will not help, so the hint
        # must point at dropping the filter instead of -n 120
        self.assertEqual(
            mod.empty_hint(15, primary_only=True),
            "no primary sessions in the last 15 min — try --all or drop -p",
        )

    def test_empty_hint_primary_tui(self):
        # in the TUI the remedy is the 'p' key, not a CLI flag
        self.assertEqual(
            mod.empty_hint(15, primary_only=True, tui=True),
            "no primary sessions in the last 15 min — press p to include subagents",
        )

    def test_empty_hint_tui(self):
        # in the TUI the remedy is the 'A' key, not a CLI flag
        self.assertEqual(
            mod.empty_hint(15, tui=True),
            "no sessions in the last 15 min — press A for all",
        )

    def test_empty_table_shows_hint(self):
        lines, styles, _ = mod.table([], 0, 140, mod.empty_hint(15))
        text = "\n".join(lines)
        self.assertIn("no sessions in the last 15 min", text)
        self.assertIn("--all", text)
        self.assertIn("-n 120", text)
        self.assertEqual(styles[2], "chrome")  # hint line, not a data row

    def test_cli_empty_window_shows_hint(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "-n", "0", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no sessions in the last 0 min", p.stdout)
        self.assertIn("--all", p.stdout)


class TestColor(FixtureTest):
    def run_cli(self, *argv, extra_env=None):
        return subprocess.run(
            [sys.executable, SCRIPT, *argv],
            capture_output=True,
            env=make_env(self.root, extra_env),
            timeout=30,
        )

    def test_color_always_emits_colors(self):
        p = self.run_cli("--all", "--color", "always")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"\x1b[1;36m", p.stdout)  # bold cyan: BUSY
        self.assertIn(b"\x1b[33m", p.stdout)  # subdued yellow: busy?
        self.assertIn(b"\x1b[2;33m", p.stdout)  # dim yellow: abandoned
        self.assertNotIn(b"\x1b[1;33m", p.stdout)  # not bold anymore
        self.assertIn(b"\x1b[37m", p.stdout)  # white chrome (not bold)
        self.assertNotIn(b"\x1b[2m", p.stdout)  # dim is gone everywhere

    def test_color_never_keeps_mono_bold_only(self):
        p = self.run_cli("--all", "--color", "never")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(b"\x1b[36m", p.stdout)
        self.assertNotIn(b"\x1b[33m", p.stdout)
        self.assertIn(b"\x1b[1m", p.stdout)  # BUSY/busy? stay bold
        self.assertIn(b"\x1b[2m", p.stdout)  # abandoned is dim without colors

    def test_color_auto_piped_is_plain(self):
        p = self.run_cli("--all")  # stdout is a pipe -> auto -> no colors
        self.assertNotIn(b"\x1b[36m", p.stdout)
        self.assertNotIn(b"\x1b[33m", p.stdout)


class TestWatchLoop(FixtureTest):
    def test_watch_zero_keeps_looping(self):
        # --watch 0 must not silently degrade to a single frame.
        out, alive, _ = run_pty(
            [sys.executable, SCRIPT, "--watch", "0"], keys=[2.2], root=self.root
        )
        self.assertGreaterEqual(
            out.count(b"\x1b[2J"),
            2,
            f"expected >=2 frames, got {out.count(b'\\x1b[2J')} (alive={alive})",
        )

    def test_watch_survives_db_error(self):
        # the --watch loop must render an error frame and keep looping,
        # not die on the first failed read
        def corrupt(_master=None, _proc=None):
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(self.db + suffix)
                except FileNotFoundError:
                    pass
            with open(self.db, "wb") as f:
                f.write(b"this is not a database")

        out, alive, rc = run_pty(
            [sys.executable, SCRIPT, "--watch", "0.6"],
            keys=[corrupt, 2.0],
            root=self.root,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertIn(b"db read failed, retrying", plain(out))
        self.assertGreaterEqual(out.count(b"\x1b[2J"), 3)


class TestInteractive(FixtureTest):
    def iargs(self, *extra):
        return [sys.executable, SCRIPT, "-i", *extra]

    def test_model_prompt_blocks_past_poll_timeout(self):
        # 'm' then hesitate >2s, then bare Enter: must cancel, never fire a
        # spurious re-pin POST.
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"m", 2.6, b"\n", 0.9], root=self.root
        )
        self.assertEqual(
            read_stub_log(self.stub_log),
            [],
            f"unexpected opencode calls: {read_stub_log(self.stub_log)}",
        )
        self.assertIn(b"model switch cancelled", plain(out))

    def test_model_input_keeps_variant(self):
        # typed 'provider/model#variant' must send variant as its own field.
        # Post-fix row order is deterministic (newest first, ses_E4nomsg
        # leads); 10 x j walks down to ses_A0idle at index 10.
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"jjjjjjjjjj", 0.4, b"m", 0.4, b"prov/mdl#v2\n", repaint, 0.8],
            root=self.root,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive, "UI died after the model switch")
        self.assertIn(b"model s_A0idle: ok", plain(out))
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected exactly one call, got {log}")
        argv = log[0]
        self.assertEqual(argv[:3], ["api", "post", "/api/session/ses_A0idle/model"])
        payload = json.loads(argv[argv.index("-d") + 1])
        self.assertEqual(
            payload, {"model": {"providerID": "prov", "id": "mdl", "variant": "v2"}}
        )

    def test_delete_confirm_blocks_past_poll_timeout(self):
        # 'd' then hesitate >2s, then 'y': confirmation must still be pending.
        # the selected row is row 0 = ses_E4nomsg (newest since the LEFT JOIN)
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"d", 2.6, b"y", repaint, 0.8], root=self.root
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive, "UI died after the delete")
        self.assertIn(b"delete _E4nomsg: ok", plain(out))
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one delete call, got {log}")
        self.assertEqual(log[0][:2], ["api", "delete"])

    def test_tiny_terminal_does_not_crash(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[], root=self.root, rows=1, cols=80, settle=1.2
        )
        self.assertNotIn(b"Traceback", out)
        self.assertIn(b"terminal too small", plain(out))

    def test_db_error_keeps_ui_alive(self):
        def corrupt(_master=None, _proc=None):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(self.db + suffix)
                except FileNotFoundError:
                    pass
            with open(self.db, "wb") as f:
                f.write(b"this is not a database")

        out, alive, rc = run_pty(
            self.iargs(), keys=[b"r", corrupt, 0.5, b"r", 1.2], root=self.root
        )
        self.assertNotIn(b"Traceback", out)
        self.assertIn(b"db read failed", plain(out))

    def test_vanished_db_keeps_ui_alive(self):
        # the DB file disappearing (opencode upgrade/move) must degrade the
        # same way as corruption: keep the view, show an error status
        def vanish(_master=None, _proc=None):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(self.db + suffix)
                except FileNotFoundError:
                    pass

        out, alive, rc = run_pty(
            self.iargs(), keys=[vanish, 0.5, b"r", 1.2], root=self.root
        )
        self.assertNotIn(b"Traceback", out)
        self.assertIn(b"db read failed", plain(out))

    def test_non_utf8_locale_does_not_crash(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"m", 0.4, b"\xe9", 0.4, b"\n", 0.9],
            root=self.root,
            extra_env={"LC_ALL": "C", "LANG": "C"},
        )
        self.assertNotIn(b"UnicodeDecodeError", out)
        self.assertNotIn(b"Traceback", out)

    def test_interactive_all_toggle(self):
        # 'A' toggles the all-sessions view live: footer count grows and
        # the live-first ordering puts the busy session above the row that
        # used to be newest
        out, alive, rc = run_pty(self.iargs(), keys=[b"A", 1.2], root=self.root)
        plain_out = plain(out)
        self.assertIn(b"showing all sessions", plain_out)
        # the footer's 13->14 change is drawn as a single-digit patch, so
        # b"14 shown" never appears on the wire; assert an all-view-only
        # row instead (F5old is 2 h old, invisible in the window view)
        self.assertIn(b"s_F5old", plain_out)
        self.assertLess(
            plain_out.rindex(b"s_B1busy"),  # live BUSY session id
            plain_out.rindex(b"_E4nomsg"),  # previously-newest session id
        )

    def test_interactive_color_toggle_changes_output(self):
        # strong form: the actual color SGRs appear with --color always
        # and do not with --color never (never still emits \x1b[37m/40m
        # from A_REVERSE -- do not assert 'no SGRs at all')
        out_on, _, _ = run_pty(
            self.iargs("--color", "always"), keys=[1.0], root=self.root
        )
        out_off, _, _ = run_pty(
            self.iargs("--color", "never"), keys=[1.0], root=self.root
        )
        self.assertIn(b"\x1b[36m", out_on)
        self.assertIn(b"\x1b[33m", out_on)
        self.assertNotIn(b"\x1b[36m", out_off)
        self.assertNotIn(b"\x1b[33m", out_off)

    def test_no_color_env_disables_colors(self):
        out_plain, _, _ = run_pty(self.iargs(), keys=[1.0], root=self.root)
        out_nc, _, _ = run_pty(
            self.iargs(), keys=[1.0], root=self.root, extra_env={"NO_COLOR": "1"}
        )
        self.assertIn(b"\x1b[36m", out_plain)  # auto on a tty colors BUSY
        self.assertNotIn(b"\x1b[36m", out_nc)
        self.assertNotIn(b"\x1b[33m", out_nc)

    def test_help_bar_fits_at_130_cols(self):
        # the compact bar fits at 130 columns, including the new keys
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=130)
        plain_out = plain(out)
        self.assertIn(b"q quit", plain_out)
        self.assertIn(b"A all", plain_out)
        self.assertIn(b"Enter open", plain_out)
        self.assertIn(b"p primary", plain_out)
        self.assertIn(b"int", plain_out)
        self.assertIn(b"del aband", plain_out)

    def test_selection_is_white_on_blue(self):
        # the row under the interactive cursor: bold white text on a blue
        # band (reverse-of-default rendered dim/gray before). SGR asserts
        # run on the RAW stream -- plain() strips the very sequences we
        # are looking for.
        out, alive, rc = run_pty(
            self.iargs("--color", "always"), keys=[0.8], root=self.root
        )
        self.assertIn(b"\x1b[44m", out)  # blue band: selected row
        self.assertIn(b"\x1b[37m", out)  # white chrome text

    def test_bulk_discard_abandoned(self):
        # 'D' offers discarding abandoned sessions in view, with an explicit
        # warning: once deleted they cannot be resumed or restarted
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"D", 0.6, b"y", repaint, 0.8], root=self.root
        )
        plain_out = plain(out)
        self.assertIn(b"discard 1 abandoned", plain_out)
        self.assertIn(b"children", plain_out)
        self.assertIn(b"cannot restart/resume", plain_out)
        self.assertNotIn(b"Traceback", out)  # the batch must not crash the UI
        self.assertTrue(alive, "UI died during/after the batch")
        self.assertIn(b"discarded 1/1 abandoned", plain_out)
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one delete call, got {log}")
        self.assertEqual(log[0][:3], ["api", "delete", "/api/session/ses_H6cut"])

    def test_bulk_discard_unverified_db_fails_closed(self):
        # corrupt DB mid-batch: claims are unverifiable -> nothing is
        # deleted, the summary survives the failed view refresh
        def corrupt_db(_master=None, _proc=None):
            for suffix in ("-wal", "-shm"):
                try:
                    os.remove(self.db + suffix)
                except FileNotFoundError:
                    pass
            with open(self.db, "wb") as f:
                f.write(b"this is not a database")

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"D", corrupt_db, 0.4, b"y", repaint, 0.8],
            root=self.root,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertEqual(read_stub_log(self.stub_log), [])
        plain_out = plain(out)
        self.assertIn(b"unverified", plain_out)
        self.assertIn(b"refresh failed", plain_out)

    def test_help_bar_never_clips_a_segment(self):
        # a key+description pair that does not fully fit is skipped whole: the
        # old behaviour clipped "q quit" into "q q" at 120 cols, and a bare key
        # ("D") could be left without its description
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=120)
        plain_out = plain(out)
        self.assertIn(b"A all", plain_out)
        self.assertNotIn(b"del aband", plain_out)
        self.assertNotIn(b"q q", plain_out)
        self.assertNotIn("A all · D".encode(), plain_out)
        self.assertNotIn("· D".encode(), plain_out)

    def test_bulk_discard_prompt_survives_80_cols(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"D", 0.6, b"n", 0.8], root=self.root, cols=80
        )
        plain_out = plain(out)
        self.assertIn(b"y/n", plain_out)
        self.assertIn(b"children", plain_out)
        self.assertIn(b"cannot restart/resume", plain_out)

    def test_bulk_discard_skips_newly_claimed(self):
        # a session that gained a claim between listing and confirming is
        # skipped: opencode will auto-resume it, deleting would be a loss
        def claim_it(_master=None, _proc=None):
            import sqlite3

            con = sqlite3.connect(self.db)
            con.execute(
                "UPDATE session_v2 SET time_suspended = ? WHERE id = ?",
                (int(time.time() * 1000), "ses_H6cut"),
            )
            con.commit()
            con.close()

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"D", claim_it, 0.4, b"y", repaint, 0.8],
            root=self.root,
        )
        self.assertEqual(read_stub_log(self.stub_log), [])
        self.assertIn(b"now claimed", plain(out))

    def test_bulk_discard_confirm_blocks_past_poll_timeout(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"D", 2.6, b"y", repaint, 0.8], root=self.root
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive, "UI died during/after the batch")
        self.assertIn(b"discarded 1/1 abandoned", plain(out))
        self.assertEqual(len(read_stub_log(self.stub_log)), 1)

    def test_bulk_discard_abandoned_cancel(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"D", 0.6, b"n", 0.8], root=self.root
        )
        self.assertEqual(read_stub_log(self.stub_log), [])
        self.assertIn(b"discard 1 abandoned", plain(out))
        self.assertIn(b"cancelled", plain(out))

    def test_interactive_primary_toggle(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"p", repaint, 1.2], root=self.root
        )
        plain_out = plain(out)
        self.assertIn(b"primary only", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertNotIn(b"ses_B1busy", last_frame)

    def test_enter_launches_opencode(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"\n", 1.2], root=self.root)
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        argv = log[0]
        self.assertEqual(argv[0], "-s")
        self.assertTrue(argv[1].startswith("ses_"))
        self.assertEqual(argv[2], os.path.join(self.root, "proj"))
        self.assertFalse(alive, "oc-sessions should exit after launching opencode")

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
        self.assertNotEqual(rc, 0, "a failed launch must exit non-zero")

    def test_enter_missing_opencode_errors(self):
        empty_bin = os.path.join(self.root, "emptybin")
        os.makedirs(empty_bin, exist_ok=True)
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"\n", 1.2],
            root=self.root,
            extra_env={"PATH": empty_bin},
        )
        self.assertIn(b"cannot launch opencode", plain(out))
        self.assertFalse(alive)
        self.assertNotEqual(rc, 0, "a failed launch must exit non-zero")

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

    def test_enter_on_child_with_missing_parent_uses_child(self):
        # a child whose parent row is gone must not mix the parent's sid with
        # the child's directory: fall back to the child's own sid + directory
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_ZZmissing", "ses_E4nomsg"),
        )
        con.commit()
        con.close()
        out, alive, rc = run_pty(self.iargs(), keys=[b"\n", 1.2], root=self.root)
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        argv = log[0]
        self.assertEqual(argv[0], "-s")
        self.assertEqual(argv[1], "ses_E4nomsg")
        self.assertEqual(argv[2], os.path.join(self.root, "proj"))
        self.assertFalse(alive)

    def test_launch_missing_directory_errors(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            mod.launch({"sid": "ses_x", "parent": None, "directory": None})
        self.assertIn("cannot enter", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
