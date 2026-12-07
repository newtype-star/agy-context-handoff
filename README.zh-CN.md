# AGY Context Handoff (`agy-context-handoff` + `session-handoff-monitor`)

[English](./README.md) | **简体中文**

[![CI](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/newtype-star/agy-context-handoff/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+ Stdlib Only](https://img.shields.io/badge/Python-3.10%2B%20Stdlib%20Only-green.svg)](#快速安装)

> Dual-layer context lifecycle management, transactional zero-focus-steal session rollover, and on-demand multi-generation transcript search for **Google Antigravity** — pure Python 3 standard library, zero external dependencies.

面向 **Google Antigravity** 的双层上下文交接与跨代会话续接方案：通过**内层语义断点免抢鼠键自动换窗（C-Lite 插件）+ 外层零 Token 后台兜底（V2.1 哨兵）+ SQLite WAL 三阶段 CAS 租约锁 + 跨代原始日志按需检索**，在不破坏前缀缓存（Prompt Cache）的前提下，让长程开发任务稳定跨越多代上下文窗口。

---

## 核心特性

- **双事件 fail-open 轻量插件（`agy-context-handoff`）**：
  - 仅注册 `PreInvocation` 与 `PostInvocation`（零 `PreToolUse`、零 `SessionStart`，彻底规避 `{}` fail-closed 误拦截）；
  - 子代理/Swarm Worker（`rootConversationId != conversationId`）、监控会话（`monitor_role.flag`）以及 `< 200 KB` 日常短对话直接短路退出；
  - 离散两档预算提醒（每代正常至多注入两次），遇到活跃 Swarm 或 Orchestrator 只读规划轮（`in_plan_mode`）时先收敛清理，不输出矛盾指令。
- **免抢鼠键事务型换窗（`agy_new_context.py`）**：
  - 经 `run_command` 走本地 `ConversationService` HTTP API 完成续建、模型保真、置顶切换，不动物理鼠标键盘、锁屏可用；
  - 自动校验中英文六项交接文档、写入统一 `handoff_schema: "2.1"` YAML 元数据、完整祖先清单以及 4,000 字符封顶的结构化运行锚点（永久保留 Gen-0 初始目标与近期实质约束）；
  - 提交后 `PostInvocation` 自动终止旧循环并在旧会话末尾渲染可点击的新会话跳转卡片 `[标题](conversation://<new_cid>)`；人工回到旧会话发新消息时自动标为 `revisited` 放行只读追问并默认阻止误分叉（需显式 `--allow-branch`）。
- **三阶段 CAS 租约锁与外层零 Token 兜底（`session-handoff-monitor` V2.1）**：
  - 内外层共享单库 `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite`（WAL 模式、`BEGIN IMMEDIATE` 原子锁：`preparing (60s + PID)` -> `created` -> `committed`），彻底消除并发双开与崩溃重复建窗；
  - 外层每 30 秒零 Token 轮询：感知内层换窗自动避让与 `SLOT_ADOPT` 传递追平；遇到 Terminal Sandbox 拦截、模型拖延或 429/硬配额异常时自动兜底恢复。
- **跨代原始日志按需回查（`search_lineage.py`）**：
  - 零常驻进程，直接流式检索整条血缘链所有祖先的合并日志 `transcript_full.jsonl`（天然支持 `<3` 字中文与正则，不依赖按 100 KiB 切分的 `chunks/*.jsonl`），支持按步号精确回读并按字符预算截断。
- **默认英文 + 简体中文可选（`en` / `zh-CN`）**：
  - 公开版本开箱默认英文（`"en"`）；支持通过 `thresholds.json`、环境变量 `AGY_CTX_LANG` 或 CLI `--lang` 零改代码切换简体中文（`"zh-CN"`）。
- **纯 Python 3 标准库**：零 `pip install` 依赖、零外部二进制依赖。

---

## 架构总览

```mermaid
flowchart TB
    subgraph Inner["内层 · agy-context-handoff 插件（语义断点主动换窗）"]
        H1["PreInvocation Hook: 短路豁免 + T1/T2 离散提醒 + 回访分流"]
        CLI["agy_new_context.py: 硬门禁 -> 六项校验 -> CreateConversation -> 置顶"]
        H2["PostInvocation Hook: 见 handed_off.lock 停旧循环 + 渲染跳转卡"]
        H1 --> CLI --> H2
    end

    subgraph Shared["共享状态总线（纯标准库 SQLite WAL）"]
        DB["lineage.sqlite: 谱系表 + 3 阶段 CAS 租约锁"]
        DOC["handoffs/root/genN.md: YAML 2.1 + 祖先链 + 结构化根锚点"]
        SRCH["search_lineage.py: 按需流式回查全量祖先 transcript_full.jsonl"]
        DOC --> SRCH
    end

    subgraph Outer["外层 · session-handoff-monitor V2.1（零 Token 后台兜底）"]
        SENT["sentinel.py: 每 30s 轮询 · 锁避让 · 兜底触发 · 硬强注"]
        ADOPT["SLOT_ADOPT: 感知内层提交自动追平新代 CID"]
        HELP["handoff_helper.py: 兜底 /handoff · 429/配额恢复 · 监控自续命"]
        SENT --> ADOPT --> HELP
    end

    CLI <--> DB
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

如需通宵无人值守监控、多会话统一监管、429 异常自愈与 450k/512k 兜底：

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

### 跨代原始日志检索与精确回读

```bash
# 沿交接文档 YAML 祖先链跨代搜索关键词（支持正则与 <3 字中文）
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py search \
  --doc "~/.gemini/antigravity/handoffs/<root_lineage_id>/gen1.md" \
  --query "关键报错" --max-hits 20

# 按步号闭区间精确回读原始输入、工具调用与输出（默认剥离 thinking）
python -X utf8 ~/.gemini/config/plugins/agy-context-handoff/scripts/search_lineage.py read \
  --cid "<target_cid>" --start 12 --end 18 --max-chars 12000
```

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
├── agy-context-handoff/               # 内层 C-Lite 插件（复制到 ~/.gemini/config/plugins/）
│   ├── plugin.json                    # 官方白名单字段插件清单
│   ├── hooks.json                     # 双事件 Hook（仅 PreInvocation + PostInvocation）
│   ├── README.md / README.zh-CN.md    # 插件说明（英文默认 + 简体中文）
│   ├── hooks/hook_entry.py            # fail-open 感知、提醒与回访分流入口
│   ├── scripts/
│   │   ├── _common.py                 # 共享核心（与外层技能严格 SHA-256 同步）
│   │   ├── lineage_db.py              # SQLite WAL 血缘表与 3 阶段 CAS 租约锁
│   │   ├── agy_new_context.py         # 事务型内层换窗器 CLI
│   │   └── search_lineage.py          # 跨代原始日志流式检索与按步精读 CLI
│   └── skills/context-handoff/SKILL.md
├── session-handoff-monitor/           # 外层 V2.1 零 Token 监控技能（复制到 ~/.gemini/config/skills/）
│   ├── SKILL.md
│   ├── config/models.json             # 可扩展 UI 模型名 <-> API ID 映射表
│   └── scripts/
│       ├── _common.py
│       ├── lineage_db.py
│       ├── sentinel.py                # 零 Token 后台轮询哨兵
│       └── handoff_helper.py          # 状态管理、模板渲染、锚点组装与续建 CLI
├── docs/
│   ├── phase0_verification_report.md        # Antigravity 运行时边界实测报告（英文默认）
│   └── phase0_verification_report.zh-CN.md  # Antigravity 运行时边界实测报告（简体中文）
├── tests/
│   ├── test_phase1_suite.py           # Phase 1 外层与共享核心隔离测试套件
│   └── test_phase2_suite.py           # Phase 2 插件、Hook、跨代检索与合规测试套件
└── .github/workflows/ci.yml           # Windows + Ubuntu 双平台自动 CI
```

---

## 已知平台边界与维护说明

1. **Hook 冷启动开销**：Windows 下每轮模型调用会同步执行两次 Python Hook（`PreInvocation` + `PostInvocation`，合计约 `160–300 ms`/轮）。
2. **Orchestrator 续建粒度**：API `CreateConversation` 会保留 `gemini-pro-orchestrator*` 模型 ID，但接口无 `mode` 参数，新建会话默认以非 Plan 执行态启动；如强依赖 UI 的 Plan-Execute 审批流，请在续篇 UI 中手动开启 Plan mode。
3. **Terminal Sandbox 优雅降级**：若本机开启了确定性拦截本地回环端口的 Terminal Sandbox，`agy_new_context.py` 会标记 `sandbox_blocked=true` 并平滑交由外层监控兜底（绝不申请 `BypassSandbox`）。
4. **共享核心同步**：`config/models.json`、`scripts/_common.py`、`scripts/lineage_db.py` 在 `agy-context-handoff/` 与 `session-handoff-monitor/` 中保持 100% 字节一致，修改时请同步两端并通过测试套件的 SHA-256 校验。

---

## 运行隔离测试

全部测试均在 `tempfile.TemporaryDirectory()` 与进程内 Mock `ConversationService` 中运行，不触碰真实会话或配置目录：

```bash
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase1_suite.py
PYTHONDONTWRITEBYTECODE=1 python -X utf8 -B -W error::ResourceWarning tests/test_phase2_suite.py
```

如需在本机对某条真实本地会话额外运行只读冒烟检查，可显式设置环境变量 `AGY_SMOKE_TEST_CID=<conversation_id>`。

---

## License

[MIT](./LICENSE)
