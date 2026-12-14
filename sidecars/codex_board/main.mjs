/**
 * Codex Supervisor v4.0 native Antigravity side-pane backend.
 */
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';
import {
  aggregateEvents,
  filterOpenAIModelIds,
  readApiKey,
  readCachedModels,
  readConfig,
  readEventTailLines,
  readPolicy,
  readSetupStatus,
  resolvePaths,
  statSignature,
  writeCachedModels,
  writeConfig,
  writePolicy,
} from './store.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
let liveSyncedModels = null;
let liveSyncedAt = null;

function getModelsState() {
  if (Array.isArray(liveSyncedModels) && liveSyncedModels.length > 0) {
    return { list: liveSyncedModels, source: 'live', syncedAt: liveSyncedAt };
  }
  return readCachedModels();
}

async function refreshModelsFromOpenAI() {
  const apiKey = readApiKey();
  if (!apiKey) {
    return { ok: false, error: '未在本地配置中找到 OPENAI_API_KEY', ...getModelsState() };
  }
  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    const resp = await fetch('https://api.openai.com/v1/models', {
      headers: { Authorization: `Bearer ${apiKey}` },
      signal: controller.signal,
    });
    clearTimeout(timer);
    if (!resp.ok) {
      return { ok: false, error: `OpenAI API 返回 HTTP ${resp.status}`, ...getModelsState() };
    }
    const json = await resp.json();
    const sorted = filterOpenAIModelIds((json?.data || []).map((m) => m?.id));
    if (!sorted.length) {
      return { ok: false, error: '接口未返回可用的对话/编程模型', ...getModelsState() };
    }
    writeCachedModels(sorted);
    liveSyncedModels = sorted;
    liveSyncedAt = new Date().toISOString();
    return { ok: true, count: sorted.length, list: sorted, source: 'live', syncedAt: liveSyncedAt };
  } catch (err) {
    return { ok: false, error: `拉取失败: ${err?.message || String(err)}`, ...getModelsState() };
  }
}

const STATIC = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'],
};

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

for (const [route, [file, contentType]] of Object.entries(STATIC)) {
  app.api(route, () => new Response(readFileSync(join(__dirname, file), 'utf-8'), { contentType }), 'GET');
}

app.api('/api/state', (data) => {
  const conv = String(data.conversationId || app.config?.conversationId || '').trim();
  const scope = String(data.scope || 'current');
  const setup = readSetupStatus();
  const { eventsPath, configPath, policyPath, modelsCachePath } = resolvePaths();
  const sig = createHash('sha256')
    .update([
      statSignature(eventsPath),
      statSignature(configPath),
      statSignature(policyPath),
      statSignature(modelsCachePath),
      JSON.stringify(setup),
      String(liveSyncedAt || ''),
      String(process.env.CODEX_SUPERVISOR_MAX_ROUNDS || ''),
      conv,
      scope,
    ].join('|'))
    .digest('hex')
    .slice(0, 24);

  if (data.etag && data.etag === sig) {
    return { unchanged: true, etag: sig };
  }

  const cfg = readConfig();
  const policy = readPolicy();
  const models = getModelsState();
  const allTurns = aggregateEvents(readEventTailLines(500), cfg, policy.effectiveMaxRepairRounds);
  const currentTurns = conv ? allTurns.filter((t) => t.conversationId === conv) : [];
  const turns = scope === 'all' ? allTurns : currentTurns;

  return {
    unchanged: false,
    etag: sig,
    conversationId: conv || null,
    hasConversationId: Boolean(conv),
    scope,
    totalAllTurns: allTurns.length,
    totalCurrentTurns: currentTurns.length,
    config: cfg,
    policy,
    setup,
    models,
    turns,
    serverNowMs: Date.now(),
  };
}, 'GET');

app.api('/api/config', (data) => {
  const updated = writeConfig({
    model: data.model,
    effort: data.effort,
    effortMode: data.effortMode,
  });
  return { ok: true, config: updated, models: getModelsState() };
}, 'POST');

app.api('/api/policy', (data) => {
  const updated = writePolicy(data || {});
  return { ok: true, policy: updated };
}, 'POST');

app.api('/api/refresh-models', async () => {
  const res = await refreshModelsFromOpenAI();
  return { ...res, config: readConfig() };
}, 'POST');

app.run();
