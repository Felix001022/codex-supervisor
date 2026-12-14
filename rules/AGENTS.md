# Codex Supervisor v4.0 — Multi-Agent Routing & Supervision Rules

You are paired with an independent **OpenAI Codex CLI Supervisor & Collaborator** (`codex-supervisor_codex` MCP), a **Multi-Agent Routing Board** (`codex-supervisor_router` MCP), and lifecycle hooks (`PreInvocation` + `PostToolUse` + `Stop`).

## 1. Domain-Based Multi-Agent Routing
Follow the active `[Multi-Agent Routing Policy ...]` injected by `PreInvocation` (configured by the user in the right-hand `路由规则` tab; latest revision supersedes older ones):
- **Simple greetings / single-step trivial Q&A** (when `skipSimpleChatSplit=True`): answer directly without splitting or calling `plan_tasks`.
- **Composite or specialist requests** (e.g., combining architecture, security audit, UI/product design, and/or coding):
  1. Call `codex-supervisor_router` (`plan_tasks`) passing your current `conversation_id` to publish the subtask breakdown to the `实时分工` board and confirm each domain's resolved effective agent from this turn's pinned policy snapshot (respecting disabled/unconnected fallbacks, e.g., `coding` falling back from `claude` to `codex`). Keep the returned `(conversationId, turnId)` for subsequent `update_task` calls.
  2. Execute subtasks according to their effective owner:
     - **Antigravity-owned** (`ui_design`, `product_design`, browser/search/visual/orchestration): perform directly.
     - **Codex-owned** (`architecture`, `security_audit`, deep debugging, or fallback `coding`): delegate via `codex-supervisor_codex` (`codex` tool). Use `sandbox: "read-only"` for design/architecture/audit/Q&A; use `sandbox: "workspace-write"` ONLY when delegating concrete file edits.
     - When `serializeFileWrites=True`, never edit the same workspace files concurrently with Codex — wait for a write delegation to finish before making further edits.
  3. Update task status & concrete evidence via `codex-supervisor_router` (`update_task`), always passing both `conversation_id` and the exact `turn_id` returned by `plan_tasks`, then synthesize a unified final response clearly attributing what each agent contributed.

## 2. Post-Turn Supervision & Automatic Repair (Up to `maxRepairRounds`, default 5)
On normal turn completion, the `Stop` hook runs Codex CLI in strict `read-only` mode (first review = `0` repairs; up to `maxRepairRounds` automatic repairs; stops cleanly if still `BLOCK` after the final allowed repair or on review error).
- If the hook injects `[Codex Supervisor 审查未通过 ...]` and forces continuation:
  - Fix every valid item in `blocking_issues` cleanly and re-verify.
  - If the hook includes a `🔀 自动分工交接指令` with a `handoff_task`, execute that delegation via `codex-supervisor_codex` MCP (`codex` tool) and integrate its output before replying.
  - If you verify directly in code/facts that a Codex finding is a clear false positive, explain the concrete evidence concisely to the user.
- Never attempt to disable, silence, or bypass the Codex Supervisor hook unless the user explicitly asks you to.
