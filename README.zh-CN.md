# AGY Context Handoff (`agy-context-handoff` + `session-handoff-monitor`)

[English](./README.md) | **简体中文**

[![CI](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+ Stdlib Only](https://img.shields.io/badge/Python-3.10%2B%20Stdlib%20Only-green.svg)](#快速安装)

> Dual-layer context lifecycle management, cross-generation Task Ledgers, bounded anti-stall supervision, breakpoint idempotency, transactional zero-focus-steal session rollover, and on-demand multi-generation handoff & transcript search for **Google Antigravity** — pure Python 3 standard library, zero external dependencies.

面向 **Google Antigravity** 的双层上下文交接与跨代会话续接方案：通过**内层三事件 fail-open 插件（`agy-context-handoff` C-Lite V2.2）+ 外层零 Token 后台哨兵（`session-handoff-monitor` V2.2）+ SQLite WAL 血缘、任务台账与三阶段 CAS 租约锁 + 跨代交接文档、原始日志与子会话按需检索（`search_lineage.py` V2.3）**，在不破坏前缀缓存（Prompt Cache）、不遗漏未回复提问、不中途停顿、不重复写入副作用且不抢占鼠键的前提下，让长程开发任务稳定跨越多代上下文窗口。

---

## 核心特性

- **三事件 fail-open 轻量插件（`agy-context-handoff` V2.2）**：
  - 仅注册 `PreInvocation`、`PostInvocation` 与 `Stop`（零 `PreToolUse`、零 `PostToolUse`、零 `SessionStart`，彻底规避 `PreToolUse` `{}` fail-closed 误拦截）；
  - 子代理/Swarm Worker（`rootConversationId != conversationId`）、监控会话（`monitor_role.flag`）以及 `< 200 KB` 日常短对话直接短路退出；无任务台账会话的 `Stop` 直接短路返回 `{}`，**零建库、零写 `ctx_state.json`**；
  - 离散两档预算提醒（每代正常至多注入两次），遇到活跃 Swarm 或 Orchestrator 只读规划轮（`in_plan_mode`）时先收敛清理，不输出矛盾指令。
- **未回复用户问题与最新意图连续性（V2.2 支柱 1）**：
  - 当 T1/T2 提醒触发且检测到用户最新提问、暂停/纠偏或未响应指令时，`PreInvocation` 自动追加 **优先回应 / 问题保留提醒**；
  - 换窗时（`agy_new_context.py` 与 `handoff_helper.py build-prompt` 共用 `detect_pending_user_turn`）自动忽略换窗杂务轮，将 `[P0 待优先响应的用户最新消息 — 请最先处理]`（`<= 1,100` 字符，35%/65% 首尾截断保住长报错后的真实提问）**置顶于 `opening_prompt` 之上**，确保续篇第一时间先回答用户。
- **外置机器可读任务台账与 DoD（V2.2 支柱 2）**：
  - 在 `lineage.sqlite` 中通过 `task_ledgers` 表持久化 `goal`、`execution_mode`（`autonomous | awaiting_user | paused | completed`）、单调 `revision`（`--expected-revision` 乐观锁 + 防空刷）、`items`、`acceptance_criteria`、`idempotency_checks`、`breakpoint` 与 `stall_state`，并通过 `.task_ledger.json.lock` 串行原子镜像至 `<handoffs_dir>/<root_lineage_id>/task_ledger.json`；
  - 内层 `scripts/task_ledger.py` 与外层 `handoff_helper.py ledger` 共享同一套语义（`init` / `update` / `show` / `verify` / `reset-stall`）；
  - 内置**完成门禁**（存在未完成非跳过项时拒绝 `--mode completed`，除非显式 `--force-complete`）与**权威 `execution_mode` 执行契约调和**，杜绝手写提示词误停自治任务或越权破坏 `awaiting_user`/`paused`。
- **内外双层有界防停顿监管（V2.2 支柱 3）**：
  - **内层 `Stop` Hook**：7 道 fail-open 门禁在自治台账仍有可执行项且过早停轮时有界续推，并针对实测捕获的 `continuationActive=false` 平台怪癖实施多层防循环上限（无 `revision` 推进最多续推 `2` 次 + `strict=True` 原子写盘 `ctx_state.json`，单轮 `executionNum < 4`，单代 `<= 8`）；
  - **外层 `sentinel.py` `TASK_STALLED_IDLE`**：按 `90s -> 180s -> 300s` 退避最多续推 3 次（台账 `revision` 推进或新人工 `USER_INPUT` 自动清零，绝不被 `[stall-nudge:...]` 重置），配合 `handoff_helper.py prepare-stall-nudge` 下发恢复指令；
  - 双层均严格否决 `USER_CANCELED`、后台 `run_command`/`schedule` 等待（`fullyIdle != true` / `has_pending_background_task`）、手动 `/handoff`、`ask_question`、Orchestrator `in_plan_mode`、活跃 Swarm/子代理、终端/配额报错与活跃交接锁。
- **跨代断点幂等核验与 Step-0 写前检查（V2.2 支柱 4）**：
  - 换窗自动采集只读且兼容 Windows UTF-8/中文文件名的 Git 断点指纹（`GIT_OPTIONAL_LOCKS=0`、`-c core.quotePath=false`、仅保留 `cwd_basename`、`<= 10` 条脏路径 + `dirty_count`，零密钥与个人路径；外层 `build-prompt` 默认跨项目 CWD 安全），注入跨 Shell 可移植的 `[Step-0 写前幂等核验]`（`task_ledger.py verify --root-lineage-id "<root_lineage_id>"`），并按优先级预算生成 `<= 4,000` 字符的 `RUNTIME_ANCHOR`（彻底杜绝 Gen-2->Gen-3 指令泄漏）。
- **免抢鼠键事务型换窗与三阶段 CAS 租约锁**：
  - `agy_new_context.py` 经 `run_command` 调本地 `ConversationService` HTTP API 完成续建、模型保真、置顶切换与六项交接文档归档（`handoff_schema: "2.1"` + 祖先链），锁屏可用；提交后 `PostInvocation` 停旧循环并经 `metadata.user_markdown` 渲染跳转卡 `[标题](conversation://<new_cid>)`（绝不用 `errorMessage`）；
  - 共享 `lineage.sqlite`（`preparing (60s + PID)` -> `created` -> `committed`）协同内外层完成 `SLOT_ADOPT` 传递追平、锁避让、429 退避与周硬配额区分以及旧代回访/防误分叉保护。
- **跨代交接文档与原始日志按需回查（`search_lineage.py` V2.3）**：
  - 零常驻进程：支持联合检索祖先 `gen*.md` 交接文档章节与合并日志 `transcript_full.jsonl`（`--scope all|docs|transcripts`，物理路径经 `path.resolve()` 自动去重，绝不读取按 100 KiB 切分且非行对齐的 `chunks/*.jsonl`），默认按 **`recent-first`（最新代与最新步优先）** 排序，支持 `--oldest-first`、`--gen <spec>` 代数过滤（如 `3`、`18-23`、`1,3`）与 `--offset <N>` 分页；
  - 空格分隔的多词查询默认按**单步 / 单章节 `AND` 逻辑**匹配，同时支持 `--exact` 连续字面子串匹配（与 `--regex` 互斥）以及 `<3` 字短中文检索；
  - `search` 与 `read` 默认自动剪枝 **UI `Revert` 废弃分支与悬空高步号尾部**（保留并行工具批次中的乱序 `SYSTEM_MESSAGE` 与 `tool_name` 对齐关系），传入 `--include-reverted` 可查看被回退覆盖的历史内容；
  - 支持通过 `--include-children` 与 `--worker <filter>` 按需联查祖先 **Swarm Worker**（`.system_generated/swarm/members.json`，含已收尾清理的 `killed: true` Worker）及 **`invoke_subagent` 子会话**日志，返回的 `cid` 可直接传给 `search_lineage.py read --cid <child_cid>` 精确回读。
- **默认英文 + 简体中文可选（`en` / `zh-CN`）**：
  - 公开版本开箱默认英文（`"en"`）；支持通过 `thresholds.json`、环境变量 `AGY_CTX_LANG` 或 CLI `--lang` 零改代码切换简体中文（`"zh-CN"`）。
- **纯 Python 3 标准库**：零 `pip install` 依赖、零外部二进制依赖。

---

## 架构总览

```mermaid
flowchart TB
    subgraph Inner["内层 · agy-context-handoff 插件 V2.2"]
        H1["PreInvocation Hook: 豁免短路 + T1/T2 + 优先回应 + 回访分流"]
        CLI["agy_new_context.py 与 task_ledger.py: 门禁 -> P0/契约/断点 -> CreateConversation"]
        H2["PostInvocation Hook: 见 handed_off.lock 停旧循环 + 渲染跳转卡"]
        H3["Stop Hook: 7 道门禁有界防停顿 + USER_CANCELED/后台任务否决"]
        H1 --> CLI --> H2
        H2 --> H3
    end

    subgraph Shared["共享状态总线（纯标准库 SQLite WAL）"]
        DB["lineage.sqlite: 谱系表 + 3 阶段 CAS 租约锁 + task_ledgers"]
        DOC["handoffs/root/: genN.md + task_ledger.json + <=4000 字符运行锚点"]
        SRCH["search_lineage.py V2.3: 按需检索祖先 genN.md、transcript_full.jsonl 与子会话日志"]
        DOC --> SRCH
    end

    subgraph Outer["外层 · session-handoff-monitor V2.2（零 Token）"]
        SENT["sentinel.py: 每 30s 轮询 · 锁避让 · 450k/512k 兜底 · TASK_STALLED_IDLE"]
        ADOPT["SLOT_ADOPT: 感知内层提交自动追平新代 CID"]
        HELP["handoff_helper.py: prepare-handoff · prepare-stall-nudge · ledger · build-prompt · spawn"]
        SENT --> ADOPT --> HELP
    end

    CLI <--> DB
    H3 <--> DB
    CLI --> DOC
    DB <--> SENT
    DB --> ADOPT
    DOC <--> HELP
```

---

## 默认上下文阈值（开箱适配标准 512K 窗口）

水位统一取最新一条 `PLANNER_RESPONSE` 的 `input_tokens + cache_read_tokens`。默认参数面向标准 **512K** Antigravity 上下文窗口（基于 1,406 份真实会话与 40,378 次调用的缓存命中与自然收尾统计校准）：

| 阶段 / 门限 | 512K 默认值 | 环境变量 / 配置键 | 说明 |
| :--- | :---: | :--- | :--- |
| **Hook 体积短路** | **`200 KB`** | `AGY_CTX_MIN_BYTES` / `min_bytes` | 日志小于 200 KB 时 `PreInvocation` 直接跳过 |
| **主动换窗下限** | **`220k`** | `AGY_CTX_MIN_FLOOR` / `min_floor` | 防止低水位早切损毁高缓存（`--force-manual` 可绕过） |
| **内层 T1 软建议** | **`350k`** (68%) | `AGY_CTX_TIER1` / `tier1` | 避开中程自然收尾任务；阶段完成且余量大时主动换窗 |
| **内层 T2 强收尾** | **`420k`** (82%) | `AGY_CTX_TIER2` / `tier2` | 不再新开阶段，收尾当前一步即写交接文档换窗（留 30k 缓冲） |
| **外层兜底触发** | **`450k`** (88%) | `AGY_CTX_OUTER_THRESHOLD` / `outer_threshold` | 内层未切走时外层接管 `/handoff`；监控自身也在此自续命 |
| **外层硬强制注入** | **`512k`** (100%) | `AGY_CTX_OUTER_FORCE_THRESHOLD` / `outer_force_inject_threshold` | 排队未消费且超限时可重试强制注入（最多 3 次） |
| **小窗口自动缩放** | `0.68 / 0.82` | `AGY_CTX_EFFECTIVE_LIMIT` / `effective_limit` | 有效窗口小于基准上限时（如 200k 模型），T1/T2 自动按比例下调 |

---

## 语言切换与大窗口自定义配置（`thresholds.json`）

**无需修改任何源码**，只需在 `~/.gemini/config/plugin-data/agy-context-handoff/thresholds.json` 写入 JSON 即可同时控制运行时语言与上下文阈值：

### 运行时语言解析优先级

1. CLI 参数：`--lang zh-CN` 或 `--lang en`（`zh` / `zh-cn` / `zh_cn` / `zh-hans` / `cn` 均自动归一化为 `zh-CN`）
2. 环境变量：`AGY_CTX_LANG=zh-CN`（或 `en`）
3. 配置文件：`thresholds.json` 中的 `"lang": "zh-CN"`
4. 内置默认：`"en"`

### 示例：切换简体中文 + 786K 大窗口（如关闭原生自动压缩）

阈值优先级为 `AGY_CTX_*` 环境变量 > `thresholds.json` > 内置 512K 默认值：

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

若仅需使用 512K 默认阈值并开启简体中文提示词，只需在 `thresholds.json` 中写入 `{"lang": "zh-CN"}` 即可。

---

## 快速安装

依赖要求：**Python 3.10+**（纯标准库，无需安装任何第三方包）。

### 1. 安装内层插件 `agy-context-handoff`（核心推荐）

将仓库内的 `agy-context-handoff/` 复制到 Antigravity 全局插件目录（排除 `__pycache__`）：

**Windows (PowerShell):**
```powershell
Copy-Item -Recurse -Force ".\agy-context-handoff" "$env:USERPROFILE\.gemini\config\plugins\agy-context-handoff"
```

**macOS / Linux:**
```bash
mkdir -p ~/.gemini/config/plugins
cp -R ./agy-context-handoff ~/.gemini/config/plugins/agy-context-handoff
```

安装后无需重启 Antigravity，可在对话或 Customizations 页面点击 `customization://agy-context-handoff` 实时启停（**请勿手动修改 `~/.gemini/config/config.json`**）。

### 2. 安装外层零 Token 监控技能 `session-handoff-monitor`（可选兜底）

如需通宵无人值守监控、多会话统一监管、`TASK_STALLED_IDLE` 防停顿恢复、429 异常自愈与 450k/512k 兜底：

**Windows (PowerShell):**
```powershell
Copy-Item -Recurse -Force ".\session-handoff-monitor" "$env:USERPROFILE\.gemini\config\skills\session-handoff-monitor"
```

**macOS / Linux:**
```bash
mkdir -p ~/.gemini/config/skills
cp -R ./session-handoff-monitor ~/.gemini/config/skills/session-handoff-monitor
```

---

## 常用 CLI 示例

### 跨代任务台账与只读 Step-0 核验

```bash
# 为当前会话血缘初始化任务台账
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py init \
  --goal "完成迁移升级" --mode autonomous \
  --item "T1:实现核心模块" --item "T2:运行测试套件" --capture-breakpoint

# 带乐观锁版本号更新条目状态与验证证据
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py update \
  --expected-revision 1 --set-status T1=done --evidence "T1=全部测试通过"

# 换窗后执行只读 Step-0 断点漂移与幂等核验
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/task_ledger.py verify \
  --root-lineage-id "<root_lineage_id>"

# 从外层监控 CLI 按槽位查看同一份任务台账
python -X utf8 ~/.gemini/config/skills/session-handoff-monitor/scripts/handoff_helper.py ledger show \
  --state "<monitor-state.json>" --slot "<slot_name>" --format markdown
```

### 跨代交接文档、原始日志检索与精确回读（`search_lineage.py` V2.3）

```bash
# 默认按 recent-first 联合搜索祖先 gen*.md 与 transcript_full.jsonl（空格多词执行单步/单节 AND 匹配）
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "关键报错 lineage_db" --max-hits 20

# 按代数范围过滤、分页，或仅在交接文档中做连续字面子串匹配
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "三阶段 CAS 租约锁" --exact --scope docs --gen 1-3 --max-hits 10 --offset 0

# 按需联查祖先 Swarm Worker（含已收尾的 killed Worker）与 invoke_subagent 子会话日志
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --cid "<target_cid>" --query "断言失败" --include-children --worker "verifier"

# 按步号闭区间回读主会话或子会话原始记录（默认自动剪枝 UI Revert 废弃分支并剥离 thinking）
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<child_cid>" --start 12 --end 18 --max-chars 12000
```

| 子命令 | 参数 | 默认值 | 说明 |
| :--- | :--- | :---: | :--- |
| `search` | `--oldest-first` | `recent-first` | 改为按最旧代与最早步优先排序 |
| `search` | `--gen <spec>` | *(全部祖先)* | 按代数过滤扫描目标（支持单代 `3`、区间 `18-23` 或列表 `1,3,5-7`） |
| `search` | `--offset <N>` | `0` | 分页跳过前 `N` 条排序后命中项（配合 `--max-hits` 使用） |
| `search` | `--scope <mode>` | `all` | 检索范围：`all`（交接文档 + 日志）、`docs`（仅 `gen*.md`）或 `transcripts`（仅日志） |
| `search` | `--handoffs-dir <dir>` | `ANTIGRAVITY_HANDOFFS_DIR` | 指定交接文档归档根目录 |
| `search` | `--exact` | `false` | 要求连续字面子串完全匹配（与 `--regex` 互斥；默认对空格分隔多词做单步/单章节 `AND` 匹配） |
| `search` | `--include-children` | `false` | 一并扫描祖先 Swarm Worker 与 `invoke_subagent` 子会话日志 |
| `search` | `--worker <filter>` | *(无)* | 自动开启子会话检索，且仅返回匹配该 Worker 名称或 `<child_cid>` 的命中项 |
| `search` / `read` | `--include-reverted` | `false` | 保留 UI `Revert` 覆盖的废弃分支与悬空高步号尾部，不做自动剪枝 |

### 手动触发事务型换窗

```bash
# 低于 220k 如确需手动换窗，可显式加 --force-manual；可传 --lang zh-CN 输出中文续篇提示
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/agy_new_context.py \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" --force-manual --lang zh-CN
```

---

## 目录结构

```text
.
├── README.md                          # 英文主文档（默认）
├── README.zh-CN.md                    # 简体中文文档
├── agy-context-handoff/               # 内层 C-Lite V2.2 插件（复制到 ~/.gemini/config/plugins/）
│   ├── plugin.json                    # 官方白名单字段插件清单
│   ├── hooks.json                     # 三事件 Hook（仅 PreInvocation + PostInvocation + Stop）
│   ├── README.md / README.zh-CN.md    # 插件说明（英文默认 + 简体中文）
│   ├── hooks/hook_entry.py            # fail-open 预算提醒、优先回应、跳转卡、回访与 Stop 防停顿入口
│   ├── scripts/
│   │   ├── _common.py                 # 共享核心（与外层技能严格 SHA-256 同步）
│   │   ├── lineage_db.py              # SQLite WAL 血缘表、task_ledgers 与 3 阶段 CAS 租约锁
│   │   ├── agy_new_context.py         # 事务型内层换窗器 CLI
│   │   ├── task_ledger.py             # 跨代任务台账与只读 Step-0 核验 CLI
│   │   └── search_lineage.py          # V2.3 跨代交接文档/日志/子会话检索与 Revert 剪枝精读 CLI
│   └── skills/context-handoff/SKILL.md
├── session-handoff-monitor/           # 外层 V2.2 零 Token 监控技能（复制到 ~/.gemini/config/skills/）
│   ├── SKILL.md
│   ├── config/models.json             # 可扩展 UI 模型名 <-> API ID 映射表
│   └── scripts/
│       ├── _common.py
│       ├── lineage_db.py
│       ├── sentinel.py                # 零 Token 后台轮询哨兵（含 TASK_STALLED_IDLE）
│       └── handoff_helper.py          # 状态、模板、防停顿、台账、锚点组装与续建 CLI
├── docs/
│   ├── phase0_verification_report.md        # Phase 0 + Phase 3 平台边界实测报告（英文默认）
│   └── phase0_verification_report.zh-CN.md  # Phase 0 + Phase 3 平台边界实测报告（简体中文）
├── tests/
│   ├── test_phase1_suite.py           # Phase 1 外层与共享核心隔离测试套件
│   ├── test_phase2_suite.py           # Phase 2 插件、Hook、跨代检索与合规测试套件
│   └── test_phase3_suite.py           # Phase 3 意图连续性、任务台账、防停顿与断点核验测试套件
└── .github/workflows/ci.yml           # Windows + Ubuntu 双平台自动 CI（Phase 1 / 2 / 3）
```

---

## 已知平台边界与维护说明

1. **Hook 冷启动开销**：Windows 下每轮模型调用会同步执行两次 Python Hook（`PreInvocation` + `PostInvocation`，合计约 `160–300 ms`/轮）；`Stop` 仅在整轮执行循环结束时触发一次（零逐工具开销，且无台账会话立即短路）。
2. **`Stop` Hook `continuationActive=false` 怪癖**：在 `agy.exe 1.5.25` 隔离实测中确认 `Stop` 对 `{}` 与 0 字节输出均 fail-open、`executionNum` 从 `0` 起始，且续跑后第 2 次 `Stop` 中 `continuationActive` 仍保持 `false`。`hook_entry.py` 采用 `ctx_state.json` 持久计数 + `executionNum` + 单代上限多层防循环（详见 [docs/phase0_verification_report.zh-CN.md](./docs/phase0_verification_report.zh-CN.md) §7）。
3. **Orchestrator 续建粒度**：API `CreateConversation` 会保留 `gemini-pro-orchestrator*` 模型 ID，但接口无 `mode` 参数，新建会话默认以非 Plan 执行态启动；如强依赖 UI 的 Plan-Execute 审批流，请在续篇 UI 中手动开启 Plan mode。
4. **Terminal Sandbox 优雅降级**：若本机开启了确定性拦截本地回环端口的 Terminal Sandbox，`agy_new_context.py` 会标记 `sandbox_blocked=true` 并平滑交由外层监控兜底（绝不申请 `BypassSandbox`）。
5. **共享核心同步**：`config/models.json`、`scripts/_common.py`、`scripts/lineage_db.py` 在 `agy-context-handoff/` 与 `session-handoff-monitor/` 中保持 100% 字节一致，修改时请同步两端并通过测试套件的 SHA-256 校验。

---

## 运行隔离测试

全部测试均在 `tempfile.TemporaryDirectory()` 与进程内 Mock `ConversationService` 中运行，不触碰真实会话或配置目录：

```bash
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase1_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase2_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase3_suite.py
```

如需在本机对某条真实本地会话额外运行只读冒烟检查，可显式设置环境变量 `AGY_SMOKE_TEST_CID=<conversation_id>`。

---

## License

[MIT](./LICENSE)
