#!/usr/bin/env python3
"""Antigravity wait.py 与 hook.py 的离线测试：覆盖正常完成、多任务 all/any、已送达裁剪、
服务退出、超时以及 Stop hook 跳过存活 waiter / 清理残留 waiter。

用法：python tests/test_agy_wait.py（不调用 Codex）
"""

import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
AGY_DIR = ROOT / "antigravity"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_TMP = tempfile.TemporaryDirectory(prefix="codex-sub-agytest-")
_TMP_CLAUDE = tempfile.TemporaryDirectory(prefix="codex-sub-claudetest-")
STATE = Path(_TMP.name)

_prev_client = os.environ.get("CODEX_SUB_CLIENT")
_prev_agy_dir = os.environ.get("CODEX_SUB_AGY_STATE_DIR")
_prev_claude_dir = os.environ.get("CODEX_SUB_STATE_DIR")
os.environ["CODEX_SUB_AGY_STATE_DIR"] = _TMP.name
try:
    os.environ["CODEX_SUB_CLIENT"] = "antigravity"
    agy_server = _load_module("codex_sub_agy_server", ROOT / "server.py")
    agy_hook = _load_module("codex_sub_agy_hook", AGY_DIR / "hook.py")
    agy_wait = _load_module("codex_sub_agy_wait", AGY_DIR / "wait.py")
    os.environ["CODEX_SUB_CLIENT"] = "claude"
    os.environ["CODEX_SUB_STATE_DIR"] = _TMP_CLAUDE.name
    claude_server = _load_module("codex_sub_claude_server", ROOT / "server.py")
finally:
    if _prev_client is None:
        os.environ.pop("CODEX_SUB_CLIENT", None)
    else:
        os.environ["CODEX_SUB_CLIENT"] = _prev_client
    if _prev_agy_dir is None:
        os.environ.pop("CODEX_SUB_AGY_STATE_DIR", None)
    else:
        os.environ["CODEX_SUB_AGY_STATE_DIR"] = _prev_agy_dir
    if _prev_claude_dir is None:
        os.environ.pop("CODEX_SUB_STATE_DIR", None)
    else:
        os.environ["CODEX_SUB_STATE_DIR"] = _prev_claude_dir

agy_hook.STATE_DIR = STATE
agy_wait.STATE_DIR = STATE

HOST_PID = 99990
SERVER_PID = 99991
WAITER_PID = 99992
WAITER_PPID = 99993


def fake_table(server_alive: bool = True, waiter_alive: bool = True):
    table = {
        HOST_PID: (1, "language_server.exe"),
        WAITER_PPID: (HOST_PID, "pwsh.exe"),
    }
    if server_alive:
        table[SERVER_PID] = (HOST_PID, "python.exe")
    if waiter_alive:
        table[WAITER_PID] = (WAITER_PPID, "python.exe")
    return table


def make_task(tid, status="running", conv="conv-1", detach=False, reported=False, text=None):
    return {
        "id": tid,
        "status": status,
        "detach": detach,
        "conversation_id": conv,
        "reported": reported,
        "waited": False,
        "text": text if text is not None else f"[{tid}] {status}\n--- result ---\nok {tid}",
    }


