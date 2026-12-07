# AGY Context Handoff (C-Lite)

[English](./README.md) | **简体中文**

`agy-context-handoff` 是面向 Antigravity 的轻量级上下文预算感知与事务型换窗插件（C-Lite 内层），与外层 450k 监控（`session-handoff-monitor`）通过同一份 SQLite 血缘库与 3 阶段 CAS 租约锁无缝协同。

## 核心能力与设计原则

- **双事件 fail-open Hook（仅 `PreInvocation` + `PostInvocation`）**：
  - 绝不注册 `PreToolUse`（规避 Phase 0 验证 1 证实的 `{}` fail-closed 误拦截风险）与 `SessionStart`；
  - 顶层严格 fail-open：任何异常、畸形输入或文件锁冲突均静默输出 `{}`、零 stderr、退出码 `0`；
  - 对监控会话（`monitor_role.flag`）、Swarm Worker / `invoke_subagent` 子会话以及小于 `200 KB` 的轻量会话不注入任何内容、不扫大文件，尽早短路退出。
- **离散有界预算提醒（默认 512k 窗口：350k T1 / 420k T2；支持通过 `thresholds.json` 自定义大窗口与语言）**：
  - 正常状态下每代至多提醒两次（T1 软建议、T2 强收尾），避免每轮注入破坏前缀缓存；
  - 将活跃 Swarm 与 Orchestrator 只读规划轮（`in_plan_mode`）阻塞警示与正式换窗命令严格分离：阻塞期间仅输出前置收敛指令，不附加矛盾的立即换窗命令；待 Swarm 全部 `kill` 或 `exit_plan_mode` 完成后，下一轮自动补发一次正式换窗命令；
  - 明确要求自治执行（严禁调用 `ask_question` 询问是否换窗或提前结轮停工），且内层本地 API 换窗白天/夜间均严禁调用 `voice-call.ps1`。
- **事务型免抢鼠键换窗 + 跨代原始日志检索**：
  - 由 Agent 在语义断点通过 `run_command` 调用 `scripts/agy_new_context.py` 完成交接文档校验（同时兼容中英文六项交接规范，命中 `>= 4/6` 节放行并在返回 JSON `warnings` 中提示缺失章节，`< 4` 节拒绝）、规范归档、统一 YAML 元数据（`handoff_schema: "2.1"`）与祖先链注入、3 阶段 CAS 锁、`CreateConversation` 续建、置顶轮换与 `handed_off.lock` 提交；
  - 换窗提交后由 `PostInvocation` 立即 `terminate` 旧会话循环，同时通过 `metadata.user_markdown` 渲染可点击的新会话跳转卡片 `[<title>](conversation://<new_cid>)`（Orchestrator 续建时一并展示非 Plan mode 提示，绝不使用 `errorMessage`）；
  - 若旧会话再遇后台/定时唤醒，`PreInvocation` 自动静默拦截并展示跳转卡片；若用户手动回到旧会话发新消息，自动标记 DB 为 `revisited`、解锁放行，允许纯只读追问直接回答，仅在准备修改工作区文件前向用户确认；已回访（`revisited`）旧代默认禁止再次内层换窗以防并发分叉，仅在显式传入 `--allow-branch` 时才允许新开分支；
  - 续篇可通过 `scripts/search_lineage.py` 直接检索祖先 `transcript_full.jsonl` 并按步号精确回读（天然支持 `<3` 字中文与正则，计入 `tool_calls` 字符预算，绝不依赖损坏的 `chunks/`）。

## 插件目录拓扑

```text
agy-context-handoff/
├── plugin.json                        # 插件清单（仅含官方合法顶层字段）
├── hooks.json                         # 双事件 Hook 配置（PreInvocation / PostInvocation）
├── README.md                          # 英文主说明文档（默认，不会被 Agent 自动加载）
├── README.zh-CN.md                    # 本文档（简体中文说明）
├── assets/
│   └── logo.svg                       # 128x128 透明边距高对比度图标
├── config/
│   └── models.json                    # UI 显示名 <-> API 模型 ID 双向映射表（与外层监控共享）
├── hooks/
│   └── hook_entry.py                  # fail-open 双事件 Hook 入口
├── scripts/
│   ├── _common.py                     # 共享核心工具、双语 i18n、模型推断、锚点提取与 Swarm 检查
│   ├── lineage_db.py                  # SQLite WAL 血缘库与 3 阶段 CAS 租约锁
│   ├── agy_new_context.py             # 事务型内层换窗 CLI
│   └── search_lineage.py              # 跨代原始日志搜索与按步回读 CLI
└── skills/
    └── context-handoff/
        └── SKILL.md                   # 按需加载的内层交接与跨代检索指南
```

## 安装位置与启用

将整个 `agy-context-handoff/` 目录复制到 Antigravity 全局插件目录（**复制前请排除各目录下的 `__pycache__/*.pyc` 缓存文件**）：

