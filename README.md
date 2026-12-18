# codex-subagent

English | [简体中文](README.zh-CN.md)

Use Codex as a subagent inside Claude Code or Antigravity: the host delegates tasks, Codex works in the background, and finished results come back into the conversation on their own.

Pure Python standard library, no third-party dependencies. Verified on Windows 11.

## Features

- **Async dispatch**: `codex_spawn` returns a task ID by default. Multiple tasks can run in parallel in one long-lived Codex process
- **Automatic result delivery**: host hooks deliver finished results to the conversation without polling. See [Waiting and results](#waiting-and-results) for host-specific behavior
- **Mid-flight control**: `codex_steer` sends a follow-up instruction and Codex changes course after its current step; `codex_interrupt` stops a task and keeps what's done; pass `thread_id` to continue a thread
- **Code review**: `codex_review` runs Codex's built-in review mode — does not modify files, defect-focused, with file and line numbers
- **Host & session isolation**: Claude Code identifies sessions by process ID. Antigravity routes hook results by `conversation_id`. The two hosts use separate state directories by default
- **Model settings**: the default model is `gpt-6.3-astra` on the standard tier. `codex_spawn` defaults to `high` reasoning effort. `gpt-6.1-terra` uses the Fast tier unless `fast=false`

## How it works

```
Claude Code / Antigravity ──MCP──> server.py ──JSON-RPC──> codex app-server (long-lived child process)
Claude Code               ──hook──> hook.py
Antigravity               ──hook──> antigravity/hook.py
```

## Requirements

- Windows 11, Python 3.10+ (`python` on PATH), and Claude Code 2.1.212+ or Antigravity
- A logged-in Codex. By default the `codex.exe` bundled with the Codex desktop app is used (in the app's install directory under `C:\Program Files\WindowsApps\`, updated with the app; older app versions kept it under `%LOCALAPPDATA%\OpenAI\Codex\bin\`); the app itself does not need to be running. The npm package `@openai/codex` also works, or point `CODEX_SUB_BIN` at any binary. Both share the login and config in `~/.codex`

## Install

Clone anywhere; `<install-dir>` below stands for that path.

### Claude Code

1. Register the MCP server:

```bash
claude mcp add codex-sub -s user -- python "<install-dir>\server.py"
```

2. Merge the hooks into `~/.claude/settings.json` (escape backslashes as `\\` in JSON):

```json
{
  "hooks": {
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python \"<install-dir>\\hook.py\" UserPromptSubmit", "timeout": 10}]}],
    "PostToolUse":      [{"hooks": [{"type": "command", "command": "python \"<install-dir>\\hook.py\" PostToolUse", "timeout": 10}]}],
    "Stop":             [{"hooks": [{"type": "command", "command": "python \"<install-dir>\\hook.py\" Stop", "timeout": 10}]}]
  }
}
```

3. Optional: add `"mcp__codex-sub"` to `permissions.allow`, otherwise every call asks for confirmation.

Restart your Claude Code session. To try it without touching global config: `claude --plugin-dir "<install-dir>"`.

### Antigravity

Install as a global Antigravity plugin (writes manifest, MCP/hook pointers, and rules to `~/.gemini/config/plugins/codex-sub/`; `server.py` and `antigravity/hook.py` continue to run directly from `<install-dir>`):

```bash
python "<install-dir>\antigravity\install.py"
```

Antigravity runs `server.py --client antigravity` with `PreInvocation` / `Stop` hooks and an isolated state directory (`%LOCALAPPDATA%\codex-sub-agy`).

## Usage

Ask Claude Code or Antigravity directly. It delegates to Codex only when you ask for Codex, when the work splits into parts that can run in parallel, or for a second-opinion review; otherwise it does the work itself:

> Hand the auth module refactor to Codex. Meanwhile fix the API tests yourself, then merge when it's done.

> Have Codex review what I just changed.

> Run two Codex tasks in parallel: one fixes `add`, one fixes `mul`, each in its own worktree.

| Tool | Purpose |
|---|---|
| `codex_spawn` | Dispatch a task (`wait_s` waits first in Claude Code; `thread_id` continues a thread; `worktree` runs in a separate branch; `model` / `effort` override per task; `fast` switches the Codex Fast tier on or off for that task, on by default for Terra) |
| `codex_review` | Review uncommitted changes, compare against a base branch, review a commit, or follow custom instructions. Supports `model` and `fast`. Only `codex_spawn` accepts `effort` |
| `codex_wait` | Wait for results (default 3000s in Claude Code; foreground fallback in Antigravity, default 120s / max 150s); a timeout only returns the current state, the task keeps running |
| `codex_status` | List tasks, or show one task's details and full output |
| `codex_steer` | Send a follow-up instruction to a running task |
| `codex_interrupt` | Interrupt, keeping what has been produced |

- Pass `thread_id` to continue a finished task's in-memory thread. Threads stay out of Codex desktop history and expire when `app-server` exits or restarts, even if the MCP server stays up. Subagents can use skills and plugins in `~/.codex`.
- Pass `detach=true` to suppress end-of-turn reminders. Hooks can still deliver the result.

### Waiting and results

- **Claude Code** moves long MCP calls such as `codex_wait` to the background after about two minutes by default in the main interactive conversation. The result wakes the session. Subagent calls and default `claude -p` sessions wait in the foreground.
- **Antigravity** requires the current `conversation_id` on `codex_spawn` (including follow-ups) and `codex_review` for automatic delivery via `PreInvocation` or `Stop`. Pass an absolute workspace `cwd` for new tasks. When omitting `ids` on `codex_wait` or `codex_status`, pass `conversation_id` to limit the query to your conversation.
- To wait in **Antigravity** when no other local work remains, run `python "<install-dir>\antigravity\wait.py" --conversation-id <cid> <task_id>` as a background command (`WaitMsBeforeAsync=1500`, without `NotificationTimeoutSeconds`) and end the turn; Antigravity wakes the conversation when the waiter exits. The waiter can also exit on timeout or unknown IDs, so confirm completion from the delivered result or `codex_status`. Reserve `codex_wait` for environments without shell commands or explicit inline waits.
- Hooks and waits may show only the first 6000 characters and 30 changed files. Use `codex_status(ids=["<task_id>"], full=true)` for the full result and file list.

## Permissions

Subagents run with **the built-in sandbox off** (`sandbox=danger-full-access`) and **interactive tool approvals disabled** (`approvalPolicy=never`) by default: they can edit any file and run any command without stopping to ask, and interactive follow-up questions are automatically declined so background tasks do not pause waiting for input. The reason: Codex's Windows sandbox runs commands under a restricted account that cannot see tools installed in the user profile (Python, pnpm, uv, …), so a sandboxed subagent cannot run tests.

`codex_review` uses the same permissions. Review mode is intended to inspect changes without editing files and needs to run commands such as `git`. On Windows, the `read-only` sandbox can prevent even file-reading commands from starting. Set `CODEX_SUB_SANDBOX` to change the server default. There is no per-task sandbox option.

## Configuration

| Environment variable | Default |
|---|---|
| `CODEX_SUB_BIN` | auto-detected |
| `CODEX_SUB_SANDBOX` | `danger-full-access` |
| `CODEX_SUB_MODEL` / `CODEX_SUB_EFFORT` / `CODEX_SUB_SERVICE_TIER` | `gpt-6.3-astra` / `high` / `default` |
| `CODEX_SUB_STATE_DIR` | `%LOCALAPPDATA%\codex-sub` (Claude mode logs and session state; server and hook must use the same value) |
| `CODEX_SUB_AGY_STATE_DIR` | `%LOCALAPPDATA%\codex-sub-agy` (Antigravity mode logs and session state) |

## Notes

- Relies on some experimental `codex app-server` APIs; Codex updates may change the protocol. Verified with Codex 0.177
- Each MCP server starts one `app-server` on first dispatch. Antigravity conversations on the same server share it. On Windows, the server attempts to attach a `KILL_ON_JOB_CLOSE` Job Object to clean up child processes on unexpected exit

Run `python tests/smoke.py` from the repository root with `CODEX_SUB_CLIENT=claude` so the temporary Claude state directory is used. This test calls Codex and creates a temporary Git repository.

Uninstall:
- Claude Code: `claude mcp remove codex-sub -s user`, then remove the three hooks from `~/.claude/settings.json`.
- Antigravity: `python "<install-dir>\antigravity\install.py" --uninstall`.

## License

MIT
