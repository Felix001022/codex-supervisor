#!/usr/bin/env node
/**
 * Zero-dependency Stdio MCP Server (`router`) for Codex Supervisor v4.0.
 *
 * Guarantees strict per-(conversationId, turnId) isolation and pinned turn
 * policy snapshots:
 * - Never guesses or borrows another conversation's active turn when
 *   conversation_id is missing, unknown, or mismatched with turn_id.
 * - Resolves `plan_tasks` against the exact policy snapshot pinned by
 *   `PreInvocation` for that (conversationId, turnId), so mid-turn edits in
 *   the "路由规则" tab apply cleanly on the next turn.
 */
import readline from 'node:readline';
import {
  appendEvent,
  readActiveTurn,
  readPolicy,
  resolveDomainOwner,
} from '../sidecars/codex_board/store.mjs';

const SERVER_INFO = { name: 'codex-supervisor-router', version: '4.0.0' };
const PROTOCOL_VERSION = '2024-11-05';

const TOOLS = [
  {
    name: 'get_policy',
    description:
      'Read the multi-agent routing policy. When conversation_id (and optional turn_id) is supplied and registered, returns that turn\'s pinned policy snapshot; otherwise returns the current saved policy.',
    inputSchema: {
      type: 'object',
      properties: {
        conversation_id: { type: 'string', description: 'Optional Antigravity conversation ID.' },
        turn_id: { type: 'string', description: 'Optional canonical turn ID.' },
      },
      additionalProperties: false,
    },
  },
  {
    name: 'plan_tasks',
    description:
      'Publish the current turn multi-agent task routing plan to the right-hand "实时分工" board using the turn\'s pinned PreInvocation policy snapshot. Requires a verifiable conversation_id (or host ANTIGRAVITY_CONVERSATION_ID).',
    inputSchema: {
      type: 'object',
      required: ['tasks'],
      properties: {
        conversation_id: {
          type: 'string',
          description: 'Verifiable Antigravity conversation ID (falls back only to host ANTIGRAVITY_CONVERSATION_ID).',
        },
        turn_id: {
          type: 'string',
          description: 'Optional canonical turn ID for strict turn pinning.',
        },
        summary: {
          type: 'string',
          description: 'Optional 1-sentence summary of the overall orchestration plan.',
        },
        tasks: {
          type: 'array',
          items: {
            type: 'object',
            required: ['id', 'title', 'domain'],
            properties: {
              id: { type: 'string', description: 'Stable task ID (e.g. t1, t2).' },
              title: { type: 'string', description: 'Concise task title in Chinese/English.' },
              domain: {
                type: 'string',
                description: 'Domain ID (ui_design, product_design, architecture, security_audit, coding, or custom).',
              },
              status: {
                type: 'string',
                enum: ['planned', 'delegated', 'running', 'done', 'failed'],
                description: 'Initial status (default planned).',
              },
              execution_mode: {
                type: 'string',
                enum: ['read-only', 'write'],
                description: 'Whether this subtask only reads/designs or modifies files.',
              },
              reason: {
                type: 'string',
                description: 'Optional extra routing note appended to the rule-hit note.',
              },
              depends_on: {
                type: 'array',
                items: { type: 'string' },
                description: 'Optional list of upstream task IDs.',
              },
            },
          },
        },
      },
    },
  },
  {
    name: 'update_task',
    description:
      'Update the status and execution evidence of a previously planned subtask on the "实时分工" board. Requires the exact verifiable conversation_id and non-empty turn_id returned by plan_tasks; missing or mismatched turn_id is rejected without writing events.',
    inputSchema: {
      type: 'object',
      required: ['conversation_id', 'turn_id', 'task_id', 'status'],
      properties: {
        conversation_id: {
          type: 'string',
          minLength: 1,
          description: 'Required verifiable Antigravity conversation ID returned by plan_tasks (falls back only to host ANTIGRAVITY_CONVERSATION_ID).',
        },
        turn_id: {
          type: 'string',
          minLength: 1,
          description: 'Required non-empty canonical turn ID returned by plan_tasks for strict turn isolation.',
        },
        task_id: {
          type: 'string',
          minLength: 1,
          description: 'Stable task ID from plan_tasks (e.g. t1, t2).',
        },
        status: {
          type: 'string',
          enum: ['planned', 'delegated', 'running', 'done', 'failed'],
        },
        executor: {
          type: 'string',
          enum: ['antigravity', 'codex', 'claude'],
        },
        evidence: {
          type: 'string',
          description: 'Concise summary of actual work or returned tool result.',
        },
        duration_sec: { type: 'number' },
      },
    },
  },
];