def write_session(path: Path, tasks: dict):
    data = {
        "host_pid": HOST_PID,
        "server_pid": SERVER_PID,
        "app_server_pid": None,
        "updated": time.time(),
        "tasks": tasks,
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class AgyWaitAndHookTest(unittest.TestCase):
    def setUp(self):
        for p in STATE.glob("*"):
            if p.is_file():
                p.unlink()
        self.session = STATE / f"session-{HOST_PID}-{SERVER_PID}.json"
        self.ack = STATE / f"session-{HOST_PID}-{SERVER_PID}.ack.json"

    def _run_wait(self, argv, table_fn=None, alive_fast=True, poll=0.05, liveness=0.1, grace=0.2):
        out, err = io.StringIO(), io.StringIO()
        tf = table_fn or (lambda: fake_table(server_alive=True))
        with (
            mock.patch.object(agy_wait, "process_table", side_effect=tf),
            mock.patch.object(agy_wait, "_pid_alive_fast", return_value=alive_fast),
            mock.patch.object(agy_wait, "POLL_INTERVAL_S", poll),
            mock.patch.object(agy_wait, "LIVENESS_INTERVAL_S", liveness),
            mock.patch.object(agy_wait, "MISSING_GRACE_S", grace),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = agy_wait.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_requires_ids_or_conversation_id(self):
        rc, _, err = self._run_wait([])
        self.assertEqual(rc, 1)
        self.assertIn("provide task id", err)

    def test_waits_for_completion_and_cleans_waiter_file(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})

        def finish_later():
            time.sleep(0.15)
            self.assertTrue(list(STATE.glob("waiter-*.json")), "等待期间应存在 waiter 登记文件")
            write_session(self.session, {"t1": make_task("t1", "completed", conv="conv-1")})

        th = threading.Thread(target=finish_later)
        th.start()
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "t1"])
        th.join()

        self.assertEqual(rc, 0)
        self.assertIn("[t1] completed", out)
        self.assertIn("result preview queued for PreInvocation hook", out)
        self.assertNotIn("ok t1", out, "带 conversation_id 时正文由 PreInvocation 送达，不重复打印")
        self.assertEqual(list(STATE.glob("waiter-*.json")), [], "退出后应清理 waiter 文件")

    def test_no_conversation_id_prints_full_text(self):
        write_session(self.session, {"t1": make_task("t1", "completed", conv="", text="[t1] completed\nFULL BODY")})
        rc, out, _ = self._run_wait(["t1"])
        self.assertEqual(rc, 0)
        self.assertIn("FULL BODY", out)

    def test_mode_any_exits_on_first_completion(self):
        write_session(self.session, {
            "t1": make_task("t1", "running", conv="conv-1"),
            "t2": make_task("t2", "running", conv="conv-1"),
        })

        def finish_one():
            time.sleep(0.1)
            write_session(self.session, {
                "t1": make_task("t1", "completed", conv="conv-1"),
                "t2": make_task("t2", "running", conv="conv-1"),
            })

        th = threading.Thread(target=finish_one)
        th.start()
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "--mode", "any", "t1,t2"])
        th.join()

        self.assertEqual(rc, 0)
        self.assertIn("[t1] completed", out)
        self.assertIn("[t2] running", out)

    def test_mode_all_handles_pruned_delivered_task(self):
        write_session(self.session, {
            "t1": make_task("t1", "running", conv="conv-1"),
            "t2": make_task("t2", "running", conv="conv-1"),
        })

        def progress():
            time.sleep(0.1)
            # t1 已完成且被 hook 送达并从状态文件裁剪，t2 仍在跑
            self.ack.write_text(json.dumps({"delivered": ["t1"], "stop_reminders": {}}), encoding="utf-8")
            write_session(self.session, {"t2": make_task("t2", "running", conv="conv-1")})
            time.sleep(0.15)
            write_session(self.session, {"t2": make_task("t2", "completed", conv="conv-1")})

        th = threading.Thread(target=progress)
        th.start()
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "t1", "t2"])
        th.join()

        self.assertEqual(rc, 0)
        self.assertIn("[t1] finished (already delivered", out)
        self.assertIn("[t2] completed", out)

    def test_conversation_only_filters_detach_and_other_convs(self):
        write_session(self.session, {
            "t1": make_task("t1", "running", conv="conv-1", detach=False),
            "t_det": make_task("t_det", "running", conv="conv-1", detach=True),
            "t_other": make_task("t_other", "running", conv="conv-2", detach=False),
        })

        def finish_t1():
            time.sleep(0.1)
            write_session(self.session, {
                "t1": make_task("t1", "completed", conv="conv-1", detach=False),
                "t_det": make_task("t_det", "running", conv="conv-1", detach=True),
                "t_other": make_task("t_other", "running", conv="conv-2", detach=False),
            })

        th = threading.Thread(target=finish_t1)
        th.start()
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1"])
        th.join()

        self.assertEqual(rc, 0)
        self.assertIn("[t1] completed", out)
        self.assertNotIn("t_det", out)
        self.assertNotIn("t_other", out)

    def test_missing_unseen_id_does_not_hang(self):
        write_session(self.session, {})
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "deadbeef"], grace=0.1)
        self.assertEqual(rc, 0)
        self.assertIn("not found", out)

    def test_mode_any_does_not_exit_early_for_unknown_id_while_another_runs(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})

        def finish_later():
            time.sleep(0.25)
            write_session(self.session, {"t1": make_task("t1", "completed", conv="conv-1")})

        th = threading.Thread(target=finish_later)
        th.start()
        t0 = time.time()
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "--mode", "any", "t1", "typo_id"], grace=0.08)
        elapsed = time.time() - t0
        th.join()

        self.assertEqual(rc, 0)
        self.assertGreaterEqual(elapsed, 0.2, "未知 ID 不应让 --mode any 在宽限期后提前退出")
        self.assertIn("[t1] completed", out)
        self.assertIn("[typo_id] not found", out)

    def test_timeout_returns_zero_with_note(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})
        rc, out, _ = self._run_wait(["--conversation-id", "conv-1", "--timeout", "0.15", "t1"])
        self.assertEqual(rc, 0)
        self.assertIn("timed out", out)
        self.assertIn("[t1] running", out)

    def test_server_exit_returns_error_promptly(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})
        state = {"alive": True}

        def table_fn():
            return fake_table(server_alive=state["alive"])

        def kill_server():
            time.sleep(0.12)
            state["alive"] = False
            self.session.unlink()

        th = threading.Thread(target=kill_server)
        th.start()
        rc, _, err = self._run_wait(
            ["--conversation-id", "conv-1", "t1"],
            table_fn=table_fn,
            alive_fast=None,
            liveness=0.05,
        )
        th.join()

        self.assertEqual(rc, 1)
        self.assertIn("MCP server exited", err)

    def test_stop_hook_skips_watched_task_and_reminds_unwatched(self):
        write_session(self.session, {
            "t1": make_task("t1", "running", conv="conv-1"),
            "t2": make_task("t2", "running", conv="conv-1"),
        })
        waiter_file = STATE / f"waiter-{WAITER_PID}.json"
        waiter_file.write_text(json.dumps({
            "pid": WAITER_PID,
            "ppid": WAITER_PPID,
            "conversation_id": "conv-1",
            "task_ids": ["t1"],
            "started": time.time(),
        }), encoding="utf-8")

        emitted = []
        with mock.patch.object(agy_hook, "emit", side_effect=emitted.append):
            agy_hook.deliver("Stop", "conv-1", self.session, self.ack,
                             table=fake_table(waiter_alive=True), snapshot_at=time.time())

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].get("decision"), "continue")
        self.assertIn("t2", emitted[0]["reason"])
        self.assertNotIn("t1", emitted[0]["reason"])
        self.assertIn("wait.py", emitted[0]["reason"])
        self.assertIn("NotificationTimeoutSeconds", emitted[0]["reason"])
        self.assertIn("--conversation-id conv-1 t2", emitted[0]["reason"])
        self.assertTrue(waiter_file.exists())

    def test_stop_hook_silent_when_all_running_watched(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})
        (STATE / f"waiter-{WAITER_PID}.json").write_text(json.dumps({
            "pid": WAITER_PID,
            "ppid": WAITER_PPID,
            "conversation_id": "conv-1",
            "task_ids": ["t1"],
            "started": time.time(),
        }), encoding="utf-8")

        emitted = []
        with mock.patch.object(agy_hook, "emit", side_effect=emitted.append):
            agy_hook.deliver("Stop", "conv-1", self.session, self.ack,
                             table=fake_table(waiter_alive=True), snapshot_at=time.time())

        self.assertEqual(emitted, [{}])

    def test_stop_hook_cleans_dead_waiter_and_reminds(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})
        stale = STATE / f"waiter-{WAITER_PID}.json"
        stale.write_text(json.dumps({
            "pid": WAITER_PID,
            "ppid": WAITER_PPID,
            "conversation_id": "conv-1",
            "task_ids": ["t1"],
            "started": time.time() - 60,
        }), encoding="utf-8")
        old_ts = time.time() - 60
        os.utime(stale, (old_ts, old_ts))

        emitted = []
        with mock.patch.object(agy_hook, "emit", side_effect=emitted.append):
            agy_hook.deliver("Stop", "conv-1", self.session, self.ack,
                             table=fake_table(waiter_alive=False), snapshot_at=time.time())

        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0].get("decision"), "continue")
        self.assertIn("t1", emitted[0]["reason"])
        self.assertFalse(stale.exists(), "已退出的 waiter 文件应被清理")

    def test_stop_hook_ignores_other_conversation_waiter(self):
        write_session(self.session, {"t1": make_task("t1", "running", conv="conv-1")})
        (STATE / f"waiter-{WAITER_PID}.json").write_text(json.dumps({
            "pid": WAITER_PID,
            "ppid": WAITER_PPID,
            "conversation_id": "conv-2",
            "task_ids": [],
            "started": time.time(),
        }), encoding="utf-8")

        emitted = []
        with mock.patch.object(agy_hook, "emit", side_effect=emitted.append):
            agy_hook.deliver("Stop", "conv-1", self.session, self.ack,
                             table=fake_table(waiter_alive=True), snapshot_at=time.time())

        self.assertEqual(emitted[0].get("decision"), "continue")
        self.assertIn("t1", emitted[0]["reason"])

    def test_agy_and_claude_schemas_and_instructions_isolated(self):
        self.assertTrue(agy_server.IS_AGY)
        self.assertFalse(claude_server.IS_AGY)

        agy_by_name = {t["name"]: t for t in agy_server.TOOLS}
        claude_by_name = {t["name"]: t for t in claude_server.TOOLS}

        for tool_name in ("codex_spawn", "codex_review"):
            self.assertIn("wait_s", claude_by_name[tool_name]["inputSchema"]["properties"])
            self.assertNotIn("wait_s", agy_by_name[tool_name]["inputSchema"]["properties"])
            self.assertNotIn("wait_s", agy_by_name[tool_name]["description"])

        self.assertIn("omit cwd on thread_id follow-ups", agy_by_name["codex_spawn"]["description"])
        self.assertIn("wait.py", agy_by_name["codex_wait"]["description"])
        self.assertIn("NotificationTimeoutSeconds", agy_by_name["codex_wait"]["description"])
        self.assertIn("wait.py", agy_server.INSTRUCTIONS)
        self.assertIn("NotificationTimeoutSeconds", agy_server.INSTRUCTIONS)
        self.assertNotIn("wait.py", claude_server.INSTRUCTIONS)

    def test_tool_wait_timeout_note_isolated_between_agy_and_claude(self):
        agy_server.STATE.tasks.clear()
        t_conv = agy_server.Task("a1111111", "p", str(ROOT), False, conversation_id="conv-xyz")
        t_plain = agy_server.Task("a2222222", "p", str(ROOT), False, conversation_id="")
        agy_server.STATE.add(t_conv)
        agy_server.STATE.add(t_plain)

        out_conv = agy_server.tool_wait({"ids": ["a1111111"], "timeout": 0.01}, agy_server.Call())
        self.assertIn("--conversation-id conv-xyz a1111111", out_conv)
        self.assertIn("NotificationTimeoutSeconds", out_conv)
        self.assertIn("do not loop codex_wait", out_conv)

        out_any = agy_server.tool_wait({"ids": ["a1111111", "a2222222"], "mode": "any", "timeout": 0.01}, agy_server.Call())
        self.assertIn("--conversation-id conv-xyz --mode any a1111111 a2222222", out_any)

        out_plain = agy_server.tool_wait({"ids": ["a2222222"], "timeout": 0.01}, agy_server.Call())
        self.assertIn('wait.py" a2222222', out_plain)
        self.assertNotIn("--conversation-id", out_plain)

        claude_server.STATE.tasks.clear()
        t_claude = claude_server.Task("c1111111", "p", str(ROOT), False)
        claude_server.STATE.add(t_claude)
        out_claude = claude_server.tool_wait({"ids": ["c1111111"], "timeout": 0.01}, claude_server.Call())
        self.assertIn("call codex_wait again or check codex_status.", out_claude)
        self.assertNotIn("wait.py", out_claude)

    def test_agents_md_keeps_install_placeholder(self):
        rules = (AGY_DIR / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(r"<install-dir>\antigravity\wait.py", rules)
        self.assertIn("NotificationTimeoutSeconds", rules)

    def test_hook_rebuilds_corrupt_ack_and_delivers(self):
        write_session(self.session, {"t1": make_task("t1", "completed", conv="conv-1")})
        self.ack.write_text("{broken", encoding="utf-8")
        self.assertTrue(agy_hook._has_actionable("PreInvocation", {"t1": make_task("t1", "completed", conv="conv-1")},
                                                 self.ack, "conv-1"))
        emitted = []
        with mock.patch.object(agy_hook, "emit", side_effect=emitted.append):
            agy_hook.deliver("PreInvocation", "conv-1", self.session, self.ack)
        self.assertEqual(len(emitted), 1)
        self.assertIn("injectSteps", emitted[0])
        self.assertEqual(json.loads(self.ack.read_text(encoding="utf-8"))["delivered"], ["t1"])

    def test_read_json_retries_transient_permission_error(self):
        self.ack.write_text('{"delivered": ["t1"]}', encoding="utf-8")
        real_read = Path.read_text
        calls = {"n": 0}

        def flaky_read(path_obj, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PermissionError("transient replace lock")
            return real_read(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", autospec=True, side_effect=flaky_read):
            data = agy_hook.read_json(self.ack)
        self.assertEqual(data, {"delivered": ["t1"]})
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
