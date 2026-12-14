/**
 * Pure Node stdlib data, routing-policy, and event-aggregation store for
 * Codex Supervisor v4.0 (shared by both the sidecar board and router MCP).
 */
import { createHash } from 'node:crypto';
import {
  accessSync,
  chmodSync,
  closeSync,
  constants,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  renameSync,
  statSync,
  writeFileSync,
  writeSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { delimiter, join } from 'node:path';

export const DEFAULT_MODELS = [
  'gpt-6.3-astra',
  'gpt-6.2-sol',
  'gpt-6.2-astra',
  'gpt-6.1-sol',
  'gpt-6.1-terra',
  'gpt-5.3-codex',
  'gpt-5.5',
  'gpt-5.4',
];

export const DEFAULT_POLICY = {
  version: 1,
  revision: 1,
  maxRepairRounds: 5,
  serializeFileWrites: true,
  skipSimpleChatSplit: true,
  includeGitContext: false,
  agents: {
    antigravity: {
      id: 'antigravity',
      label: 'Antigravity (Gemini)',
      enabled: true,
      available: true,
      role: 'UI / 产品 / 联网与统筹整合',
    },
    codex: {
      id: 'codex',
      label: 'Codex CLI',
      enabled: true,
      available: true,
      role: '系统架构 / 安全与并发审计 / 深度排错',
    },
    claude: {
      id: 'claude',
      label: 'Claude Code',
      enabled: false,
      available: false,
      role: '核心代码实现 / 重构 / 单测（后端待接入）',
    },
  },
  domains: [
    { id: 'ui_design',      icon: '🎨', label: 'UI / 视觉设计', primary: 'antigravity', fallback: 'codex' },
    { id: 'product_design', icon: '📋', label: '产品方案',      primary: 'antigravity', fallback: 'codex' },
    { id: 'architecture',   icon: '🏛️', label: '系统架构',      primary: 'codex',       fallback: 'antigravity' },
    { id: 'security_audit', icon: '🛡️', label: '安全与审计',    primary: 'codex',       fallback: 'antigravity' },
    { id: 'coding',         icon: '💻', label: '代码实现',      primary: 'claude',      fallback: 'codex' },
  ],
};

const VALID_AGENTS = new Set(['antigravity', 'codex', 'claude']);
const MAX_EVENTS_BYTES = 5 * 1024 * 1024;
const EXCLUDED_MODEL_SUBSTRINGS = [
  'whisper', 'tts', 'dall-e', 'embedding', 'moderation',
  'transcribe', 'realtime', 'audio', 'image', 'sora',
  'babbage', 'davinci', 'search-api', '-healthcare', 'omni-moderation',
  'computer-use', 'chatgpt-4o-latest', 'gpt-3.5',
];
const SECRET_PATTERNS = [
  /\bsk-[A-Za-z0-9_-]{16,}\b/g,
  /\bAIza[A-Za-z0-9_-]{20,}\b/g,
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
  /\bBearer\s+[A-Za-z0-9._-]{16,}\b/gi,
];

export function redactText(input) {
  let s = String(input || '');
  for (const pat of SECRET_PATTERNS) {
    s = s.replace(pat, '[REDACTED]');
  }
  return s;
}

export function resolvePaths(homeOverride) {
  const codexHome = homeOverride || process.env.CODEX_SUPERVISOR_HOME || process.env.CODEX_HOME
    || join(homedir(), '.config', 'codex-supervisor');
  return {
    codexHome,
    eventsPath: join(codexHome, 'events.jsonl'),
    configPath: join(codexHome, 'config.toml'),
    policyPath: join(codexHome, 'routing_policy.json'),
    activeTurnsPath: join(codexHome, 'active_turns.json'),
    envPath: join(codexHome, 'openai.env'),
    modelsCachePath: join(codexHome, 'models_cache.json'),
  };
}

function isExecutable(filePath) {
  if (!filePath) return false;
  try {
    accessSync(filePath, constants.X_OK);
    return statSync(filePath).isFile();
  } catch {
    return false;
  }
}

export function readSetupStatus(homeOverride) {
  const { codexHome, envPath } = resolvePaths(homeOverride);
  const home = homedir();
  const pathDirs = [
    ...(process.env.PATH ? process.env.PATH.split(delimiter) : []),
    '/opt/homebrew/bin',
    '/usr/local/bin',
    join(home, '.local', 'bin'),
    join(home, '.npm-global', 'bin'),
    join(home, '.volta', 'bin'),
  ];
  const hasCodexBin = isExecutable(process.env.CODEX_SUPERVISOR_BIN)
    || pathDirs.some((dir) => isExecutable(join(dir, 'codex')))
    || isExecutable('/Applications/Codex.app/Contents/Resources/codex');

  let hasAuth = Boolean(process.env.OPENAI_API_KEY?.trim());
  if (!hasAuth) {
    try {
      const auth = statSync(join(codexHome, 'auth.json'));
      hasAuth = auth.isFile() && auth.size > 0;
    } catch {}
  }
  if (!hasAuth) {
    try {
      hasAuth = /^[\t ]*OPENAI_API_KEY=(?![\t ]*(?:"[\t ]*"|'[\t ]*')?[\t ]*$)/m.test(
        readFileSync(envPath, 'utf-8')
      );
    } catch {}
  }
  return { hasCodexBin, hasAuth, codexHome };
}

function ensureDir(dir) {
  try {
    if (!existsSync(dir)) mkdirSync(dir, { recursive: true, mode: 0o700 });
    chmodSync(dir, 0o700);
  } catch {}
}

function atomicWriteFile(filePath, content) {
  const tmp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(tmp, content, { encoding: 'utf-8', mode: 0o600 });
  chmodSync(tmp, 0o600);
  renameSync(tmp, filePath);
  chmodSync(filePath, 0o600);
}

// ---------------------------------------------------------------------------
// Model & effort config (config.toml)
// ---------------------------------------------------------------------------

export function readConfig(homeOverride) {
  const { configPath } = resolvePaths(homeOverride);
  let model = 'gpt-6.1-sol';
  let effort = 'medium';
  let effortMode = 'fixed';
  try {
    if (existsSync(configPath)) {
      const text = readFileSync(configPath, 'utf-8');
      for (const raw of text.split('\n')) {
        const line = raw.trim();
        if (line.startsWith('# codex_supervisor_effort_mode=')) {
          const val = line.split('=', 2)[1].trim();
          if (val === 'auto' || val === 'fixed') effortMode = val;
          continue;
        }
        if (!line || line.startsWith('#') || !line.includes('=')) continue;
        const eq = line.indexOf('=');
        const key = line.slice(0, eq).trim();
        const val = line.slice(eq + 1).trim().replace(/^["']|["']$/g, '');
        if (key === 'model' && val) model = val;
        else if (key === 'model_reasoning_effort' && ['low', 'medium', 'high'].includes(val)) effort = val;
      }
    }
  } catch {}
  return { model, effort, effortMode };
}

export function writeConfig({ model, effort, effortMode }, homeOverride) {
  const { codexHome, configPath } = resolvePaths(homeOverride);
  ensureDir(codexHome);
  const cur = readConfig(homeOverride);
  const nextModel = String(model || cur.model).replace(/["\r\n]/g, '').trim() || cur.model;
  const nextEffort = ['low', 'medium', 'high'].includes(effort) ? effort : cur.effort;
  const nextMode = ['fixed', 'auto'].includes(effortMode) ? effortMode : cur.effortMode;

  let lines = [];
  if (existsSync(configPath)) {
    try {
      lines = readFileSync(configPath, 'utf-8').split('\n');
    } catch {}
  }

  let hasModel = false;
  let hasEffort = false;
  let hasModeComment = false;
  const out = lines.map((line) => {
    const t = line.trim();
    if (t.startsWith('model') && t.includes('=') && !t.startsWith('model_')) {
      hasModel = true;
      return `model = "${nextModel}"`;
    }
    if (t.startsWith('model_reasoning_effort') && t.includes('=')) {
      hasEffort = true;
      return `model_reasoning_effort = "${nextEffort}"`;
    }
    if (t.startsWith('# codex_supervisor_effort_mode=') || t.startsWith('codex_supervisor_effort_mode')) {
      hasModeComment = true;
      return `# codex_supervisor_effort_mode=${nextMode}`;
    }
    return line;
  });

  if (!hasModel) out.unshift(`model = "${nextModel}"`);
  if (!hasEffort) out.splice(1, 0, `model_reasoning_effort = "${nextEffort}"`);
  if (!hasModeComment) out.push(`# codex_supervisor_effort_mode=${nextMode}`);

  const merged = out.join('\n').trim() + '\n';
  atomicWriteFile(configPath, merged);
  return { model: nextModel, effort: nextEffort, effortMode: nextMode };
}

// ---------------------------------------------------------------------------
// Multi-Agent Routing Policy (routing_policy.json)
// ---------------------------------------------------------------------------

export function agentDisplayName(id) {
  return ({
    antigravity: 'Antigravity',
    codex: 'Codex',
    claude: 'Claude',
    unroutable: '无可用 Agent',
  })[id] || String(id || '');
}

export function isAgentUsable(agents, id) {
  const a = agents?.[id];
  return Boolean(a && a.enabled && a.available);
}

export function resolveDomainOwner(domain, agents) {
  const primary = domain?.primary || 'antigravity';
  const fallback = domain?.fallback || (primary === 'antigravity' ? 'codex' : 'antigravity');
  const label = domain?.label || domain?.id || '通用';

  if (isAgentUsable(agents, primary)) {
    return {
      owner: primary,
      fellBack: false,
      ruleNote: `命中「${label}」规则`,
    };
  }
  if (fallback && fallback !== primary && isAgentUsable(agents, fallback)) {
    const reasonPrefix = agents?.[primary]?.available === false
      ? `首选 ${agentDisplayName(primary)} 未接入`
      : `首选 ${agentDisplayName(primary)} 已关闭`;
    return {
      owner: fallback,
      fellBack: true,
      ruleNote: `${reasonPrefix}，回退至 ${agentDisplayName(fallback)}`,
    };
  }
  for (const cand of ['antigravity', 'codex', 'claude']) {
    if (isAgentUsable(agents, cand)) {
      return {
        owner: cand,
        fellBack: true,
        ruleNote: `首选与备选均不可用，回退至 ${agentDisplayName(cand)}`,
      };
    }
  }
  return {
    owner: 'unroutable',
    fellBack: true,
    ruleNote: '当前没有已启用且可用的 Agent',
  };
}

function normalizePolicy(raw) {
  const base = structuredClone(DEFAULT_POLICY);
  if (!raw || typeof raw !== 'object') return enrichPolicy(base);

  if (Number.isInteger(raw.revision) && raw.revision >= 1) {
    base.revision = raw.revision;
  }
  if (raw.maxRepairRounds !== undefined) {
    const n = Number(raw.maxRepairRounds);
    if (Number.isInteger(n) && n >= 0 && n <= 10) base.maxRepairRounds = n;
  }
  if (typeof raw.serializeFileWrites === 'boolean') {
    base.serializeFileWrites = raw.serializeFileWrites;
  }
  if (typeof raw.skipSimpleChatSplit === 'boolean') {
    base.skipSimpleChatSplit = raw.skipSimpleChatSplit;
  }
  base.includeGitContext = Boolean(raw.includeGitContext);

  if (raw.agents && typeof raw.agents === 'object') {
    for (const id of ['antigravity', 'codex', 'claude']) {
      const incoming = raw.agents[id];
      if (!incoming || typeof incoming !== 'object') continue;
      // Claude stays unavailable until a real Claude backend is explicitly wired
      const available = id === 'claude' ? false : true;
      base.agents[id].available = available;
      base.agents[id].enabled = available ? Boolean(incoming.enabled) : false;
    }
  }

  if (Array.isArray(raw.domains)) {
    const incomingMap = new Map();
    for (const d of raw.domains) {
      if (d && typeof d.id === 'string') incomingMap.set(d.id, d);
    }
    base.domains = base.domains.map((def) => {
      const inc = incomingMap.get(def.id);
      if (!inc) return def;
      const primary = VALID_AGENTS.has(inc.primary) ? inc.primary : def.primary;
      const fallback = VALID_AGENTS.has(inc.fallback) && inc.fallback !== primary
        ? inc.fallback
        : (primary === 'codex' ? 'antigravity' : 'codex');
      return { ...def, primary, fallback };
    });
  }

  return enrichPolicy(base);
}

function enrichPolicy(pol) {
  const envRaw = process.env.CODEX_SUPERVISOR_MAX_ROUNDS;
  let envOverrideMaxRounds = null;
  if (envRaw !== undefined && String(envRaw).trim() !== '') {
    const parsed = Number(envRaw);
    if (Number.isInteger(parsed) && parsed >= 0 && parsed <= 10) {
      envOverrideMaxRounds = parsed;
    }
  }
  const effectiveMaxRepairRounds = envOverrideMaxRounds !== null ? envOverrideMaxRounds : pol.maxRepairRounds;
  const resolvedDomains = pol.domains.map((d) => ({
    ...d,
    effective: resolveDomainOwner(d, pol.agents),
  }));
  const canonical = JSON.stringify({
    maxRepairRounds: effectiveMaxRepairRounds,
    serializeFileWrites: pol.serializeFileWrites,
    skipSimpleChatSplit: pol.skipSimpleChatSplit,
    includeGitContext: pol.includeGitContext,
    agents: Object.fromEntries(
      Object.entries(pol.agents).map(([k, v]) => [k, { enabled: v.enabled, available: v.available }])
    ),
    domains: resolvedDomains.map((d) => ({ id: d.id, primary: d.primary, fallback: d.fallback, owner: d.effective.owner })),
  });
  const policyHash = createHash('sha256').update(canonical).digest('hex').slice(0, 12);
  return {
    ...pol,
    domains: resolvedDomains,
    effectiveMaxRepairRounds,
    envOverrideMaxRounds,
    policyHash,
  };
}

export function readPolicy(homeOverride) {
  const { policyPath } = resolvePaths(homeOverride);
  try {
    if (existsSync(policyPath)) {
      const parsed = JSON.parse(readFileSync(policyPath, 'utf-8'));
      return normalizePolicy(parsed);
    }
  } catch {}
  return normalizePolicy(null);
}

export function writePolicy(patch, homeOverride) {
  const { codexHome, policyPath } = resolvePaths(homeOverride);
  ensureDir(codexHome);
  const cur = readPolicy(homeOverride);

  const merged = {
    version: 1,
    revision: (cur.revision || 1) + 1,
    maxRepairRounds: patch?.maxRepairRounds !== undefined ? patch.maxRepairRounds : cur.maxRepairRounds,
    serializeFileWrites: patch?.serializeFileWrites !== undefined ? patch.serializeFileWrites : cur.serializeFileWrites,
    skipSimpleChatSplit: patch?.skipSimpleChatSplit !== undefined ? patch.skipSimpleChatSplit : cur.skipSimpleChatSplit,
    includeGitContext: patch?.includeGitContext !== undefined ? patch.includeGitContext : cur.includeGitContext,
    agents: structuredClone(cur.agents),
    domains: cur.domains.map(({ id, icon, label, primary, fallback }) => ({ id, icon, label, primary, fallback })),
  };

  if (patch?.agents && typeof patch.agents === 'object') {
    for (const id of ['antigravity', 'codex', 'claude']) {
      if (patch.agents[id] && typeof patch.agents[id].enabled === 'boolean') {
        merged.agents[id].enabled = id === 'claude' ? false : patch.agents[id].enabled;
      }
    }
  }

  if (Array.isArray(patch?.domains)) {
    const patchMap = new Map(patch.domains.filter((d) => d && d.id).map((d) => [d.id, d]));
    merged.domains = merged.domains.map((d) => {
      const p = patchMap.get(d.id);
      if (!p) return d;
      const primary = VALID_AGENTS.has(p.primary) ? p.primary : d.primary;
      const fallback = VALID_AGENTS.has(p.fallback) && p.fallback !== primary
        ? p.fallback
        : (primary === 'codex' ? 'antigravity' : 'codex');
      return { ...d, primary, fallback };
    });
  }

  const normalized = normalizePolicy(merged);
  const toDisk = {
    version: normalized.version,
    revision: normalized.revision,
    maxRepairRounds: normalized.maxRepairRounds,
    serializeFileWrites: normalized.serializeFileWrites,
    skipSimpleChatSplit: normalized.skipSimpleChatSplit,
    includeGitContext: normalized.includeGitContext,
    agents: normalized.agents,
    domains: normalized.domains.map(({ id, icon, label, primary, fallback }) => ({ id, icon, label, primary, fallback })),
  };
  atomicWriteFile(policyPath, JSON.stringify(toDisk, null, 2) + '\n');
  return normalized;
}

// ---------------------------------------------------------------------------
// Active Turn Registry & Safe Event Append
// ---------------------------------------------------------------------------

export function readActiveTurn(conversationId, turnId, homeOverride) {
  const convId = String(conversationId || '').trim();
  const tid = String(turnId || '').trim();
  // Strict isolation: NEVER guess or borrow another conversation's turn when conversationId is absent
  if (!convId) return null;

  const { activeTurnsPath } = resolvePaths(homeOverride);
  try {
    if (!existsSync(activeTurnsPath)) return null;
    const data = JSON.parse(readFileSync(activeTurnsPath, 'utf-8'));
    if (!data || typeof data !== 'object') return null;

    if (tid) {
      const exact = data.byTurn?.[`${convId}::${tid}`];
      if (exact && exact.conversationId === convId && exact.turnId === tid) {
        return exact;
      }
      // Also support matching current byConv entry ONLY when both conversationId and turnId match
      const convEntry = data.byConv?.[convId];
      if (convEntry && convEntry.conversationId === convId && convEntry.turnId === tid) {
        return convEntry;
      }
      return null;
    }

    const byConv = data.byConv?.[convId];
    if (byConv && byConv.conversationId === convId && byConv.turnId) {
      return byConv;
    }
    return null;
  } catch {
    return null;
  }
}

export function appendEvent(event, homeOverride) {
  const { codexHome, eventsPath } = resolvePaths(homeOverride);
  ensureDir(codexHome);
  const payload = { v: 2, ts: new Date().toISOString(), ...event };
  const line = redactText(JSON.stringify(payload)) + '\n';
  try {
    if (existsSync(eventsPath) && statSync(eventsPath).size > MAX_EVENTS_BYTES) {
      try {
        renameSync(eventsPath, eventsPath + '.1');
      } catch {}
    }
    const fd = openSync(eventsPath, 'a', 0o600);
    try {
      writeSync(fd, Buffer.from(line, 'utf-8'));
    } finally {
      closeSync(fd);
    }
  } catch {}
}

// ---------------------------------------------------------------------------
// Models cache & API helpers
// ---------------------------------------------------------------------------

export function filterOpenAIModelIds(ids) {
  const datedRe = /-202\d-\d{2}-\d{2}$/;
  const filtered = (ids || [])
    .map((id) => String(id || ''))
    .filter((id) => {
      if (!id) return false;
      const low = id.toLowerCase();
      if (datedRe.test(low)) return false;
      for (const ex of EXCLUDED_MODEL_SUBSTRINGS) {
        if (low.includes(ex)) return false;
      }
      return true;
    });
  return [...new Set(filtered)].sort((a, b) =>
    b.localeCompare(a, undefined, { numeric: true, sensitivity: 'base' })
  );
}

export function readApiKey(homeOverride) {
  const { envPath } = resolvePaths(homeOverride);
  try {
    if (existsSync(envPath)) {
      const text = readFileSync(envPath, 'utf-8');
      for (const raw of text.split('\n')) {
        const line = raw.trim();
        if (line.startsWith('OPENAI_API_KEY=')) {
          const val = line.slice('OPENAI_API_KEY='.length).trim().replace(/^["']|["']$/g, '');
          if (val) return val;
        }
      }
    }
  } catch {}
  return process.env.OPENAI_API_KEY || '';
}

export function readCachedModels(homeOverride) {
  const { modelsCachePath } = resolvePaths(homeOverride);
  try {
    if (existsSync(modelsCachePath)) {
      const parsed = JSON.parse(readFileSync(modelsCachePath, 'utf-8'));
      if (Array.isArray(parsed) && parsed.length > 0) {
        return { list: parsed, source: 'cache', syncedAt: null };
      }
    }
  } catch {}
  return { list: DEFAULT_MODELS, source: 'preset', syncedAt: null };
}

export function writeCachedModels(list, homeOverride) {
  const { codexHome, modelsCachePath } = resolvePaths(homeOverride);
  ensureDir(codexHome);
  atomicWriteFile(modelsCachePath, JSON.stringify(list, null, 2) + '\n');
}

export function readEventTailLines(limit = 500, homeOverride) {
  const { eventsPath } = resolvePaths(homeOverride);
  try {
    if (!existsSync(eventsPath)) return [];
    const st = statSync(eventsPath);
    if (st.size === 0) return [];
    const text = readFileSync(eventsPath, 'utf-8');
    // Only consume complete newline-terminated lines so concurrent writes never parse truncated JSON
    const lastNl = text.lastIndexOf('\n');
    const complete = lastNl >= 0 ? text.slice(0, lastNl) : '';
    if (!complete) return [];
    const lines = complete.split('\n').filter((l) => l.trim().length > 0);
    return lines.length > limit ? lines.slice(-limit) : lines;
  } catch {
    return [];
  }
}

export function statSignature(path) {
  try {
    const st = statSync(path);
    return `${st.ino}:${st.size}:${Math.trunc(st.mtimeMs)}`;
  } catch {
    return 'none';
  }
}

// ---------------------------------------------------------------------------
// Event Aggregation keyed strictly by (conversationId, turnId)
// ---------------------------------------------------------------------------

export function aggregateEvents(lines, defaultCfg, defaultMaxRounds = 5) {
  const turns = [];
  const setReviewState = (cur, phase, reviewStatus) => {
    cur.phase = phase;
    cur.reviewStatus = reviewStatus;
    cur.waitingReason = null;
    cur.waitingDetail = '';
    cur.pendingBackground = null;
  };
  const findOrCreate = (ev) => {
    const convId = String(ev.conversationId || 'default');
    const rawTid = ev.turnId ? String(ev.turnId) : '';
    const exactKey = rawTid ? `${convId}::${rawTid}` : '';
    if (exactKey) {
      for (let i = turns.length - 1; i >= 0; i--) {
        if (turns[i].key === exactKey) return turns[i];
      }
    } else {
      for (let i = turns.length - 1; i >= 0; i--) {
        if (turns[i].conversationId === convId) return turns[i];
      }
    }
    const cur = {
      key: exactKey || `${convId}::anon-${turns.length}`,
      conversationId: convId,
      turnId: rawTid || 'latest',
      ts: ev.ts || '',
      updatedAt: ev.ts || '',
      workspace: ev.workspace || '',
      userPrompt: ev.userPrompt || '',
      phase: 'gemini',
      routingStatus: 'direct',
      reviewStatus: 'not_started',
      waitingReason: null,
      waitingDetail: '',
      pendingBackground: null,
      mode: 'CHAT',
      model: ev.model || defaultCfg.model,
      effort: ev.effort || defaultCfg.effort,
      reviewNumber: 0,
      repairCount: 0,
      maxRepairRounds: defaultMaxRounds,
      policyRevision: null,
      startedAtMs: null,
      routingPlan: null,         // { summary, policyRevision, tasks: [...] }
      observedDelegations: [],   // [{ toolCallId, ts, server, tool, detail, error }]
      tools: [],
      progress: [],
      verdict: null,
      verdictHistory: [],
      error: null,
      aborted: null,
    };
    turns.push(cur);
    if (turns.length > 40) turns.shift();
    return cur;
  };

  for (const raw of lines) {
    let ev;
    try {
      ev = JSON.parse(raw);
    } catch {
      continue;
    }
    if (!ev || typeof ev !== 'object') continue;
    const t = ev.type;
    const cur = findOrCreate(ev);
    const evMs = ev.ts ? Date.parse(ev.ts) : NaN;
    if (ev.ts) cur.updatedAt = ev.ts;

    if (t === 'turn_start') {
      cur.ts = ev.ts || cur.ts;
      cur.workspace = ev.workspace || cur.workspace;
      cur.userPrompt = ev.userPrompt || cur.userPrompt;
      if (Number.isInteger(ev.maxRepairRounds)) cur.maxRepairRounds = ev.maxRepairRounds;
      if (Number.isInteger(ev.policyRevision)) cur.policyRevision = ev.policyRevision;
      setReviewState(cur, 'gemini', 'not_started');
      cur.aborted = null;
      cur.error = null;
      cur.startedAtMs = Number.isFinite(evMs) ? evMs : null;
    } else if (t === 'routing_plan') {
      const tasks = Array.isArray(ev.tasks) ? ev.tasks.map((task) => ({
        id: String(task.id || ''),
        title: String(task.title || ''),
        domain: String(task.domain || 'general'),
        domainIcon: String(task.domainIcon || '🧩'),
        domainLabel: String(task.domainLabel || task.domain || '通用'),
        owner: String(task.owner || 'antigravity'),
        fellBack: Boolean(task.fellBack),
        ruleNote: String(task.ruleNote || ''),
        status: String(task.status || 'planned'), // planned | delegated | running | done | failed | unroutable
        executionMode: String(task.executionMode || 'read-only'),
        dependsOn: Array.isArray(task.dependsOn) ? task.dependsOn : [],
        evidence: String(task.evidence || ''),
        durationSec: typeof task.durationSec === 'number' ? task.durationSec : null,
        updatedAt: ev.ts || '',
      })) : [];
      cur.routingStatus = tasks.length > 0 ? 'planned' : 'direct';
      cur.routingPlan = {
        summary: String(ev.summary || ''),
        policyRevision: ev.policyRevision ?? cur.policyRevision,
        ts: ev.ts || '',
        tasks,
      };
    } else if (t === 'routing_task_update') {
      if (!cur.routingPlan) {
        cur.routingPlan = { summary: '', policyRevision: cur.policyRevision, ts: ev.ts || '', tasks: [] };
      }
      const tid = String(ev.taskId || '');
      let target = cur.routingPlan.tasks.find((x) => x.id === tid);
      if (!target) {
        target = {
          id: tid || `task-${cur.routingPlan.tasks.length + 1}`,
          title: String(ev.title || tid || '子任务'),
          domain: String(ev.domain || 'general'),
          domainIcon: String(ev.domainIcon || '🧩'),
          domainLabel: String(ev.domainLabel || '通用'),
          owner: String(ev.executor || ev.owner || 'antigravity'),
          fellBack: false,
          ruleNote: String(ev.ruleNote || ''),
          status: 'planned',
          executionMode: 'read-only',
          dependsOn: [],
          evidence: '',
          durationSec: null,
          updatedAt: ev.ts || '',
        };
        cur.routingPlan.tasks.push(target);
      }
      if (ev.status) target.status = String(ev.status);
      if (ev.executor) target.owner = String(ev.executor);
      if (ev.evidence !== undefined && ev.evidence !== '') target.evidence = String(ev.evidence);
      if (typeof ev.durationSec === 'number') target.durationSec = ev.durationSec;
      target.updatedAt = ev.ts || target.updatedAt;
    } else if (t === 'delegation_observed') {
      const callId = String(ev.toolCallId || '');
      const existing = callId ? cur.observedDelegations.find((d) => d.toolCallId === callId) : null;
      const entry = {
        toolCallId: callId,
        ts: ev.ts || '',
        agent: String(ev.agent || 'codex'),
        server: String(ev.server || ''),
        tool: String(ev.tool || ''),
        detail: String(ev.detail || ''),
        error: String(ev.error || ''),
      };
      if (existing) {
        Object.assign(existing, entry);
      } else {
        cur.observedDelegations.push(entry);
        if (cur.observedDelegations.length > 20) cur.observedDelegations.shift();
      }
    } else if (t === 'tool_use') {
      cur.tools.push({
        toolCallId: String(ev.toolCallId || ''),
        ts: ev.ts || '',
        tool: ev.tool || '',
        detail: ev.detail || '',
        error: ev.error || '',
      });
      if (cur.tools.length > 30) cur.tools.shift();
      if (cur.phase === 'block' || cur.phase === 'idle') {
        cur.phase = 'gemini';
        cur.startedAtMs = Number.isFinite(evMs) ? evMs : cur.startedAtMs;
      } else if (cur.phase === 'waiting' || cur.phase === 'unknown') {
        setReviewState(cur, 'gemini', cur.verdict ? (String(cur.verdict.verdict || '').toUpperCase() === 'BLOCK' ? 'block' : 'pass') : 'not_started');
        cur.startedAtMs = Number.isFinite(evMs) ? evMs : cur.startedAtMs;
      }
    } else if (t === 'review_start') {
      setReviewState(cur, 'codex', 'reviewing');
      cur.mode = ev.mode || 'CHAT';
      cur.reviewNumber = Number.isInteger(ev.reviewNumber) ? ev.reviewNumber : (Number(ev.round) || 1);
      cur.repairCount = Number.isInteger(ev.repairCount) ? ev.repairCount : Math.max(0, cur.reviewNumber - 1);
      cur.maxRepairRounds = Number.isInteger(ev.maxRepairRounds)
        ? ev.maxRepairRounds
        : (Number.isInteger(ev.maxRounds) ? ev.maxRounds : cur.maxRepairRounds);
      cur.model = ev.model || cur.model;
      cur.effort = ev.effort || cur.effort;
      cur.error = null;
      cur.startedAtMs = Number.isFinite(evMs) ? evMs : null;
    } else if (t === 'codex_progress') {
      cur.progress.push({ ts: ev.ts || '', msg: ev.message || '' });
      if (cur.progress.length > 20) cur.progress.shift();
    } else if (t === 'review_verdict') {
      cur.mode = ev.mode || cur.mode;
      cur.model = ev.model || cur.model;
      cur.effort = ev.effort || cur.effort;
      cur.reviewNumber = Number.isInteger(ev.reviewNumber) ? ev.reviewNumber : (Number(ev.round) || cur.reviewNumber || 1);
      cur.repairCount = Number.isInteger(ev.repairCount) ? ev.repairCount : Math.max(0, cur.reviewNumber - 1);
      cur.maxRepairRounds = Number.isInteger(ev.maxRepairRounds)
        ? ev.maxRepairRounds
        : (Number.isInteger(ev.maxRounds) ? ev.maxRounds : cur.maxRepairRounds);
      cur.verdict = ev;
      cur.verdictHistory.push({
        reviewNumber: cur.reviewNumber,
        repairCount: cur.repairCount,
        verdict: String(ev.verdict || 'PASS').toUpperCase(),
        exhausted: Boolean(ev.exhausted),
        durationSec: ev.durationSec ?? null,
        summary: String(ev.summary || ''),
      });
      if (cur.verdictHistory.length > 10) cur.verdictHistory.shift();
      cur.error = null;
      const isBlock = String(ev.verdict || '').toUpperCase() === 'BLOCK';
      const status = isBlock ? 'block' : 'pass';
      setReviewState(cur, status, status);
      cur.startedAtMs = (isBlock && !ev.exhausted && Number.isFinite(evMs)) ? evMs : null;
    } else if (t === 'review_error') {
      setReviewState(cur, 'error', 'error');
      cur.error = ev.error || '未知审查错误';
      cur.startedAtMs = null;
    } else if (t === 'turn_aborted') {
      setReviewState(cur, 'idle', 'aborted');
      cur.aborted = ev.reason || '已中止';
      cur.startedAtMs = null;
    } else if (t === 'waiting_background') {
      if (ev.reason === 'pending_background_work') {
        setReviewState(cur, 'waiting', 'waiting_background');
        cur.waitingReason = 'pending_background_work';
        cur.waitingDetail = String(ev.detail || '等待后台子任务回传结果');
        cur.pendingBackground = {
          subagents: Array.isArray(ev.pendingSubagents) ? ev.pendingSubagents : [],
          tasks: Array.isArray(ev.pendingTasks) ? ev.pendingTasks : [],
          unresolvedLaunches: Number(ev.unresolvedLaunches || 0),
        };
      } else {
        setReviewState(cur, 'unknown', 'unknown');
        const missingTranscript = ev.reason === 'missing_transcript';
        cur.waitingReason = missingTranscript ? 'missing_transcript' : 'unknown';
        cur.waitingDetail = String(ev.detail || (missingTranscript
          ? '缺少会话记录，无法确认后台任务状态'
          : '等待原因未记录，无法确认后台任务状态'));
      }
    }
  }
  return turns;
}
