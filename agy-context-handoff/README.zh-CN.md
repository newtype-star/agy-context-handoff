# AGY Context Handoff (C-Lite · V2.2)

[English](./README.md) | **简体中文**

`agy-context-handoff` 是面向 Antigravity 的轻量级上下文预算感知、跨代任务台账、有界防停顿与事务型换窗插件（C-Lite 内层），与外层 450k 监控（`session-handoff-monitor`）通过同一份 SQLite 血缘/台账库（`lineage.sqlite`）与 3 阶段 CAS 租约锁无缝协同。

## 核心能力与设计原则

- **三事件 fail-open Hook（仅 `PreInvocation` + `PostInvocation` + `Stop`）**：
  - 绝不注册 `PreToolUse`（规避 Phase 0 验证 1 证实的 `{}` fail-closed 误拦截风险）、`PostToolUse` 与 `SessionStart`；
  - 顶层严格 fail-open：任何异常、畸形输入或文件锁冲突均静默输出 `{}`、零 stderr、退出码 `0`；
  - 对监控会话（`monitor_role.flag`）、Swarm Worker / `invoke_subagent` 子会话（`rootConversationId != conversationId`）以及 `< 200 KB` 短会话尽早短路退出；
  - 对未启用任务台账的普通会话，`Stop` 立即短路返回 `{}`，**零 SQLite 建库、零 `ctx_state.json` 写盘**。
- **未回复用户问题与最新意图连续性（支柱 1）**：
  - 当 T1/T2 触发且检测到用户最新提问、暂停/纠偏或未响应指令（含防落盘滞后的 `stdin.lastUserInput` 门控回退）时，`PreInvocation` 自动追加 **优先回应 / 问题保留提醒**；
  - 换窗器（`agy_new_context.py`）自动忽略换窗杂务轮（`agy_new_context.py`、`handoff_helper.py`、`task_ledger.py`、`gen<N>.md` 与 `manage_task(kill)`），将 `[P0 待优先响应的用户最新消息 — 请最先处理]`（`<= 1,100` 字符，采用 35%/65% 首尾截断保住长报错后的真实提问）**置顶于 `opening_prompt` 之上**。
- **外置机器可读任务台账与 DoD（支柱 2）**：
  - 在 `lineage.sqlite` 新增 `task_ledgers` 表（按 `root_lineage_id` 索引，WAL + `BEGIN IMMEDIATE` + 乐观锁 `--expected-revision` + 防无变更空刷），并通过 `.task_ledger.json.lock` 串行原子镜像至 `<handoffs_dir>/<root_lineage_id>/task_ledger.json`；
  - 通过 `scripts/task_ledger.py`（`init` / `update` / `show` / `verify` / `reset-stall`）管理目标、条目状态、验收标准与幂等核验项；
  - 内置**完成门禁**（存在未完成非跳过项时拒绝 `--mode completed`，除非显式 `--force-complete`）与**权威 `execution_mode` 执行契约调和**（`[权威执行契约 · mode=<mode>]`），防止手写交接提示词反向拖停自治任务或越权破坏 `awaiting_user`/`paused`。
- **有界防循环 `Stop` Hook 防停顿（支柱 3）**：
  - 当 `execution_mode == "autonomous"` 且仍有可执行项的会话在无报错空闲停轮（`terminationReason == "NO_TOOL_CALL"`、`fullyIdle == True`、`error == ""`）时，经 7 道 fail-open 门禁校验后返回有界 `{"decision": "continue", "reason": "..."}`；
  - 针对 `agy.exe 1.5.25` 实测捕获的 `continuationActive=false` 平台怪癖（详见实证报告 §7），强制实施多层防循环上限：无 `task_ledgers.revision` 推进时最多续推 **`2`** 次（`strict=True` 原子写盘 `ctx_state.json`，写失败立即退回 `{}`）、单轮 `executionNum < 4` 硬顶、单代总数 `<= 8`；
  - 严格否决 `USER_CANCELED` 与 `fullyIdle != true`（自治台账激活时落盘 `ctx_state.json` 供外层共享否决信号）、`ctx >= tier2`、手动 `/handoff` / `[handoff-req:]`、终端/配额报错、`ask_question`、Orchestrator `in_plan_mode`、活跃 Swarm、子会话/监控与锁/回访会话。
