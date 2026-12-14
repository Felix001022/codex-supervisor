(() => {
  const $ = (id) => document.getElementById(id);
  const params = new URLSearchParams(window.location.search);
  const currentConv = () => window.sidecar?.conversationId || params.get('conversationId') || '';

  const sidecarFetch = (url, init) => {
    const fn = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    return fn(url, init);
  };

  const state = {
    etag: '',
    view: 'review',   // 'routing' | 'review' | 'rules'
    scope: 'current', // 'current' | 'all'
    activeConv: currentConv(),
    hasConversationId: Boolean(currentConv()),
    turns: [],
    selectedKey: null,
    totalAllTurns: 0,
    totalCurrentTurns: 0,
    config: { model: 'gpt-6.1-sol', effort: 'medium', effortMode: 'fixed' },
    policy: null,
    setup: null,
    models: { list: [], source: 'preset', syncedAt: null },
    pickerOpen: false,
    lastCopyPayload: '',
    policyToastMsg: '',
    policyToastWarn: false,
    pollInFlight: false,
    requestSeq: 0,
    pollController: null,
  };

  function esc(s) {
    return String(s || '')
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function fmtClock(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toTimeString().slice(0, 8);
  }

  function agentBadge(agentId, statusSuffix = '') {
    const map = {
      antigravity: { name: 'Antigravity', cls: 'badge-blue' },
      codex:       { name: 'Codex', cls: 'badge-purple' },
      claude:      { name: 'Claude', cls: 'badge-gray' },
      unroutable:  { name: '无可用 Agent', cls: 'badge-block' },
    };
    const info = map[String(agentId || '').toLowerCase()] || { name: String(agentId || '?'), cls: 'badge-gray' };
    const text = statusSuffix ? `${info.name} · ${statusSuffix}` : info.name;
    return `<span class="badge ${info.cls}">${esc(text)}</span>`;
  }

  function ownerInfo(owner) {
    switch (String(owner || '').toLowerCase()) {
      case 'antigravity': return { label: 'Antigravity 主做', cls: 'badge-blue' };
      case 'codex':       return { label: 'Codex 主做', cls: 'badge-purple' };
      case 'collaborate': return { label: '双人协同分工', cls: 'badge-live' };
      default:            return null;
    }
  }

  function modeLabel(mode) {
    return ({
      CHAT: '对话事后审查',
      CODE_WITH_DIFF: '代码 Diff 审查',
      CODE_WITHOUT_DIFF: '非Git代码审查',
    })[mode] || mode || 'CHAT';
  }

  function routingStatusBadge(cur) {
    const count = cur.routingPlan?.tasks?.length || 0;
    const isPlanned = cur.routingStatus === 'planned' || count > 0;
    return isPlanned
      ? { key: 'planned', label: `已拆单 · ${count} 项`, cls: 'badge-blue' }
      : { key: 'direct', label: '未拆单（直达）', cls: 'badge-gray' };
  }

  function reviewStatusBadge(cur) {
    const rs = cur.reviewStatus || (
      cur.phase === 'pass' ? 'pass'
        : cur.phase === 'block' ? 'block'
          : cur.phase === 'codex' ? 'reviewing'
            : cur.phase === 'error' ? 'error'
              : cur.phase === 'waiting' ? 'waiting_background'
                : cur.phase === 'unknown' ? 'unknown'
                  : cur.aborted ? 'aborted'
                    : 'not_started'
    );
    switch (rs) {
      case 'pass':               return { key: rs, label: '已审查 · PASS', cls: 'badge-pass' };
      case 'block':              return { key: rs, label: cur.verdict?.exhausted ? '已审查 · BLOCK(达上限)' : '已审查 · BLOCK', cls: 'badge-block' };
      case 'reviewing':          return { key: rs, label: 'Codex 审查中', cls: 'badge-live' };
      case 'waiting_background': return { key: rs, label: '等待后台子任务', cls: 'badge-wait' };
      case 'unknown':            return { key: rs, label: '状态未知（缺记录）', cls: 'badge-gray' };
      case 'error':              return { key: rs, label: '审查异常', cls: 'badge-live' };
      case 'aborted':            return { key: rs, label: '审查未启动（已中止）', cls: 'badge-gray' };
      default:                   return { key: 'not_started', label: '审查未启动', cls: 'badge-gray' };
    }
  }

  function renderTurnDimensionStrip(cur) {
    const r = routingStatusBadge(cur);
    const rev = reviewStatusBadge(cur);
    return `
      <div class="dim-strip">
        <span class="dim-item"><span class="dim-label">分工</span><span class="badge ${r.cls}">${esc(r.label)}</span></span>
        <span class="dim-item"><span class="dim-label">审查</span><span class="badge ${rev.cls}">${esc(rev.label)}</span></span>
      </div>
    `;
  }

  function showToast(msg, isErr = false) {
    const el = $('pickerToast');
    el.textContent = msg || '';
    el.classList.toggle('err', !!isErr);
    if (msg) {
      setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 3500);
    }
  }

  function showPolicyToast(msg, isWarn = false) {
    state.policyToastMsg = msg || '';
    state.policyToastWarn = !!isWarn;
    const el = $('policyToast');
    if (el) {
      el.textContent = state.policyToastMsg;
      el.classList.toggle('warn', state.policyToastWarn);
    }
    if (msg) {
      setTimeout(() => {
        if (state.policyToastMsg === msg) {
          state.policyToastMsg = '';
          const cur = $('policyToast');
          if (cur) cur.textContent = '';
        }
      }, 3500);
    }
  }

  function renderConfigHeader() {
    const { model, effort, effortMode } = state.config;
    $('modelLabel').textContent = model;
    $('effortLabel').textContent = effortMode === 'auto' ? 'auto' : effort;
  }

  function renderPicker() {
    const { model, effort, effortMode } = state.config;
    const { list, source } = state.models;

    for (const btn of $('effortGrid').querySelectorAll('.effort-btn')) {
      const bm = btn.dataset.mode;
      const be = btn.dataset.effort;
      const active = (effortMode === 'auto' && bm === 'auto') || (effortMode !== 'auto' && bm === 'fixed' && be === effort);
      btn.classList.toggle('active', active);
    }

    const badge = $('modelSourceBadge');
    if (source === 'live') {
      badge.textContent = '本次已同步';
      badge.className = 'badge badge-pass';
    } else if (source === 'cache') {
      badge.textContent = '本地缓存';
      badge.className = 'badge badge-blue';
    } else {
      badge.textContent = '预置候选';
      badge.className = 'badge badge-gray';
    }

    const models = list.includes(model) ? list : [model, ...list];
    $('modelGrid').innerHTML = models.map((m) => {
      const active = m === model;
      return `<button type="button" class="model-item ${active ? 'active' : ''}" data-model="${esc(m)}">
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(m)}</span>
        <span>${active ? '✓' : ''}</span>
      </button>`;
    }).join('');
  }

  function getDisplayedTurnIndex() {
    if (!state.turns.length) return -1;
    if (state.selectedKey !== null) {
      const idx = state.turns.findIndex((t) => t.key === state.selectedKey);
      if (idx >= 0) return idx;
      state.selectedKey = null;
    }
    return state.turns.length - 1;
  }

  function renderPrimaryNav() {
    for (const [id, v] of [['ptabRouting', 'routing'], ['ptabReview', 'review'], ['ptabRules', 'rules']]) {
      const el = $(id);
      if (el) el.classList.toggle('active', state.view === v);
    }
    const isRules = state.view === 'rules';
    $('scopeBar').classList.toggle('hidden', isRules);
    $('statusBar').classList.toggle('hidden', isRules);
  }

  function renderEmptyTurnState() {
    const missingConv = state.scope === 'current' && !state.hasConversationId;
    return `
      <div class="empty-state">
        <div class="empty-icon">🛡️</div>
        <div class="empty-title">${missingConv ? '无法识别当前会话' : (state.scope === 'current' ? '当前对话等待首次轮次' : 'Codex 监管面板已就绪')}</div>
        <p class="empty-desc">
          ${missingConv
            ? '当前视图未收到宿主传入的会话 ID，为防止串入其他对话记录，此处保持为空；如需查看历史审查，请切换上方「全部」。'
            : (state.scope === 'current' && state.totalAllTurns > 0
              ? '当前对话还没有新轮次记录。在左侧发一条消息即可实时查看，或点上方「全部」查看其他对话历史。'
              : '在左侧发送聊天、想法或代码任务后，这里会实时显示多 Agent 分工、事后审查与独立观点。')}
        </p>
      </div>`;
  }

  function renderPoolStrip() {
    const agents = state.policy?.agents || {
      antigravity: { enabled: true, available: true },
      codex: { enabled: true, available: true },
      claude: { enabled: false, available: false },
    };
    const agOn = agents.antigravity?.enabled && agents.antigravity?.available;
    const cxOn = agents.codex?.enabled && agents.codex?.available;
    const clOn = agents.claude?.enabled && agents.claude?.available;
    return `
      <div class="pool-strip">
        <button type="button" class="pool-pill ${agOn ? '' : 'off'}" data-goto-rules="1">
          <span class="dot-sm ${agOn ? 'dot-green' : 'dot-gray'}"></span>Antigravity
        </button>
        <button type="button" class="pool-pill ${cxOn ? '' : 'off'}" data-goto-rules="1">
          <span class="dot-sm ${cxOn ? 'dot-purple' : 'dot-gray'}"></span>Codex
        </button>
        <button type="button" class="pool-pill ${clOn ? '' : 'off'}" data-goto-rules="1">
          <span class="dot-sm ${clOn ? 'dot-green' : 'dot-gray'}"></span>${clOn ? 'Claude' : 'Claude 待接入'}
        </button>
      </div>
    `;
  }

  function renderSetupBanner() {
    const setup = state.setup;
    if (!setup || (setup.hasCodexBin && setup.hasAuth)) return '';
    const steps = [];
    if (!setup.hasCodexBin) {
      steps.push('1. 安装 Codex CLI：<code>npm i -g @openai/codex</code>（或安装 macOS Codex.app）');
    }
    if (!setup.hasAuth) {
      const n = steps.length + 1;
      steps.push(`${n}. 在隔离目录登录 Codex：<code>CODEX_HOME=~/.config/codex-supervisor codex login</code>`);
    }
    return `
      <div class="card verdict-wait setup-card">
        <div class="card-head">
          <span>⚙️ 首次使用配置引导</span>
          <span class="badge badge-wait">${!setup.hasCodexBin ? '缺少 Codex CLI' : '待登录 Codex'}</span>
        </div>
        <div class="card-body" style="font-size:11.5px;">
          本插件默认使用独立目录（不自动读取或复制其他目录的凭据），请先在终端完成：
          <ul class="clean setup-steps">${steps.map((s) => `<li>${s}</li>`).join('')}</ul>
        </div>
      </div>
    `;
  }

  function renderRoutingView(cur) {
    let html = renderPoolStrip() + renderSetupBanner();
    if (!cur) {
      html += renderEmptyTurnState();
      return html;
    }

    html += renderTurnDimensionStrip(cur);

    if (cur.userPrompt) {
      html += `<div class="prompt-box"><strong>你：</strong>${esc(cur.userPrompt.slice(0, 220))}${cur.userPrompt.length > 220 ? '…' : ''}</div>`;
    }

    const plan = cur.routingPlan;
    const tasks = plan?.tasks || [];
    if (tasks.length > 0) {
      html += `
        <div class="section-head">
          <span>自动分工计划 · ${tasks.length} 项子任务</span>
          <span class="badge badge-gray">策略 rev ${esc(plan.policyRevision ?? state.policy?.revision ?? 1)}</span>
        </div>
      `;
      const statusTextMap = {
        planned: '计划中',
        delegated: '已委派',
        running: '运行中',
        done: '已完成',
        failed: '失败',
        unroutable: '无可用代理',
      };
      const badgeSuffixMap = {
        planned: '建议委派',
        delegated: '已委派',
        running: '执行中',
        done: '已执行',
        failed: '执行失败',
        unroutable: '待接入',
      };

      for (const t of tasks) {
        const st = t.status || 'planned';
        const dur = typeof t.durationSec === 'number' ? ` ${t.durationSec.toFixed(1)}s` : '';
        const stLabel = (statusTextMap[st] || st) + dur;
        html += `
          <div class="task-card ${esc(st)}">
            <div class="task-top">
              <div class="task-title">${esc(t.domainIcon || '🧩')} ${esc(t.title)}</div>
              <span class="task-status ${esc(st)}">${esc(stLabel)}</span>
            </div>
            <div class="task-meta">
              ${agentBadge(t.owner, badgeSuffixMap[st] || st)}
              ${t.executionMode === 'write' ? '<span class="badge badge-live">写文件</span>' : ''}
            </div>
            ${t.ruleNote ? `<button type="button" class="rule-link" data-goto-rules="1">${esc(t.ruleNote)} →</button>` : ''}
            ${st === 'running' || st === 'delegated' ? '<div class="prog-track"><div class="prog-bar"></div></div>' : ''}
            ${t.evidence ? `<div class="task-evidence">${esc(t.evidence)}</div>` : ''}
          </div>
        `;
      }
    } else {
      html += `
        <div class="card">
          <div class="card-head">
            <span>自动分工状态</span>
            <span class="badge badge-gray">未拆单</span>
          </div>
          <div class="card-body" style="font-size:12px;color:var(--cs-fg-muted);">
            本轮未发布多子任务分工计划（单领域或简单对话按规则直达处理）。遇到包含架构、审计、UI、代码等复合需求时，将自动按「路由规则」拆单并在此实时更新。
          </div>
        </div>
      `;
    }

    // Separate card for PostToolUse-observed actual Codex MCP calls (never conflated with plans)
    const obs = cur.observedDelegations || [];
    if (obs.length > 0) {
      html += `
        <div class="card routing">
          <div class="card-head">
            <span>📡 实际观测到的外部委派（PostToolUse 实录）</span>
            <span class="badge badge-blue">${obs.length} 次调用</span>
          </div>
          <div class="timeline">
            ${obs.map((d) => {
              const cls = d.error ? 'err' : 'codex';
              const suffix = d.error ? ` [失败: ${d.error}]` : ' [已返回]';
              return `<div class="tl-item ${cls}">${esc(fmtClock(d.ts))} ⚡ ${esc(d.agent)}:${esc(d.tool)} · ${esc(d.detail)}${esc(suffix)}</div>`;
            }).join('')}
          </div>
        </div>
      `;
    }

    // Show post-review routing advice clearly marked as advice (not execution record)
    if (cur.verdict?.routing?.best_owner) {
      const oi = ownerInfo(cur.verdict.routing.best_owner) || { label: cur.verdict.routing.best_owner, cls: 'badge-gray' };
      html += `
        <div class="card">
          <div class="card-head">
            <span>💬 事后复审归属建议（非执行记录）</span>
            <span class="badge ${oi.cls}">${esc(oi.label)}</span>
          </div>
          <div class="card-body" style="font-size:12px;">${esc(cur.verdict.routing.reason || '')}</div>
        </div>
      `;
    }

    html += `
      <div class="footer-banner">
        <span>✨ 完成后整合，自动进入「事后审查」</span>
        <button type="button" class="mini-btn" id="jumpReviewBtn">看审查结果</button>
      </div>
    `;
    return html;
  }

  function renderReviewView(cur) {
    const setupHtml = renderSetupBanner();
    if (!cur) return setupHtml + renderEmptyTurnState();

    const rev = reviewStatusBadge(cur);
    const geminiTxt = rev.key === 'waiting_background'
      ? '等待后台子任务回传'
      : rev.key === 'unknown'
        ? '状态未知（缺记录）'
        : cur.phase === 'gemini'
          ? (cur.tools.length ? `调用 ${cur.tools[cur.tools.length - 1].tool}` : '思考与回复中…')
          : (cur.phase === 'block' && cur.verdict && !cur.verdict.exhausted ? '收到打回，准备修正' : '本轮已输出');
    const codexTxt = rev.key === 'reviewing'
      ? `事后审查 (${cur.model})`
      : rev.key === 'pass'
        ? `PASS · ${cur.verdict?.durationSec ?? ''}s`
        : rev.key === 'block'
          ? (cur.verdict?.exhausted ? 'BLOCK · 达上限' : 'BLOCK · 已打回')
          : rev.key === 'error'
            ? '审查异常'
            : rev.key === 'waiting_background'
              ? '等待后台完成后审查'
              : rev.key === 'unknown'
                ? '状态未知 · 暂未审查'
                : rev.key === 'aborted'
                  ? '审查未启动（已中止）'
                  : '审查未启动';

    const maxR = cur.maxRepairRounds ?? state.policy?.effectiveMaxRepairRounds ?? 5;
    const reviewNum = cur.reviewNumber || 0;
    const repairCnt = cur.repairCount || 0;
    const counterText = reviewNum > 0
      ? `第 ${reviewNum} 次审查 · 已返工 ${repairCnt}/${maxR} 次`
      : `待首次审查 · 上限 ${maxR} 次返工`;

    let html = setupHtml + renderTurnDimensionStrip(cur) + `
      <div class="agent-strip">
        <div class="agent-node">
          <div class="agent-name">🤖 Antigravity</div>
          <div class="agent-status">${esc(geminiTxt)}</div>
        </div>
        <div class="link-arrow">◀━━▶</div>
        <div class="agent-node right">
          <div class="agent-name">🛡️ Codex CLI</div>
          <div class="agent-status">${esc(codexTxt)}</div>
        </div>
      </div>
      <div class="meta-line">
        <span class="retry-counter">${esc(counterText)}</span>
        <span>#${esc(cur.conversationId.slice(0, 8))} · ${esc(fmtClock(cur.ts))}</span>
      </div>
    `;

    if (cur.userPrompt) {
      html += `<div class="prompt-box"><strong>你：</strong>${esc(cur.userPrompt.slice(0, 260))}${cur.userPrompt.length > 260 ? '…' : ''}</div>`;
    }

    if (rev.key === 'reviewing') {
      const lastProg = cur.progress.length ? cur.progress[cur.progress.length - 1].msg : '正在读取本轮记录并执行事后只读审查…';
      html += `
        <div class="card verdict-live">
          <div class="card-head">
            <span>🔍 Codex 事后独立审查中</span>
            <span class="badge badge-live">${esc(cur.model)} · ${esc(cur.effort)}</span>
          </div>
          <div class="card-body">${esc(lastProg)}</div>
        </div>
      `;
    } else if (cur.error) {
      html += `
        <div class="card verdict-error">
          <div class="card-head">
            <span>⚠️ 审查异常（未完成审查，非 PASS）</span>
          </div>
          <div class="card-body">${esc(cur.error)}</div>
        </div>
      `;
    } else if (rev.key === 'waiting_background') {
      const pb = cur.pendingBackground || {};
      const parts = [];
      if (Array.isArray(pb.subagents) && pb.subagents.length) parts.push(`${pb.subagents.length} 个子代理`);
      if (Array.isArray(pb.tasks) && pb.tasks.length) parts.push(`${pb.tasks.length} 个后台任务`);
      if (pb.unresolvedLaunches > 0) parts.push(`${pb.unresolvedLaunches} 个启动中子代理`);
      const detailTxt = cur.waitingDetail || '等待后台子任务回传结果后自动触发 Codex 事后审查。';
      html += `
        <div class="card verdict-wait">
          <div class="card-head">
            <span>⏳ 等待后台子任务</span>
            <span class="badge badge-wait">${esc(parts.length ? parts.join(' · ') : '进行中')}</span>
          </div>
          <div class="card-body">${esc(detailTxt)}</div>
        </div>
      `;
    } else if (rev.key === 'unknown') {
      html += `
        <div class="card verdict-unknown">
          <div class="card-head">
            <span>❓ 状态未知（无法判断后台任务）</span>
            <span class="badge badge-gray">暂未审查</span>
          </div>
          <div class="card-body">${esc(cur.waitingDetail || '缺少会话记录或等待原因未记录，无法确认是否仍有后台任务在运行。')}</div>
        </div>
      `;
    } else if (rev.key === 'aborted') {
      html += `
        <div class="card">
          <div class="card-head">
            <span>⏹️ 审查未启动（本轮已中止）</span>
            <span class="badge badge-gray">${esc(cur.aborted || '已中止')}</span>
          </div>
          <div class="card-body" style="font-size:12px;color:var(--cs-fg-muted);">本轮未进入正常结束审查（原因：${esc(cur.aborted || '已中止')}）。</div>
        </div>
      `;
    } else if (rev.key === 'not_started' && !cur.verdict) {
      html += `
        <div class="card">
          <div class="card-head">
            <span>⏳ 审查未启动</span>
            <span class="badge badge-gray">待回复结束</span>
          </div>
          <div class="card-body" style="font-size:12px;color:var(--cs-fg-muted);">Antigravity 正在处理本轮请求；正常回复结束后将自动启动 Codex 事后审查。</div>
        </div>
      `;
    }

    if (cur.verdict && rev.key !== 'reviewing' && !cur.error) {
      const v = cur.verdict;
      const isBlock = String(v.verdict || '').toUpperCase() === 'BLOCK';
      const cardCls = isBlock ? 'verdict-block' : 'verdict-pass';
      const badgeCls = isBlock ? 'badge-block' : 'badge-pass';
      const title = isBlock
        ? (v.exhausted ? `⚠️ BLOCK · 已达返工上限 (${repairCnt}/${maxR})，请人工处理` : '🚨 BLOCK · 已自动打回修正')
        : '✅ PASS · 事后审查通过';
      const modelMeta = `${v.model || cur.model}${v.effort ? ' · ' + v.effort : ''} · ${v.durationSec ?? ''}s`;

      html += `
        <div class="card ${cardCls}">
          <div class="card-head">
            <span>${title}</span>
            <span class="badge ${badgeCls}">${esc(modelMeta)}</span>
          </div>
          <div class="card-body">${esc(v.summary)}</div>
      `;

      const issues = v.blocking_issues || [];
      if (issues.length) {
        html += `<ul class="clean issues">`;
        for (const it of issues) {
          html += `<li><strong>[${esc(String(it.severity || 'HIGH').toUpperCase())}] ${esc(it.location || '?')}</strong> — ${esc(it.issue)}`;
          if (it.suggested_fix) html += `<span class="fix-hint">↳ 修复建议：${esc(it.suggested_fix)}</span>`;
          html += `</li>`;
        }
        html += `</ul>`;
      }
      html += `</div>`;

      if (v.routing && v.routing.best_owner) {
        const oi = ownerInfo(v.routing.best_owner) || { label: v.routing.best_owner, cls: 'badge-gray' };
        html += `
          <div class="card routing">
            <div class="card-head">
              <span>🔀 任务归属判断</span>
              <span class="badge ${oi.cls}">${esc(oi.label)}</span>
            </div>
            <div class="card-body">${esc(v.routing.reason || '')}</div>
            ${v.routing.handoff_task ? `<div class="handoff-box">⚡ <strong>自动交接给 Codex：</strong>${esc(v.routing.handoff_task)}</div>` : ''}
          </div>
        `;
      }

      const thoughts = v.codex_thoughts || [];
      if (thoughts.length) {
        state.lastCopyPayload = thoughts.map((x, i) => `${i + 1}. ${x}`).join('\n');
        html += `
          <div class="card thoughts">
            <div class="card-head">
              <span>💡 Codex 独立想法 / 补充思路</span>
              <button type="button" class="mini-btn" id="copyThoughtsBtn">复制想法</button>
            </div>
            <ul class="clean">
              ${thoughts.map((t) => `<li>${esc(t)}</li>`).join('')}
            </ul>
          </div>
        `;
      }
    }

    const acts = [
      ...cur.tools.slice(-10).map((x) => ({
        cls: x.error ? 'err' : '',
        txt: `${fmtClock(x.ts)} 🔧 ${x.tool}${x.detail ? ' · ' + x.detail : ''}${x.error ? ' [' + x.error + ']' : ''}`,
      })),
      ...cur.progress.slice(-6).map((x) => ({
        cls: 'codex',
        txt: `${fmtClock(x.ts)} 🛡️ ${x.msg}`,
      })),
    ];
    if (acts.length) {
      html += `
        <div class="card">
          <div class="card-head">
            <span>📡 本轮活动流</span>
            <span class="badge badge-gray">${cur.tools.length} 次工具</span>
          </div>
          <div class="timeline">
            ${acts.map((a) => `<div class="tl-item ${a.cls}">${esc(a.txt)}</div>`).join('')}
          </div>
        </div>
      `;
    }

    return html;
  }

  function renderRulesView() {
    const pol = state.policy;
    if (!pol) {
      return '<div class="empty-state"><div class="empty-title">正在加载路由规则…</div></div>';
    }
    const ag = pol.agents || {};
    const agOn = Boolean(ag.antigravity?.enabled);
    const cxOn = Boolean(ag.codex?.enabled);
    const envOverride = pol.envOverrideMaxRounds;

    let html = renderSetupBanner() + `
      <div class="card">
        <div class="card-head">
          <span>Agent 接入状态</span>
          <span class="badge badge-gray">策略 rev ${esc(pol.revision || 1)}</span>
        </div>
        <div class="rule-row">
          <div class="rule-left">
            <div class="rule-name"><span class="dot-sm ${agOn ? 'dot-green' : 'dot-gray'}"></span>Antigravity (Gemini)</div>
            <div class="rule-sub">${esc(ag.antigravity?.role || 'UI / 产品 / 统筹整合')}</div>
          </div>
          <button type="button" class="toggle blue ${agOn ? 'on' : ''}" data-agent-toggle="antigravity" aria-label="切换 Antigravity"></button>
        </div>
        <div class="rule-row">
          <div class="rule-left">
            <div class="rule-name"><span class="dot-sm ${cxOn ? 'dot-purple' : 'dot-gray'}"></span>Codex (${esc(state.config.model)})</div>
            <div class="rule-sub">${esc(ag.codex?.role || '架构 / 审计 / 排错')}</div>
          </div>
          <button type="button" class="toggle purple ${cxOn ? 'on' : ''}" data-agent-toggle="codex" aria-label="切换 Codex"></button>
        </div>
        <div class="rule-row">
          <div class="rule-left">
            <div class="rule-name"><span class="dot-sm dot-gray"></span>Claude Code <span class="badge badge-gray">后端待接入</span></div>
            <div class="rule-sub">接入后一键启用，代码实现自动切给 Claude</div>
          </div>
          <button type="button" class="toggle disabled" data-agent-toggle="claude" aria-label="Claude 待接入"></button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <span>领域分配规则</span>
          <span class="badge badge-blue">下轮自动生效</span>
        </div>
        ${(pol.domains || []).map((d) => {
          const eff = d.effective || {};
          const sub = eff.fellBack ? `生效：${eff.ruleNote}` : `生效：${eff.owner || d.primary}`;
          return `
            <div class="rule-row">
              <div class="rule-left">
                <div class="rule-name">${esc(d.icon || '🧩')} ${esc(d.label)}</div>
                <div class="rule-sub">${esc(sub)}</div>
              </div>
              <select class="domain-select" data-domain-id="${esc(d.id)}">
                <option value="antigravity" ${d.primary === 'antigravity' ? 'selected' : ''}>Antigravity</option>
                <option value="codex" ${d.primary === 'codex' ? 'selected' : ''}>Codex</option>
                <option value="claude" ${d.primary === 'claude' ? 'selected' : ''}>Claude (预留)</option>
              </select>
            </div>
          `;
        }).join('')}
      </div>

      <div class="card">
        <div class="card-head">
          <span>审批与安全阀</span>
          <span class="badge badge-gray">首审不计入返工</span>
        </div>
        <div class="rule-row">
          <div class="rule-left">
            <div class="rule-name">最大自动返工次数</div>
            <div class="rule-sub">${envOverride !== null && envOverride !== undefined
              ? `⚠️ 当前被环境变量 CODEX_SUPERVISOR_MAX_ROUNDS=${envOverride} 覆盖`
              : '超过上限仍未通过时停止循环，交由人工处理'}</div>
          </div>
          <div class="stepper">
            <button type="button" class="step-btn" id="roundsDecBtn" ${pol.maxRepairRounds <= 0 ? 'disabled' : ''}>−</button>
            <span class="step-val">${esc(pol.maxRepairRounds)} 次</span>
            <button type="button" class="step-btn" id="roundsIncBtn" ${pol.maxRepairRounds >= 10 ? 'disabled' : ''}>+</button>
          </div>
        </div>
        <label class="check-row">
          <input type="checkbox" id="chkSerializeWrites" ${pol.serializeFileWrites ? 'checked' : ''}>
          <span>写文件任务串行防冲突（路由协作偏好，下轮生效）</span>
        </label>
        <label class="check-row">
          <input type="checkbox" id="chkSkipSimple" ${pol.skipSimpleChatSplit ? 'checked' : ''}>
          <span>简单闲聊直达不拆单（路由协作偏好，下轮生效）</span>
        </label>
        <label class="check-row">
          <input type="checkbox" id="chkIncludeGitContext" ${pol.includeGitContext ? 'checked' : ''}>
          <span>附带 Git 变更上下文审查（默认关闭；开启后在 Git 仓库回合主动附带 git diff 与未跟踪文本，并以仓库根目录作为只读审查工作目录，下轮生效）</span>
        </label>
      </div>
      <div class="policy-toast ${state.policyToastWarn ? 'warn' : ''}" id="policyToast">${esc(state.policyToastMsg)}</div>
    `;
    return html;
  }

  function renderMain() {
    renderConfigHeader();
    renderPrimaryNav();
    $('countCurrent').textContent = String(state.totalCurrentTurns);
    $('countAll').textContent = String(state.totalAllTurns);
    $('tabCurrent').classList.toggle('active', state.scope === 'current');
    $('tabAll').classList.toggle('active', state.scope === 'all');

    const idx = getDisplayedTurnIndex();
    const cur = idx >= 0 ? state.turns[idx] : null;

    if (!cur) {
      $('app').className = 'app state-idle';
      const missingConv = state.scope === 'current' && !state.hasConversationId;
      $('statusText').textContent = missingConv
        ? '未识别到当前会话 ID（已隔离留空，可切「全部」查看历史）'
        : '待命 · 发送消息后自动显示实时动态';
      $('pagerLabel').textContent = '0/0';
      $('prevTurnBtn').disabled = true;
      $('nextTurnBtn').disabled = true;
    } else {
      const isLatest = idx === state.turns.length - 1;
      $('app').className = 'app state-' + (cur.phase || 'idle');
      $('pagerLabel').textContent = `${idx + 1}/${state.turns.length}`;
      $('prevTurnBtn').disabled = idx <= 0;
      $('nextTurnBtn').disabled = isLatest;

      const elapsedStr = cur.startedAtMs
        ? ` (${Math.max(0, (Date.now() - cur.startedAtMs) / 1000).toFixed(1)}s)`
        : '';
      if (cur.phase === 'gemini') {
        const lastTool = cur.tools.length ? ` · ${cur.tools[cur.tools.length - 1].tool}` : '';
        const prefix = (cur.verdict && String(cur.verdict.verdict).toUpperCase() === 'BLOCK') ? '返工修正中' : 'Gemini 工作中';
        $('statusText').textContent = `${prefix}${elapsedStr}${lastTool}`;
      } else if (cur.phase === 'waiting') {
        $('statusText').textContent = `⏳ 等待后台子任务 · ${cur.waitingDetail || '待后台完成后自动审查'}`;
      } else if (cur.phase === 'unknown') {
        $('statusText').textContent = `❓ 状态未知 · ${cur.waitingDetail || '缺少会话记录，无法确认后台任务状态'}`;
      } else if (cur.phase === 'codex') {
        $('statusText').textContent = `Codex 事后独立审查中${elapsedStr} · ${modeLabel(cur.mode)}`;
      } else if (cur.phase === 'pass' && cur.verdict) {
        $('statusText').textContent = `✅ 通过 (${cur.verdict.durationSec ?? ''}s) · ${cur.verdict.summary || ''}`;
      } else if (cur.phase === 'block' && cur.verdict) {
        $('statusText').textContent = cur.verdict.exhausted
          ? `⚠️ BLOCK · 已达自动返工上限 (${cur.repairCount}/${cur.maxRepairRounds})，请人工处理`
          : '🚨 BLOCK · 已拦截打回，等待 Gemini 修正';
      } else if (cur.phase === 'error') {
        $('statusText').textContent = '⚠️ 审查异常（未产出裁决，非 PASS）';
      } else {
        $('statusText').textContent = cur.aborted ? `⏹️ 审查未启动 (${cur.aborted})` : '待命监控中';
      }
    }

    if (state.view === 'routing') {
      $('mainContent').innerHTML = renderRoutingView(cur);
    } else if (state.view === 'rules') {
      $('mainContent').innerHTML = renderRulesView();
    } else {
      $('mainContent').innerHTML = renderReviewView(cur);
    }

    bindDynamicEvents();
  }

  function bindDynamicEvents() {
    const copyBtn = $('copyThoughtsBtn');
    if (copyBtn) {
      copyBtn.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(state.lastCopyPayload);
          copyBtn.textContent = '已复制 ✓';
          setTimeout(() => { copyBtn.textContent = '复制想法'; }, 1500);
        } catch {
          copyBtn.textContent = '请手动选中复制';
        }
      });
    }
    const jumpReview = $('jumpReviewBtn');
    if (jumpReview) {
      jumpReview.addEventListener('click', () => switchView('review'));
    }
    for (const el of $('mainContent').querySelectorAll('[data-goto-rules="1"]')) {
      el.addEventListener('click', () => switchView('rules'));
    }
    for (const btn of $('mainContent').querySelectorAll('[data-agent-toggle]')) {
      btn.addEventListener('click', () => {
        const aid = btn.dataset.agentToggle;
        if (aid === 'claude') {
          showPolicyToast('Claude Code 后端尚未接入；接通后即可在此一键启用', true);
          return;
        }
        const curEnabled = Boolean(state.policy?.agents?.[aid]?.enabled);
        savePolicy({ agents: { [aid]: { enabled: !curEnabled } } });
      });
    }
    for (const sel of $('mainContent').querySelectorAll('.domain-select')) {
      sel.addEventListener('change', () => {
        const did = sel.dataset.domainId;
        const primary = sel.value;
        savePolicy({ domains: [{ id: did, primary }] });
      });
    }
    const dec = $('roundsDecBtn');
    if (dec) {
      dec.addEventListener('click', () => {
        const curVal = Number(state.policy?.maxRepairRounds ?? 5);
        if (curVal > 0) savePolicy({ maxRepairRounds: curVal - 1 });
      });
    }
    const inc = $('roundsIncBtn');
    if (inc) {
      inc.addEventListener('click', () => {
        const curVal = Number(state.policy?.maxRepairRounds ?? 5);
        if (curVal < 10) savePolicy({ maxRepairRounds: curVal + 1 });
      });
    }
    const chkSer = $('chkSerializeWrites');
    if (chkSer) {
      chkSer.addEventListener('change', () => savePolicy({ serializeFileWrites: chkSer.checked }));
    }
    const chkSkip = $('chkSkipSimple');
    if (chkSkip) {
      chkSkip.addEventListener('change', () => savePolicy({ skipSimpleChatSplit: chkSkip.checked }));
    }
    const chkGit = $('chkIncludeGitContext');
    if (chkGit) {
      chkGit.addEventListener('change', () => savePolicy({ includeGitContext: chkGit.checked }));
    }
  }

  function switchView(nextView) {
    state.view = nextView;
    renderMain();
  }

  function resetViewForContext(nextScope, nextConv) {
    state.requestSeq += 1;
    if (state.pollController) {
      try { state.pollController.abort(); } catch {}
      state.pollController = null;
    }
    state.pollInFlight = false;
    state.scope = nextScope;
    state.activeConv = nextConv;
    state.hasConversationId = Boolean(nextConv);
    state.turns = [];
    state.selectedKey = null;
    state.etag = '';
    renderMain();
  }

  async function pollState(force = false) {
    const conv = currentConv();
    if (conv !== state.activeConv) {
      resetViewForContext(state.scope, conv);
      force = true;
    }
    if (!force && state.pollInFlight) return;
    if (force && state.pollController) {
      try { state.pollController.abort(); } catch {}
      state.pollController = null;
    }

    const reqSeq = ++state.requestSeq;
    const reqScope = state.scope;
    const reqConv = conv;
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    state.pollController = controller;
    state.pollInFlight = true;

    try {
      const q = new URLSearchParams({ scope: reqScope });
      if (reqConv) q.set('conversationId', reqConv);
      if (!force && state.etag) q.set('etag', state.etag);
      const init = {
        method: 'GET',
        headers: { 'X-Sidecar-Background-Poll': '1' },
      };
      if (controller) init.signal = controller.signal;
      const res = await sidecarFetch(`/api/state?${q.toString()}`, init);
      if (reqSeq !== state.requestSeq || reqScope !== state.scope || reqConv !== currentConv()) return;
      if (!res.ok) return;
      const data = await res.json();
      if (reqSeq !== state.requestSeq || reqScope !== state.scope || reqConv !== currentConv()) return;
      if (data.unchanged) return;
      state.etag = data.etag || '';
      state.hasConversationId = Boolean(data.hasConversationId);
      state.turns = Array.isArray(data.turns) ? data.turns : [];
      state.totalAllTurns = Number(data.totalAllTurns || 0);
      state.totalCurrentTurns = Number(data.totalCurrentTurns || 0);
      if (data.config) state.config = data.config;
      if (data.policy) state.policy = data.policy;
      if (data.setup) state.setup = data.setup;
      if (data.models) state.models = data.models;
      renderMain();
      if (state.pickerOpen) renderPicker();
    } catch {
      // Ignore aborted or transient poll errors
    } finally {
      if (reqSeq === state.requestSeq) {
        state.pollInFlight = false;
        state.pollController = null;
      }
    }
  }

  async function saveConfig(patch) {
    const next = { ...state.config, ...patch };
    state.config = next;
    renderConfigHeader();
    renderPicker();
    try {
      const res = await sidecarFetch('/api/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(next),
      });
      if (!res.ok) {
        showToast(`保存失败 (HTTP ${res.status})`, true);
        return;
      }
      const data = await res.json();
      if (data.config) state.config = data.config;
      if (data.models) state.models = data.models;
      state.etag = '';
      renderConfigHeader();
      renderPicker();
      if (state.view === 'rules') renderMain();
      const modeTxt = state.config.effortMode === 'auto' ? 'Auto(聊天Low/代码High)' : state.config.effort;
      showToast(`已保存 ${state.config.model} · ${modeTxt} ✓`);
    } catch (e) {
      showToast(`保存失败: ${e?.message || e}`, true);
    }
  }

  async function savePolicy(patch) {
    try {
      const res = await sidecarFetch('/api/policy', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      });
      if (!res.ok) {
        showPolicyToast(`策略保存失败 (HTTP ${res.status})`, true);
        return;
      }
      const data = await res.json();
      if (data.policy) state.policy = data.policy;
      state.etag = '';
      showPolicyToast(`规则已保存（策略 rev ${state.policy?.revision ?? ''}，下轮生效）✓`);
      renderMain();
    } catch (e) {
      showPolicyToast(`保存异常: ${e?.message || e}`, true);
    }
  }

  async function refreshModels() {
    showToast('正在从 OpenAI API 同步最新模型…');
    try {
      const res = await sidecarFetch('/api/refresh-models', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const data = await res.json();
      if (!data.ok) {
        showToast(data.error || '刷新失败', true);
      } else {
        state.models = { list: data.list || [], source: data.source || 'live', syncedAt: data.syncedAt || null };
        state.etag = '';
        renderPicker();
        showToast(`已从 OpenAI API 同步 ${data.count} 个模型 ✓`);
      }
    } catch (e) {
      showToast(`刷新异常: ${e?.message || e}`, true);
    }
  }

  // Primary navigation bindings
  $('ptabRouting').addEventListener('click', () => switchView('routing'));
  $('ptabReview').addEventListener('click', () => switchView('review'));
  $('ptabRules').addEventListener('click', () => switchView('rules'));

  $('modelBtn').addEventListener('click', () => {
    state.pickerOpen = !state.pickerOpen;
    $('pickerPanel').classList.toggle('hidden', !state.pickerOpen);
    if (state.pickerOpen) renderPicker();
  });
  $('closePickerBtn').addEventListener('click', () => {
    state.pickerOpen = false;
    $('pickerPanel').classList.add('hidden');
  });
  $('refreshModelsBtn').addEventListener('click', refreshModels);

  $('effortGrid').addEventListener('click', (e) => {
    const btn = e.target.closest('.effort-btn');
    if (!btn) return;
    saveConfig({ effortMode: btn.dataset.mode, effort: btn.dataset.effort });
  });

  $('modelGrid').addEventListener('click', (e) => {
    const btn = e.target.closest('.model-item');
    if (!btn) return;
    saveConfig({ model: btn.dataset.model });
  });

  $('tabCurrent').addEventListener('click', () => {
    resetViewForContext('current', currentConv());
    pollState(true);
  });
  $('tabAll').addEventListener('click', () => {
    resetViewForContext('all', currentConv());
    pollState(true);
  });

  $('prevTurnBtn').addEventListener('click', () => {
    const idx = getDisplayedTurnIndex();
    if (idx <= 0) return;
    state.selectedKey = state.turns[idx - 1].key;
    renderMain();
  });
  $('nextTurnBtn').addEventListener('click', () => {
    const idx = getDisplayedTurnIndex();
    if (idx < 0 || idx >= state.turns.length - 1) return;
    state.selectedKey = (idx + 1 === state.turns.length - 1) ? null : state.turns[idx + 1].key;
    renderMain();
  });

  window.__codexBoardState = () => ({
    view: state.view,
    scope: state.scope,
    activeConv: state.activeConv,
    hasConversationId: state.hasConversationId,
    turns: state.turns,
    policy: state.policy,
    requestSeq: state.requestSeq,
  });

  pollState(true);
  setInterval(() => pollState(false), 700);
  setInterval(() => {
    if (state.view === 'rules') return;
    const idx = getDisplayedTurnIndex();
    if (idx >= 0 && state.turns[idx].startedAtMs) {
      const p = state.turns[idx].phase;
      if (p === 'gemini' || p === 'codex') renderMain();
    }
  }, 500);
})();
