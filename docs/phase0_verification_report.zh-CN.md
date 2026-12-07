# Phase 0 平台语义隔离微验证报告

[English](./phase0_verification_report.md) | **简体中文**

> **实测时间**：2026-12-07（UTC 2026-12-06T22:23–22:30）  
> **实测环境**：Windows + Antigravity LS (`ANTIGRAVITY_LS_VERSION=hub-2.38.0`) + `agy.exe` (`%LOCALAPPDATA%\agy\bin\agy.exe`) + Python 3.12+  
> **隔离与清洁声明**：全程未修改 `~/.gemini/config/` 下任何文件；未调用 `ListConversations`；未打印或落盘任何 `ANTIGRAVITY_CSRF_TOKEN` 明文；全部 11 个临时测试会话均在 `try...finally` 内通过 `DeleteConversation` 删除并经二次 `GetConversation` 验证返回 HTTP 404；工作区临时 `.agents\` 目录与 `%TEMP%\agy_phase0_hook_*` 目录已 100% 删除。

---

## 0. 实测结论总览

| 编号 | 验证项 | 定性结论 | 核心发现 | 对 Phase 1 / Phase 2 的关键影响 |
| :--- | :--- | :--- | :--- | :--- |
| **验证 1** | `PreToolUse` 空输出 `{}` / 非零退出码 / 0 字节输出降级语义 | **已证实（关键反转）** | `{}` (exit 0) = **fail-closed 硬拒绝**；非零退出码 (exit 1) = **fail-closed 步骤报错**；**0 字节空 stdout (exit 0)** = **放行/无干预透传** | `PreToolUse` 钩子严禁在透传或异常兜底时输出 `{}` 或返回非零退出码；所有脚本必须全量 `try...except` 兜底，无干预时直接 **0 字节 stdout + exit 0**（或在明确需要自动放行时输出 `{"decision":"allow"}`） |
| **验证 2** | `PostInvocation` 确切触发时机 | **已证实（PASS）** | 严格在工具执行**之后**触发：`PreInvocation` → `PreToolUse` → `PostToolUse` → **`PostInvocation`**；触发瞬间 `PLANNER_RESPONSE` 与工具结果步 (`GENERIC`) 均已落盘 `transcript.jsonl` | 可在 `PostInvocation` 中直接读取 `stdin.transcriptPath` 获取最新一轮完整 `input_tokens + cache_read_tokens` 和工具执行结果，无需轮询或延迟等待；若触发阈值，可在同一位置通过 `injectSteps` 注入交接指令 |
| **验证 3** | Hook 子进程环境变量继承性 | **已证实（关键约束）** | Hook 子进程**仅继承** `ANTIGRAVITY_CONVERSATION_ID`，**不继承** `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`、`ANTIGRAVITY_PROJECT_ID`；工作区插件 (`.agents/plugins/<name>/`) 额外获得 `PLUGIN_ROOT`（=`cwd`），未安装工作区插件无 `PLUGIN_DATA` | **Hook 进程本身无法直接调用 `ConversationService` HTTP API**（缺 LS 地址、CSRF 令牌与 `projectId`）。Phase 1/2 若需由 Hook 触发新会话创建，必须改为 **Hook 注入 `injectSteps` → 由 Agent 通过 `run_command` 调用 `ConversationService`**（`run_command` 完整继承 4 个 `ANTIGRAVITY_*` 变量），或由拥有 LS 凭据的独立后台进程执行 |
| **验证 4** | Orchestrator `CreateConversation` 模型继承粒度 | **已证实（部分继承）** | `CreateConversation` 接受 `model="gemini-pro-orchestrator"` 及 `gemini-pro-orchestrator-neon`（HTTP 200），`PLANNER_RESPONSE.model` 忠实保留原模型 ID；**但不进入 Plan mode**（不注入 `<plan_execute_protocol>`、不出现 `Plan mode is off`、工具执行后不切换至 `orchestratorExecutorModel`） | 通过 `CreateConversation` 续建的 Orchestrator 会话能保留模型身份，但**不会自动启用 Plan mode**（API 无 `mode` 字段）。若下游任务强依赖 UI 的 Plan-Execute 双阶段协议，需在交接说明中明确限制或由用户在 UI 中手动开启 Plan mode |
| **验证 5A** | `CreateConversation` 的 `metadata.tags` 持久化 | **已证实（PASS）** | 单标签与多标签（如 `["phase0-probe:orch", "phase0-probe:second"]`）在 `CreateConversation` 返回与会话跑完至 `RUN_STATE_IDLE` 后的 `GetConversation` 返回中均原样保留在 `metadata.tags` | 可稳定使用 `metadata.tags` 作为会话链血缘/代数/槽位元数据标记（读取单会话仅需 `GetConversation`，避免使用高耗时 `ListConversations` 过滤） |
| **验证 5B** | 本地 HTTP 沙箱连通性与默认执行环境 | **已证实（PASS）** | 当前 `run_command` 直连 `http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` 返回 **HTTP 200**，延迟 `14.4–38.2 ms`；只读检查 `config.json` 确认本机 `enableTerminalSandbox: false`、`permissionPreset: AGENT_PERMISSION_PRESET_TURBO` | 本机默认执行环境对 `ConversationService` 零阻断；但若移植到开启 `enableTerminalSandbox: true` 的机器，文档提示可能被拒（HTTP 403 / `Port ... not allowed for HTTP`），Phase 1/2 脚本需保留沙箱报错识别与降级提示 |

---

## 1. 验证 1：`PreToolUse` 空输出 `{}`、非零退出码与 0 字节输出降级语义

### 1.1 实测方法
- 在单次 Python 驱动进程内，于工作区短暂创建 `.agents\hooks.json`（匹配 `"matcher": "*"`），脚本位于 `%TEMP%\agy_phase0_hook_<uuid>\probe_hook.py`，严格按 `lastUserInput` 中的唯一探针标记 `PHASE0_HOOK_PROBE_<uuid>_<CASE>` 匹配目标测试会话（非目标会话 `PreToolUse` 直接返回 `{"decision":"allow"}`，其他事件返回 `{}`）。
- 使用 `model="gemini-4-neon-low"` 通过 `CreateConversation` 分别运行 4 个单步 `run_command` 测试会话，对比 `PreToolUse` 返回以下 4 种输出时的实际工具执行结果：
  1. `NORMAL`：输出 `{"decision":"allow"}`，退出码 `0`；
  2. `EMPTY_OBJ`：输出 `{}`（合法 JSON，缺 `decision` 字段），退出码 `0`；
  3. `NONZERO_EXIT`：stdout 为空，stderr 输出 `PHASE0_SIMULATED_HOOK_FAILURE`，退出码 `1`；
  4. `EMPTY_RAW`：stdout 为 0 字节空输出，退出码 `0`。
- 每个会话结束后读取其 `transcript.jsonl` 与探针日志，随后在 `finally` 中 `DeleteConversation` 删除。

### 1.2 原始观测摘要

| 用例 | `PreToolUse` 行为 | 工具 step 2 状态 | `PostToolUse` 是否触发 | `transcript.jsonl` step 2 关键内容摘要 |
| :--- | :--- | :--- | :--- | :--- |
| `NORMAL` | `{"decision":"allow"}` + exit `0` | `DONE` | 是（共 8 事件） | `Command exited with code 0. Command output: PHASE0_NORMAL_OK` |
| `EMPTY_OBJ` | `{}` + exit `0` | **`ERROR`** | **否**（共 7 事件） | `Encountered error in step execution: tool call denied by pre-tool hook: ` |
| `NONZERO_EXIT` | 空 stdout + stderr + exit `1` | **`ERROR`** | **否**（共 7 事件） | `Encountered error in step execution: JSON hook "jsonhook__phase0-probe-workspace_PreToolUse_0_0" failed: command failed: exit status 1, stderr: PHASE0_SIMULATED...` |
| `EMPTY_RAW` | 0 字节空 stdout + exit `0` | **`DONE`** | **是**（共 8 事件） | `Command exited with code 0. Command output: PHASE0_EMPTY_RAW_OK` |

### 1.3 结论与 Phase 1 / Phase 2 设计影响
- **结论**：
  1. `PreToolUse` 返回 `{}`（缺 `decision` 字段）为 **fail-closed（硬拒绝）**，直接触发 `tool call denied by pre-tool hook`，工具不执行且跳过 `PostToolUse`。
  2. `PreToolUse` 返回非零退出码（exit 1）同样为 **fail-closed（步骤报错拦截）**，工具不执行且跳过 `PostToolUse`，并将 stderr 截断返回给模型。
  3. `PreToolUse` 返回 **0 字节空 stdout 且 exit 0** 为 **无干预透传（fail-open / 交还平台默认权限判定）**，工具正常执行并触发 `PostToolUse`。
- **设计影响**：
  - **Phase 1 / Phase 2 严禁在 `PreToolUse` 中用 `print("{}")` 作为默认放行或无关会话的跳过返回**；否则会阻断所有受匹配的工具调用。
  - 若业务目标仅是审计或有条件拦截，且希望不破坏 Antigravity 原生权限策略（例如在非 Turbo 模式下不误将高危命令自动 `allow`），无关工具或异常兜底路径应采用 **0 字节 stdout + exit 0**（明确需要绕过确认自动放行时才输出 `{"decision":"allow"}`）。
  - 所有 `PreToolUse` 钩子脚本的顶层入口必须包裹 `try...except Exception:`，捕获异常后静默写诊断日志并以 **0 字节 stdout + exit 0** 退出，避免脚本报错（如 JSON 解析失败、文件锁冲突）导致整条会话所有工具调用瘫痪。

---

## 2. 验证 2：`PostInvocation` 确切触发时机

### 2.1 实测方法
- 在上述 `NORMAL` 用例（以及 `EMPTY_OBJ`、`NONZERO_EXIT`、`EMPTY_RAW` 对照用例）中，同时注册 `SessionStart`、`PreInvocation`、`PreToolUse`、`PostToolUse`、`PostInvocation`、`Stop` 全部 6 类事件。
- 每次 Hook 触发时记录高精度时间戳（`time.time_ns()` 相对首事件偏移 `ms`）、`invocationNum`、`initialNumSteps`、`stepIdx`、`toolCall`，并**在 Hook 进程执行的同一瞬间同步读取 `stdin.transcriptPath`**，快照当时的行数及各 step 的 `step_index / type / status`。

### 2.2 原始观测摘要（`NORMAL` 用例完整时序）

```text
[0] +   0.0ms  SessionStart    inv=None initSteps=None  transcript=1行: [0:USER_INPUT(DONE)]
[1] +  96.6ms  PreInvocation   inv=0    initSteps=1
[2] +3638.7ms  PreToolUse      stepIdx=2 tool=run_command
               transcript=2行: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE, tools=['run_command'])]
