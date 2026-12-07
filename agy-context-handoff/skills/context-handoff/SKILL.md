---
name: context-handoff
description: >-
  Write a complete 6-section handoff document, trigger transactional context
  rollover via agy_new_context.py at 350k/420k semantic breakpoints (default 512k window, customizable via thresholds.json; or on
  explicit user request), and search/read multi-generation ancestor transcripts
  on demand via search_lineage.py. Use when approaching context limits,
  executing proactive handoffs, or recovering exact historical details from
  previous generations in the same session lineage.
---

# Context Handoff (C-Lite Inner Layer)

本技能配合 `agy-context-handoff` 插件的双事件 Hook（`PreInvocation` / `PostInvocation`）工作，负责在语义断点由 Agent 主动完成免抢鼠键的事务型换窗，并在续篇会话中按需回查跨代原始日志。

## 1. 脚本位置与双层协同

本插件内的两个核心 CLI 均位于同插件 `scripts/` 目录（相对本文件为 `../../scripts/`；触发正式提醒时 `PreInvocation` Hook 也会在系统消息中注入精确绝对路径）：

- 事务型换窗器：`scripts/agy_new_context.py`
- 跨代日志检索与精读器：`scripts/search_lineage.py`

> **平台约束（Phase 0 验证 3）**：Antigravity Hook 子进程仅继承 `ANTIGRAVITY_CONVERSATION_ID`，不继承 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与 `ANTIGRAVITY_PROJECT_ID`。因此换窗动作必须由 Agent 通过 `run_command` 调用 `agy_new_context.py` 执行，而不是在 Hook 内直连 API。

本插件与外层兜底监控（`session-handoff-monitor`，默认 450k，支持通过 `thresholds.json` 自定义大窗口）共享同一份 SQLite 数据库（默认 `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite`）和 3 阶段 CAS 租约锁：
- 内层成功换窗后，写入 `handed_off.lock` 并由 `PostInvocation` 立即 `terminate` 结束旧会话，同时通过 `metadata.user_markdown` 渲染可点击的新会话跳转卡片 `[<title>](conversation://<new_cid>)`，外层监控自动传递接管新代会话，不会双开；
- 若本机启用了 Terminal Sandbox 确定性拦截本地 HTTP（HTTP 403 / `ConnectionRefused` / 缺 LS 凭据），`agy_new_context.py` 会写入 `sandbox_blocked=true` 并以 `rc=0` 返回 `{"degraded_to_outer": true}`。**此时严禁申请 `BypassSandbox`**，直接继续完成任务，后续由外层监控兜底；若仅为单次瞬时超时不会锁死 `sandbox_blocked`，可稍后重试。

## 2. 何时换窗与前置门控

| 水位 / 触发条件 | 动作要求 |
| :--- | :--- |
| `< 220k` tokens | 默认被 `agy_new_context.py` 门控拒绝（避免过早换窗损耗前缀缓存）。仅当用户明确要求立即换窗时，才传 `--force-manual`。 |
| `350k` tokens（默认 T1 软建议，可通过 `thresholds.json` 调整） | 仅在**刚完成独立阶段且预计剩余工作量仍大**时主动换窗；若约 50k 内可自然收尾，直接做完不换窗。 |
| `420k` tokens（默认 T2 强收尾，可通过 `thresholds.json` 调整） | **仅收尾当前原子步骤**（不再新开阶段），先取消活跃 `schedule` 定时任务，再写交接文档并立即调用 `agy_new_context.py`（逾期由外层监控接管）。 |

