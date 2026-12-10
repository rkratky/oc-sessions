#!/usr/bin/env python3
"""Tests for the oc-sessions script.

Run from the repo root:
    python3 tests/test_oc_sessions.py

The suite builds a synthetic OpenCode database (the schema subset the tool
reads), a stub `opencode` CLI that only logs its argv, and drives the script
through a pty for interactive/curses behaviour. Nothing here touches the live
OpenCode database or issues real API calls.
"""

import ast
import contextlib
import curses
import fcntl
import importlib.machinery
import importlib.util
import inspect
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
from unittest import mock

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
    env["OC_THEME"] = "dark"
    for key in ("COLORTERM", "COLORFGBG", "NO_COLOR", "FORCE_COLOR"):
        env.pop(key, None)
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


def sgr_state(data, end):
    """Active (fg, reverse, bold, italic) from SGR sequences before `end`."""
    fg = None
    reverse = bold = italic = False
    for match in re.finditer(rb"\x1b\[([0-9;]*)m", data[:end]):
        params = [int(p) for p in match.group(1).split(b";") if p] or [0]
        i = 0
        while i < len(params):
            p = params[i]
            if p == 0:
                fg, reverse, bold, italic = None, False, False, False
            elif p == 1:
                bold = True
            elif p == 3:
                italic = True
            elif p == 7:
                reverse = True
            elif p == 22:
                bold = False
            elif p == 23:
                italic = False
            elif p == 27:
                reverse = False
            elif p == 39:
                fg = None
            elif p in (38, 48):
                mode = params[i + 1] if i + 1 < len(params) else None
                if mode == 5:
                    if p == 38 and i + 2 < len(params):
                        fg = params[i + 2]
                    i += 2
                elif mode == 2:
                    if p == 38:
                        fg = tuple(params[i + 2 : i + 5])
                    i += 4
            i += 1
    return fg, reverse, bold, italic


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


