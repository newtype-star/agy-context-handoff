# AGY 实验性上下文交接项目维护约束（实测边界与内部约定）

本文件仅记录经实测或查源码确认的非显而易见平台边界、私有契约与同步红线（基线环境：Antigravity `hub-2.38.0` / Windows 11）。常规配置详情见各组件目录内 `SKILL.md` 与 `README.md`。

## 一、四端共享模块同步与防漂移红线

1. **共享模块四副本**：`config/models.json`、`scripts/lineage_db.py`、`scripts/_common.py` 同时存在于以下 4 处，修改任一共享文件后必须同步至全部 4 处并保证 SHA-256 100% 一致：
   - 工作区外层：`session-handoff-monitor/`
   - 现网外层：`~/.gemini/config/skills/session-handoff-monitor/`
   - 工作区插件：`agy-context-handoff/`
   - 现网插件：`~/.gemini/config/plugins/agy-context-handoff/`
2. **无字节码测试命令**：每次改动后须设置 `PYTHONDONTWRITEBYTECODE=1` 并以 `-B` 运行全量隔离套件（仅靠外层 `-B` 无法阻止测试子进程生成 `__pycache__/*.pyc`）：
   ```powershell
   $env:PYTHONDONTWRITEBYTECODE = "1"
   python -X utf8 -B -W error::ResourceWarning tests\test_phase1_suite.py
   python -X utf8 -B -W error::ResourceWarning tests\test_phase2_suite.py
   python -X utf8 -B -W error::ResourceWarning tests\test_phase3_suite.py
   ```
3. **现网安全红线**：
   - 备份目录只能放工作区 `backups/` 下，**严禁**放入 `~/.gemini/config/skills/` 或 `~/.gemini/config/plugins/`（Antigravity 会递归发现并静默冲突同名 Skill/插件）。
   - **严禁**把开发中的插件放进当前工作区 `.agents/plugins/` 或 `.agents/hooks.json`（会被 Language Server 自动热加载影响本工作区运行中的会话）。
   - **严禁**由脚本手改 `~/.gemini/config/config.json` 启停插件；统一通过 `[AGY Context Handoff (C-Lite)](customization://agy-context-handoff)` 页面实时切换。

## 二、Antigravity 运行时实测硬边界

1. **`PreToolUse` fail-closed 与 `Stop` fail-open / 续跑怪癖**：
   - `PreToolUse` 输出 `{}`（缺 `decision`）或非零退出码均会直接阻断工具执行；仅 **0 字节空 stdout + exit 0**（或显式 `{"decision":"allow"}`）才会透传放行。
   - 本项目 V2.2（Phase 3）注册 3 类事件：`PreInvocation`、`PostInvocation`、`Stop`，依旧严守**零 `PreToolUse`、零 `PostToolUse`、零 `SessionStart`**。
   - `Stop` 输出 `{}` 或 0 字节 stdout + exit 0 均为 fail-open；但实测 `executionNum` 从 `0` 起算，且在 `agy.exe 1.5.25` 中返回 `{"decision":"continue"}` 续跑后 `executionNum` 递增（`0 -> 1`）而 `continuationActive` 仍保持 `false`，**严禁单靠 `continuationActive` 防死循环**，必须叠加持久化计数（`ctx_state.json` `strict=True` 写失败即熔断）、`executionNum` 与单代硬上限。
2. **Hook 环境变量隔离与数据库路径统一**：
   - Hook 子进程仅继承 `ANTIGRAVITY_CONVERSATION_ID`（工作区插件另含 `PLUGIN_ROOT`），**不继承** `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`、`ANTIGRAVITY_PROJECT_ID`，且工作区插件无 `PLUGIN_DATA`。
   - 调用 `ConversationService` 必须走完整继承四变量的 `run_command` 子进程（如 `agy_new_context.py`）。
   - `lineage_db.get_default_db_path()` 严禁按 `PLUGIN_DATA` 分叉，只认 `ANTIGRAVITY_LINEAGE_DB` 覆盖，缺省固定指向 `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite`，确保 Hook、内层换窗器与外层哨兵永远读写同一数据库。