换窗前必须满足全部门控条件（不满足时脚本返回 `rc=2`）：
1. **无活跃 Swarm / 子代理**：严禁带着未 `kill` 的 Swarm Worker 或仍在运行的 `invoke_subagent` 换窗。处于活跃 Swarm 期间，Hook 只会下发“先收束、合入并 `kill` 全部 Worker”的前置收敛警示（不给立即换窗命令）；待全部清理完毕后，下一轮才会放出正式换窗命令。
2. **不在 Orchestrator 只读规划轮（`in_plan_mode`）**：若当前处于规划轮，先完成最小规划并调用 `exit_plan_mode` 进入执行轮，随后再写交接文档并换窗。
3. **无未清理的旧代定时任务**：如有当前会话创建的 `schedule` 后台定时任务，先用 `manage_task` 取消，避免旧会话频繁被唤醒。
4. **自治运行、绝不早停或弹窗询问**：T1/T2 属于自治运行决策，**严禁调用 `ask_question` 向用户询问是否换窗，也严禁因收到预算提醒直接向用户结轮停工**。
5. **已回访（`revisited`）旧代默认禁分叉**：此前已交接并因人工回访解除锁的旧代会话，默认禁止再次执行内层换窗（脚本返回 `rc=2` / `revisited_session_branch_forbidden`，避免并发分叉改写同一工作区）；仅在用户明确要求从旧代另开分支时，才显式传入 `--allow-branch`。

## 3. 编写符合全局六项规范的交接文档

建议写入 Hook 提示的规范路径 `<handoffs_dir>/<root_lineage_id>/gen<N>.md`（默认 `~/.gemini/antigravity/handoffs/<root_lineage_id>/gen<N>.md`）。若写入其他路径，`agy_new_context.py` 会保留原件并自动归档一份副本到规范路径，同时幂等注入统一格式 YAML 元数据头（`handoff_schema: "2.1"`、`lineage_id`、`from_cid`、`generation`、`search_cli_path` 与完整 `ancestors` 列表）。

交接文档必须完整覆盖以下 **6 项**（用清晰的 `1.`–`6.` 或 `## 1.`–`## 6.` 标题分段，宁可长也要完整，其余内容从简）：

1. **遇到的困难或问题，以及如何处理或解决**
2. **提出、尝试或搁置的方案、选项、思路，以及原因**
3. **用户要求、决定、同意、排除的事项，以及确立的偏好、约束、边界**（准确原样记录）
4. **当前进展：已覆盖、已定、已完成的内容**
5. **未决、未解决、已承诺或预期接下来发生的事项**
6. **难以重建的具体细节**：名称、数字、日期、确切措辞、路径、链接或引用，原样保留

> **校验宽松度**：编写时仍须以完整 6 项为标准；为避免高水位下因局部章节合并误拒，内层换窗器在命中 **`>= 4/6` 节** 时放行并在返回 JSON 的 `warnings` 中提示缺失章节，**`< 4` 节**仍拒绝（`rc=2`）。

如需定制新会话开场指令，可二选一：
- 在交接文档末尾用独立行标记包裹：
  ```markdown
  <!-- HANDOFF_PROMPT_BEGIN -->
  <续篇开场指令>
  <!-- HANDOFF_PROMPT_END -->
  ```
- 或将开场提示写入独立文本文件并通过 `--prompt-file` 传入。

## 4. 执行事务型换窗 (`agy_new_context.py`)

写完交接文档后，通过 `run_command` 执行：

```powershell
python -X utf8 "<PLUGIN_ROOT>\scripts\agy_new_context.py" --doc "<HANDOFF_MD_PATH>"
```

常用可选参数：
- `--voice-mode daytime|silent`：显式指定续篇的白天语音 / 夜间静音条款（单用插件且处于夜间静音模式时务必传入 `--voice-mode silent`）
- `--title "<自定义标题>"`：覆盖自动生成的续篇标题
- `--prompt-file "<opening_prompt.txt>"`：指定独立开场提示词文件
- `--model "<api_model_id>"` / `--ui-model "<UI 模型显示名>"`：显式覆盖续建模型
- `--force-manual`：用户主动要求在低于 220k 水位时强制换窗
- `--allow-branch`：仅在用户明确要求从已回访（`revisited`）旧代另开分支换窗时显式放行
- `--no-pin-switch`：创建续篇但不切换置顶状态

脚本成功提交后会写入 `handed_off.lock`，同轮 `PostInvocation` Hook 会渲染可点击跳转卡片 `[<title>](conversation://<new_cid>)` 并立即 `terminate` 结束旧会话循环，无需再向用户输出额外告别语。

## 5. 在续篇中按需回查跨代原始日志 (`search_lineage.py`)