const VALID_TASK_STATUSES = new Set(['planned', 'delegated', 'running', 'done', 'failed']);

function toolError(message, details = {}) {
  const payload = { ok: false, error: message, ...details };
  return {
    isError: true,
    content: [{ type: 'text', text: JSON.stringify(payload, null, 2) }],
    structuredContent: payload,
  };
}

function resolveVerifiedTurn(args = {}, { requireTurnId = false } = {}) {
  const convId = String(args.conversation_id || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
  const explicitTurnId = String(args.turn_id || '').trim();

  if (!convId) {
    return {
      error: toolError(
        'Missing verifiable conversation_id (and no host ANTIGRAVITY_CONVERSATION_ID set). Refusing to guess another conversation.'
      ),
    };
  }

  if (requireTurnId && !explicitTurnId) {
    return {
      error: toolError(
        'Missing required non-empty turn_id. Pass the exact turnId returned by plan_tasks so task updates cannot leak into a newer turn.',
        { conversationId: convId, turnId: null }
      ),
    };
  }

  const entry = readActiveTurn(convId, explicitTurnId);
  if (!entry) {
    return {
      error: toolError(
        explicitTurnId
          ? `Turn (${convId}::${explicitTurnId}) is not registered for this conversation. Refusing to borrow another conversation or turn.`
          : `Conversation "${convId}" has no registered active turn snapshot. Refusing to borrow another conversation's turn.`,
        { conversationId: convId, turnId: explicitTurnId || null }
      ),
    };
  }

  return {
    conversationId: entry.conversationId,
    turnId: entry.turnId,
    pinnedPolicy: entry.policy && typeof entry.policy === 'object' ? entry.policy : null,
  };
}

function handleToolCall(name, args = {}) {
  if (name === 'get_policy') {
    const convId = String(args.conversation_id || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
    const tid = String(args.turn_id || '').trim();
    if (convId) {
      const entry = readActiveTurn(convId, tid);
      if (entry?.policy) {
        const out = { ...entry.policy, source: 'pinned_turn_snapshot', conversationId: entry.conversationId, turnId: entry.turnId };
        return {
          content: [{ type: 'text', text: JSON.stringify(out, null, 2) }],
          structuredContent: out,
        };
      }
    }
    const policy = { ...readPolicy(), source: 'saved_disk_policy' };
    return {
      content: [{ type: 'text', text: JSON.stringify(policy, null, 2) }],
      structuredContent: policy,
    };
  }

  if (name === 'plan_tasks') {
    const ctx = resolveVerifiedTurn(args);
    if (ctx.error) return ctx.error;
    const { conversationId, turnId, pinnedPolicy } = ctx;
    if (!pinnedPolicy) {
      return toolError(
        `Active turn (${conversationId}::${turnId}) is missing its pinned policy snapshot.`,
        { conversationId, turnId }
      );
    }

    const domainMap = new Map((pinnedPolicy.domains || []).map((d) => [d.id, d]));
    const rawTasks = Array.isArray(args.tasks) ? args.tasks : [];

    const resolvedTasks = rawTasks.map((t, idx) => {
      const dom = domainMap.get(t.domain);
      const resolution = resolveDomainOwner(
        dom || { id: t.domain, label: t.domain || '通用', primary: 'antigravity', fallback: 'codex' },
        pinnedPolicy.agents
      );
      const baseNote = resolution.ruleNote;
      const fullNote = t.reason ? `${baseNote} · ${t.reason}` : baseNote;
      const effectiveStatus = resolution.owner === 'unroutable' ? 'unroutable' : (t.status || 'planned');
      return {
        id: String(t.id || `t${idx + 1}`),
        title: String(t.title || `子任务 ${idx + 1}`),
        domain: String(t.domain || 'general'),
        domainIcon: dom?.icon || '🧩',
        domainLabel: dom?.label || String(t.domain || '通用'),
        owner: resolution.owner,
        fellBack: Boolean(resolution.fellBack),
        ruleNote: fullNote,
        status: effectiveStatus,
        executionMode: t.execution_mode === 'write' ? 'write' : 'read-only',
        dependsOn: Array.isArray(t.depends_on) ? t.depends_on.map(String) : [],
      };
    });

    appendEvent({
      type: 'routing_plan',
      conversationId,
      turnId,
      policyRevision: pinnedPolicy.revision ?? 1,
      summary: String(args.summary || ''),
      tasks: resolvedTasks,
    });

    const out = {
      ok: true,
      conversationId,
      turnId,
      policyRevision: pinnedPolicy.revision ?? 1,
      serializeFileWrites: Boolean(pinnedPolicy.serializeFileWrites),
      tasks: resolvedTasks,
    };
    return {
      content: [{ type: 'text', text: JSON.stringify(out, null, 2) }],
      structuredContent: out,
    };
  }

  if (name === 'update_task') {
    const ctx = resolveVerifiedTurn(args, { requireTurnId: true });
    if (ctx.error) return ctx.error;
    const { conversationId, turnId } = ctx;
    const taskId = String(args.task_id || '').trim();
    if (!taskId) {
      return toolError('Missing required non-empty task_id.', { conversationId, turnId });
    }
    const status = String(args.status || '').trim();
    if (!VALID_TASK_STATUSES.has(status)) {
      return toolError(`Invalid status "${status}". Expected one of: ${[...VALID_TASK_STATUSES].join(', ')}.`, {
        conversationId,
        turnId,
        taskId,
      });
    }

    appendEvent({
      type: 'routing_task_update',
      conversationId,
      turnId,
      taskId,
      status,
      executor: args.executor ? String(args.executor) : undefined,
      evidence: args.evidence ? String(args.evidence) : '',
      durationSec: typeof args.duration_sec === 'number' ? args.duration_sec : undefined,
    });
    const out = { ok: true, conversationId, turnId, taskId, status };
    return {
      content: [{ type: 'text', text: JSON.stringify(out) }],
      structuredContent: out,
    };
  }

  throw new Error(`Unknown tool: ${name}`);
}

function writeMsg(msg) {
  process.stdout.write(JSON.stringify(msg) + '\n');
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    return;
  }
  const { id, method, params } = req;
  if (method === 'notifications/initialized' || id === undefined) {
    return;
  }
  try {
    if (method === 'initialize') {
      writeMsg({
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion: PROTOCOL_VERSION,
          capabilities: { tools: {} },
          serverInfo: SERVER_INFO,
        },
      });
    } else if (method === 'ping') {
      writeMsg({ jsonrpc: '2.0', id, result: {} });
    } else if (method === 'tools/list') {
      writeMsg({ jsonrpc: '2.0', id, result: { tools: TOOLS } });
    } else if (method === 'tools/call') {
      const result = handleToolCall(params?.name, params?.arguments || {});
      writeMsg({ jsonrpc: '2.0', id, result });
    } else {
      writeMsg({
        jsonrpc: '2.0',
        id,
        error: { code: -32601, message: `Method not found: ${method}` },
      });
    }
  } catch (err) {
    writeMsg({
      jsonrpc: '2.0',
      id,
      error: { code: -32000, message: err?.message || String(err) },
    });
  }
});