3. **Hook `stdin` / `PostInvocation` / UI 渲染细微行为**：
   - 全部 6 类 Hook 的 `stdin` JSON 实际包含文档未显式列出的 `rootConversationId`（`rootConversationId != conversationId` 可 O(1) 豁免子代理与 Swarm Worker）。
   - `PostInvocation` 严格在工具执行完成且 `PLANNER_RESPONSE` 与 `GENERIC` 步均落盘 `transcript.jsonl` 后触发（`invocationNum` 从 `0` 起算）。
   - `ephemeralMessage` 已退化为永久留存隐藏消息；停机 UI 提示必须使用 `injectSteps[].systemMessage.metadata.user_markdown`（`systemMessage: ""`），**严禁使用 `errorMessage`**（会触发外层 `has_terminal_error` 误判）。
   - 插件 `hooks.json` 必须直接放在插件根目录，不可放进 `hooks/hooks.json`。
   - Phase 0–3 完整实测暗坑与红队闭环细则见本地 `docs/lessons_learned.md`（若本机存在；该文件已加入 `.gitignore`，仅作本地备忘不入库）。
4. **`ConversationService` 性能与标签陷阱**：
   - `CreateConversation(tags=[...])` 写入不可变 `metadata.tags`，而 `UpdateConversation` 写入 `annotations.tags`（与 `ListConversations(tags=...)` 过滤字段不匹配）。
   - 本机 1,400+ 会话下带过滤条件的 `ListConversations` 耗时 21s 至 >25s 超时，**严禁进入任何热路径**；幂等查重与传递追平全部走 `lineage.sqlite`（`handoff_locks` 三阶段 CAS 租约锁 + `lineage.parent_cid`）。
   - `CreateConversation` 不写 `parentConversationId`，须由本地 `lineage.sqlite` 维护谱系。
5. **Orchestrator 与规划轮状态机**：
   - `CreateConversation(model="gemini-pro-orchestrator*")` 可保留 `PLANNER_RESPONSE.model` 不降级，但**不会自动启用 UI Plan-Execute 双模型模式**。
   - 自定义 Orchestrator 会话的 `transcript.jsonl` 不记录 `gemini-pro-orchestrator`，且每次收到新 `USER_INPUT` 会静默切回只读规划轮而不输出 `Plan mode is on`；长执行轮后 `Plan mode is off` 会滑出 64KB 尾窗，判定 `in_plan_mode` 须结合 `ctx_state.json` 持久标记与过滤扫描，且 `_extract_settings_change` 只能扫描 `USER_INPUT`（`</USER_REQUEST>` 后缀）与 `USER_SETTINGS_CHANGE` 步，严禁扫 `GENERIC` 防止读代码文件劫持模型。
6. **日志与 Swarm 权威数据源**：
   - `.system_generated/logs/chunks/*.jsonl` 为 100 KiB 定长字节切片（非行对齐，逐行 JSON 解析必崩），检索只能流式读取合并版 `transcript_full.jsonl`（回退 `transcript.jsonl`）。
   - `GetConversation` 无法区分已 `killed` 与活跃 `waiting` 的 Swarm Worker，权威状态统一在 `<brain>/<cid>/.system_generated/swarm/members.json`（`<1ms` 可读）。
7. **Windows 工程边界与语音红线**：
   - Windows TCP 环回连接未监听端口约需 `2.06s` 才返回 `WinError 10061 (WSAECONNREFUSED)`，`agy_new_context.py` 沙箱探针重试超时必须 `>= 3.0s`，且单次超时绝不可永久写死 `sandbox_blocked=True`。
   - 内层自发换窗（`agy_new_context.py`）走本地 HTTP API、不动物理鼠标键盘，白天与夜间均**严禁调用 `voice-call.ps1` 或等待 5 秒**；仅外层退化至跨项目前台 `windows-mcp` / `cua-driver` 前台模式时遵循 `windows-computer-use` V2 §六语音边界。