交接文档保留结构化状态与关键锚点；当你需要核实前几代中的确切报错堆栈、命令输出、被省略的代码或原始措辞时，使用交接文档 YAML 头中的 `search_cli_path`（即 `scripts/search_lineage.py`）检索与精读，**不要盲猜历史细节**。

### 5.1 跨代搜索 (`search`)

直接流式扫描血缘链上所有祖先的 `transcript_full.jsonl`（天然支持 `<3` 字中文如 `"锁"`/`"交接"` 与正则，且绝不依赖可能损坏的 `chunks/` 索引），并自动为 `GENERIC` 工具结果步恢复 `tool_name`。支持通过 `--doc`（直接读交接文档 YAML 祖先链）或 `--cid`（查 SQLite 血缘）两种方式定位血缘：

```powershell
# 方式 A：直接传入交接文档路径（推荐，与开场提示词示例一致）
python -X utf8 "<SEARCH_CLI_PATH>" search --doc "<HANDOFF_MD_PATH>" --query "<关键词>" --max-hits 20

# 方式 B：传入当前或祖先会话 ID 查询 SQLite 血缘
python -X utf8 "<SEARCH_CLI_PATH>" search --cid "$env:ANTIGRAVITY_CONVERSATION_ID" --query "<关键词>" --max-hits 20
```

可选过滤参数：
- `--regex`：将 `--query` 作为正则表达式匹配
- `--case-sensitive`：区分大小写
- `--types USER_INPUT,PLANNER_RESPONSE,GENERIC`：按步骤类型过滤
- `--max-hits <N>`：限制返回命中条数

### 5.2 按步号精确回读 (`read`)

根据 `search` 返回的 `cid` 与 `step_index`，读取指定步号闭区间 `[start, end]` 的原始记录：

```powershell
python -X utf8 "<SEARCH_CLI_PATH>" read --cid "<TARGET_CID>" --start 12 --end 18 --max-chars 12000
```

- 默认剥离内部 `thinking` 字段以节省上下文；仅在确需核查思考过程时追加 `--include-thinking`。
- `--max-chars` 同时计入 `content`、`error` 与 `tool_calls` JSON 体积，超出预算时按步安全截断并标注 `"truncated": true`，可缩小 `--start`/`--end` 区间分段读取。

## 6. 关键硬边界与维护须知

### 6.1 内层免语音边界与语音条款继承
- 内层自发换窗全程走本地 `ConversationService` HTTP API，**不占用物理键鼠、不需要用户亲自操作**。
- **无论白天还是夜间，严禁在换窗前后调用 `voice-call.ps1`**。
- 续篇 `<VOICE_CLAUSE>` 优先级：**显式 `--voice-mode`（或 `AGY_CTX_VOICE_MODE`） > 文档/开场提示词已明示的静音或白天条款 > `lineage.sqlite` 本代/活跃监控条款 > 默认 `"白天照常语音提醒"`**。脚本绝不会用默认白天条款反向覆盖单用插件时写下的夜间静音声明。

### 6.2 Orchestrator 续建粒度说明（Phase 0 验证 4）
- `ConversationService/CreateConversation` 原生接受 `gemini-pro-orchestrator`、`gemini-pro-orchestrator-neon`、`gemini-pro-orchestrator-argon` 等模型 ID，并在续建会话中忠实保留该 Orchestrator 模型身份（不会静默降级为 `flash`）。
- 但 `CreateConversation` API 目前不提供 `mode` 参数，因此**API 续建的新会话默认处于非 Plan 执行态**（不会自动注入 `<plan_execute_protocol>`）。
- 换窗器会将该限制同时写入新会话开场提示与 `handed_off.lock`（经旧会话 `PostInvocation` 跳转卡片向用户展示）。若下游任务强依赖 UI 的 Plan-Execute 双阶段审批流，仍需用户在续篇 UI 中手动开启 Plan mode。

### 6.3 共享核心代码同步提醒
本插件下的 `config/models.json`、`scripts/_common.py` 与 `scripts/lineage_db.py` 与外层 `session-handoff-monitor` 共享同一套实现；维护修改任意共享文件时，务必同步更新两端副本并校验 SHA-256 一致，防止内外层锁契约或模型表发生漂移。
