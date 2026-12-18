# codex-subagent

[English](README.md) | 简体中文

在 Claude Code 或 Antigravity 里把 Codex 当子代理用：宿主派任务，Codex 在后台跑，结果自动回到对话里。

仅依赖 Python 标准库，没有第三方依赖；在 Windows 11 上验证。

## 功能

- 异步派发：`codex_spawn` 默认返回任务 ID。多个任务可在同一个常驻的 Codex 进程里并行执行
- 结果自动送回：宿主通过 hook 将完成结果送回对话，无需轮询。两种宿主的用法见[等待与结果](#等待与结果)
- 中途干预：`codex_steer` 追加指令，Codex 在当前步骤后转向；`codex_interrupt` 中断，已做完的部分保留；带 `thread_id` 可以接着问
- 代码审查：`codex_review` 调 Codex 自带的审查模式，不改文件、找缺陷、带文件行号
- 宿主与会话隔离：Claude Code 通过进程 ID 区分会话。Antigravity 按 `conversation_id` 投递 hook 结果。两种宿主默认使用独立的状态目录
- 模型设置：默认模型为 `gpt-6.3-astra`，使用标准服务档。`codex_spawn` 默认推理强度为 `high`。`gpt-6.1-terra` 默认走 Fast 档，可用 `fast=false` 关闭

## 原理

```
Claude Code / Antigravity ──MCP──> server.py ──JSON-RPC──> codex app-server（常驻子进程）
Claude Code               ──hook──> hook.py
Antigravity               ──hook──> antigravity/hook.py
```

## 前置条件

- Windows 11，Python 3.10+（`python` 在 PATH 里），Claude Code 2.1.212+ 或 Antigravity
- 已登录的 Codex。默认用 Codex 桌面应用自带的 `codex.exe`（在 `C:\Program Files\WindowsApps\` 下的应用安装目录里，随应用更新；旧版应用放在 `%LOCALAPPDATA%\OpenAI\Codex\bin\`），不需要打开应用；npm 安装的 `@openai/codex` 也可以，或用 `CODEX_SUB_BIN` 指定路径。两者共用 `~/.codex` 的登录态和配置

## 安装

克隆到任意目录，下面用 `<安装目录>` 代替。

### Claude Code

1. 注册 MCP 服务：

```bash
claude mcp add codex-sub -s user -- python "<安装目录>\server.py"
```

2. 把 hook 合并进 `~/.claude/settings.json`（JSON 里反斜杠写成 `\\`）：

```json
{
  "hooks": {
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python \"<安装目录>\\hook.py\" UserPromptSubmit", "timeout": 10}]}],
    "PostToolUse":      [{"hooks": [{"type": "command", "command": "python \"<安装目录>\\hook.py\" PostToolUse", "timeout": 10}]}],
    "Stop":             [{"hooks": [{"type": "command", "command": "python \"<安装目录>\\hook.py\" Stop", "timeout": 10}]}]
  }
}
```

3. 可选：在 `permissions.allow` 里加 `"mcp__codex-sub"`，否则每次调用都会弹确认。

重启 Claude Code 会话生效。只想先试试、不改全局配置：`claude --plugin-dir "<安装目录>"`。

### Antigravity

运行安装脚本注册为 Antigravity 全局插件（只往 `~/.gemini/config/plugins/codex-sub/` 写入清单、MCP/hook 指针配置和规则，`server.py` 与 `antigravity/hook.py` 仍直接从 `<安装目录>` 运行）：

```bash
python "<安装目录>\antigravity\install.py"
```

Antigravity 运行 `server.py --client antigravity` 与 `PreInvocation` / `Stop` hook，使用独立状态目录 `%LOCALAPPDATA%\codex-sub-agy`。

## 用法

直接跟 Claude Code 或 Antigravity 说。它只在三种情况下派给 Codex：你点名要 Codex、工作能拆成并行的几部分、需要第二意见审查；其余自己做：

> 把 auth 模块的重构派给 Codex，你先去改 API 测试，等它完了再合并。

> 让 Codex 审一下我刚才的改动。

> 派两个 Codex 任务并行：一个修 add，一个修 mul，各自开 worktree。

| 工具 | 作用 |
|---|---|
| `codex_spawn` | 派任务（Claude Code 下可用 `wait_s` 先等一会儿；`thread_id` 续问；`worktree` 在独立分支里干；`model` / `effort` 按任务覆盖；`fast` 开关该任务的 Codex Fast 档，Terra 默认开） |
| `codex_review` | 审查未提交改动、相对基准分支的改动、某个提交，或按自定义说明审查。支持 `model` 和 `fast`。只有 `codex_spawn` 接受 `effort` |
| `codex_wait` | 等结果（Claude Code 默认 3000 秒；Antigravity 下作为前台等待兜底，默认 120 秒、上限 150 秒）；超时只返回状态，不会中止任务 |
| `codex_status` | 列任务，或看某个任务的详情和全文 |
| `codex_steer` | 给运行中的任务追加指令 |
| `codex_interrupt` | 中断，保留已产出的部分 |

- 任务结束后传 `thread_id` 可在同一内存线程上续问。线程不进 Codex 桌面历史。`app-server` 退出或重启后，旧线程 ID 失效，即使 MCP 服务仍在运行。子代理能用 `~/.codex` 里的技能和插件。
- 传 `detach=true` 可免去回合结束时的等待提醒，hook 仍能送达结果。

### 等待与结果

- **Claude Code** 交互主会话默认将运行约两分钟的 `codex_wait` 等长调用转入后台，结果返回时唤醒会话。子代理发起的调用和默认的 `claude -p` 会话在前台等待。
- **Antigravity** 的 `codex_spawn`（含续问）和 `codex_review` 需要传入当前 `conversation_id`，`PreInvocation` 或 `Stop` hook 才能自动送达结果。新任务传工作区绝对路径 `cwd`。`codex_wait` 或 `codex_status` 省略 `ids` 时，传 `conversation_id` 将范围限定在本会话。
- **Antigravity** 无其他本地工作且需等待结果时，在后台运行 `python "<安装目录>\antigravity\wait.py" --conversation-id <cid> <task_id>`（`WaitMsBeforeAsync=1500`，不传 `NotificationTimeoutSeconds`）并结束回合，脚本退出时自动唤醒会话。等待器也可能因超时或未知 ID 退出，唤醒后根据送达结果或 `codex_status` 确认任务是否结束。`codex_wait` 仅用于无命令行环境或显式要求内联等待。
- hook 和等待返回的预览可能只包含前 6000 字及前 30 个改动文件。用 `codex_status(ids=["<task_id>"], full=true)` 获取全文和完整文件列表。

## 权限

子代理默认**关闭内置沙箱**（`sandbox=danger-full-access`）并**不请求交互式审批**（`approvalPolicy=never`）：能直接修改文件、执行命令，不中断等待确认；交互式提问会自动拒绝并由子代理自行判断，避免后台任务挂起等待输入。这么设是因为 Codex 的 Windows 沙箱用受限账户执行命令，读不到装在用户目录下的 Python、pnpm、uv 等工具，子代理无法运行测试。

`codex_review` 使用相同权限。审查模式用于检查改动，不编辑文件，但需要执行 `git` 等命令。Windows 下的 `read-only` 沙箱可能导致读文件的命令也无法启动。可用 `CODEX_SUB_SANDBOX` 修改服务默认值，不支持按任务选沙箱。

## 配置

| 环境变量 | 默认 |
|---|---|
| `CODEX_SUB_BIN` | 自动查找 |
| `CODEX_SUB_SANDBOX` | `danger-full-access` |
| `CODEX_SUB_MODEL` / `CODEX_SUB_EFFORT` / `CODEX_SUB_SERVICE_TIER` | `gpt-6.3-astra` / `high` / `default` |
| `CODEX_SUB_STATE_DIR` | `%LOCALAPPDATA%\codex-sub`（Claude 模式日志和会话状态；server 与 hook 要设同一个值） |
| `CODEX_SUB_AGY_STATE_DIR` | `%LOCALAPPDATA%\codex-sub-agy`（Antigravity 模式日志和会话状态） |

## 说明

- 依赖 `codex app-server` 的部分 experimental 接口，Codex 更新可能改协议；在 Codex 0.177 上验证
- 每个 MCP 服务在首次派发任务时启动一个 `app-server`，连接同一服务的 Antigravity 会话共用该进程。Windows 下服务尝试绑定 `KILL_ON_JOB_CLOSE` Job Object，用于异常退出时清理子进程树

在仓库根目录以 `CODEX_SUB_CLIENT=claude` 运行 `python tests/smoke.py`，确保使用临时 Claude 状态目录。测试会真实调用 Codex 并创建临时 Git 仓库。

卸载：
- Claude Code：`claude mcp remove codex-sub -s user`，再删掉 `~/.claude/settings.json` 里的三条 hook。
- Antigravity：`python "<安装目录>\antigravity\install.py" --uninstall`。

## License

MIT
