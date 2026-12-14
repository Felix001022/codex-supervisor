# Codex Supervisor for Antigravity (`v4.2.0`)

A native Antigravity **right-hand side-pane** (`aux_pane`, alongside `Swarm`) plugin that pairs **Antigravity (Gemini)** with **OpenAI Codex CLI** for domain-based multi-agent routing, collaborative MCP delegation, and post-turn independent supervision.

一款原生嵌入 **Antigravity 右侧边栏**（与 `Swarm` 并列）的多 Agent 协同与监管插件，让 **Antigravity（Gemini）** 与 **OpenAI Codex CLI** 自动配合完成「按领域分工 → 协作委派 → 事后只读审查与自动返工」。

---

## 核心功能 / Features

1. **右侧三板块原生侧边栏（`sidecars/codex_board/`）**
   - **实时分工**：展示专家池状态（`Antigravity`、`Codex`、预留 `Claude 待接入`）、本轮按领域拆单任务卡与规则命中/回退说明，并将 `PostToolUse` 捕获的实际外部委派记录独立分栏展示。
   - **事后审查**：实时展示双 Agent 状态条、`PASS / BLOCK / 审查异常` 裁决卡、`第 X 次审查 · 已返工 Y/N 次` 进度、`🔀 任务归属判断`、`💡 Codex 独立想法`（支持一键复制）与 `📡 本轮活动流`。
   - **路由规则**：可视化调整专家开关、5 大领域（UI/视觉设计、产品方案、系统架构、安全与审计、代码实现）主责分配、最大自动返工上限（默认 `5` 次，可调 `0..10`）、写文件串行偏好、简单闲聊直达与 **Git 变更上下文开关（默认关闭）**；顶部支持在线切换 Codex 模型与思考强度（`Auto / Low / Medium / High`）。
   - **双维度正交状态条**：将「分工状态（`未拆单（直达）` / `已拆单 · N 项`）」与「审查状态（`审查未启动` / `等待后台子任务` / `状态未知（缺记录）` / `Codex 审查中` / `已审查 · PASS/BLOCK` / `审查异常`）」拆开显示，清晰区分正常跳过分工与审查进度。
2. **双 MCP 协作服务（`mcp_config.json` + `bin/`）**
   - `codex` MCP：Antigravity 可在执行中主动把架构设计、安全审计、深度排错或代码修复委派给 Codex 执行。
   - `router` MCP（`mcp/router_mcp.mjs`）：发布与更新本轮子任务计划，严格按 `(conversationId, turnId)` 隔离并读取每轮锁定的策略快照。
3. **生命周期钩子（`hooks/codex_supervisor_hook.py`）**
   - `PreInvocation`：为每轮锁定策略快照（带跨进程文件锁 `active_turns.lock`），仅在有效策略变化时增量注入提示。
   - `PostToolUse`：记录工具活动并去重观测真实的 Codex MCP 委派。
   - `Stop`：每轮正常回复结束后自动调用只读 Codex CLI 独立审查；内部子代理（如 `browser`、`image-generator`）自动静默跳过，避免误审或拖慢父对话空闲状态。

---

## 环境要求与平台支持 / Requirements & Platform Support

- **Antigravity**（支持原生插件、Hooks、MCP 与 Sidecar `aux_pane`）
- **Node.js 18+**（`router` MCP 与侧边栏服务）
- **Python 3.10+**（生命周期钩子与回归测试）
- **OpenAI Codex CLI**（可通过 `npm i -g @openai/codex`、Homebrew 或 macOS `Codex.app` 安装，需拥有可用的 OpenAI / Codex 账号或 API Key）

> **平台实测边界说明**：
> - **已在本机实测验证**：Apple Silicon macOS（`arm64`）。
> - **已做便携改造但待干净环境实测**：Intel macOS 与 Linux（所有脚本已移除硬编码用户目录、Homebrew 路径与 `Codex.app` 强依赖，按 `PATH` 与常见路径自动探测 `codex` / `node`）。
> - **暂不支持**：Windows（当前启动脚本与文件锁依赖 POSIX `/bin/sh` 与 `fcntl.flock`）。

---

## 快速安装与首次配置 / Quick Start

### 1. 克隆并安装插件

```bash
git clone https://github.com/Felix001022/codex-supervisor.git
agy plugin install ./codex-supervisor
```

> 安装前可用 `agy plugin validate ./codex-supervisor --strict` 自检清单与结构。

### 2. 在独立目录登录 Codex（首次必需）

本插件默认使用独立的隔离目录 `~/.config/codex-supervisor`，**不会自动读取或复制你其他目录里的凭据**。请在终端运行：

