#!/usr/bin/env python3
"""
Antigravity 后台等待器：监视 Codex-MCP 状态文件直到指定任务完成，退出时触发 Antigravity 自动唤醒。

原理：Antigravity 对单次 MCP 工具调用有 3 分钟超时上限，但对后台 shell 命令（run_command）没有该限制，
且命令退出时会自动唤醒会话；配合 PreInvocation hook 按 .ack.json 去重送达完整结果，既免去循环调用
codex_wait，又允许用户在等待期间继续与 Antigravity 对话。

用法：
  python antigravity/wait.py --conversation-id <cid> <task_id> [task_id2 ...]
  python antigravity/wait.py --conversation-id <cid> [--mode all|any] [--timeout 3600]
"""

import argparse
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

os.environ["CODEX_SUB_CLIENT"] = "antigravity"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import STATE_DIR, ancestors, parse_host_pid, process_table, server_alive  # noqa: E402

TERMINAL = ("completed", "interrupted", "failed")
POLL_INTERVAL_S = 0.5
LIVENESS_INTERVAL_S = 5.0
MISSING_GRACE_S = 2.0


def _pid_alive_fast(pid: int) -> Optional[bool]:
    """Windows 下用 OpenProcess 快速检查单个 PID 是否存活；非 Windows 或权限受限时返回 None 回退到进程表。"""
    if os.name != "nt" or pid <= 0:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
        k32.GetExitCodeProcess.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) 说明进程可能存活但无权限查询，交给 process_table
            if err == 5:
                return None
            return False
        try:
            code = wt.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, obj: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
    body = json.dumps(obj, ensure_ascii=False)
    for attempt in range(5):
        try:
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (attempt + 1))
    try:
        tmp.unlink()
    except OSError:
        pass


def _cleanup_stale_waiters(table: Dict[int, Tuple[int, str]], snapshot_at: float) -> None:
    if not STATE_DIR.exists():
        return
    for p in STATE_DIR.glob("waiter-*.json"):
        try:
            if p.stat().st_mtime >= snapshot_at - 1.0:
                continue
        except OSError:
            continue
        w = _read_json(p)
        if not w:
            try:
                if time.time() - p.stat().st_mtime > 10:
                    p.unlink()
            except OSError:
                pass
            continue
        pid = w.get("pid")
        ppid = w.get("ppid")
        entry = table.get(pid) if isinstance(pid, int) else None
        alive = bool(entry and entry[1].lower().startswith("python") and (not ppid or entry[0] == ppid))
        if not alive:
            try:
                p.unlink()
            except OSError:
                pass


def _find_live_sessions(table: Dict[int, Tuple[int, str]]) -> List[Tuple[int, Path, Dict[str, Any]]]:
    if not STATE_DIR.exists():
        return []
    live: List[Tuple[int, Path, Dict[str, Any]]] = []
    for path in STATE_DIR.glob("session-*.json"):
        if path.name.endswith(".ack.json"):
            continue
        data = _read_json(path)
        if not data:
            continue
        host_pid = data.get("host_pid") if isinstance(data.get("host_pid"), int) else parse_host_pid(path)
        if host_pid is not None and server_alive(table, data.get("server_pid"), host_pid):
            live.append((host_pid, path, data))
    return live