- **离散有界预算提醒（默认 512k 窗口：350k T1 / 420k T2；支持通过 `thresholds.json` 自定义大窗口与语言）**：
  - 正常状态下每代至多提醒两次（T1 软建议、T2 强收尾），避免破坏前缀缓存；
  - 活跃 Swarm 与 Orchestrator 只读规划轮（`in_plan_mode`）阻塞警示与正式换窗命令严格分离；
  - 明确要求自治换窗（严禁调 `ask_question` 询问是否换窗），且内层本地 API 换窗白天/夜间均严禁调用 `voice-call.ps1`。
- **断点幂等核验与事务型换窗（支柱 4）**：
  - `scripts/agy_new_context.py` 通过只读且兼容 Windows UTF-8/中文文件名的 `_common.collect_breakpoint_fingerprint`（`GIT_OPTIONAL_LOCKS=0`、`-c core.quotePath=false`、仅记录 `cwd_basename`、`<= 10` 条脏路径 + `dirty_count`，零密钥与个人路径；可选 `--cwd`）记录断点指纹，注入跨 Shell 可移植的 `[Step-0 写前幂等核验]`（`task_ledger.py verify --root-lineage-id "<root_lineage_id>"`），并按优先级预算生成 `<= 4,000` 字符的 `RUNTIME_ANCHOR`（再提取时跳过 Gen-2+ `step 0` 机器续篇提示，彻底消除旧指令串代污染）；
  - 校验中英文六项交接文档（`>= 4/6` 节放行并提示 `warnings`，`< 4` 节拒绝）、写入统一 YAML（`handoff_schema: "2.1"` + `task_ledger_path` / `execution_mode` + `ancestors`）、执行 3 阶段 CAS 锁、`CreateConversation`、置顶轮换与 `handed_off.lock` 提交；
  - 提交后由 `PostInvocation` 终止旧循环并通过 `metadata.user_markdown` 渲染 `[<title>](conversation://<new_cid>)` 跳转卡片（绝不用 `errorMessage`）；人工回访旧会话自动标记 `revisited` 放行只读追问并默认阻止误分叉（需 `--allow-branch`）。
- **长程跨代血缘按需检索（`scripts/search_lineage.py` · V2.3）**：
  - 支持联合检索祖先 `gen*.md` 交接文档章节与 `transcript_full.jsonl` 日志流（`--scope all|docs|transcripts`，经 `path.resolve()` 全局去重；可选 `--handoffs-dir`；绝不读取非行对齐的 `chunks/`），默认按 **`recent-first`（最新代与最新步优先）** 排序，支持 `--oldest-first`、`--gen <spec>` 代数过滤（如 `3`、`18-23`、`1,3`）与 `--offset <N>` 分页；
  - 空格分隔多词默认执行**单步 / 单章节 `AND` 匹配**，另支持 `--exact` 连续字面子串匹配（与 `--regex` 互斥）；
  - `search` 与 `read` 默认自动剪枝 **UI `Revert` 废弃分支与悬空高步号尾部**（保留并行工具批次内乱序 `SYSTEM_MESSAGE` 及 `tool_name` 对齐），传入 `--include-reverted` 可查看被回退的历史步骤；
  - 支持通过 `--include-children` 与 `--worker <filter>` 按需检索祖先 **Swarm Worker**（`.system_generated/swarm/members.json`，含已收尾的 `killed: true` Worker）与 **`invoke_subagent` 子会话**日志，返回的 `<child_cid>` 可直接传给 `search_lineage.py read --cid <child_cid>` 精读。

## 插件目录拓扑