```bash
mkdir -p ~/.config/codex-supervisor && chmod 700 ~/.config/codex-supervisor
CODEX_HOME="$HOME/.config/codex-supervisor" codex login
```

如果你使用 OpenAI API Key 认证，也可在隔离目录下通过：

```bash
printenv OPENAI_API_KEY | CODEX_HOME="$HOME/.config/codex-supervisor" codex login --with-api-key
```

> 可选：如需在侧栏模型选择器中点击「刷新列表」拉取 OpenAI `/v1/models`，可在权限为 `0600` 的 `~/.config/codex-supervisor/openai.env` 中写入 `OPENAI_API_KEY=...`（或在启动 Antigravity 的环境中提供 `OPENAI_API_KEY`）。

### 3. 在 Antigravity 中打开右侧面板

1. 确认在 Antigravity 的 `Customizations / Plugins` 中启用 **Codex Supervisor**（首次安装或升级后如侧栏未刷新，可先关闭再重新开启一次插件）。
2. 按 `⌘⌥O`（Overview）→ `Plugins` → **Codex Supervisor** 打开右侧边栏。
3. 发送一条对话，即可在右侧实时查看分工、审查结果与 Codex 独立想法。

---

## 运行时隐私、数据流与关闭方式 / Privacy & Opt-Out

**请在启用前了解插件的运行时数据流：**

- **`read-only` 沙箱仅禁止 Codex 修改本地文件，并不阻止将审查上下文发送至你所配置的 Codex / OpenAI 后端。**
- **默认模式（`includeGitContext: false`，推荐先从此模式试用）**：
  - 每次正常回复结束触发 `Stop` 审查时，会向你登录的 Codex 后端发送本轮的**用户输入、工具调用摘要与 Antigravity 最终回复**；
  - 发送前会对常见密钥前缀（`sk-`、`AIza`、`gh[pousr]_`、`Bearer`）做**有限的正则模式遮盖**，但这不是完整的 DLP，不保证遮盖所有私有信息或非标准凭据；
  - 默认模式**不会**主动采集或发送 `git diff` 与未跟踪文件内容，也不会以当前仓库目录作为审查工作目录（改在空白临时目录启动）；**注意：`read-only` 沙箱只禁止写入，不保证阻止审查进程按绝对路径读取本机其他可读文件**。
- **可选开启「附带 Git 变更上下文审查」（`includeGitContext: true`）**：
  - 你可在右侧「路由规则」页手动勾选开启（下轮生效）；
  - 开启后，**仅当**对话处于 Git 仓库且检测到工作区变更（`CODE_WITH_DIFF`）时，才会主动附带经有限模式遮盖的 `git diff` 与未跟踪文本片段，并将仓库根目录作为审查工作目录供 Codex 只读核对变更。
- **随时关闭自动审查**：
  - 方式 1：在 Antigravity 插件管理页直接停用 **Codex Supervisor**；
  - 方式 2：在侧栏「路由规则」页关闭 **Codex** 开关（下轮起跳过事后审查）；
  - 方式 3：设置环境变量 `CODEX_SUPERVISOR_DISABLE=1` 临时禁用所有钩子。

---

## 本地数据目录与环境变量 / Local Files & Overrides

- 隔离配置与运行数据默认位于 `~/.config/codex-supervisor/`（可用 `CODEX_SUPERVISOR_HOME` 或 `CODEX_HOME` 覆盖）：
  - `config.toml`：当前审查模型与推理强度
  - `routing_policy.json`：路由规则、返工上限与 `includeGitContext` 开关
  - `events.jsonl`：实时侧栏事件流
  - `logs/reviews.jsonl`：持久化审查日志
- 可选环境变量：
  - `CODEX_SUPERVISOR_BIN`：显式指定 `codex` 可执行文件路径
  - `CODEX_SUPERVISOR_NODE`：显式指定 `node` 可执行文件路径（供 `router` MCP 启动脚本使用）
  - `CODEX_SUPERVISOR_MAX_ROUNDS`：强制覆盖最大自动返工次数（`0..10`）
  - `CODEX_SUPERVISOR_TIMEOUT`：单次审查超时秒数（默认 `180`）
  - `CODEX_SUPERVISOR_DISABLE=1`：临时禁用钩子

---

## 开发与本地验证 / Development & Tests

```bash
# 1. 运行全部自动化回归测试
python3 tests/test_codex_supervisor.py

# 2. 严格校验插件清单与目录结构
agy plugin validate . --strict --json
```

> 本版本已正式下线早期实验性的独立悬浮窗（`hud`）与终端监控（`cli`）模式，统一使用 Antigravity 原生右侧边栏。

## License

[MIT](./LICENSE)