class FakeScreen:
    """Minimal curses screen: records writes into a character grid."""

    def __init__(self, h, c, fill=" "):
        self.h, self.c = h, c
        text = (fill * (c // max(1, len(fill)) + 1))[:c]
        self.grid = [[ch for ch in text] for _ in range(h)]

    def getmaxyx(self):
        return self.h, self.c

    def addnstr(self, y, x, text, n, attr=0):
        if y < 0 or y >= self.h:
            return
        for i, ch in enumerate(text[:n]):
            if 0 <= x + i < self.c:
                self.grid[y][x + i] = ch

    def row(self, y, x, n):
        return "".join(self.grid[y][x : x + n])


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

    def add_sessions(self, n):
        # The base fixture has 15 visible sessions (16 with --empty); extra
        # rows push the view past the non-interactive default limit of 40.
        con = sqlite3.connect(self.db)
        now = int(time.time() * 1000)
        for i in range(n):
            sid = f"ses_Z{i:02d}extra"
            ts = now - i * 1000
            con.execute(
                "INSERT INTO session_v2 (id, project_id, slug, directory,"
                " title, version, agent, model, time_created, time_updated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    "proj_test",
                    "slug-" + sid[-6:],
                    self.root,
                    f"extra {i}",
                    "1",
                    "general",
                    MODEL,
                    ts,
                    ts,
                ),
            )
            con.execute(
                "INSERT INTO session_message (id, session_id, type, seq,"
                " time_created, time_updated, data) VALUES (?,?,?,?,?,?,?)",
                (f"msg_{sid}_1", sid, "idle", 1, ts, ts, "{}"),
            )
        con.commit()
        con.close()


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

    def test_resolve_limit(self):
        self.assertEqual(mod.resolve_limit(None, True), 0)
        self.assertEqual(mod.resolve_limit(None, False), 40)
        self.assertEqual(mod.resolve_limit(0, False), 0)
        self.assertEqual(mod.resolve_limit(0, True), 0)
        self.assertEqual(mod.resolve_limit(5, True), 5)
        self.assertEqual(mod.resolve_limit(5, False), 5)

    def test_filter_rows_title_only_and_casefold(self):
        rows = [
            {
                "sid": "ses_Alpha",
                "agent": "general",
                "model": "prov/mdl",
                "directory": "/x/proj",
                "title": "Busy fixture",
            },
            {
                "sid": "ses_Beta",
                "agent": "builder",
                "model": "prov/other",
                "directory": "/x/other",
                "title": None,
            },
        ]
        self.assertEqual(mod.filter_rows(rows, ""), rows)
        self.assertEqual(mod.filter_rows(rows, "BUSY"), [rows[0]])
        self.assertEqual(mod.filter_rows(rows, "fixt"), [rows[0]])
        self.assertEqual(mod.filter_rows(rows, "zzz"), [])
        self.assertEqual(mod.filter_rows(rows, "ses_Alpha"), [])  # TITLE only
        self.assertEqual(mod.filter_rows(rows, "general"), [])
        self.assertEqual(mod.filter_rows(rows, "prov/mdl"), [])
        self.assertEqual(mod.filter_rows(rows, "proj"), [])

    def test_fit_tail_display_width(self):
        self.assertEqual(mod.fit_tail("abcdef", 3), "def")
        self.assertEqual(mod.fit_tail("abc", 10), "abc")
        self.assertEqual(mod.fit_tail("abc", 0), "")
        self.assertEqual(mod.fit_tail("日本", 3), "本")
        self.assertEqual(mod.fit_tail("日", 1), "")
        self.assertEqual(mod.fit_tail("e\u0301x", 2), "e\u0301x")
        self.assertEqual(mod.fit_tail("e\u0301x", 1), "x")  # no orphan accent
        self.assertEqual(mod.fit_tail("\u302e" * 5, 4), "\u302e\u302e")  # Mc is wide

    def test_interactive_signature(self):
        sig = inspect.signature(mod.interactive)
        self.assertEqual(list(sig.parameters), ["args", "theme", "color_on", "window"])
        self.assertEqual(sig.parameters["window"].default, 15)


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
        _, rows, more = self.rows_by_sid(None, True, None)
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
        self.add_sessions(30)  # 16 base (with --empty) + 30 = 46 > 40 default cap
        p = subprocess.run(
            [sys.executable, SCRIPT, "--all", "--empty", "-l", "0", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("46 shown", p.stdout)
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
    def test_dir_label(self):
        self.assertEqual(mod.dir_label("/a/b/proj/"), "proj")
        self.assertEqual(mod.dir_label("/"), "/")
        self.assertEqual(mod.dir_label(""), "-")

    def test_layout_narrow_floor(self):
        self.assertEqual(mod.layout(62, [])["state"], 6)
        self.assertEqual(mod.layout(70, [])["title"], 0)  # no room after the floor

    def test_layout_fits_longest_values(self):
        rows = [
            {
                "state": "abandoned",
                "agent": "challenger",
                "model": "prov/" + "m" * 30,
                "directory": "/a/b/proj",
                "title": "a title",
            }
        ]
        w = mod.layout(140, rows)
        self.assertEqual(w["state"], 10)
        self.assertEqual(w["agent"], 11)
        self.assertGreaterEqual(w["title"], 8)

    def test_title_floor_at_100_cols(self):
        rows = [
            {
                "state": "idle",
                "agent": "general",
                "model": "prov/" + "m" * 80,
                "directory": "/a/b/proj",
                "title": "a title",
            }
        ]
        w = mod.layout(100, rows)
        self.assertGreaterEqual(w["title"], 8)
        self.assertLessEqual(w["model"], 40)

    def test_layout_reserves_model_need(self):
        # a long DIR basename must not eat MODEL's floor: later columns'
        # minimums are reserved before a column is granted more than its need
        rows = [
            {
                "state": "idle",
                "agent": "general",
                "model": "openrouter/z-ai/glm-5.3-flash#default",
                "directory": "/a/" + "d" * 22,
                "title": "a title",
                "last_ts": time.time() * 1000,
                "sid": "ses_reserve",
                "parent": None,
                "sub": False,
            }
        ]
        w = mod.layout(100, rows)
        self.assertEqual(w["state"], 10)
        self.assertEqual(w["agent"], 11)
        self.assertGreaterEqual(w["dir"], 4)
        self.assertLessEqual(w["dir"], 6)  # capped by its share
        self.assertGreaterEqual(w["model"], 8)
        self.assertGreaterEqual(w["title"], 8)
        lines, _, _ = mod.table(rows, 0, 100, widths=w)
        self.assertIn("MODEL", lines[0])
        self.assertEqual(len(lines[0]), 100)  # header exactly cols wide
        self.assertEqual(len(lines[2]), 100)  # row exactly cols wide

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

    def test_idle_subagent_row_is_dimmed(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_G05pad"),
        )
        con.commit()
        con.close()
        rows, _ = mod.fetch(None, True, 100)
        _, styles, _ = mod.table(rows, 0, 140)
        idx = 2 + [r["sid"] for r in rows].index("ses_G05pad")
        self.assertEqual(styles[idx], "idle_sub")

    def test_all_subagent_states_use_muted_role(self):
        for token in (
            "busy_sub",
            "stale_sub",
            "abandoned_sub",
            "idle_sub",
            "new_sub",
        ):
            self.assertEqual(mod.STYLE_ROLES[token][0], "muted")

    def test_subagent_rows_keep_the_parent_cue(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_B1busy"),
        )
        con.commit()
        con.close()
        rows, _ = mod.fetch(None, True, 100)
        widths = mod.layout(140, rows)
        lines, _, _ = mod.table(rows, 0, 140, widths=widths)
        sids = [r["sid"] for r in rows]
        # PARENT is the 8-column field after LAST/AGE/STATE/AGENT/MODEL/DIR.
        offset = 9 + 5 + 2 + widths["state"] + widths["agent"]
        offset += widths["model"] + widths["dir"]
        sub = lines[2 + sids.index("ses_B1busy")][offset : offset + 8]
        primary = lines[2 + sids.index("ses_A0idle")][offset : offset + 8]
        self.assertEqual(sub, mod.short("ses_A0idle"))
        self.assertEqual(primary, "       -")

    def test_line_chars_fallback(self):
        ch = mod.line_chars("ascii")
        self.assertEqual((ch["h"], ch["v"], ch["tl"], ch["tr"]), ("-", "|", "+", "+"))
        ch = mod.line_chars("utf-8")
        self.assertEqual((ch["h"], ch["v"], ch["tl"]), ("─", "│", "┌"))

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
        # the STATE column is wide enough for 'abandoned' now
        self.assertIn("abandoned ", lines[gone_idx])
        self.assertEqual(styles[0], "hdr")  # header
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
            "no primary sessions in the last 15 min — try --subagents",
        )

    def test_empty_hint_primary_tui(self):
        # in the TUI the remedy is the 'p' key, not a CLI flag
        self.assertEqual(
            mod.empty_hint(15, primary_only=True, tui=True),
            "no primary sessions in the last 15 min — press p to include subagents",
        )

    def test_empty_hint_all_matrix(self):
        # minutes=None is the all view: only a primary filter that is HIDING
        # subagent rows may claim "no primary sessions"; a truly empty DB must
        # still say "no sessions found".
        cases = {
            (False, False, False): "no sessions found",
            (False, False, True): "no sessions found",
            (False, True, False): "no sessions found",
            (False, True, True): "no sessions found",
            (True, False, False): "no sessions found",
            (True, False, True): "no sessions found",
            (True, True, False): "no primary sessions found — try --subagents",
            (True, True, True): (
                "no primary sessions found — press p to include subagents"
            ),
        }
        for (primary, hidden, tui), want in cases.items():
            with self.subTest(primary=primary, hidden=hidden, tui=tui):
                self.assertEqual(
                    mod.empty_hint(
                        None, primary_only=primary, tui=tui, hidden_subs=hidden
                    ),
                    want,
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
            [sys.executable, SCRIPT, "-n", "0", "--subagents", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no sessions in the last 0 min", p.stdout)
        self.assertIn("--all", p.stdout)


class TestTheme(unittest.TestCase):
    def test_parse_osc11_reply_four_digits(self):
        self.assertEqual(
            mod.parse_osc11_reply(b"\x1b]11;rgb:f4f4/f4f4/f3f3\x1b\\"),
            (244, 244, 243),
        )

    def test_parse_osc11_reply_two_digits_bel(self):
        self.assertEqual(
            mod.parse_osc11_reply(b"\x1b]11;rgb:fa/fa/fa\x07"), (250, 250, 250)
        )

    def test_parse_osc11_reply_ignores_partial_data(self):
        self.assertIsNone(mod.parse_osc11_reply(b"\x1b]11;rgb:12/34"))
        self.assertIsNone(mod.parse_osc11_reply(b"\x1b]11;rgb:12/34/56"))

    def test_query_osc11_handles_chunked_reply_and_restores(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        stdin.fileno.return_value = 0
        stdout = mock.Mock()
        stdout.isatty.return_value = True
        stdout.fileno.return_value = 1
        with (
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(mod.termios, "tcgetattr", return_value="old"),
            mock.patch.object(mod.tty, "setraw"),
            mock.patch.object(mod.os, "write"),
            mock.patch.object(
                mod.select, "select", side_effect=[([0], [], []), ([0], [], [])]
            ),
            mock.patch.object(
                mod.os,
                "read",
                side_effect=[
                    b"\x1b]11;rgb:f4f4/f4f4/f3",
                    b"f3\x1b\\",
                ],
            ),
            mock.patch.object(mod.termios, "tcsetattr") as restore,
        ):
            self.assertEqual(mod.query_osc11(), (244, 244, 243))
            restore.assert_called_once()

    def test_query_osc11_restores_on_write_error(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        stdin.fileno.return_value = 0
        stdout = mock.Mock()
        stdout.isatty.return_value = True
        stdout.fileno.return_value = 1
        with (
            mock.patch.object(sys, "stdin", stdin),
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(mod.termios, "tcgetattr", return_value="old"),
            mock.patch.object(mod.tty, "setraw"),
            mock.patch.object(mod.os, "write", side_effect=OSError("nope")),
            mock.patch.object(mod.termios, "tcsetattr") as restore,
        ):
            self.assertIsNone(mod.query_osc11())
            restore.assert_called_once()

    def test_parse_colorfgbg(self):
        self.assertEqual(mod.parse_colorfgbg("15;0"), "dark")
        self.assertEqual(mod.parse_colorfgbg("0;15"), "light")
        self.assertEqual(mod.parse_colorfgbg("0;default;15"), "light")
        self.assertIsNone(mod.parse_colorfgbg("bogus"))
        self.assertIsNone(mod.parse_colorfgbg(None))

    def test_luminance_classification(self):
        self.assertGreater(mod.luminance((255, 255, 255)), 0.5)
        self.assertLess(mod.luminance((0, 0, 0)), 0.5)

    def test_palette_contrast(self):
        self.assertTrue(mod.palette_meets_contrast("light", (244, 244, 243)))
        self.assertFalse(mod.palette_meets_contrast("light", (192, 192, 192)))
        self.assertTrue(mod.palette_meets_contrast("dark", (30, 30, 30)))

    def test_detect_theme_explicit(self):
        self.assertEqual(mod.detect_theme("dark", True)["theme"], "dark")
        self.assertEqual(mod.detect_theme("light", True)["theme"], "light")
        self.assertEqual(mod.detect_theme("auto", False)["theme"], "mono")

    def test_detect_theme_uses_oc_theme(self):
        with mock.patch.dict(os.environ, {"OC_THEME": "light"}, clear=False):
            self.assertEqual(mod.detect_theme("auto", True)["theme"], "light")

    def test_detect_theme_uses_colorfgbg(self):
        with mock.patch.dict(
            os.environ, {"OC_THEME": "", "COLORFGBG": "0;15"}, clear=False
        ):
            self.assertEqual(
                mod.detect_theme("auto", True, query=lambda: None)["theme"],
                "light",
            )

    def test_detect_theme_uses_the_osc_reply(self):
        with mock.patch.dict(os.environ, {"OC_THEME": ""}, clear=False):
            result = mod.detect_theme("auto", True, query=lambda: (0, 0, 0))
        self.assertEqual(result["theme"], "dark")
        self.assertEqual(result["background"], (0, 0, 0))

    def test_detect_theme_falls_back_on_mid_gray(self):
        with mock.patch.dict(os.environ, {"OC_THEME": ""}, clear=False):
            result = mod.detect_theme("auto", True, query=lambda: (192, 192, 192))
        self.assertEqual(result["theme"], "mono")
        self.assertEqual(result["background"], (192, 192, 192))

    def test_detect_theme_falls_back_to_mono(self):
        with mock.patch.dict(
            os.environ, {"OC_THEME": "", "COLORFGBG": ""}, clear=False
        ):
            self.assertEqual(
                mod.detect_theme("auto", True, query=lambda: None)["theme"],
                "mono",
            )

    def test_style_sgr_truecolor(self):
        self.assertEqual(
            mod.style_sgr("accent", "dark", 24, True, bold=True),
            "\x1b[1;38;2;88;166;255m",
        )

    def test_style_sgr_256(self):
        self.assertEqual(
            mod.style_sgr("accent", "dark", 8, True, bold=True),
            "\x1b[1;38;5;75m",
        )
        self.assertEqual(
            mod.style_sgr("accent", "light", 8, True, bold=False),
            "\x1b[38;5;26m",
        )

    def test_style_sgr_mono(self):
        self.assertEqual(mod.style_sgr("danger", "mono", 8, True), "\x1b[1;3m")
        self.assertEqual(mod.style_sgr("warning", "mono", 8, True), "\x1b[3m")
        self.assertEqual(mod.style_sgr("chrome", "mono", 8, True), "")

    def test_style_sgr_color_off(self):
        self.assertEqual(
            mod.style_sgr("accent", "dark", 8, False, bold=True), "\x1b[1m"
        )

    def test_mono_attr_italic_fallback(self):
        self.assertEqual(
            mod.mono_attr("warning", italic_supported=False), curses.A_BOLD
        )
        self.assertEqual(
            mod.mono_attr("danger", italic_supported=False),
            curses.A_BOLD | curses.A_UNDERLINE,
        )
        self.assertEqual(
            mod.mono_attr("warning", italic_supported=True), curses.A_ITALIC
        )

    def test_color_enabled_force_color(self):
        with mock.patch.dict(
            os.environ, {"NO_COLOR": "", "FORCE_COLOR": "1"}, clear=False
        ):
            self.assertTrue(mod.color_enabled("auto", False))
        with mock.patch.dict(
            os.environ, {"NO_COLOR": "", "FORCE_COLOR": "0"}, clear=False
        ):
            self.assertFalse(mod.color_enabled("auto", True))
        with mock.patch.dict(
            os.environ, {"NO_COLOR": "1", "FORCE_COLOR": "1"}, clear=False
        ):
            self.assertFalse(mod.color_enabled("auto", True))


class TestColor(FixtureTest):
    def run_cli(self, *argv, extra_env=None):
        return subprocess.run(
            [sys.executable, SCRIPT, *argv],
            capture_output=True,
            env=make_env(self.root, extra_env),
            timeout=30,
        )

    def test_color_always_emits_colors(self):
        p = self.run_cli("--all", "--color", "always", "--theme", "dark")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"\x1b[1;38;5;75m", p.stdout)  # accent bold: header/BUSY
        self.assertIn(b"\x1b[38;5;172m", p.stdout)  # warning: busy?
        self.assertIn(b"\x1b[38;5;209m", p.stdout)  # danger: abandoned
        self.assertIn(b"\x1b[38;5;246m", p.stdout)  # muted chrome
        self.assertNotIn(b"\x1b[2m", p.stdout)  # dim is gone everywhere

    def test_light_theme_uses_the_light_palette(self):
        p = self.run_cli("--all", "--color", "always", "--theme", "light")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"38;5;26", p.stdout)  # light accent
        self.assertIn(b"38;5;94", p.stdout)  # light warning
        self.assertNotIn(b"38;5;75", p.stdout)

    def test_color_never_keeps_mono_attributes(self):
        p = self.run_cli("--all", "--color", "never")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn(b"\x1b[38;5;", p.stdout)
        self.assertIn(b"\x1b[1m", p.stdout)  # accent: header/BUSY
        self.assertIn(b"\x1b[3m", p.stdout)  # warning/muted
        self.assertIn(b"\x1b[1;3m", p.stdout)  # danger: abandoned

    def test_color_auto_piped_is_plain(self):
        p = self.run_cli("--all")  # stdout is a pipe -> auto -> no colors
        self.assertNotIn(b"\x1b[38;5;", p.stdout)

    def test_force_color_turns_colors_on_for_a_pipe(self):
        p = self.run_cli(
            "--all",
            extra_env={"FORCE_COLOR": "1"},
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"38;5;75", p.stdout)

    def test_explicit_color_always_beats_force_color_zero(self):
        p = self.run_cli(
            "--all",
            "--color",
            "always",
            extra_env={"FORCE_COLOR": "0"},
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"38;5;75", p.stdout)  # explicit --color wins

    def test_auto_uses_colorfgbg_without_a_query(self):
        p = self.run_cli(
            "--all",
            "--color",
            "always",
            extra_env={"OC_THEME": "", "COLORFGBG": "0;15"},
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"38;5;26", p.stdout)  # light accent

    def test_theme_flag_is_validated(self):
        p = self.run_cli("--theme", "bogus")
        self.assertNotEqual(p.returncode, 0)

    def test_plain_output_has_no_box_drawing(self):
        # plain output stays ASCII for the borders (the table's "…" ellipsis
        # is pre-existing and unrelated to line drawing)
        p = self.run_cli("--plain", "--color", "never")
        self.assertEqual(p.returncode, 0, p.stderr)
        text = p.stdout.decode()
        for ch in "─│┌┐└┘":
            self.assertNotIn(ch, text)

    def test_header_is_accent_bold(self):
        p = self.run_cli("--plain", "--color", "always", "--theme", "dark")
        self.assertIn(b"\x1b[1;38;5;75m", p.stdout)

    def test_subagent_rows_are_muted(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
            ("ses_A0idle", "ses_G05pad"),
        )
        con.commit()
        con.close()
        p = self.run_cli(
            "--plain", "--subagents", "--color", "always", "--theme", "dark"
        )
        self.assertIn(b"\x1b[38;5;246m", p.stdout)  # muted idle subagent row
        self.assertNotIn(b"\x1b[2m", p.stdout)

    def test_subagent_rows_are_muted_in_both_themes(self):
        con = sqlite3.connect(self.db)
        for child in ("ses_B1busy", "ses_I7clm", "ses_H6cut"):
            con.execute(
                "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
                ("ses_A0idle", child),
            )
        con.commit()
        con.close()
        for theme, index in (("dark", 246), ("light", 241)):
            with self.subTest(theme=theme):
                p = self.run_cli(
                    "--plain",
                    "--subagents",
                    "--color",
                    "always",
                    "--theme",
                    theme,
                )
                for sid in (b"ses_B1busy", b"ses_I7clm", b"ses_H6cut"):
                    line = next(l for l in p.stdout.splitlines() if sid in l)
                    self.assertTrue(
                        line.startswith(f"\x1b[38;5;{index}m".encode()), line
                    )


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

    def test_watch_recovers_widths_after_empty_start(self):
        # widths must not be frozen from a temporarily empty first frame
        import tempfile

        root = tempfile.mkdtemp(prefix="oc-sessions-watch-", dir="/tmp/opencode")
        self.addCleanup(lambda: __import__("shutil").rmtree(root, True))
        db_dir = os.path.join(root, ".local/share/opencode")
        os.makedirs(db_dir, exist_ok=True)
        db = os.path.join(db_dir, "opencode.db")
        proj = os.path.join(root, "proj")
        os.makedirs(proj)
        con = sqlite3.connect(db)
        con.executescript(SCHEMA)
        con.commit()
        con.close()

        def add_session(_master=None, _proc=None):
            con = sqlite3.connect(db)
            now = int(time.time() * 1000)
            con.execute(
                "INSERT INTO session_v2 (id, project_id, slug, directory, title,"
                " version, agent, model, time_created, time_updated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "ses_W1late",
                    "proj_test",
                    "slug-W1late",
                    proj,
                    "a later session with a long title",
                    "1",
                    "general",
                    MODEL,
                    now,
                    now,
                ),
            )
            con.commit()
            con.close()

        out, alive, rc = run_pty(
            [sys.executable, SCRIPT, "--watch", "0.5", "--color", "never"],
            keys=[add_session, 2.0],
            root=root,
        )
        text = plain(out).decode()
        last_frame = text[text.rfind("LAST") :]
        self.assertIn("openrou", last_frame)  # MODEL was not stuck at 6 cols
        self.assertNotIn("Traceback", text)


class TestInteractive(FixtureTest):
    def iargs(self, *extra):
        return [sys.executable, SCRIPT, "-i", *extra]

    def test_body_height(self):
        self.assertEqual(mod.body_height(30, 2), 24)
        self.assertEqual(mod.body_height(8, 2), 2)
        self.assertEqual(mod.body_height(4, 2), 1)

    def test_end_then_enter_launches_last_row(self):
        out, alive, rc = run_pty(
            self.iargs("--empty"), keys=[b"G", 0.4, b"\n", 1.2], root=self.root
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_F5old")  # oldest row is last in --all

    def test_home_then_enter_launches_first_row(self):
        out, alive, rc = run_pty(
            self.iargs("--empty"),
            keys=[b"G", 0.4, b"g", 0.4, b"\n", 1.2],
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
        # Post-fix row order is deterministic (all view, live-first):
        # B1busy, I7clm, E4nomsg, G05..G12, A0idle at index 11.
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"jjjjjjjjjjj", 0.4, b"m", 0.4, b"prov/mdl#v2\n", repaint, 0.8],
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
        # the selected row is row 0 = ses_B1busy (live-first in the all view)
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"d", 2.6, b"y", repaint, 0.8], root=self.root
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive, "UI died after the delete")
        self.assertIn(b"delete s_B1busy: ok", plain(out))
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
        # all is now the default; A switches to the last-15-min window
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"A", repaint, 1.2], root=self.root
        )
        plain_out = plain(out)
        self.assertIn(b"showing last 15 min", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertNotIn(b"s_F5old", last_frame)
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"A", repaint, 0.4, b"A", repaint, 1.2], root=self.root
        )
        plain_out = plain(out)
        self.assertIn(b"all sessions", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertIn(b"s_F5old", last_frame)

    def test_interactive_default_shows_all_sessions_beyond_limit(self):
        self.add_sessions(30)  # 15 base + 30 = 45 visible rows
        out, alive, rc = run_pty([sys.executable, SCRIPT], keys=[0.8], root=self.root)
        plain_out = plain(out)
        self.assertTrue(alive)
        self.assertIn(b"45 shown", plain_out)
        self.assertNotIn(b"more (raise", plain_out)

    def test_interactive_explicit_limit_still_applies(self):
        self.add_sessions(30)
        out, alive, rc = run_pty(self.iargs("-l", "5"), keys=[0.8], root=self.root)
        plain_out = plain(out)
        self.assertIn(b"5 shown", plain_out)
        self.assertIn(b"more (raise -l)", plain_out)

    def test_plain_default_keeps_row_limit(self):
        self.add_sessions(30)
        out, alive, rc = run_pty(
            [sys.executable, SCRIPT, "--plain"], keys=[0.8], root=self.root
        )
        plain_out = plain(out)
        self.assertEqual(rc, 0)
        self.assertIn(b"40 shown", plain_out)
        self.assertIn(b"more (raise -l)", plain_out)
        self.assertNotIn(b"q quit", plain_out)

    def test_watch_default_keeps_row_limit(self):
        self.add_sessions(30)
        out, alive, rc = run_pty(
            [sys.executable, SCRIPT, "--watch", "0.5"], keys=[0.8], root=self.root
        )
        plain_out = plain(out)
        self.assertTrue(alive)
        self.assertIn(b"40 shown", plain_out)
        self.assertIn(b"more (raise -l)", plain_out)

    def test_piped_default_keeps_row_limit(self):
        self.add_sessions(30)
        p = subprocess.run(
            [sys.executable, SCRIPT, "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("40 shown", p.stdout)
        self.assertIn("more (raise -l)", p.stdout)

    def test_help_mentions_interactive_limit_default(self):
        p = subprocess.run(
            [sys.executable, SCRIPT, "-h"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        help_text = " ".join(p.stdout.split())
        self.assertIn("default: no limit in interactive mode, 40 otherwise", help_text)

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
        self.assertIn(b"including subagents", plain_out)
        last_frame = plain_out[plain_out.rfind(b"LAST") :]
        self.assertIn(b"ses_B1busy", last_frame)

    def test_interactive_search_filters_and_esc_restores(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/old",
                lambda m, p: repaint(m, p, cols=140),
                0.6,
                b"\x1b",
                lambda m, p: repaint(m, p, cols=140),
                0.8,
            ],
            root=self.root,
            cols=140,
        )
        plain_out = plain(out)
        self.assertTrue(alive, "Esc in filter mode must not quit")
        last_search = plain_out.rfind(b"search: old")
        self.assertGreaterEqual(last_search, 0)
        before = plain_out[:last_search]
        self.assertIn(b"1 shown", before)  # the filtered frame counts one row
        self.assertIn(b"ses_F5old", before)
        self.assertIn(b"[auto paused]", before)
        footer = plain_out.rfind(b"1 shown", 0, last_search)
        row = plain_out.rfind(b"ses_F5old", 0, footer)
        self.assertGreaterEqual(row, 0)
        self.assertNotIn(b"ses_A0idle", plain_out[row:footer])  # non-match excluded
        after = plain_out[last_search:]
        self.assertIn(b"ses_A0idle", after)  # the full list is back
        self.assertIn(b"q quit", after)
        self.assertIn(b"ready", after)
        self.assertNotIn(b"search:", after[after.find(b"ready") :])

    def test_search_esc_keeps_cursor_on_filtered_row(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/pad", 0.4, b"\x1bOB", 0.4, b"\x1b", repaint, 0.4, b"\n", 1.2],
            root=self.root,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_G06pad")  # second pad match: G05, G06

    def test_search_pagedown_then_enter_launches_page_target(self):
        # rows=12 -> body = 12-4-2 = 6; pad matches G05..G12
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/pad", 0.4, b"\x1b[6~", 0.4, b"\n", 1.2],
            root=self.root,
            rows=12,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_G11pad")  # index 6 from G05

    def test_search_end_home_enter_launch_edges(self):
        for moves, sid in (
            ([b"\x1bOF"], "ses_G12pad"),
            ([b"\x1bOF", b"\x1bOH"], "ses_G05pad"),
        ):
            with self.subTest(sid=sid):
                if os.path.exists(self.stub_log):
                    os.remove(self.stub_log)
                keys = [b"/pad", 0.4]
                for move in moves:
                    keys += [move, 0.4]
                keys += [b"\n", 1.2]
                out, alive, rc = run_pty(self.iargs(), keys=keys, root=self.root)
                log = read_stub_log(self.stub_log)
                self.assertEqual(len(log), 1, f"expected one launch, got {log}")
                self.assertEqual(log[0][1], sid)

    def test_search_up_moves_selection_back(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/pad",
                0.4,
                b"\x1bOB",
                0.4,
                b"\x1bOB",
                0.4,
                b"\x1bOA",
                0.4,
                b"\n",
                1.2,
            ],
            root=self.root,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_G06pad")  # Down, Down, Up -> index 1

    def test_search_status_hint_and_auto_pause_marker(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/busy", lambda m, p: repaint(m, p, cols=140), 0.8],
            root=self.root,
            cols=140,
        )
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"search: busy", tail)
        self.assertIn(b"[auto paused]", tail)
        self.assertNotIn(b"[auto 2s]", tail)
        self.assertIn(b"Home/End ends", tail)
        self.assertIn(b"Enter open", tail)
        self.assertIn(b"Esc clear", tail)
        self.assertNotIn(b"PgUp/PgDn", tail)

    def test_search_esc_restores_normal_hint_bar(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/busy",
                0.4,
                b"\x1b",
                lambda m, p: repaint(m, p, cols=140),
                0.8,
            ],
            root=self.root,
            cols=140,
        )
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"/ search", tail)
        self.assertIn(b"q quit", tail)
        self.assertNotIn(b"PgUp/PgDn", tail)
        self.assertNotIn("↑↓/jk".encode(), tail)

    def test_help_overlay_mentions_search(self):
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"?", 0.8], root=self.root, cols=140
        )
        self.assertIn(b"search by title", plain(out))

    def test_search_typed_action_keys_are_text(self):
        query = b"qdimDpAra?hjkgGJK/"
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/" + query, lambda m, p: repaint(m, p, cols=140), 0.6],
            root=self.root,
            cols=140,
        )
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"search: " + query, tail)
        self.assertTrue(alive)
        self.assertEqual(read_stub_log(self.stub_log), [])

    def test_search_backspace_both_bytes(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/busy",
                0.4,
                b"\x7f",
                repaint,
                0.4,
                b"\x08",
                repaint,
                0.4,
                b"\x08\x08",
                repaint,
                0.6,
            ],
            root=self.root,
        )
        plain_out = plain(out)
        self.assertIn(b"search: bus", plain_out)
        self.assertIn(b"search: bu", plain_out)
        tail = plain_out[plain_out.rfind(b"LAST") :]
        self.assertIn(b"ses_A0idle", tail)  # empty query shows all again

    def test_search_no_match_hint_and_enter_does_nothing(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/zzz",
                repaint,
                0.6,
                b"\n",
                0.4,
                b"\x1bOB",
                0.4,
                b"\x1b",
                repaint,
                0.8,
            ],
            root=self.root,
        )
        plain_out = plain(out)
        last_search = plain_out.rfind(b"search: zzz")
        self.assertGreaterEqual(last_search, 0)
        start = plain_out.rfind(b"LAST", 0, last_search)
        end = plain_out.find(b"Esc clear", last_search)
        self.assertGreaterEqual(end, 0)
        filtered = plain_out[start : end + len(b"Esc clear")]
        self.assertIn(b"Esc clears filter", filtered)
        self.assertIn(b'no sessions match "zzz"', filtered)
        self.assertTrue(alive)
        self.assertEqual(read_stub_log(self.stub_log), [])
        self.assertIn(b"ses_A0idle", plain_out[plain_out.rfind(b"LAST") :])

    def test_search_resize_with_no_matches(self):
        def at(cols, rows=20):
            return lambda m, p: repaint(m, p, rows=rows, cols=cols)

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/zzz",
                0.4,
                at(62),
                0.6,
                b"\x7f\x7f\x7f",
                0.4,
                at(62),
                0.6,
                at(140),
                0.6,
            ],
            root=self.root,
        )
        plain_out = plain(out)
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        self.assertIn(b"search: zzz", plain_out)
        final_start = plain_out.rfind(b"openrouter/")
        self.assertGreaterEqual(final_start, 0)  # 140-col relayout is wide
        # after clearing the query at 62 cols, MODEL stayed wide: the layout
        # came from the last real data set, not the empty filtered view
        coords = plain_out.rfind(b"openrou", 0, final_start)
        self.assertGreater(coords, plain_out.rfind(b"search: zzz"))

    def test_search_non_utf8_input_does_not_crash_or_hang(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/\xe9busy", repaint, 0.6, b"\x1b", 0.6],
            root=self.root,
            extra_env={"LC_ALL": "C", "LANG": "C"},
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        self.assertIn(b"search: busy", plain(out))  # invalid byte dropped

    def test_search_auto_off_has_no_paused_marker(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"a",
                0.4,
                b"/busy",
                lambda m, p: repaint(m, p, cols=140),
                0.6,
                b"\x1b",
                lambda m, p: repaint(m, p, cols=140),
                0.8,
            ],
            root=self.root,
            cols=140,
        )
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"auto-refresh off", tail)  # normal status after Esc
        self.assertNotIn(b"[auto paused]", tail)
        self.assertNotIn(b"[auto 2s]", tail)

    def test_search_esc_from_no_match_keeps_entry_selection(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/pad",
                0.4,
                b"\x1bOB",
                0.4,
                b"\x1b",
                0.4,
                b"/zzz",
                0.4,
                b"\x1b",
                0.4,
                b"\n",
                1.2,
            ],
            root=self.root,
        )
        log = read_stub_log(self.stub_log)
        self.assertEqual(len(log), 1, f"expected one launch, got {log}")
        self.assertEqual(log[0][1], "ses_G06pad")

    def test_search_esc_db_failure_keeps_pool(self):
        def corrupt(_master=None, _proc=None):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(self.db + suffix)
                except FileNotFoundError:
                    pass
            with open(self.db, "wb") as f:
                f.write(b"this is not a database")

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/busy", 0.4, corrupt, 0.5, b"\x1b", repaint, 0.8],
            root=self.root,
        )
        plain_out = plain(out)
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        self.assertIn(b"db read failed", plain_out)
        self.assertIn(b"ses_B1busy", plain_out[plain_out.rfind(b"LAST") :])

    def test_search_esc_survives_selected_session_deleted(self):
        def delete_selected(_master=None, _proc=None):
            con = sqlite3.connect(self.db)
            con.execute(
                "DELETE FROM session_message WHERE session_id = ?", ("ses_B1busy",)
            )
            con.execute("DELETE FROM session_v2 WHERE id = ?", ("ses_B1busy",))
            con.commit()
            con.close()

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/busy", 0.4, delete_selected, 0.5, b"\x1b", repaint, 0.8],
            root=self.root,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        self.assertIn(b"ses_A0idle", plain(out)[plain(out).rfind(b"LAST") :])

    def test_search_snapshot_pauses_auto_refresh(self):
        def insert_session(_master=None, _proc=None):
            con = sqlite3.connect(self.db)
            now = int(time.time() * 1000)
            con.execute(
                "INSERT INTO session_v2 (id, project_id, slug, directory, title,"
                " version, agent, model, time_created, time_updated)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "ses_NEWins",
                    "proj_test",
                    "slug-newins",
                    os.path.join(self.root, "proj"),
                    "inserted fixture",
                    "1",
                    "general",
                    MODEL,
                    now,
                    now,
                ),
            )
            con.execute(
                "INSERT INTO session_message (id, session_id, type, seq,"
                " time_created, time_updated, data) VALUES (?,?,?,?,?,?,?)",
                ("msg_NEWins_1", "ses_NEWins", "idle", 1, now, now, "{}"),
            )
            con.commit()
            con.close()

        out, alive, rc = run_pty(
            self.iargs(),
            keys=[
                b"/fixture",
                0.5,
                insert_session,
                2.5,
                repaint,
                0.5,
                b"\x1b",
                2.5,
                repaint,
                0.8,
            ],
            root=self.root,
        )
        plain_out = plain(out)
        filter_status = plain_out.rfind(b"search: fixture")
        self.assertGreaterEqual(filter_status, 0)
        self.assertIn(b"[auto paused]", plain_out[filter_status:])
        self.assertGreaterEqual(
            plain_out.rfind(b"7 shown", 0, filter_status), 0
        )  # snapshot: 7 matching rows, no inserted session
        restored_footer = plain_out.rfind(b"16 shown")
        self.assertGreater(restored_footer, filter_status)  # refetch saw the insert
        self.assertIn(b"[auto 2s]", plain_out[restored_footer:])

    def test_search_suppresses_more_line(self):
        out, alive, rc = run_pty(
            self.iargs("-l", "5"), keys=[b"/pad", repaint, 0.8], root=self.root
        )
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"2 shown", tail)
        self.assertNotIn(b"more (raise -l)", tail)

    def test_search_long_query_keeps_hint_bar(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/" + b"a" * 120, lambda m, p: repaint(m, p, cols=40), 0.6],
            root=self.root,
            cols=40,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"search: ", tail)
        self.assertIn(b"Esc clear", tail)
        self.assertIn(b"[auto paused]", tail)
        self.assertIn(b"\x1b[30;", out)  # caret on row h-2, not the hint bar

    def test_search_wide_query_narrow_terminal(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"/" + "日".encode() * 20, lambda m, p: repaint(m, p, cols=40), 0.6],
            root=self.root,
            cols=40,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        tail = plain(out)[plain(out).rfind(b"LAST") :]
        self.assertIn(b"search: ", tail)
        self.assertIn(b"Esc clear", tail)  # the status line did not wrap over the hints
        self.assertIn(b"[auto paused]", tail)
        self.assertIn(b"\x1b[30;", out)  # caret on row h-2, not the hint bar

    def test_interactive_is_default_on_tty(self):
        out, alive, rc = run_pty(
            [sys.executable, SCRIPT], keys=[0.8], root=self.root, cols=140
        )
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
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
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
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
        )
        self.assertNotIn("ses_B1busy", p.stdout)
        p = subprocess.run(
            [sys.executable, SCRIPT, "--plain", "--subagents", "--color", "never"],
            capture_output=True,
            text=True,
            env=make_env(self.root),
            timeout=30,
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

    def test_interactive_color_toggle_changes_output(self):
        # the palette SGRs appear with --color always and not with
        # --color never (never still emits bold/italic and A_REVERSE)
        out_on, _, _ = run_pty(
            self.iargs("--color", "always", "--theme", "dark"),
            keys=[b"j", 1.0],
            root=self.root,
        )
        out_off, _, _ = run_pty(
            self.iargs("--color", "never", "--theme", "dark"),
            keys=[b"j", 1.0],
            root=self.root,
        )
        self.assertIn(b"38;5;75", out_on)
        self.assertIn(b"38;5;172", out_on)
        self.assertNotIn(b"38;5;", out_off)

    def test_no_color_env_disables_colors(self):
        out_plain, _, _ = run_pty(self.iargs(), keys=[b"j", 1.0], root=self.root)
        out_nc, _, _ = run_pty(
            self.iargs(), keys=[b"j", 1.0], root=self.root, extra_env={"NO_COLOR": "1"}
        )
        self.assertIn(b"38;5;75", out_plain)  # auto on a tty colors BUSY
        self.assertNotIn(b"38;5;", out_nc)

    def test_osc_reply_is_consumed(self):
        # A terminal reply arriving during startup must not leave its ST
        # bytes in curses input: ESC would otherwise quit immediately.
        out, alive, rc = run_pty(
            self.iargs("--color", "always"),
            keys=[b"\x1b]11;rgb:f4f4/f4f4/f3f3\x1b\\", 1.0],
            root=self.root,
            extra_env={"OC_THEME": ""},
            settle=0.05,
        )
        self.assertTrue(alive, "the TUI exited after the OSC reply")
        self.assertNotIn(b"Traceback", out)

    def test_interactive_uses_unicode_rules(self):
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root)
        self.assertIn("─".encode(), out)

    def test_interactive_help_box_uses_unicode(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"?", 0.8], root=self.root)
        self.assertIn("┌".encode(), out)

    def test_tui_chars_fallback_under_c_locale(self):
        import locale

        old = locale.setlocale(locale.LC_ALL)
        try:
            locale.setlocale(locale.LC_ALL, "C")
            self.assertEqual(mod.tui_chars()["h"], "-")
        finally:
            locale.setlocale(locale.LC_ALL, old)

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

    def test_resize_relayouts_columns(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[0.6, lambda m, p: repaint(m, p, rows=20, cols=62), 1.0],
            root=self.root,
        )
        self.assertNotIn(b"Traceback", out)
        self.assertTrue(alive)
        # Scope to the POST-resize frame: at 62 columns there is no room for
        # TITLE, so its header must disappear. The pre-resize frame is 100
        # cols wide and could satisfy a naive width check on its own.
        tail = plain(out)
        tail = tail[tail.rfind(b"LAST") :]
        self.assertNotIn(b"TITLE", tail)

    def test_help_bar_fits_at_140_cols(self):
        # the compact bar fits at 140 columns, including the new keys
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=140)
        plain_out = plain(out)
        self.assertIn(b"q quit", plain_out)
        self.assertIn(b"A all", plain_out)
        self.assertIn(b"Enter open", plain_out)
        self.assertIn(b"p primary", plain_out)
        self.assertIn(b"int", plain_out)
        self.assertIn(b"del aband", plain_out)
        self.assertIn(b"? help", plain_out)
        # the shortened bar fits everything, including "del aband", at 130
        # columns; test_help_bar_never_clips_a_segment covers the dropped case
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=130)
        plain_out = plain(out)
        self.assertIn(b"q quit", plain_out)
        self.assertIn(b"del aband", plain_out)

    def test_selection_is_reverse_video(self):
        # the row under the interactive cursor uses reverse video, which is
        # readable on any background. SGR asserts run on the RAW stream --
        # plain() strips the very sequences we are looking for.
        out, alive, rc = run_pty(
            self.iargs("--color", "always", "--theme", "dark"),
            keys=[0.8],
            root=self.root,
        )
        self.assertIn(b"\x1b[0;7m", out)  # reverse video: selected row only
        self.assertNotIn(b"\x1b[44m", out)  # no hard-coded blue band

    def test_subagent_rows_are_muted_in_curses(self):
        # the curses renderer has its own attr_of/style_for path; pin muted
        # sub rows and reverse video over a muted (selected) sub row
        con = sqlite3.connect(self.db)
        for child in ("ses_B1busy", "ses_I7clm", "ses_H6cut"):
            con.execute(
                "UPDATE session_v2 SET parent_id = ? WHERE id = ?",
                ("ses_A0idle", child),
            )
        con.commit()
        con.close()
        out, alive, _ = run_pty(
            self.iargs("--subagents", "--color", "always", "--theme", "dark"),
            keys=[0.8],
            root=self.root,
        )
        self.assertTrue(alive)
        # BUSY floats to the first row, so the selected row is a subagent.
        fg, reverse, bold, italic = sgr_state(out, out.rfind(b"ses_B1busy"))
        self.assertIsNone(fg)
        self.assertTrue(reverse)
        self.assertFalse(bold)
        self.assertFalse(italic)
        for sid in (b"ses_I7clm", b"ses_H6cut"):
            fg, reverse, bold, italic = sgr_state(out, out.rfind(sid))
            self.assertEqual(fg, 246)
            self.assertFalse(reverse)
            self.assertFalse(bold)
            self.assertFalse(italic)
        fg, reverse, _, _ = sgr_state(out, out.rfind(b"ses_A0idle"))
        self.assertIsNone(fg)  # primary idle keeps the terminal default
        self.assertFalse(reverse)

    def test_status_bar_is_not_reverse_video(self):
        # only the cursor row may invert; the status line keeps the normal
        # background so it does not read as a second selection
        for args in (
            ("--color", "always", "--theme", "dark"),
            ("--color", "never"),
        ):
            with self.subTest(args=args):
                out, alive, _ = run_pty(self.iargs(*args), keys=[0.8], root=self.root)
                self.assertTrue(alive)
                idx = out.rfind(b"ready")
                self.assertGreaterEqual(idx, 0, "status text not found")
                _, reverse, _, _ = sgr_state(out, idx)
                self.assertFalse(reverse)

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

    def test_tty_stdout_non_tty_stdin_falls_back_to_plain(self):
        # default path: a tty stdout with redirected stdin must still print
        # the table; only an explicit -i may fail
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        p = subprocess.Popen(
            [sys.executable, SCRIPT],
            stdin=subprocess.DEVNULL,
            stdout=slave,
            stderr=slave,
            env=make_env(self.root),
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        buf = bytearray()
        end = time.time() + 5
        while time.time() < end:
            r, _, _ = select.select([master], [], [], 0.05)
            if r:
                try:
                    d = os.read(master, 65536)
                except OSError:
                    break
                if not d:
                    break
                buf.extend(d)
            elif p.poll() is not None:
                break
        os.close(master)
        if p.poll() is None:
            p.kill()
        p.wait(2)
        self.assertEqual(p.returncode, 0)
        self.assertIn(b"shown", plain(bytes(buf)))

    def test_screen_rows_pins_header_and_footer(self):
        lines = ["HDR", "RULE"] + [f"row{i}" for i in range(20)] + ["RULE2", "SUM"]
        styles = ["hdr", "chrome"] + [None] * 20 + ["chrome", "chrome"]
        for sel, scroll in ((0, 0), (19, 10), (5, 3)):
            top, body, footer, new_scroll, visible = mod.screen_rows(
                lines, styles, 20, sel, scroll, 12
            )
            self.assertEqual([ln for ln, _ in top], ["HDR", "RULE"])
            self.assertEqual([ln for ln, _ in footer], ["RULE2", "SUM"])
            # 12 rows - header 2 - status/hint 2 - footer 2
            self.assertEqual(visible, 6)
            self.assertIn(f"row{sel}", [ln for ln, _ in body])

    def test_screen_rows_footer_with_more_line(self):
        lines = ["HDR", "RULE"] + [f"row{i}" for i in range(10)]
        lines += ["MORE", "RULE2", "SUM"]
        styles = ["hdr", "chrome"] + [None] * 10 + ["chrome"] * 3
        _, _, footer, _, visible = mod.screen_rows(lines, styles, 10, 0, 0, 12)
        self.assertEqual([ln for ln, _ in footer], ["MORE", "RULE2", "SUM"])
        self.assertEqual(visible, 5)  # 12 - 4 - 3

    def test_help_geometry_rejects_box_at_terminal_width(self):
        # at exactly 49 columns the box is as wide as the terminal; put()
        # bails at x >= c-1, so the right border would never be painted
        self.assertIsNone(mod.help_geometry(24, 49))
        self.assertIsNotNone(mod.help_geometry(24, 51))

    def test_help_box_is_opaque(self):
        # the help box must blank its interior, or the table behind it bleeds
        # through the gaps between keys and descriptions
        scr = FakeScreen(30, 100, "z-ai/glm-5.3-flash")
        mod.draw_help(scr)
        geo = mod.help_geometry(30, 100)
        self.assertIsNotNone(geo)
        top, left, width, height = geo
        for y in range(top + 1, top + height - 1):
            self.assertNotIn(
                "z-ai", scr.row(y, left, width), f"table text bleeds through row {y}"
            )
        self.assertIn("Home/End", "\n".join("".join(r) for r in scr.grid))

    def test_help_overlay_opens_and_closes(self):
        out, alive, rc = run_pty(
            self.iargs(),
            keys=[b"?", repaint, 0.6, b"\x1b", repaint, 0.8],
            root=self.root,
            cols=140,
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
        self.assertIn(b"Home", plain_out)  # help-only text
        self.assertTrue(alive)

    def test_esc_on_list_quits(self):
        out, alive, rc = run_pty(self.iargs(), keys=[b"\x1b", 0.8], root=self.root)
        self.assertFalse(alive)

    def test_help_bar_never_clips_a_segment(self):
        # a key+description pair that does not fully fit is skipped whole: the
        # old behaviour clipped "q quit" into "q q" at 120 cols, and a bare key
        # ("D") could be left without its description
        out, alive, rc = run_pty(self.iargs(), keys=[0.8], root=self.root, cols=108)
        plain_out = plain(out)
        self.assertIn(b"A all", plain_out)
        self.assertIn(b"q quit", plain_out)
        self.assertNotIn(b"del aband", plain_out)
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
        out, alive, rc = run_pty(
            self.iargs(), keys=[b"jj", 0.4, b"\n", 1.2], root=self.root
        )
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
        out, alive, rc = run_pty(
            self.iargs("--subagents"), keys=[b"jj", 0.4, b"\n", 1.2], root=self.root
        )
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
        out, alive, rc = run_pty(
            self.iargs("--subagents"), keys=[b"jj", 0.4, b"\n", 1.2], root=self.root
        )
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