```text
agy-context-handoff/
├── plugin.json                        # 插件清单（仅含官方合法顶层字段）
├── hooks.json                         # 三事件 Hook 配置（PreInvocation / PostInvocation / Stop）
├── README.md                          # 英文主说明文档（默认，不会被 Agent 自动加载）
├── README.zh-CN.md                    # 本文档（简体中文说明）
├── assets/
│   └── logo.svg                       # 128x128 透明边距高对比度图标
├── config/
│   └── models.json                    # UI 显示名 <-> API 模型 ID 双向映射表（与外层监控共享）
├── hooks/
│   └── hook_entry.py                  # fail-open 三事件 Hook 入口（预算提醒、跳转卡、回访分流与 Stop 防停顿）
├── scripts/
│   ├── _common.py                     # 共享核心：双语 i18n、模型推断、P0 意图检测、执行契约、Git 断点与锚点预算
│   ├── lineage_db.py                  # SQLite WAL 血缘库、task_ledgers 台账表与 3 阶段 CAS 租约锁
│   ├── agy_new_context.py             # 事务型内层换窗 CLI
│   ├── task_ledger.py                 # 跨代任务台账与只读 Step-0 核验 CLI
│   └── search_lineage.py              # V2.3 跨代交接文档/日志/子会话检索与 Revert 剪枝回读 CLI
└── skills/
    └── context-handoff/
        └── SKILL.md                   # 按需加载的内层交接、任务台账与跨代检索指南
```

## 安装位置与启用

将整个 `agy-context-handoff/` 目录复制到 Antigravity 全局插件目录（**复制前请排除各目录下的 `__pycache__/*.pyc` 缓存文件**）：