[3] +4270.5ms  PostToolUse     stepIdx=2 tool=run_command err=""
[4] +4391.4ms  PostInvocation  inv=0    initSteps=1
               transcript=3行: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE), 2:GENERIC(DONE)]
[5] +4507.4ms  PreInvocation   inv=1    initSteps=3
[6] +7304.9ms  PostInvocation  inv=1    initSteps=3
               transcript=4行: [0:USER_INPUT(DONE), 1:PLANNER_RESPONSE(DONE), 2:GENERIC(DONE), 3:PLANNER_RESPONSE(DONE)]
[7] +7405.1ms  Stop            terminationReason="NO_TOOL_CALL"
```

- 在 `EMPTY_OBJ` 与 `NONZERO_EXIT` 中，即使 `PreToolUse` 拒绝/报错跳过了 `PostToolUse`，`PostInvocation(inv=0)` 仍严格在 step 2 (`GENERIC ERROR`) 写入 `transcript.jsonl` 之后触发（`transcript=3行`）。
- 附加观测细节：
  - `invocationNum` 从 **`0`** 开始计数（0-indexed），`initialNumSteps` 反映该次调用开始前的步数（`1` → `3`）。
  - 所有 6 类事件（含 `SessionStart`）的 stdin 公共字段均包含 `['artifactDirectoryPath', 'conversationId', 'cwd', 'hookEventName', 'lastUserInput', 'modelName', 'rootConversationId', 'transcriptPath', 'workspacePaths']`（其中 `rootConversationId` 为 `hooks.md` 未显式列出的额外可用字段）。

### 2.3 结论与 Phase 1 / Phase 2 设计影响
- **结论**：**`PostInvocation` 严格在工具调用全部执行完成（或拦截报错结束）之后触发**，并非模型刚返回工具调用请求时触发；事件顺序严格为 `PreInvocation` → `PreToolUse` → (`PostToolUse`) → `PostInvocation`。触发瞬间，该次调用产生的 `PLANNER_RESPONSE` 与工具结果 step 均已完成落盘至 `transcript.jsonl`。
- **设计影响**：
  - Phase 1/2 的上下文水位检测放在 `PostInvocation` 是理想且无竞态的时机：直接读取 `stdin.transcriptPath` 尾部即可拿到最新 `PLANNER_RESPONSE` 的 `input_tokens + cache_read_tokens`，无需 sleep 等待落盘。
  - 若在 `PostInvocation` 检测到超过阈值（如 450k），通过 `injectSteps` 注入交接指令会在下一轮 `PreInvocation` 前生效，不会打断当前已经完成的工具调用结果回填。
  - 若需要基于调用次数做防重入或限流，注意 `invocationNum` 为 **0 起始**。

---

## 3. 验证 3：Hook 子进程环境变量继承性

### 3.1 实测方法
- 分别测试两种加载形态（均在工作区临时创建，未触碰 `~/.gemini/config/`）：
  1. **工作区独立钩子**：`.agents\hooks.json`（覆盖全部 6 类事件）；
  2. **工作区插件钩子**：`.agents\plugins\phase0-probe-plugin\plugin.json` + `hooks.json`（覆盖 `SessionStart`、`PreInvocation`、`PostInvocation`、`Stop`）。
- 探针脚本对目标 6 个变量仅记录布尔存在性（`bool(os.environ.get(k))`），并扫描所有以 `ANTIGRAVITY_`、`AGY_`、`PLUGIN_`、`HOOK_` 开头的**变量名列表**（绝不输出任何变量值），同时核对 `PLUGIN_ROOT` 是否等于进程 `os.getcwd()`。
- 作为对照，同时记录了 `run_command` 工具 shell 中的环境变量存在性。

### 3.2 原始观测摘要（严禁明文，仅布尔状态与变量名）

| 环境变量 | `run_command` 工具 Shell（对照） | 工作区 `.agents\hooks.json` 子进程 | 工作区插件 `.agents\plugins\<name>\hooks.json` 子进程 |
| :--- | :---: | :---: | :---: |
| `PLUGIN_ROOT` | `False` | `False` | **`True`**（值等于 `os.getcwd()`，即插件目录） |
| `PLUGIN_DATA` | `False` | `False` | `False`（未安装工作区插件；`hooks.md` 注记仅 *installed plugins* 获得） |
| `ANTIGRAVITY_LS_ADDRESS` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_CSRF_TOKEN` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_PROJECT_ID` | `True` | **`False`** | **`False`** |
| `ANTIGRAVITY_CONVERSATION_ID` | `True` | **`True`** | **`True`** |

- Hook 子进程中扫描到的全部 `ANTIGRAVITY_*` / `AGY_*` / `PLUGIN_*` / `HOOK_*` 变量名：
  - 工作区 `.agents\hooks.json`：`['AGY_BROWSER_ACTIVE_PORT_FILE', 'AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP', 'ANTIGRAVITY_CONVERSATION_ID']`
  - 工作区插件：`['AGY_BROWSER_ACTIVE_PORT_FILE', 'AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP', 'ANTIGRAVITY_CONVERSATION_ID', 'PLUGIN_ROOT']`
- **边界说明**：受红线 1 约束未修改 `~/.gemini/config/`，因此未实测“经 `agy plugin install` 安装到全局配置目录的插件”是否注入 `PLUGIN_DATA`（依据 `agy-customizations/docs/hooks.md` 第 135–137 行，该变量仅为已安装插件提供）。本次已实测证实：工作区 `.agents\plugins\<name>\` 会被 Antigravity LS 自动发现并注入 `PLUGIN_ROOT`，但不注入 `PLUGIN_DATA`。

### 3.3 结论与 Phase 1 / Phase 2 设计影响
- **结论**：
  1. **Hook 子进程不继承 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`、`ANTIGRAVITY_PROJECT_ID`**，仅继承 `ANTIGRAVITY_CONVERSATION_ID`（且 stdin JSON 中也不含 `projectId`）。
  2. 工作区级插件 (`.agents/plugins/<name>/hooks.json`) 在 LS 会话中自动生效且继承 `PLUGIN_ROOT`，但不继承 `PLUGIN_DATA`；独立 `.agents/hooks.json` 两者均无。
