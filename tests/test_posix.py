#!/usr/bin/env python3
"""Offline Linux checks: process table, ancestor chain and process-group termination.

Usage: python tests/test_posix.py (does not call Codex)
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(prefix="codex-sub-posixtest-")
os.environ["CODEX_SUB_STATE_DIR"] = _TMP.name
import server  # noqa: E402


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc only")
class PosixTest(unittest.TestCase):
    def test_process_table_has_self_and_parent(self):
        table = server.process_table()
        self.assertEqual(table[os.getpid()][0], os.getppid())
        self.assertTrue(table[os.getpid()][1].lower().startswith("python"))

    def test_ancestors_reach_parent(self):
        chain = server.ancestors(os.getpid(), server.process_table())
        self.assertEqual(chain[0], os.getppid())

    def test_terminate_tree_kills_group_with_grandchild(self):
        proc = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60"], start_new_session=True)
        time.sleep(0.3)
        members = [pid for pid, (ppid, _) in server.process_table().items() if ppid == proc.pid]
        self.assertTrue(members)
        server.terminate_tree(proc.pid)
        proc.wait(timeout=5)
        time.sleep(0.3)
        alive = [pid for pid in members if pid in server.process_table()]
        self.assertEqual(alive, [])

    def test_default_model_is_offered(self):
        self.assertIn(server.DEFAULT_MODEL, server.MODELS)


if __name__ == "__main__":
    unittest.main()