def _pick_session(
    live: List[Tuple[int, Path, Dict[str, Any]]],
    table: Dict[int, Tuple[int, str]],
    task_ids: List[str],
    conversation_id: str,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    if not live:
        return None, None
    id_set = set(task_ids)

    def pick_best(items: List[Tuple[Path, Dict[str, Any]]]) -> Tuple[Path, Dict[str, Any]]:
        if id_set:
            for p, d in items:
                tasks = d.get("tasks") or {}
                if any(tid in tasks for tid in id_set):
                    return p, d
        if conversation_id:
            for p, d in items:
                tasks = d.get("tasks") or {}
                if any(isinstance(t, dict) and t.get("conversation_id") == conversation_id for t in tasks.values()):
                    return p, d
        items.sort(key=lambda item: float(item[1].get("updated") or 0), reverse=True)
        return items[0]

    ancestor_set = set(ancestors(os.getpid(), table))
    same_host = [(p, d) for host_pid, p, d in live if host_pid in ancestor_set]
    if same_host:
        return pick_best(same_host)
    return pick_best([(p, d) for _, p, d in live])


def _read_delivered(session_path: Path) -> Set[str]:
    ack = _read_json(session_path.with_name(session_path.stem + ".ack.json"))
    if not ack:
        return set()
    return {str(tid) for tid in (ack.get("delivered") or ())}


def _parse_ids(raw_ids: List[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for item in raw_ids:
        for part in item.replace(",", " ").split():
            tid = part.strip()
            if tid and tid not in seen:
                seen.add(tid)
                out.append(tid)
    return out


def _format_done_report(
    watched: List[str],
    tasks: Dict[str, Any],
    delivered: Set[str],
    seen_running: Set[str],
    timed_out: bool = False,
) -> str:
    lines: List[str] = []
    header = "Codex wait timed out (tasks keep running):" if timed_out else "Codex task(s) finished:"
    lines.append(header)
    inline_blocks: List[str] = []
    for tid in watched:
        t = tasks.get(tid)
        if isinstance(t, dict):
            status = str(t.get("status") or "unknown")
            if status in TERMINAL:
                if tid in delivered:
                    lines.append(f"- [{tid}] {status} (already delivered to conversation)")
                elif t.get("conversation_id"):
                    lines.append(
                        f'- [{tid}] {status} (result preview queued for PreInvocation hook; '
                        f'call codex_status(ids=["{tid}"], full=true) if over 6000 chars or 30 files)'
                    )
                else:
                    lines.append(f"- [{tid}] {status}")
                    text = str(t.get("text") or "").strip()
                    if text:
                        inline_blocks.append(text)
            else:
                lines.append(f"- [{tid}] {status}")
        elif tid in delivered:
            lines.append(f"- [{tid}] finished (already delivered to conversation)")
        elif tid in seen_running:
            lines.append(f"- [{tid}] finished/reported (no longer in active session file; call codex_status if needed)")
        else:
            lines.append(f"- [{tid}] not found in active session (already reported or server restarted; call codex_status if needed)")
    if inline_blocks:
        lines.append("")
        lines.extend(inline_blocks)
    return "\n".join(lines)


def _server_is_alive(server_pid: Any, host_pid: Any) -> bool:
    if not isinstance(server_pid, int) or not isinstance(host_pid, int):
        return False
    fast = _pid_alive_fast(server_pid)
    if fast is False:
        return False
    return server_alive(process_table(), server_pid, host_pid)


def run_wait(
    task_ids: List[str],
    conversation_id: str,
    mode: str = "all",
    timeout: float = 3600.0,
) -> int:
    if not task_ids and not conversation_id:
        print("error: provide task id(s) or --conversation-id", file=sys.stderr)
        return 1

    waiter_path = STATE_DIR / f"waiter-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    started = time.time()

    def write_waiter(ids: List[str]) -> None:
        _write_json_atomic(waiter_path, {
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "conversation_id": conversation_id,
            "task_ids": ids,
            "started": started,
        })

    # 启动后立即登记 waiter，保证 run_command 切入后台、宿主触发 Stop hook 前文件已落盘
    write_waiter(task_ids)

    def _handle_signal(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_signal)
            except (OSError, ValueError):
                pass

    try:
        snapshot_at = time.time()
        table = process_table()
        _cleanup_stale_waiters(table, snapshot_at)
        live = _find_live_sessions(table)
        session_path, data = _pick_session(live, table, task_ids, conversation_id)

        # 短暂宽限：防止 MCP 服务刚启动尚未完成第一次 flush
        grace_deadline = started + MISSING_GRACE_S
        while session_path is None and time.time() < grace_deadline:
            time.sleep(POLL_INTERVAL_S)
            table = process_table()
            live = _find_live_sessions(table)
            session_path, data = _pick_session(live, table, task_ids, conversation_id)

        if session_path is None or data is None:
            print("No live Codex MCP server session found; check codex_status or retry.", file=sys.stderr)
            return 1

        host_pid = data.get("host_pid") if isinstance(data.get("host_pid"), int) else parse_host_pid(session_path)
        server_pid = data.get("server_pid")
        tasks = data.get("tasks") or {}
        delivered = _read_delivered(session_path)

        watched = list(task_ids)
        if not watched:
            running_for_conv = [
                str(t["id"]) for t in tasks.values()
                if isinstance(t, dict)
                and t.get("conversation_id") == conversation_id
                and t.get("status") == "running"
                and not t.get("detach")
            ]
            if running_for_conv:
                watched = running_for_conv
                write_waiter(watched)
            else:
                undelivered_done = [
                    str(t["id"]) for t in tasks.values()
                    if isinstance(t, dict)
                    and t.get("conversation_id") == conversation_id
                    and t.get("status") in TERMINAL
                    and not t.get("reported")
                    and str(t.get("id")) not in delivered
                ]
                if undelivered_done:
                    print(_format_done_report(undelivered_done, tasks, delivered, set()))
                    return 0
                print("No running Codex tasks for this conversation.")
                return 0

        seen_running: Set[str] = set()
        deadline = (started + timeout) if timeout > 0 else float("inf")
        last_stat: Optional[Tuple[int, int]] = None
        last_liveness = time.time()
        last_reload = 0.0

        while True:
            now = time.time()
            need_read = False
            try:
                st = session_path.stat()
                cur_stat = (st.st_mtime_ns, st.st_size)
                if cur_stat != last_stat or (now - last_reload) >= LIVENESS_INTERVAL_S:
                    need_read = True
                    last_stat = cur_stat
            except OSError:
                # 状态文件被删除：检查 MCP 服务是否已退出
                if not _server_is_alive(server_pid, host_pid):
                    print(f"Codex MCP server exited while waiting for {', '.join(watched)}; check codex_status or retry.",
                          file=sys.stderr)
                    return 1
                need_read = False

            if need_read:
                fresh = _read_json(session_path)
                if fresh is not None:
                    data = fresh
                    tasks = data.get("tasks") or {}
                    delivered = _read_delivered(session_path)
                    last_reload = now

            running_now: List[str] = []
            finished_now: List[str] = []
            missing_unseen: List[str] = []
            unknown_now: List[str] = []
            for tid in watched:
                t = tasks.get(tid)
                if isinstance(t, dict):
                    if t.get("status") == "running":
                        seen_running.add(tid)
                        running_now.append(tid)
                    else:
                        finished_now.append(tid)
                elif tid in delivered or tid in seen_running:
                    finished_now.append(tid)
                else:
                    missing_unseen.append(tid)

            # 对从未见过的 ID 给短暂宽限，之后归为未知（不计入真实完成，避免误触发 --mode any），同时绝不死等
            if missing_unseen and now >= grace_deadline:
                unknown_now.extend(missing_unseen)
                missing_unseen = []

            if mode == "any":
                if finished_now or (not running_now and not missing_unseen):
                    print(_format_done_report(watched, tasks, delivered, seen_running))
                    return 0
            else:
                if not running_now and not missing_unseen:
                    print(_format_done_report(watched, tasks, delivered, seen_running))
                    return 0

            if now >= deadline:
                print(_format_done_report(watched, tasks, delivered, seen_running, timed_out=True))
                return 0

            if now - last_liveness >= LIVENESS_INTERVAL_S:
                last_liveness = now
                if not _server_is_alive(server_pid, host_pid):
                    print(f"Codex MCP server exited while waiting for {', '.join(watched)}; check codex_status or retry.",
                          file=sys.stderr)
                    return 1

            remaining = deadline - time.time()
            time.sleep(min(POLL_INTERVAL_S, max(0.05, remaining)))
    except KeyboardInterrupt:
        return 130
    finally:
        try:
            waiter_path.unlink()
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Wait for Antigravity Codex-MCP tasks until completion.")
    parser.add_argument("pos_ids", nargs="*", help="Task IDs to wait for")
    parser.add_argument("--ids", nargs="*", default=[], help="Task IDs to wait for (space or comma separated)")
    parser.add_argument("--conversation-id", default="", help="Antigravity Conversation ID")
    parser.add_argument("--mode", choices=("all", "any"), default="all", help="Wait for all tasks or any task")
    parser.add_argument("--timeout", type=float, default=3600.0, help="Max seconds to wait (0 = unlimited, default 3600)")
    args = parser.parse_args(argv)
    task_ids = _parse_ids(list(args.pos_ids) + list(args.ids))
    return run_wait(task_ids, args.conversation_id.strip(), args.mode, args.timeout)


if __name__ == "__main__":
    sys.exit(main())