- **通用路径**：`~/.gemini/config/plugins/agy-context-handoff/`
- **Windows 示例**：`C:\Users\<用户名>\.gemini\config\plugins\agy-context-handoff\`

安装后 Antigravity 会自动发现该插件，技能与三事件 Hook 无需重启即可在下一轮对话中生效。

## 一键开关与无损回退

- **启用 / 禁用 / 卸载**：在 Antigravity 对话或 Customizations 页面点击 **[agy-context-handoff](customization://agy-context-handoff)** 即可一键实时切换（热生效，无需重启）。
- **配置安全提示**：切勿手动编辑 `~/.gemini/config/config.json`，以免跳过热加载或覆盖并发写入的权限配置。
- **无损回退**：禁用或移除本插件后，外层 450k 监控（`session-handoff-monitor`）仍可完全独立运行；已归档的交接文档、`task_ledger.json` 镜像与 `lineage.sqlite` 记录保留完好，不会影响任何既有会话。

## 安装前须知与已知局限

在决定安装到全局插件目录前，请知晓以下 5 项真实运行特征与维护边界：

1. **Windows 同步 Hook 冷启动开销**：`hooks.json` 在 Windows 下通过 `cmd /c python -X utf8 hooks/hook_entry.py` 同步执行。每轮模型调用会冷启动 `PreInvocation` + `PostInvocation` 两次 Python 进程（合计约 `160–300 ms`）；`Stop` 仅在整轮执行循环结束时触发一次（零逐工具开销，且无台账会话立即短路）。
2. **全局生效、暂无单项目开关**：安装到 `~/.gemini/config/plugins/` 后，对本机全部工作区的所有顶层会话全局生效。运行时默认注入英文提醒，可通过 `thresholds.json`（`"lang": "zh-CN"`）或 `AGY_CTX_LANG=zh-CN` 切换简体中文；目前仅支持通过 `[agy-context-handoff](customization://agy-context-handoff)` 全局启停，暂无工作区级 opt-out 文件。
3. **未专项训练模型的遵从度需实测观察**：当前 Gemini / Claude / Orchestrator 模型均未针对本交接协议做专项后训练，上线初期建议在真实 350k+ 长会话中观察其断点判断与台账更新稳定性。
4. **配置目录明文持久化 Gen-0 根锚点与台账**：执行内层换窗或初始化任务台账会在 `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` 及 `task_ledger.json` 中明文落盘 Gen-0 原始请求文本（`root_anchor_text`）、项目 ID、交接路径与台账状态。
5. **共享核心多副本防漂移**：`config/models.json`、`scripts/_common.py` 与 `scripts/lineage_db.py` 同时存在于本插件与外层 `session-handoff-monitor` 技能目录中。日后修改任意共享文件时，务必同步更新两端并校验 SHA-256 字节一致，避免锁契约或模型表漂移。

## 跨代血缘检索与精确回读（`search_lineage.py` V2.3）

```bash
# 默认按 recent-first 联合检索祖先 gen*.md 与 transcript_full.jsonl（空格多词按单步/单章节 AND 匹配）
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "关键报错 lineage_db" --gen 1-3 --max-hits 20 --offset 0

# 按需检索祖先 Swarm Worker / invoke_subagent 子会话日志，并直接用返回的 child_cid 精确回读
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --cid "<target_cid>" --query "断言失败" --include-children --worker "verifier"

python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<child_cid>" --start 12 --end 18 --max-chars 12000
```

| 子命令 | 参数 | 默认值 | 说明 |
| :--- | :--- | :---: | :--- |
| `search` | `--oldest-first` | `recent-first` | 改为最旧代与最早步优先排序（`ancestors_scanned` 始终保持代数升序） |
| `search` | `--gen <spec>` | *(全部祖先)* | 按代数过滤目标祖先（单代 `3`、区间 `18-23` 或列表 `1,3,5-7`） |
| `search` | `--offset <N>` | `0` | 在排序后的总命中集上跳过前 `N` 条用于分页（配合 `--max-hits <N>`） |
| `search` | `--scope <mode>` | `all` | 检索范围：`all`（交接文档 + 日志）、`docs`（仅 `HANDOFF_DOC` 章节）或 `transcripts`（仅日志） |
| `search` | `--handoffs-dir <dir>` | `ANTIGRAVITY_HANDOFFS_DIR` | 指定交接文档 `gen*.md` 归档根目录 |
| `search` | `--exact` | `false` | 连续字面子串匹配（与 `--regex` 互斥；默认对空格分隔多词执行单步/单章节 `AND` 匹配） |
| `search` | `--include-children` | `false` | 一并扫描祖先 Swarm Worker（`members.json`，含 `killed: true`）及 `invoke_subagent` 子会话日志 |
| `search` | `--worker <filter>` | *(无)* | 自动开启 `--include-children`，且仅返回匹配该 Worker 名称或 `<child_cid>` 的子会话命中项 |
| `search` / `read` | `--include-reverted` | `false` | 保留默认被自动剪枝的 UI `Revert` 废弃分支与悬空高步号尾部 |

## 阈值与语言配置（`thresholds.json` 与环境变量覆盖项）

开箱默认使用 **英文（`"en"`）** 与标准 **512k 上下文窗口**（内层 `350k / 420k`，外层 `450k / 512k`）。如需切换简体中文或自定义大窗口（例如关闭了原生自动压缩且窗口为 `786k`），无需修改插件源码，直接在 `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` 写入 JSON 即可同时对内层 Hook 与外层哨兵生效（优先级：CLI `--lang` > `AGY_CTX_*` 环境变量 > `thresholds.json` > 内置默认值）：

```json
{
  "lang": "zh-CN",
  "effective_limit": 786000,
  "tier1": 450000,
  "tier2": 512000,
  "min_floor": 220000,
  "min_bytes": 200000,
  "outer_threshold": 560000,
  "outer_force_inject_threshold": 640000
}
```

全部环境变量覆盖项（缺省使用 `thresholds.json` 或 512k / 英文默认值）：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `AGY_CTX_LANG` | `en` | 运行时提示词/输出语言（`en` 或 `zh-CN`；`zh` / `zh-cn` / `zh_cn` / `zh-hans` / `cn` 自动归一化为 `zh-CN`） |
| `AGY_CTX_EFFECTIVE_LIMIT` | `512000` | 有效上下文上限（tokens）；当小于基准上限时，T1/T2 自动按 `0.68` / `0.82` 比例向下缩放 |
| `AGY_CTX_TIER1` | `350000` | T1 软建议阈值（tokens） |
| `AGY_CTX_TIER2` | `420000` | T2 强收尾阈值（tokens） |
| `AGY_CTX_OUTER_THRESHOLD` | `450000` | 外层哨兵兜底阈值（tokens） |
| `AGY_CTX_OUTER_FORCE_THRESHOLD` | `512000` | 外层哨兵硬强注阈值（tokens） |
| `AGY_CTX_MIN_BYTES` | `200000` | `PreInvocation` 对 `transcript.jsonl` 的体积短路下限（字节） |
| `AGY_CTX_MIN_FLOOR` | `220000` | `agy_new_context.py` 主动换窗最小水位下限（保护前缀缓存；可用 `--force-manual` 跳过） |
| `AGY_CTX_VOICE_MODE` | *(空)* | 可选 `daytime` / `silent`；显式覆盖单用插件时的续篇语音条款 |
| `ANTIGRAVITY_THRESHOLDS_FILE` | `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` | 可选自定义阈值配置文件路径（默认位于 `ANTIGRAVITY_LINEAGE_DB` 同目录） |
| `ANTIGRAVITY_LINEAGE_DB` | `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` | 共享血缘、任务台账与 CAS 锁 SQLite 路径（故意忽略 `PLUGIN_DATA`，确保与外层监控共用单库） |
| `ANTIGRAVITY_HANDOFFS_DIR` | `~/.gemini/antigravity/handoffs` | 规范交接文档与 `task_ledger.json` 归档根目录（`<root_lineage_id>/gen<N>.md`） |
| `ANTIGRAVITY_BRAIN_ROOT` | `~/.gemini/antigravity/brain` | Antigravity 会话日志与 `scratch/` 根目录 |

## 已知平台边界（Phase 0 与 Phase 3 实证）

1. **Hook 环境变量边界**：Hook 子进程不继承 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与 `ANTIGRAVITY_PROJECT_ID`，因此换窗必须由 Agent 通过 `run_command` 调用 `scripts/agy_new_context.py`。
2. **Terminal Sandbox 降级**：若运行环境开启了确定性拦截本地回环端口的 Terminal Sandbox（HTTP 403 / `ConnectionRefused` / 缺凭据），`agy_new_context.py` 会记录 `sandbox_blocked=true` 并以 `rc=0` 优雅退回外层兜底监控（默认 450k；严禁申请 `BypassSandbox`）；单次瞬时超时不会永久锁死内层换窗。
3. **Orchestrator 续建粒度**：通过 `CreateConversation` 续建 Orchestrator 会话可 100% 保留 `gemini-pro-orchestrator*` 模型 ID，但 API 无 `mode` 参数，新建会话默认处于非 Plan 执行态；换窗器会在新会话开场提示与旧会话结束跳转卡片中双端提醒，如需继续使用 UI 的 Plan mode 交互审批流，请在续篇 UI 中手动切换。
4. **`Stop` Hook `continuationActive` 怪癖**：在 `agy.exe 1.5.25` 隔离探针中实测证实 `Stop` 对 `{}` 与 0 字节输出均 fail-open、`executionNum` 从 `0` 起始，且返回 `{"decision":"continue"}` 续跑后第 2 次 `Stop`（`executionNum=1`）中 `continuationActive` 仍为 `false`。因此 `hook_entry.py` 采用 `ctx_state.json` 持久计数 + `executionNum` + 单代上限多层防循环（详见 `docs/phase0_verification_report.zh-CN.md` §7）。

## 零外部依赖声明

本插件全部脚本（`hook_entry.py`、`_common.py`、`lineage_db.py`、`agy_new_context.py`、`task_ledger.py`、`search_lineage.py`）均基于 **纯 Python 3 标准库**（含内置 `sqlite3`、`urllib`、`json`、`pathlib`、`re` 等）编写：
- 零第三方 Python 包依赖，无需 `pip install`；
- 零外部二进制工具或远程网络服务依赖（只读 `git` 断点采集在无 `git` 环境下自动优雅降级）；
- 所有图标与文档资源均为本地纯文本/SVG，无任何外链。