- **通用路径**：`~/.gemini/config/plugins/agy-context-handoff/`
- **Windows 示例**：`C:\Users\<用户名>\.gemini\config\plugins\agy-context-handoff\`

安装后 Antigravity 会自动发现该插件，技能与双事件 Hook 无需重启即可在下一轮对话中生效。

## 一键开关与无损回退

- **启用 / 禁用 / 卸载**：在 Antigravity 对话或 Customizations 页面点击 **[agy-context-handoff](customization://agy-context-handoff)** 即可一键实时切换（热生效，无需重启）。
- **配置安全提示**：切勿手动编辑 `~/.gemini/config/config.json`，以免跳过热加载或覆盖并发写入的权限配置。
- **无损回退**：禁用或移除本插件后，外层 450k 监控（`session-handoff-monitor`）仍可完全独立运行；已归档的交接文档与 `lineage.sqlite` 血缘记录保留完好，不会影响任何既有会话。

## 安装前须知与已知局限

在决定安装到全局插件目录前，请知晓以下 5 项真实运行特征与维护边界：

1. **Windows 同步 Hook 冷启动开销**：`hooks.json` 在 Windows 下通过 `cmd /c python -X utf8 hooks/hook_entry.py` 同步执行。即便命中子代理豁免或 `<200 KB` 体积短路，每轮模型调用仍会冷启动 `PreInvocation` + `PostInvocation` 两次 Python 进程（单次约 `100–250 ms`，每轮合计约 `160–300 ms`），并非 0 ms 无耗时。
2. **全局生效、暂无单项目开关**：安装到 `~/.gemini/config/plugins/` 后，对本机全部工作区的所有顶层会话全局生效。运行时默认注入英文提醒，可通过 `thresholds.json`（`"lang": "zh-CN"`）或 `AGY_CTX_LANG=zh-CN` 切换简体中文；目前仅支持通过 `[agy-context-handoff](customization://agy-context-handoff)` 全局启停，暂无工作区级 opt-out 文件。
3. **未专项训练模型的遵从度需实测观察**：当前 Gemini / Claude / Orchestrator 模型均未针对本交接协议做专项后训练，上线初期建议在真实 350k+ 长会话中观察其断点判断与格式稳定性。
4. **配置目录明文持久化 Gen-0 根锚点**：即使单用插件不启动外层监控，执行内层换窗也会在 `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` 中明文落盘该会话链的 Gen-0 原始请求文本（`root_anchor_text`）、项目 ID 与交接路径。
5. **共享核心多副本防漂移**：`config/models.json`、`scripts/_common.py` 与 `scripts/lineage_db.py` 同时存在于本插件与外层 `session-handoff-monitor` 技能目录中。日后修改任意共享文件时，务必同步更新两端并校验 SHA-256 字节一致，避免锁契约或模型表漂移。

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
| `ANTIGRAVITY_LINEAGE_DB` | `~/.gemini/config/plugin-data/agy-context-handoff/lineage.sqlite` | 共享血缘与 CAS 锁 SQLite 路径（故意忽略 `PLUGIN_DATA`，确保与外层监控共用单库） |
| `ANTIGRAVITY_HANDOFFS_DIR` | `~/.gemini/antigravity/handoffs` | 规范交接文档归档根目录（`<root_lineage_id>/gen<N>.md`） |
| `ANTIGRAVITY_BRAIN_ROOT` | `~/.gemini/antigravity/brain` | Antigravity 会话日志与 `scratch/` 根目录 |

## 已知平台边界（Phase 0 实证）

1. **Hook 环境变量边界**：Hook 子进程不继承 `ANTIGRAVITY_LS_ADDRESS`、`ANTIGRAVITY_CSRF_TOKEN` 与 `ANTIGRAVITY_PROJECT_ID`，因此换窗必须由 Agent 通过 `run_command` 调用 `scripts/agy_new_context.py`。
2. **Terminal Sandbox 降级**：若运行环境开启了确定性拦截本地回环端口的 Terminal Sandbox（HTTP 403 / `ConnectionRefused` / 缺凭据），`agy_new_context.py` 会记录 `sandbox_blocked=true` 并以 `rc=0` 优雅退回外层兜底监控（默认 450k；严禁申请 `BypassSandbox`）；单次瞬时超时不会永久锁死内层换窗。
3. **Orchestrator 续建粒度**：通过 `CreateConversation` 续建 Orchestrator 会话可 100% 保留 `gemini-pro-orchestrator*` 模型 ID，但 API 无 `mode` 参数，新建会话默认处于非 Plan 执行态；换窗器会在新会话开场提示与旧会话结束跳转卡片中双端提醒，如需继续使用 UI 的 Plan mode 交互审批流，请在续篇 UI 中手动切换。

## 零外部依赖声明

本插件全部脚本（`hook_entry.py`、`_common.py`、`lineage_db.py`、`agy_new_context.py`、`search_lineage.py`）均基于 **纯 Python 3 标准库**（含内置 `sqlite3`、`urllib`、`json`、`pathlib`、`re` 等）编写：
- 零第三方 Python 包依赖，无需 `pip install`；
- 零外部二进制工具或远程网络服务依赖；
- 所有图标与文档资源均为本地纯文本/SVG，无任何外链。