- **设计影响（重大架构修正）**：
  - **否决“由 Hook 子进程直接调用 `ConversationService/CreateConversation`”的直连设计**：Hook 进程既无 LS 端口也无 CSRF 令牌和 `projectId`，无法通过官方路径直接发起 `ConversationService` 请求。
  - **推荐的合规分工架构**：
    - **Hook 层（感知 + 门控 + 注入）**：在 `PostInvocation`（或 `Stop`）中仅依赖 `stdin`（`transcriptPath`、`conversationId`、`artifactDirectoryPath`、`modelName`、`cwd`）与本地状态文件（如写入 `artifactDirectoryPath` 或 `PLUGIN_DATA` / 用户数据目录）完成 token 水位计算与状态机判断，并通过 `injectSteps`（`systemMessage`）向 Agent 注入交接/续建指令；
    - **Agent / `run_command` 层（执行 API 调用）**：由 Agent 在收到注入指令完成交接文档后，通过 `run_command` 执行辅助脚本（该 shell 完整拥有 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN`、`ANTIGRAVITY_PROJECT_ID`），完成 `CreateConversation` 与 `UpdateConversation`（如旋转 pin）。
  - 若插件需持久化跨会话数据且可能以工作区插件形式（非全局安装）部署，代码不能强依赖 `PLUGIN_DATA` 一定存在，必须做好回退路径（如 `PLUGIN_DATA` → `~/.gemini/antigravity/plugin_data/<name>` 或 `artifactDirectoryPath`）。

---

## 4. 验证 4：Orchestrator `CreateConversation` 模型继承粒度（含验证 5A）

### 4.1 实测方法
- 先执行 `agy models` 核对本机官方模型 ID 清单（包含 `gemini-pro-orchestrator`、`gemini-pro-orchestrator-neon`、`gemini-pro-orchestrator-argon`、`gemini-4-carbon-high` 等），并只读查看 `config.json` 中本机配置（`orchestratorModel: MODEL_PLACEHOLDER_M427`、`orchestratorExecutorModel: MODEL_PLACEHOLDER_M535`）。
- 通过 `ConversationService/CreateConversation` 传入 `$ANTIGRAVITY_PROJECT_ID` 与自定义 `tags`，在 `try...finally` 内完成 6 组对照实测，轮询 `GetConversation` 至 `RUN_STATE_IDLE` 后检查 `metadata.tags`、`transcript.jsonl`、`PLANNER_RESPONSE.model`、`input_tokens` 以及工具执行期间是否发生模型切换或出现 Plan mode 标记：
  1. `gemini-pro-orchestrator` + 极简指令 `"请直接输出 OK 两字，不要调用任何工具。"` + `tags=["phase0-probe:orch"]`；
  2. `gemini-4-carbon-high` + 同款极简 OK 指令 + `tags=["phase0-probe:carbon-ok"]`（作为 `input_tokens` 基线对照）；
  3. `gemini-pro-orchestrator` + 系统提示词/工具自检 JSON 指令 + 多标签 `tags=["phase0-probe:orch", "phase0-probe:second"]`；
  4. `gemini-pro-orchestrator-neon` + 同款自检 JSON 指令 + `tags=["phase0-probe:orch-neon"]`；
  5. `gemini-4-carbon-high` + 同款自检 JSON 指令 + `tags=["phase0-probe:carbon"]`；
  6. `gemini-pro-orchestrator` + 单步工具调用 `"请用 run_command 执行 echo ORCH_EXEC_TEST，然后直接回复 DONE。"` + `tags=["phase0-probe:orch-tool"]`（验证工具执行前后的模型是否切换为执行模型）。

### 4.2 原始观测摘要

| 探针用例 | 请求 `model` | `Create` 状态 / 耗时 | `GetConversation` `metadata.tags` | `PLANNER_RESPONSE.model` | `input_tokens` | Plan mode / 协议观测 |
| :--- | :--- | :---: | :--- | :--- | :---: | :--- |
| 1. `orch-ok` | `gemini-pro-orchestrator` | HTTP 200 / `61.4 ms` | `["phase0-probe:orch"]` | `gemini-pro-orchestrator` | `19892` | `transcript.jsonl` 无 `<plan_execute_protocol>`、无 `Plan mode is off` |
| 2. `carbon-ok` | `gemini-4-carbon-high` | HTTP 200 / `78.2 ms` | `["phase0-probe:carbon-ok"]` | `gemini-4-carbon-high` | `19897` | 与 `orch-ok` 仅差 5 tokens（时间戳级差异），证明未注入额外 Plan 协议段 |
| 3. `orch-introspect` | `gemini-pro-orchestrator` | HTTP 200 / `50.9 ms` | `["phase0-probe:orch", "phase0-probe:second"]` | `gemini-pro-orchestrator` | `20018` | 模型自报：`has_plan_execute_protocol: false`、`plan_mode_phrase: null`、`plan_related_tools: []` |
| 4. `orch-neon-introspect` | `gemini-pro-orchestrator-neon` | HTTP 200 / `57.9 ms` | `["phase0-probe:orch-neon"]` | `gemini-pro-orchestrator-neon` | `20023` | 模型自报：`has_plan_execute_protocol: false`、`plan_mode_phrase: null`（仅列技能侧 `render:plan_blueprint`） |
| 5. `carbon-introspect` | `gemini-4-carbon-high` | HTTP 200 / `43.9 ms` | `["phase0-probe:carbon"]` | *(45s 轮询超时，未产出回复即清理)* | — | 创建与 tags 均成功；长思考超时不构成异常 |
| 6. `orch-tool` | `gemini-pro-orchestrator` | HTTP 200 / `38.3 ms` | `["phase0-probe:orch-tool"]` | step 1: `gemini-pro-orchestrator`<br>step 3: `gemini-pro-orchestrator` | step 1: `19898`<br>step 3: `2343 + 17849 cache` | 直接调用 `run_command` 成功输出 `ORCH_EXEC_TEST`；全程未进入 Plan mode、未出现 `Plan mode is off`、未切换至 `gemini-4-carbon-high` |

### 4.3 结论与 Phase 1 / Phase 2 设计影响
- **验证 4 结论**：
  1. `CreateConversation` 原生接受 `model="gemini-pro-orchestrator"` 与 `model="gemini-pro-orchestrator-neon"`（均返回 HTTP 200），并在整个多步执行过程中将 `PLANNER_RESPONSE.model` 保持为对应 Orchestrator 模型 ID，**不会静默降级为 `flash`**。
  2. 但 `CreateConversation` 接口本身不提供 `mode` 参数（对比 `agy --help` 仅 CLI 有 `--mode plan`），新建的 Orchestrator 会话**默认不进入 Plan mode**：系统提示词输入 token 数（`19892`）与普通 `gemini-4-carbon-high`（`19897`）几乎完全一致，不注入 `<plan_execute_protocol>`，不出现 `Plan mode is off`，也不会在执行工具时切换到 `orchestratorExecutorModel`。
- **验证 5A 结论**：
  - `CreateConversation` 传入的 `tags`（包括单标签与多标签数组）在创建返回值与后续 `GetConversation` 返回值的 `metadata.tags` 中均 **100% 原样持久化**。
- **设计影响**：
  - **模型继承**：Phase 1/2 交接续建时可直接将上游推断出的 `gemini-pro-orchestrator` / `gemini-pro-orchestrator-neon` 传给 `CreateConversation(model=...)`，确保计费与底层模型路由不降级；同时应在文档或交接开场提示中知情告知——API 续建会话处于非 Plan 执行态，如需继续使用 UI 的 Plan mode 交互流程，需用户在 UI 手动切换。
  - **标签溯源**：可用 `metadata.tags`（例如 `["handoff:chain:<id>", "handoff:gen:<n>"]`）记录交接血缘，并通过已知 `cid` 调 `GetConversation`（单次 3–28 ms）校验，严禁依赖 `ListConversations` 做标签全库过滤。

---

## 5. 验证 5B：本地 HTTP 沙箱连通性与默认执行环境

### 5.1 实测方法
1. 在当前 `run_command` 环境下，使用 Python `urllib.request` 向 `http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/GetConversation` 连续发起 3 次 `POST` 请求（查询当前会话 `$ANTIGRAVITY_CONVERSATION_ID`），携带 `Content-Type: application/json`、`Connect-Protocol-Version: 1` 与 `x-antigravity-csrf-token` 请求头，记录 HTTP 状态码与单次耗时。
2. 只读检查 `~/.gemini/config/config.json`、`%APPDATA%\Antigravity\User\settings.json` 及当前环境中的 `ANTIGRAVITY_*` 配置项（仅输出非敏感字段）。

### 5.2 原始观测摘要
- **HTTP 连通性与延迟**：
  - LS 主机地址前缀：`localhost`（具体端口随当前 LS 实例动态分配）；
  - 连续 3 次 `GetConversation` 均返回 **HTTP 200**，耗时分别为 **`38.2 ms`、`20.2 ms`、`14.4 ms`**（随后在验证 4 中观测到的 `GetConversation` 延迟为 `2.8–28.0 ms`，`CreateConversation` 为 `38.3–78.2 ms`，`DeleteConversation` 约 `47.3 ms`）。
- **测试基线环境设置**（读取自 `~/.gemini/config/config.json` -> `userSettings`）：
  - `"enableTerminalSandbox": false`
  - `"sandboxEnabledAtV2Migration": false`
  - `"autoExecutionPolicy": "CASCADE_COMMANDS_AUTO_EXECUTION_EAGER"`
  - `"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"`
  - `"nonWorkspaceFileAccessPolicy": "AGENT_SETTING_POLICY_ALLOW"`

### 5.3 结论与 Phase 1 / Phase 2 设计影响
- **结论**：本机当前处于关闭 Terminal Sandbox、自动执行策略为 `EAGER` / `TURBO` 的执行环境，`run_command` 访问本地 `ConversationService` HTTP 接口稳定返回 HTTP 200 且为毫秒级延迟，无任何网络或沙箱拦截。
- **设计影响**：
  - **本机 Phase 1 / Phase 2 开发与验证**：由 Agent 通过 `run_command` 调本地脚本访问 `ConversationService` 路径完全畅通，无需额外绕行。
  - **跨环境健壮性**：`conversations/SKILL.md` 明确提示当启用 Terminal Sandbox 时，请求本地 LS 端口可能返回连接被拒、HTTP 403 或 `"Port ... not allowed for HTTP"`。Phase 1/2 的 HTTP 客户端封装应显式捕获此类错误并给出可定位的错误提示（引导用户在非沙箱通道重跑或检查 `enableTerminalSandbox`），切勿静默吞错。

---

## 6. 清理与零残留审计

| 清理对象 | 数量 / 路径 | 清理验证结果 |
| :--- | :--- | :--- |
| 临时测试会话（验证 4 + 5A） | 6 个（`<probe-cid-1>` .. `<probe-cid-6>`） | 全部 `DeleteConversation` 返回 HTTP 200，二次 `GetConversation` 均返回 **HTTP 404** |
| 临时测试会话（验证 1/2/3） | 5 个（`<probe-cid-7>` .. `<probe-cid-11>`） | 全部 `DeleteConversation` 返回 HTTP 200，二次 `GetConversation` 均返回 **HTTP 404** |
| 工作区临时 `.agents` 目录 | `<workspace>/.agents` | 已删除，`AGENTS_EXISTS=False`，`Get-ChildItem -Force` 确认不存在 |
| 临时探针目录 | `%TEMP%\agy_phase0_hook_*` | 已删除，`TEMP_EXISTS=False`，通配检索返回空 |
| 全局配置目录 | `~/.gemini/config/` | 全程仅只读查询 `config.json` 与 `session-handoff-monitor`，零写入 |

---

## 7. Phase 3 实证增补（V2.2 `Stop` Hook、`PreInvocation` 落盘时序与 `projectId` 发现边界）

> - **实测时间**：2026-12-08
> - **实测环境**：Windows + Antigravity LS (`ANTIGRAVITY_LS_VERSION=hub-2.38.0`) + `agy.exe` (`1.5.25`) + Python 3.12+
> - **隔离与清洁声明**：全程未修改 `~/.gemini/config/` 与项目工作区（仓库内零 `.agents/` 创建）；全部隔离探针运行于 `%TEMP%\agy_phase3_probe_<id>`（CLI 用例剥离父进程 `ANTIGRAVITY_*` 环境变量）；未打印或落盘任何令牌明文；全部 3 个 LS 探针会话与 4 个 CLI 探针会话均已删除并二次核验不存在（`HTTP 404` / `in_list_after_clean=false`），临时目录 100% 清理。

### 7.1 Phase 3 实测结论总览

| 编号 | 验证项 | 定性结论 | 核心观测发现 | 对 Phase 3（V2.2）的关键影响 |
| :--- | :--- | :--- | :--- | :--- |
| **P3-A** | `CreateConversation` `projectId` 与 `.agents/` 发现边界（`hub-2.38.0`） | **已证实（边界）** | 省略 `projectId` 时返回 `metadata.projectId: "outside-of-project"`；传入未注册临时目录 `%TEMP%\agy_phase3_probe_<id>` 虽返回 HTTP 200 并原样写入 `metadata.projectId`，但 **`hook_fired: false`** —— LS 不会把未注册路径挂载为工作区，也不会扫描其 `.agents/hooks.json`（仅扫描已注册工作区或 `~/.gemini/config/`）。 | 黑盒测试保持在 `tempfile.TemporaryDirectory()` 内直接以子进程运行 `hook_entry.py`，严禁在仓库内创建 `.agents/`。 |
| **P3-B** | `Stop` Hook `stdin` 字段契约与 fail-open 语义（`agy.exe 1.5.25`，4 用例 / 5 轮 / 24 事件） | **已证实（PASS）** | 精确包含 **14 个 `stdin` 键**：`artifactDirectoryPath`、`continuationActive`、`conversationId`、`cwd`、`error`、`executionNum`、`fullyIdle`、`hookEventName`、`lastUserInput`、`modelName`、`rootConversationId`、`terminationReason`、`transcriptPath`、`workspacePaths`（不含 `invocationNum`/`initialNumSteps`，包含 `rootConversationId`）。**`{}` + exit 0** 与 **0 字节 stdout + exit 0** 均为 **fail-open**（`rc=0`、`status="SUCCESS"`、零 stderr）。 | 选用 **`Stop` Hook**（而非 `PostInvocation` `force_continue`）承担 Pillar 3 内层防停顿：零逐工具调用开销，支持 `rootConversationId` O(1) 豁免子会话/Swarm，并原生提供 `terminationReason` / `fullyIdle` / `error` / `executionNum`。 |
| **P3-C** | `Stop` Hook 续推（`{"decision":"continue"}`）与 **`continuationActive=false` 平台怪癖** | **已证实（关键怪癖）** | `executionNum` 为 **0 起始**（首次 `Stop` 为 `0`，非文档示例的 `1`）。返回 `{"decision":"continue","reason":"..."}` 会注入 `SYSTEM_MESSAGE`（`source="SYSTEM"`），续跑 `PreInvocation(invocationNum=1, initialNumSteps=3)` → `PLANNER_RESPONSE` → `PostInvocation(inv=1)` → 第 2 次 `Stop`（`PostInvocation` 后 +82 ms）。但第 2 次 `Stop` 中 `executionNum` 已递增为 **`0 -> 1`**，**`continuationActive` 却仍然为 `false`**（与 `hooks.md` §6 不符；受 P3-A 边界限制 `hub-2.38.0` 一致性未实测）。 | **绝不可单独依赖 `continuationActive` 防循环**（否则将触发无限烧 Token 死循环）。强制实施多层防循环门禁：`ctx_state.json` 持久计数（无 `task_ledgers.revision` 推进时 `stall_continue_count < 2`，且 `strict=True` 写盘失败立即退回 `{}`）、独立 `executionNum < 2`（无进度）与 `executionNum < 4` 单轮硬顶、单代总上限 `<= 8`，以及 `executionNum is None and continuationActive is True` 拦截。 |
| **P3-D** | `PreInvocation` 日志落盘时序（首轮与 `-r` 续轮） | **已证实（PASS）** | 首轮与第 2 轮（`-r <cid>`）触发 `PreInvocation(inv=0)` 时，新 `USER_INPUT` 均已落盘（`marker_in_transcript=true`），且 `stdin.lastUserInput` 同步携带剥离包装后的用户提示词。另观测到 CLI `1.5.25` 的 `stdin.transcriptPath` 指向 `transcript_full.jsonl`（区别于 `hub-2.38.0` 的 `transcript.jsonl`）。 | `detect_pending_user_turn(...)` 以磁盘 `entries` 为主、仅在严格落盘滞后条件下回退 `stdin.lastUserInput`（`entries` 为空，或 `invocationNum == 0` 且 `max_entry_step < initialNumSteps - 1` 且尾部非 `SYSTEM_MESSAGE`），避免尾窗与后台唤醒误报。 |
| **P3-E** | `PostInvocation` `force_continue` 与 `Stop` Hook 对比 | **已证实（权衡）** | 在 `PostInvocation(inv=0)` 返回 `{"terminationBehavior":"force_continue","injectSteps":[{"systemMessage":...}]}` 可续跑 1 轮（`SYSTEM_MESSAGE`，`source="SYSTEM_SDK"`），但会抑制当轮 `Stop`（最终 `Stop` 的 `executionNum` 仍为 `0`），且无法获知 `terminationReason`、`fullyIdle`、`error`、`executionNum`。 | 进一步印证 `Stop` Hook 是更安全的防停顿挂载点：仅在执行循环真正结束时触发，并可原生否决 `USER_CANCELED`、`ERROR`、`MAX_INVOCATIONS` 与 `fullyIdle != true`。 |

### 7.2 Phase 3 探针矩阵与观测摘要（`agy.exe 1.5.25`）

| 用例 | 被测事件 | Hook 输出 | 实测观测结果 |
| :--- | :--- | :--- | :--- |
| 用例 1（`STOP_EMPTY_OBJ`） | `Stop` | `{}` + exit `0` | 正常结束（`rc=0`、`status="SUCCESS"`、零 stderr），确认 fail-open |
| 用例 2（`STOP_EMPTY_RAW`） | `Stop` | 0 字节 stdout + exit `0` | 正常结束（`rc=0`、`status="SUCCESS"`、零 stderr），确认 fail-open |
| 用例 3（`STOP_CONTINUE_ONCE`） | `Stop` | 第 1 次 `Stop`：`{"decision":"continue","reason":"..."}`；第 2 次 `Stop`：`{}` | 第 1 次 `Stop` 收到 `executionNum=0, continuationActive=false, terminationReason="NO_TOOL_CALL", fullyIdle=true, error=""`；注入 step 2 `SYSTEM_MESSAGE` 并续跑 `PreInvocation(inv=1, initSteps=3)` → `PLANNER_RESPONSE` → `PostInvocation(inv=1)` → 第 2 次 `Stop`（+82 ms），观测到 **`executionNum=1` 但 `continuationActive=false`** |
| 用例 4（`POST_FORCE_CONTINUE`） | `PostInvocation` | `inv=0`：`{"terminationBehavior":"force_continue","injectSteps":[...]}` | 经 `SYSTEM_SDK` 续跑 1 轮；抑制了 `inv=0` 的 `Stop`（最终 `Stop` 中 `executionNum` 仍为 `0`），缺少 `terminationReason` / `fullyIdle` 字段 |
| 第 2 轮续跑（`-r <cid>`） | `PreInvocation` | `{}` + exit `0` | `PreInvocation(inv=0, initSteps=3)` 已看到全部 3 行日志（含 `[2: USER_INPUT(USER_EXPLICIT, DONE)]` 落盘），`stdin.lastUserInput` 同步包含第 2 轮正文 |

### 7.3 Phase 3 清理与零残留审计

| 清理对象 | 数量 / 路径 | 清理验证结果 |
| :--- | :--- | :--- |
| 临时 LS 探针会话（P3-A） | 3 个（`<probe-p3-ls-1>` .. `<probe-p3-ls-3>`） | 全部 `DeleteConversation` 返回 HTTP 200，二次 `GetConversation` 均返回 **HTTP 404** |
| 临时 CLI 探针会话（P3-B..E） | 4 个（`<probe-p3-cli-1>` .. `<probe-p3-cli-4>`） | 经 `agy.exe conversations clean -y` 清除（`rc=0`、`in_list_after_clean=false`），残留 CLI brain 目录已删除（`EXISTS=False`） |
| 临时探针目录 | `%TEMP%\agy_phase3_probe_*` | 已删除（`TEMP_DIR_EXISTS=False`、`REMAINING_PROBES=0`） |
| 工作区 `.agents` 与全局 `~/.gemini/config/` | `<workspace>/.agents`、`~/.gemini/config/` | 全程未创建 / 未修改（`WS_AGENTS=False`） |
