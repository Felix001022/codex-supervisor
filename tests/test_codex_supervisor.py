#!/usr/bin/env python3
"""Regression tests for Codex Supervisor launchers, hooks, MCP, and sidecar."""

from __future__ import annotations

import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
HOOK_SCRIPT = ROOT / "hooks" / "codex_supervisor_hook.py"
STORE_MODULE = ROOT / "sidecars" / "codex_board" / "store.mjs"
NODE_BIN = os.environ.get("CODEX_SUPERVISOR_NODE") or shutil.which("node")
if not NODE_BIN:
    NODE_BIN = "/opt/homebrew/bin/node"
    if not os.access(NODE_BIN, os.X_OK):
        NODE_BIN = "/Applications/Codex.app/Contents/Resources/node"


def test_portable_launchers_and_setup_status() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-launchers-") as tmpdir:
        tmp = Path(tmpdir).resolve()
        home = tmp / "home"
        codex_home = tmp / "codex-home"
        fake_bin = tmp / "tools"
        for directory in (home, codex_home, fake_bin):
            directory.mkdir()
        for name in ("mkdir", "chmod", "sed", "dirname"):
            tool = shutil.which(name)
            assert tool, f"Required shell utility not found: {name}"
            (fake_bin / name).symlink_to(Path(tool).resolve())

        codex = fake_bin / "codex"
        codex.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$CODEX_HOME" "$OPENAI_API_KEY" "$@"\n')
        codex.chmod(0o755)
        node = fake_bin / "node"
        node_context = tmp / "node-context"
        node.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$PWD" "$CODEX_HOME" > '
            f'{shlex.quote(str(node_context))}\nexec {shlex.quote(str(Path(NODE_BIN).resolve()))} "$@"\n'
        )
        node.chmod(0o755)
        env = {
            "HOME": str(home),
            "CODEX_SUPERVISOR_HOME": str(codex_home),
            "CODEX_HOME": str(tmp / "unused-codex-home"),
            "PATH": str(fake_bin),
        }

        def setup_status(has_auth: bool, *secrets: str) -> None:
            result = subprocess.run(
                [NODE_BIN, "--input-type=module", "-e",
                 f"import {{ readSetupStatus }} from {json.dumps(STORE_MODULE.as_uri())};"
                 "console.log(JSON.stringify(readSetupStatus(process.argv[1])));",
                 str(codex_home)],
                env=env, capture_output=True, text=True, timeout=10, check=True,
            )
            assert all(secret not in result.stdout for secret in secrets)
            assert json.loads(result.stdout) == {
                "hasAuth": has_auth, "hasCodexBin": True, "codexHome": str(codex_home),
            }

        setup_status(False)
        auth_file = codex_home / "auth.json"
        auth_secret = "dummy-auth-secret"
        auth_file.write_text(json.dumps({"OPENAI_API_KEY": auth_secret}), encoding="utf-8")
        setup_status(True, auth_secret)
        auth_file.unlink()

        env_secret = "dummy-api-key-$(>key-was-evaluated)"
        (codex_home / "openai.env").write_text(f"OPENAI_API_KEY='{env_secret}'\n", encoding="utf-8")
        setup_status(True, env_secret)
        for key_env in ({}, {"OPENAI_API_KEY": ""}, {"OPENAI_API_KEY": "already-set"}):
            result = subprocess.run(
                ["/bin/sh", str(ROOT / "bin" / "start_codex_mcp.sh")],
                cwd=tmp, env={**env, **key_env}, capture_output=True, text=True, timeout=10,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.splitlines() == [
                str(home), str(codex_home), key_env.get("OPENAI_API_KEY") or env_secret,
                "mcp-server", "-c", "approval_policy=never",
            ]
        assert not any((directory / "key-was-evaluated").exists() for directory in (tmp, home))

        initialize = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "launcher-test", "version": "1"}},
        }
        router = subprocess.run(
            ["/bin/sh", str(ROOT / "bin" / "start_router_mcp.sh")],
            input=json.dumps(initialize) + "\n", cwd=tmp, env={**env, "PATH": fake_bin.name},
            capture_output=True, text=True, timeout=10,
        )
        assert router.returncode == 0 and not router.stderr, router.stderr
        response = json.loads(router.stdout)
        assert response["jsonrpc"] == "2.0" and response["id"] == initialize["id"]
        assert response["result"]["serverInfo"]["name"] == "codex-supervisor-router"
        assert response["result"]["protocolVersion"] == initialize["params"]["protocolVersion"]
        assert node_context.read_text().splitlines() == [str(home), str(codex_home)]

        missing_env = {**env, "PATH": "", "CODEX_SUPERVISOR_BIN": str(tmp / "missing-codex")}
        with patch.dict(os.environ, missing_env, clear=True):
            hook = runpy.run_path(str(HOOK_SCRIPT))
            with patch("os.access", return_value=False):
                assert hook["resolve_codex_bin"]() is None
                review, error, _ = hook["run_codex_streaming_review"](
                    str(home), "", "CHAT", "missing-codex", "test-turn", "test-model", "low"
                )
                assert review is None and "Codex CLI not found" in error and "CODEX_SUPERVISOR_BIN" in error

    print("[PASS] Portable launchers, missing Codex handling, and secret-free setup status verified")


def test_include_git_context_privacy_and_redaction() -> None:
    with tempfile.TemporaryDirectory(prefix="codex-git-privacy-") as tmpdir:
        tmp = Path(tmpdir).resolve()
        home = tmp / "home"
        codex_home = tmp / "codex-home"
        repo = tmp / "repo"
        isolation_root = tmp / "isolated"
        for directory in (home, codex_home, repo, isolation_root):
            directory.mkdir()
        stub = tmp / "codex"
        capture = tmp / "review-input.json"
        stub_code = f"""\
import json, os, sys
from pathlib import Path

Path({str(capture)!r}).write_text(json.dumps({{
    'cwd': os.getcwd(), 'entries': os.listdir(), 'prompt': sys.stdin.read(),
}}), encoding='utf-8')
Path(sys.argv[sys.argv.index('-o') + 1]).write_text(json.dumps({{
    'verdict': 'PASS', 'summary': 'ok', 'codex_thoughts': [],
    'routing': {{'best_owner': 'antigravity', 'reason': 'ok', 'handoff_task': ''}},
    'blocking_issues': [], 'non_blocking_notes': [],
}}), encoding='utf-8')
print(json.dumps({{'type': 'turn.completed'}}))
"""
        stub.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -c {shlex.quote(stub_code)} "$@"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update({
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "GIT_CONFIG_NOSYSTEM": "1",
            "CODEX_SUPERVISOR_HOME": str(codex_home), "CODEX_SUPERVISOR_BIN": str(stub),
            "CODEX_SUPERVISOR_NO_UI": "1", "TMPDIR": str(isolation_root),
        })

        def git(*args: str) -> None:
            result = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=10)
            assert result.returncode == 0, result.stderr

        git("init", "-q")
        tracked = repo / "tracked.txt"
        untracked = repo / "untracked.txt"
        original = "initial tracked content\n"
        tracked.write_text(original, encoding="utf-8")
        git("add", tracked.name)
        git("-c", "user.name=Regression Test", "-c", "user.email=regression@example.test", "commit", "-qm", "Baseline")

        marker = "PRIVATE_REPO_SENTINEL"
        secret = "sk-test-secret-1234567890abcdef"
        for opted_in in (False, True):
            if opted_in:
                (codex_home / "routing_policy.json").write_text('{"includeGitContext": true}', encoding="utf-8")
            conv_id = "opted-in" if opted_in else "default-private"
            transcript = tmp / f"{conv_id}.jsonl"
            transcript.write_text(
                json.dumps({"step_index": "1", "source": "USER_EXPLICIT", "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Review the change</USER_REQUEST>"}) + "\n"
                + json.dumps({"step_index": "2", "type": "PLANNER_RESPONSE", "content": "Ready for review"}) + "\n",
                encoding="utf-8",
            )
            payload = {
                "conversationId": conv_id, "cwd": str(repo), "workspacePaths": [str(repo)],
                "transcriptPath": str(transcript), "artifactDirectoryPath": str(tmp / "artifacts"),
                "lastUserInput": "Review the change",
            }

            def call_hook(event: str, **fields: object) -> dict:
                result = subprocess.run(
                    [sys.executable, str(HOOK_SCRIPT), event], env=env, cwd=repo,
                    input=json.dumps({**payload, **fields}), capture_output=True, text=True, timeout=20,
                )
                assert result.returncode == 0, result.stderr
                return json.loads(result.stdout)

            tracked.write_text(original, encoding="utf-8")
            untracked.unlink(missing_ok=True)
            call_hook("pre-invocation", invocationNum=0)
            tracked.write_text(f"{original}{marker} tracked {secret}\n", encoding="utf-8")
            untracked.write_text(f"{marker} untracked {secret}\n", encoding="utf-8")
            capture.unlink(missing_ok=True)
            assert call_hook("stop", terminationReason="NO_TOOL_CALL", fullyIdle=True) == {"decision": ""}

            invocation = json.loads(capture.read_text(encoding="utf-8"))
            cwd = Path(invocation["cwd"]).resolve()
            prompt = invocation["prompt"]
            events = [json.loads(line) for line in (codex_home / "events.jsonl").read_text().splitlines()]
            modes = [event["mode"] for event in events
                     if event["type"] == "review_start" and event.get("conversationId") == conv_id]
            assert len(modes) == 1, modes
            assert secret not in prompt
            heading = "## Repository Diff & File Changes"
            if opted_in:
                assert modes == ["CODE_WITH_DIFF"]
                assert cwd == repo
                assert heading in prompt
                assert f"+{marker} tracked [REDACTED]" in prompt
                assert f"{marker} untracked [REDACTED]" in prompt
            else:
                assert modes[0] != "CODE_WITH_DIFF"
                assert cwd != repo and cwd.parent == isolation_root
                assert invocation["entries"] == []
                assert marker not in prompt and heading not in prompt

    print("[PASS] Git context is isolated by default and opt-in diff/untracked context is redacted")


def test_hook_emits_turn_ids() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="codex-hook-tid-"))
    fake_home = tmp / "home"
    art_dir = tmp / "artifacts"
    try:
        env = os.environ.copy()
        env["CODEX_SUPERVISOR_HOME"] = str(fake_home)
        env["CODEX_SUPERVISOR_NO_UI"] = "1"

        def call(mode: str, payload: dict) -> dict:
            r = subprocess.run(
                ["python3", str(HOOK_SCRIPT), mode],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            assert r.returncode == 0, f"{mode} failed: {r.stderr}"
            return json.loads(r.stdout.strip())

        base = {
            "conversationId": "conv-iso-1",
            "workspacePaths": [],
            "artifactDirectoryPath": str(art_dir),
            "cwd": str(tmp),
            "lastUserInput": "Hello interleaved test",
        }
        pre_res = call("pre-invocation", {**base, "invocationNum": 0})
        assert isinstance(pre_res, dict) and "injectSteps" in pre_res, f"Expected initial policy injectSteps, got {pre_res}"
        assert call("post-tool-use", {**base, "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": "foo.py"}}}) == {}
        assert call("stop", {**base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}) == {"decision": ""}
        assert call("stop", {**base, "terminationReason": "USER_CANCELED", "fullyIdle": True}) == {"decision": ""}

        events = [
            json.loads(line)
            for line in (fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        types = [e["type"] for e in events]
        assert types == ["turn_start", "tool_use", "waiting_background", "turn_aborted"], f"Unexpected types: {types}"
        tids = {e.get("turnId") for e in events}
        assert len(tids) == 1 and "" not in tids and None not in tids, f"Inconsistent/missing turnIds: {tids}"
        print("[PASS] Hook emits consistent (conversationId, turnId) across all event types")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_model_config_closed_loop() -> None:
    """Verify config.toml changes propagate to codex exec -m and model_reasoning_effort."""
    tmp = Path(tempfile.mkdtemp(prefix="codex-model-loop-"))
    fake_home = tmp / "home"
    fake_home.mkdir()
    art_dir = tmp / "artifacts"
    args_log = tmp / "captured_args.json"
    stub = tmp / "fake_codex"
    try:
        (fake_home / "config.toml").write_text(
            'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\nsandbox_mode = "read-only"\n',
            encoding="utf-8",
        )
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(args_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
            "out_idx = sys.argv.index('-o') + 1\n"
            "out_path = sys.argv[out_idx]\n"
            "verdict = {\n"
            "  'verdict': 'PASS',\n"
            "  'summary': 'ok',\n"
            "  'codex_thoughts': ['thought 1'],\n"
            "  'routing': {'best_owner': 'antigravity', 'reason': 'ok', 'handoff_task': ''},\n"
            "  'blocking_issues': [],\n"
            "  'non_blocking_notes': []\n"
            "}\n"
            "open(out_path, 'w').write(json.dumps(verdict))\n"
            "print(json.dumps({'type': 'turn.completed'}))\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o755)

        env = os.environ.copy()
        env["CODEX_SUPERVISOR_HOME"] = str(fake_home)
        env["CODEX_SUPERVISOR_BIN"] = str(stub)
        env["CODEX_SUPERVISOR_NO_UI"] = "1"

        payload = {
            "conversationId": "conv-model-1",
            "workspacePaths": [],
            "artifactDirectoryPath": str(art_dir),
            "cwd": str(tmp),
            "lastUserInput": "Test switching model to gpt-6.3-astra",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
        }
        r = subprocess.run(
            ["python3", str(HOOK_SCRIPT), "stop"],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout.strip()) == {"decision": ""}
        captured = json.loads(args_log.read_text(encoding="utf-8"))
        m_idx = captured.index("-m")
        assert captured[m_idx + 1] == "gpt-6.3-astra", f"Expected -m gpt-6.3-astra, got {captured}"
        assert 'model_reasoning_effort="high"' in captured, f"Expected high effort, got {captured}"
        events = [
            json.loads(line)
            for line in (fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        verdicts = [e for e in events if e.get("type") == "review_verdict"]
        assert verdicts and verdicts[-1]["model"] == "gpt-6.3-astra" and verdicts[-1]["effort"] == "high"
        print("[PASS] Closed-loop config.toml -> codex exec -m / effort propagation verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_sidecar_store_and_auto_effort() -> None:
    """Verify sidecar store.mjs aggregation, 3-state model cache, config write, and Auto effort in hook."""
    tmp = Path(tempfile.mkdtemp(prefix="codex-sidecar-store-"))
    fake_home = tmp / "home"
    fake_home.mkdir()
    try:
        store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
        js = f"""
import {{ aggregateEvents, filterOpenAIModelIds, readCachedModels, readConfig, writeCachedModels, writeConfig }} from {store_url!r};

const home = {str(fake_home)!r};
// 1. Preset -> Cache distinction
let m0 = readCachedModels(home);
if (m0.source !== 'preset') throw new Error('Expected preset source, got ' + m0.source);
writeCachedModels(['gpt-7.0-nova', 'gpt-6.3-astra'], home);
let m1 = readCachedModels(home);
if (m1.source !== 'cache' || m1.list[0] !== 'gpt-7.0-nova') throw new Error('Expected cache source');

// 2. Future-proof filter (keeps gpt-7*, o5*, excludes whisper/tts/healthcare/dated)
const filtered = filterOpenAIModelIds(['gpt-7.0-nova', 'gpt-6.3-astra', 'gpt-6.3-astra-healthcare', 'whisper-1', 'gpt-5.4-2026-03-05', 'o5-mini']);
if (!filtered.includes('gpt-7.0-nova') || !filtered.includes('o5-mini') || filtered.includes('whisper-1') || filtered.includes('gpt-6.3-astra-healthcare')) {{
  throw new Error('Unexpected filtered models: ' + JSON.stringify(filtered));
}}

// 3. Config write with Auto effort mode preserves strict TOML validity
const saved = writeConfig({{ model: 'gpt-6.3-astra', effort: 'high', effortMode: 'auto' }}, home);
const loaded = readConfig(home);
if (loaded.model !== 'gpt-6.3-astra' || loaded.effortMode !== 'auto') throw new Error('Config roundtrip failed: ' + JSON.stringify(loaded));

// 4. Interleaved aggregation
const turns = aggregateEvents([
  JSON.stringify({{ type: 'turn_start', conversationId: 'A', turnId: 't1', userPrompt: 'A1' }}),
  JSON.stringify({{ type: 'turn_start', conversationId: 'B', turnId: 't1', userPrompt: 'B1' }}),
  JSON.stringify({{ type: 'review_verdict', conversationId: 'A', turnId: 't1', verdict: 'PASS', summary: 'A ok', codex_thoughts: ['x'], routing: {{ best_owner: 'antigravity', reason: 'ok', handoff_task: '' }}, blocking_issues: [] }}),
], loaded);
const tA = turns.find(t => t.key === 'A::t1');
const tB = turns.find(t => t.key === 'B::t1');
if (tA.phase !== 'pass' || tB.phase !== 'gemini' || tB.verdict !== null) throw new Error('Sidecar aggregation leaked across conversations');

console.log('SIDECAR_STORE_OK');
"""
        r = subprocess.run([NODE_BIN, "--input-type=module", "-e", js], capture_output=True, text=True, timeout=15)
        assert r.returncode == 0, f"Sidecar store test failed:\nstdout={r.stdout}\nstderr={r.stderr}"
        assert "SIDECAR_STORE_OK" in r.stdout

        # Verify Python hook reads effortMode=auto -> CHAT gets low, CODE_WITH_DIFF gets high
        py_check = (
            "import os, sys\n"
            f"os.environ['CODEX_SUPERVISOR_HOME'] = {str(fake_home)!r}\n"
            f"sys.path.insert(0, {str(ROOT / 'hooks')!r})\n"
            "import codex_supervisor_hook as h\n"
            "assert h.read_configured_settings('CHAT') == ('gpt-6.3-astra', 'low')\n"
            "assert h.read_configured_settings('CODE_WITH_DIFF') == ('gpt-6.3-astra', 'high')\n"
            "print('AUTO_EFFORT_HOOK_OK')\n"
        )
        r2 = subprocess.run(["python3", "-c", py_check], capture_output=True, text=True, timeout=15)
        assert r2.returncode == 0, f"Auto effort hook check failed:\n{r2.stderr}"
        assert "AUTO_EFFORT_HOOK_OK" in r2.stdout
        print("[PASS] Sidecar store.mjs, 3-state model source, future-proof filter, and Auto effort mode verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_sidecar_polling_race_and_css() -> None:
    """Verify delayed 'all' response never leaks into 'current' after switching tabs, and CSS prevents timeline squishing."""
    css_text = (ROOT / "sidecars" / "codex_board" / "styles.css").read_text(encoding="utf-8")
    assert "flex-shrink: 0;" in css_text, "Expected flex-shrink: 0 on sidecar cards"
    assert ".timeline {\n  display: block;" in css_text, "Expected .timeline to use display: block so rows never squish"

    app_js = (ROOT / "sidecars" / "codex_board" / "app.js").read_text(encoding="utf-8")
    harness = r"""
const listeners = {};
const makeEl = (id) => ({
  id,
  style: {},
  className: '',
  textContent: '',
  innerHTML: '',
  disabled: false,
  dataset: {},
  classList: { toggle() {}, add() {}, remove() {} },
  addEventListener(ev, fn) { (listeners[id] ||= {})[ev] = fn; },
  querySelectorAll() { return []; },
  closest() { return null; },
});
const els = new Proxy({}, { get(t, k) { if (!t[k]) t[k] = makeEl(k); return t[k]; } });
global.document = { getElementById: (id) => els[id] };

const pending = [];
global.fetch = (url, init) => new Promise((resolve, reject) => {
  pending.push({ url, init, resolve, reject });
});
global.window = {
  location: { search: '' },
  sidecar: { conversationId: '' },
};
const realSetTimeout = global.setTimeout;
global.setInterval = () => 0;
global.setTimeout = (fn) => realSetTimeout(fn, 0);

""" + app_js + r"""

(async () => {
  // Initial load triggered scope=current (pending[0])
  if (pending.length !== 1 || !pending[0].url.includes('scope=current')) {
    throw new Error('Expected initial scope=current poll');
  }
  // Switch to 'all' (pending[1])
  listeners['tabAll'].click();
  if (pending.length !== 2 || !pending[1].url.includes('scope=all')) {
    throw new Error('Expected scope=all poll on tabAll click');
  }
  const allReq = pending[1];

  // BEFORE 'all' resolves, switch back to 'current' (with NO conversationId)
  listeners['tabCurrent'].click();
  if (pending.length !== 3 || !pending[2].url.includes('scope=current')) {
    throw new Error('Expected immediate scope=current poll not blocked by in-flight all request');
  }
  const curReq = pending[2];

  // Now resolve the STALE 'all' request containing another conversation's turn!
  allReq.resolve({
    ok: true,
    async json() {
      return {
        unchanged: false,
        etag: 'e-all',
        hasConversationId: false,
        totalAllTurns: 1,
        totalCurrentTurns: 0,
        turns: [{ key: 'otherConv::t1', conversationId: 'otherConv', turnId: 't1', phase: 'pass', userPrompt: 'SECRET OTHER CONV', tools: [], progress: [], verdict: { verdict: 'PASS', summary: 'leaked' } }],
      };
    },
  });
  await new Promise((r) => setTimeout(r, 10));

  let st = window.__codexBoardState();
  if (st.scope !== 'current') throw new Error('Expected scope=current');
  if (st.turns.length !== 0) throw new Error('STALE scope=all response leaked into scope=current!');
  if (els['mainContent'].innerHTML.includes('SECRET OTHER CONV')) {
    throw new Error('Rendered HTML leaked stale other-conversation turn!');
  }

  // Now resolve fresh scope=current response
  curReq.resolve({
    ok: true,
    async json() {
      return {
        unchanged: false,
        etag: 'e-cur',
        hasConversationId: false,
        totalAllTurns: 1,
        totalCurrentTurns: 0,
        turns: [],
      };
    },
  });
  await new Promise((r) => setTimeout(r, 10));

  st = window.__codexBoardState();
  if (st.turns.length !== 0) throw new Error('Expected empty turns after fresh scope=current');
  if (!els['mainContent'].innerHTML.includes('无法识别当前会话')) {
    throw new Error('Expected honest missing-conversationId empty message');
  }

  console.log('SIDECAR_POLLING_RACE_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run([NODE_BIN, "-e", harness], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"Polling race test failed:\nstdout={res.stdout}\nstderr={res.stderr}"
    assert "SIDECAR_POLLING_RACE_OK" in res.stdout
    print("[PASS] Sidecar delayed-response polling race & CSS layout regression verified")


def test_v4_repair_boundaries_and_replay_safety() -> None:
    """Test maxRepairRounds=0 (1st BLOCK terminal), maxRepairRounds=5 (6 reviews: 0/5..5/5), and duplicate replay safety."""
    tmp = Path(tempfile.mkdtemp(prefix="codex-v4-bounds-"))
    fake_home = tmp / "home"
    fake_home.mkdir()
    art_dir = tmp / "artifacts"
    stub = tmp / "always_block_codex"
    try:
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "out_path = sys.argv[sys.argv.index('-o') + 1]\n"
            "verdict = {\n"
            "  'verdict': 'BLOCK',\n"
            "  'summary': 'still broken',\n"
            "  'codex_thoughts': ['keep fixing'],\n"
            "  'routing': {'best_owner': 'antigravity', 'reason': 'fix', 'handoff_task': ''},\n"
            "  'blocking_issues': [{'location': 'app.py:1', 'severity': 'high', 'issue': 'bug', 'suggested_fix': 'fix'}],\n"
            "  'non_blocking_notes': []\n"
            "}\n"
            "open(out_path, 'w').write(json.dumps(verdict))\n"
            "print(json.dumps({'type': 'turn.completed'}))\n",
            encoding="utf-8",
        )
        os.chmod(stub, 0o755)

        def call_hook(mode: str, payload: dict, extra_env: dict | None = None) -> dict:
            env = os.environ.copy()
            env["CODEX_SUPERVISOR_HOME"] = str(fake_home)
            env["CODEX_SUPERVISOR_BIN"] = str(stub)
            env["CODEX_SUPERVISOR_NO_UI"] = "1"
            env.pop("CODEX_SUPERVISOR_MAX_ROUNDS", None)
            if extra_env:
                env.update(extra_env)
            r = subprocess.run(
                ["python3", str(HOOK_SCRIPT), mode],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            assert r.returncode == 0, r.stderr
            return json.loads(r.stdout.strip())

        # Case A: maxRepairRounds = 0 -> first BLOCK must be terminal immediately
        (fake_home / "routing_policy.json").write_text(json.dumps({"maxRepairRounds": 0}), encoding="utf-8")
        tr0 = tmp / "t0.jsonl"
        tr0.write_text(
            json.dumps({"step_index": "1", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Zero cap</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": "2", "type": "PLANNER_RESPONSE", "content": "Attempt 0"}) + "\n",
            encoding="utf-8",
        )
        base0 = {"conversationId": "conv-zero", "workspacePaths": [], "transcriptPath": str(tr0), "artifactDirectoryPath": str(art_dir), "cwd": str(tmp), "lastUserInput": "Zero cap"}
        call_hook("pre-invocation", {**base0, "invocationNum": 0})
        res0 = call_hook("stop", {**base0, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        assert res0 == {"decision": ""}, f"Expected terminal stop at maxRepairRounds=0, got {res0}"
        ev0 = [json.loads(l) for l in (fake_home / "events.jsonl").read_text().splitlines() if l.strip()]
        v0 = [e for e in ev0 if e.get("conversationId") == "conv-zero" and e.get("type") == "review_verdict"][-1]
        assert v0["exhausted"] is True and v0["reviewNumber"] == 1 and v0["repairCount"] == 0 and v0["maxRepairRounds"] == 0

        # Case B: default maxRepairRounds = 5 -> 6 reviews (0/5..5/5); reviews 1..5 return continue, review 6 stops exhausted
        (fake_home / "routing_policy.json").unlink()
        tr5 = tmp / "t5.jsonl"
        tr5.write_text(
            json.dumps({"step_index": "1", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Five cap</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": "2", "type": "PLANNER_RESPONSE", "content": "Draft 1"}) + "\n",
            encoding="utf-8",
        )
        base5 = {"conversationId": "conv-five", "workspacePaths": [], "transcriptPath": str(tr5), "artifactDirectoryPath": str(art_dir), "cwd": str(tmp), "lastUserInput": "Five cap"}
        pre_out = call_hook("pre-invocation", {**base5, "invocationNum": 0})
        assert "injectSteps" in pre_out and "maxRepairRounds=5" in pre_out["injectSteps"][0]["systemMessage"]["systemMessage"]

        # Mid-turn policy change to 1 must NOT override pinned turn snapshot of 5
        (fake_home / "routing_policy.json").write_text(json.dumps({"revision": 9, "maxRepairRounds": 1}), encoding="utf-8")

        for step_num in range(1, 7):
            res = call_hook("stop", {**base5, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
            if step_num <= 5:
                assert res.get("decision") == "continue", f"Review {step_num} should continue, got {res}"
                # Replay exact same Stop payload without new reply -> must NOT spend another repair round!
                dup = call_hook("stop", {**base5, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
                assert dup == {"decision": ""}, f"Duplicate replay should not force continue: {dup}"
                # Append a new assistant repair reply for the next review
                with tr5.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"step_index": str(step_num + 2), "type": "PLANNER_RESPONSE", "content": f"Repair {step_num}"}) + "\n")
            else:
                assert res == {"decision": ""}, f"6th review (5/5 repairs) must stop exhausted, got {res}"

        ev5 = [json.loads(l) for l in (fake_home / "events.jsonl").read_text().splitlines() if l.strip()]
        v5s = [e for e in ev5 if e.get("conversationId") == "conv-five" and e.get("type") == "review_verdict"]
        assert len(v5s) == 6, f"Expected 6 review verdicts, got {len(v5s)}"
        assert [(v["reviewNumber"], v["repairCount"], v["exhausted"]) for v in v5s] == [
            (1, 0, False), (2, 1, False), (3, 2, False), (4, 3, False), (5, 4, False), (6, 5, True),
        ]

        # Delta-only PreInvocation: unchanged policy on next turn does not re-inject; changed policy does!
        with tr5.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": "99", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Next turn</USER_REQUEST>"}) + "\n")
        pre_next = call_hook("pre-invocation", {**base5, "lastUserInput": "Next turn", "invocationNum": 0})
        assert "injectSteps" in pre_next and "maxRepairRounds=1" in pre_next["injectSteps"][0]["systemMessage"]["systemMessage"]
        with tr5.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": "100", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Same policy turn</USER_REQUEST>"}) + "\n")
        pre_same = call_hook("pre-invocation", {**base5, "lastUserInput": "Same policy turn", "invocationNum": 0})
        assert pre_same == {}, f"Expected no duplicate policy injection, got {pre_same}"

        print("[PASS] v4.0 repair boundaries (0 & 5 -> 6 reviews), replay safety, pinning, and delta injection verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_v4_router_mcp_and_delegation_separation() -> None:
    """Verify router_mcp.mjs tools, fallback resolution, unroutable safety, and PostToolUse delegation separation."""
    tmp = Path(tempfile.mkdtemp(prefix="codex-v4-router-"))
    fake_home = tmp / "home"
    fake_home.mkdir()
    art_dir = tmp / "artifacts"
    try:
        env = os.environ.copy()
        env["CODEX_SUPERVISOR_HOME"] = str(fake_home)
        env["CODEX_SUPERVISOR_NO_UI"] = "1"
        env["ANTIGRAVITY_CONVERSATION_ID"] = "conv-router-1"

        # Register active turn via PreInvocation first
        base = {"conversationId": "conv-router-1", "workspacePaths": [], "artifactDirectoryPath": str(art_dir), "cwd": str(tmp), "lastUserInput": "Build SaaS arch + UI + code"}
        r_pre = subprocess.run(["python3", str(HOOK_SCRIPT), "pre-invocation"], input=json.dumps({**base, "invocationNum": 0}), capture_output=True, text=True, env=env, timeout=15)
        assert r_pre.returncode == 0, r_pre.stderr

        # Talk to mcp/router_mcp.mjs over stdio JSON-RPC
        proc = subprocess.Popen(
            [NODE_BIN, str(ROOT / "mcp" / "router_mcp.mjs")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout
        try:
            def rpc(req: dict) -> dict:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            init_r = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
            assert init_r["result"]["serverInfo"]["name"] == "codex-supervisor-router"
            tools_r = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tools_by_name = {t["name"]: t for t in tools_r["result"]["tools"]}
            names = list(tools_by_name.keys())
            assert names == ["get_policy", "plan_tasks", "update_task"], names
            upd_req = set(tools_by_name["update_task"]["inputSchema"].get("required", []))
            assert {"conversation_id", "turn_id", "task_id", "status"}.issubset(upd_req), upd_req

            plan_r = rpc({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "plan_tasks",
                    "arguments": {
                        "conversation_id": "conv-router-1",
                        "summary": "Split UI, architecture, and coding",
                        "tasks": [
                            {"id": "t1", "title": "产品与UI", "domain": "ui_design", "status": "running"},
                            {"id": "t2", "title": "系统架构", "domain": "architecture", "status": "delegated"},
                            {"id": "t3", "title": "核心代码", "domain": "coding", "status": "planned", "execution_mode": "write"},
                        ],
                    },
                },
            })
            plan_sc = plan_r["result"]["structuredContent"]
            planned = plan_sc["tasks"]
            router_turn_id = plan_sc["turnId"]
            assert planned[0]["owner"] == "antigravity" and not planned[0]["fellBack"]
            assert planned[1]["owner"] == "codex" and not planned[1]["fellBack"]
            assert planned[2]["owner"] == "codex" and planned[2]["fellBack"] is True and "Claude" in planned[2]["ruleNote"]

            # Missing turn_id on update_task must be rejected
            upd_missing_tid = rpc({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "update_task",
                    "arguments": {"conversation_id": "conv-router-1", "task_id": "t2", "status": "done"},
                },
            })
            assert upd_missing_tid["result"].get("isError") is True, upd_missing_tid

            upd_r = rpc({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "update_task",
                    "arguments": {
                        "conversation_id": "conv-router-1",
                        "turn_id": router_turn_id,
                        "task_id": "t2",
                        "status": "done",
                        "executor": "codex",
                        "evidence": "Returned layered architecture",
                        "duration_sec": 12.4,
                    },
                },
            })
            assert upd_r["result"]["structuredContent"]["ok"] is True
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        # Observe actual Codex MCP call twice with same toolCall.id -> must dedupe to 1 observedDelegation!
        obs_payload = {
            **base,
            "toolCall": {"id": "call_obs_1", "name": "call_mcp_tool", "args": {"ServerName": "codex-supervisor_codex", "ToolName": "codex", "Arguments": {"prompt": "Design architecture"}}},
        }
        for _ in range(2):
            r_obs = subprocess.run(["python3", str(HOOK_SCRIPT), "post-tool-use"], input=json.dumps(obs_payload), capture_output=True, text=True, env=env, timeout=15)
            assert r_obs.returncode == 0, r_obs.stderr

        # Verify store.mjs aggregates routingPlan + deduped observedDelegations + unroutable handling
        store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
        check_js = f"""
import {{ aggregateEvents, readEventTailLines, readConfig, readPolicy, writePolicy }} from {store_url!r};
const home = {str(fake_home)!r};
const turns = aggregateEvents(readEventTailLines(200, home), readConfig(home), 5);
const t = turns.find(x => x.conversationId === 'conv-router-1');
if (!t || !t.routingPlan || t.routingPlan.tasks.length !== 3) throw new Error('Missing routingPlan tasks');
const t2 = t.routingPlan.tasks.find(x => x.id === 't2');
if (t2.status !== 'done' || t2.evidence !== 'Returned layered architecture') throw new Error('update_task did not apply');
if (t.observedDelegations.length !== 1 || t.observedDelegations[0].toolCallId !== 'call_obs_1') throw new Error('Expected 1 deduped observed delegation');

// Trying to enable unavailable Claude must keep it disabled; disabling both antigravity & codex yields unroutable
const p1 = writePolicy({{ agents: {{ claude: {{ enabled: true }} }} }}, home);
if (p1.agents.claude.enabled !== false || p1.agents.claude.available !== false) throw new Error('Reserved claude must stay unavailable');
const p2 = writePolicy({{ agents: {{ antigravity: {{ enabled: false }}, codex: {{ enabled: false }} }} }}, home);
if (!p2.domains.every(d => d.effective.owner === 'unroutable')) throw new Error('Expected unroutable when all agents disabled');
console.log('V4_ROUTER_AND_POLICY_OK');
"""
        r_js = subprocess.run([NODE_BIN, "--input-type=module", "-e", check_js], capture_output=True, text=True, timeout=15)
        assert r_js.returncode == 0, f"Router store check failed:\n{r_js.stdout}\n{r_js.stderr}"
        assert "V4_ROUTER_AND_POLICY_OK" in r_js.stdout
        print("[PASS] v4.0 router MCP, Claude fallback, unroutable guard, and observed delegation separation verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_v4_pinned_policy_and_strict_context_isolation() -> None:
    """Reproduce & verify fixes for:
    1. Mid-turn policy edits must NOT affect the active turn's router plan, and MUST apply on the next turn.
    2. Missing, unknown, or mismatched (conversationId, turnId) MUST error cleanly and never borrow another conversation's turn.
    """
    tmp = Path(tempfile.mkdtemp(prefix="codex-v4-pin-iso-"))
    fake_home = tmp / "home"
    fake_home.mkdir()
    art_dir = tmp / "artifacts"
    tr_a = tmp / "tr_a.jsonl"
    tr_b = tmp / "tr_b.jsonl"
    try:
        env = os.environ.copy()
        env["CODEX_SUPERVISOR_HOME"] = str(fake_home)
        env["CODEX_SUPERVISOR_NO_UI"] = "1"
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)

        # Start Conv A Turn 1 under Policy Rev 1 (codex enabled)
        tr_a.write_text(
            json.dumps({"step_index": "1", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Conv A Turn 1</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        tr_b.write_text(
            json.dumps({"step_index": "1", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Conv B Turn 1</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        base_a = {"conversationId": "conv-A", "workspacePaths": [], "transcriptPath": str(tr_a), "artifactDirectoryPath": str(art_dir), "cwd": str(tmp), "lastUserInput": "Conv A Turn 1"}
        base_b = {"conversationId": "conv-B", "workspacePaths": [], "transcriptPath": str(tr_b), "artifactDirectoryPath": str(art_dir), "cwd": str(tmp), "lastUserInput": "Conv B Turn 1"}

        assert subprocess.run(["python3", str(HOOK_SCRIPT), "pre-invocation"], input=json.dumps({**base_a, "invocationNum": 0}), capture_output=True, text=True, env=env, timeout=15).returncode == 0
        assert subprocess.run(["python3", str(HOOK_SCRIPT), "pre-invocation"], input=json.dumps({**base_b, "invocationNum": 0}), capture_output=True, text=True, env=env, timeout=15).returncode == 0

        # Mid-turn: disable Codex in Policy Rev 2 on disk!
        (fake_home / "routing_policy.json").write_text(
            json.dumps({"version": 1, "revision": 2, "maxRepairRounds": 5, "agents": {"antigravity": {"enabled": True}, "codex": {"enabled": False}, "claude": {"enabled": False}}}),
            encoding="utf-8",
        )

        proc = subprocess.Popen(
            [NODE_BIN, str(ROOT / "mcp" / "router_mcp.mjs")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout
        try:
            seq = 0
            def rpc(name: str, arguments: dict) -> dict:
                nonlocal seq
                seq += 1
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq, "method": "tools/call", "params": {"name": name, "arguments": arguments}}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())["result"]

            # 1. Conv A Turn 1 must STILL use pinned Policy Rev 1 (codex enabled) even after Rev 2 disabled Codex mid-turn!
            plan_a1 = rpc("plan_tasks", {"conversation_id": "conv-A", "tasks": [{"id": "t1", "title": "系统架构", "domain": "architecture"}]})
            assert not plan_a1.get("isError"), plan_a1
            sc_a1 = plan_a1["structuredContent"]
            assert sc_a1["policyRevision"] == 1, f"Expected pinned rev 1, got {sc_a1}"
            assert sc_a1["tasks"][0]["owner"] == "codex" and sc_a1["tasks"][0]["domainIcon"] == "🏛️"
            turn_a1 = sc_a1["turnId"]

            # 2. Missing conversation_id (and no ANTIGRAVITY_CONVERSATION_ID env) -> MUST error, NOT write into Conv B!
            miss_plan = rpc("plan_tasks", {"tasks": [{"id": "x1", "title": "orphan", "domain": "architecture"}]})
            assert miss_plan.get("isError") is True, f"Expected error for missing conversation_id, got {miss_plan}"
            miss_upd = rpc("update_task", {"task_id": "t1", "status": "done"})
            assert miss_upd.get("isError") is True, f"Expected error for missing conversation_id on update_task, got {miss_upd}"

            # 3. Unknown conversation_id -> MUST error, NOT borrow Conv B's turnId!
            unk_plan = rpc("plan_tasks", {"conversation_id": "conv-UNKNOWN", "tasks": [{"id": "x2", "title": "unk", "domain": "architecture"}]})
            assert unk_plan.get("isError") is True, f"Expected error for unknown conversation_id, got {unk_plan}"

            # 4. Valid Conv B plan gives turn_b1; then mismatched (conv-A, turn_b1) MUST error!
            plan_b1 = rpc("plan_tasks", {"conversation_id": "conv-B", "tasks": [{"id": "b1", "title": "UI", "domain": "ui_design"}]})
            assert not plan_b1.get("isError"), plan_b1
            turn_b1 = plan_b1["structuredContent"]["turnId"]
            assert turn_b1 != turn_a1
            mismatch_upd = rpc("update_task", {"conversation_id": "conv-A", "turn_id": turn_b1, "task_id": "t1", "status": "done"})
            assert mismatch_upd.get("isError") is True, f"Expected error for mismatched (conv-A, turn_b1), got {mismatch_upd}"

            # 5. Valid (conv-A, turn_a1) update succeeds while Conv B is untouched!
            ok_upd = rpc("update_task", {"conversation_id": "conv-A", "turn_id": turn_a1, "task_id": "t1", "status": "done", "evidence": "A done"})
            assert not ok_upd.get("isError") and ok_upd["structuredContent"]["conversationId"] == "conv-A"

            # 6. Next turn in Conv A (Turn 2) adopts Policy Rev 2 (Codex disabled -> architecture falls back to Antigravity)!
            with tr_a.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"step_index": "2", "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Conv A Turn 2</USER_REQUEST>"}) + "\n")
            assert subprocess.run(
                ["python3", str(HOOK_SCRIPT), "pre-invocation"],
                input=json.dumps({**base_a, "lastUserInput": "Conv A Turn 2", "invocationNum": 0}),
                capture_output=True, text=True, env=env, timeout=15,
            ).returncode == 0
            plan_a2 = rpc("plan_tasks", {"conversation_id": "conv-A", "tasks": [{"id": "t2", "title": "系统架构2", "domain": "architecture"}]})
            assert not plan_a2.get("isError"), plan_a2
            sc_a2 = plan_a2["structuredContent"]
            assert sc_a2["policyRevision"] == 2, f"Expected Rev 2 on Turn 2, got {sc_a2}"
            assert sc_a2["tasks"][0]["owner"] == "antigravity" and sc_a2["tasks"][0]["fellBack"] is True
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        # Verify Conv B's turn in events.jsonl was never polluted by missing/unknown/Conv A calls
        evs = [json.loads(l) for l in (fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        b_updates = [e for e in evs if e.get("conversationId") == "conv-B" and e.get("type") == "routing_task_update"]
        assert b_updates == [], f"Conv B was polluted by invalid/Conv A updates: {b_updates}"
        unk_evs = [e for e in evs if e.get("conversationId") == "conv-UNKNOWN"]
        assert unk_evs == [], f"Unknown conversation emitted events: {unk_evs}"

        print("[PASS] v4.0 pinned turn policy snapshot (mid-turn vs next-turn) & strict (conversationId, turnId) isolation verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_v4_concurrent_active_turns_and_late_update_isolation() -> None:
    """Verify:
    1. Concurrent cross-process record_active_turn calls (forced to overlap mid-read/write)
       do NOT lose either conversation's pinned policy snapshot (flock serializes them).
    2. Same-conversation turn switch reusing task_id='t1':
       - update_task without turn_id / blank turn_id / unknown turn_id is rejected with ZERO events written.
       - late update_task with Turn 1's turnId updates ONLY Turn 1 and never alters Turn 2's 't1'.
    """
    tmp = Path(tempfile.mkdtemp(prefix="codex_v4_conc_"))
    try:
        fake_home = tmp / "codex_home"
        fake_home.mkdir()
        env = {**os.environ, "CODEX_SUPERVISOR_HOME": str(fake_home), "CODEX_SUPERVISOR_NO_UI": "1"}
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)

        # Seed active_turns.json with an existing conversation so both concurrent writers start from a shared baseline
        seed_script = f"""
import sys
sys.path.insert(0, {str(ROOT / "hooks")!r})
import codex_supervisor_hook as h
pol_seed = h.load_effective_policy()
h.record_active_turn("conv-SEED", "turn-SEED-1", pol_seed)
"""
        assert subprocess.run(["python3", "-c", seed_script], env=env, capture_output=True, text=True, timeout=15).returncode == 0

        ready_flag = tmp / "p1_inside_cs.flag"
        p1_done_flag = tmp / "p1_done.flag"
        p2_done_flag = tmp / "p2_done.flag"

        # Process 1: holds active_turns.lock, reads old snapshot, signals Process 2, sleeps 0.3s, then writes conv-A (Rev 1, codex enabled)
        p1_code = f"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / "hooks")!r})
import codex_supervisor_hook as h

pol_a = h.load_effective_policy()
pol_a["revision"] = 1
pol_a["agents"]["codex"]["enabled"] = True

orig_read = h._read_active_turns_unlocked
def slow_read(path):
    res = orig_read(path)
    Path({str(ready_flag)!r}).write_text("ready", encoding="utf-8")
    time.sleep(0.30)
    return res

h._read_active_turns_unlocked = slow_read
h.record_active_turn("conv-A", "turn-A1", pol_a)
Path({str(p1_done_flag)!r}).write_text(str(time.monotonic()), encoding="utf-8")
"""

        # Process 2: started while Process 1 is paused mid-critical-section; registers conv-B (Rev 2, codex disabled)
        p2_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / "hooks")!r})
import codex_supervisor_hook as h

pol_b = h.load_effective_policy()
pol_b["revision"] = 2
pol_b["agents"]["codex"]["enabled"] = False
for d in pol_b["domains"]:
    d["effectiveOwner"] = h.resolve_domain_owner(d, pol_b["agents"])

orig_read = h._read_active_turns_unlocked
saw_conv_a = False
def verify_serialized_read(path):
    global saw_conv_a
    res = orig_read(path)
    saw_conv_a = "conv-A" in res.get("byConv", {{}})
    return res

h._read_active_turns_unlocked = verify_serialized_read
h.record_active_turn("conv-B", "turn-B1", pol_b)
assert saw_conv_a, "Process 2 read active_turns.json BEFORE Process 1 finished (lock did not serialize!)"
Path({str(p2_done_flag)!r}).write_text(str(time.monotonic()), encoding="utf-8")
"""

        p1 = subprocess.Popen(["python3", "-c", p1_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 5.0
        while not ready_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready_flag.exists(), "Process 1 never reached critical section"

        # Start Process 2 WHILE Process 1 is sleeping inside record_active_turn after reading old active_turns.json
        p2 = subprocess.Popen(["python3", "-c", p2_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, f"p1 failed: {out1} {err1}"
        assert p2.returncode == 0, f"p2 failed: {out2} {err2}"

        # Verify mutual exclusion: all three conversations survive in active_turns.json
        active_data = json.loads((fake_home / "active_turns.json").read_text(encoding="utf-8"))
        for cid in ("conv-SEED", "conv-A", "conv-B"):
            assert cid in active_data.get("byConv", {}), f"Lost conversation {cid} under concurrency: {list(active_data.get('byConv', {}).keys())}"

        # Also register Turn 2 for conv-A (same conversation switches turns!)
        turn2_code = f"""
import sys
sys.path.insert(0, {str(ROOT / "hooks")!r})
import codex_supervisor_hook as h
pol_a2 = h.load_effective_policy()
pol_a2["revision"] = 3
h.record_active_turn("conv-A", "turn-A2", pol_a2)
"""
        assert subprocess.run(["python3", "-c", turn2_code], env=env, capture_output=True, text=True, timeout=15).returncode == 0

        # Verify via real router_mcp.mjs:
        # (a) Both conv-A (turn-A1 -> Rev 1, codex enabled) and conv-B (turn-B1 -> Rev 2, codex disabled) resolve their own snapshots
        # (b) Same conversation conv-A plans task_id='t1' in turn-A1 AND task_id='t1' in turn-A2;
        #     late update_task without turn_id / blank turn_id / bogus turn_id fails and writes NO event;
        #     late update_task with turn_id='turn-A1' updates ONLY turn-A1 and leaves turn-A2's 't1' untouched!
        proc = subprocess.Popen(
            [NODE_BIN, str(ROOT / "mcp" / "router_mcp.mjs")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin and proc.stdout
        try:
            seq = 0
            def call(name: str, arguments: dict) -> dict:
                nonlocal seq
                seq += 1
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": seq, "method": "tools/call", "params": {"name": name, "arguments": arguments}}) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())["result"]

            # Both concurrently registered conversations resolve their distinct pinned policy snapshots
            pa1 = call("plan_tasks", {
                "conversation_id": "conv-A",
                "turn_id": "turn-A1",
                "tasks": [{"id": "t1", "title": "A1 架构", "domain": "architecture", "status": "planned"}],
            })
            assert not pa1.get("isError"), pa1
            assert pa1["structuredContent"]["policyRevision"] == 1
            assert pa1["structuredContent"]["tasks"][0]["owner"] == "codex"
            assert pa1["structuredContent"]["turnId"] == "turn-A1"

            pb1 = call("plan_tasks", {
                "conversation_id": "conv-B",
                "turn_id": "turn-B1",
                "tasks": [{"id": "t1", "title": "B1 架构", "domain": "architecture", "status": "planned"}],
            })
            assert not pb1.get("isError"), pb1
            assert pb1["structuredContent"]["policyRevision"] == 2
            assert pb1["structuredContent"]["tasks"][0]["owner"] == "antigravity"
            assert pb1["structuredContent"]["tasks"][0]["fellBack"] is True

            # conv-A Turn 2 (now active byConv) plans SAME task_id='t1'
            pa2 = call("plan_tasks", {
                "conversation_id": "conv-A",
                "tasks": [{"id": "t1", "title": "A2 架构", "domain": "architecture", "status": "planned"}],
            })
            assert not pa2.get("isError"), pa2
            assert pa2["structuredContent"]["turnId"] == "turn-A2"
            assert pa2["structuredContent"]["policyRevision"] == 3

            ev_count_before = len((fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines())

            # Late update_task WITHOUT turn_id, with BLANK turn_id, and with UNKNOWN turn_id -> ALL must error & write 0 events!
            for bad_args in (
                {"conversation_id": "conv-A", "task_id": "t1", "status": "done", "evidence": "missing tid"},
                {"conversation_id": "conv-A", "turn_id": "   ", "task_id": "t1", "status": "done", "evidence": "blank tid"},
                {"conversation_id": "conv-A", "turn_id": "turn-BOGUS", "task_id": "t1", "status": "done", "evidence": "bogus tid"},
            ):
                bad_res = call("update_task", bad_args)
                assert bad_res.get("isError") is True, f"Expected error for {bad_args}, got {bad_res}"

            ev_count_after_bad = len((fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines())
            assert ev_count_after_bad == ev_count_before, f"Rejected update_task calls wrote events: {ev_count_before} -> {ev_count_after_bad}"

            # Late update_task WITH Turn 1's explicit turn_id -> succeeds ONLY on turn-A1, never touches turn-A2!
            late_a1 = call("update_task", {
                "conversation_id": "conv-A",
                "turn_id": "turn-A1",
                "task_id": "t1",
                "status": "done",
                "evidence": "Late A1 finished",
            })
            assert not late_a1.get("isError"), late_a1
            assert late_a1["structuredContent"]["turnId"] == "turn-A1"
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        # Verify aggregated turn state via store.mjs: turn-A1 updated, turn-A2 completely untouched!
        store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
        check_js = f"""
import {{ aggregateEvents, readEventTailLines, readConfig }} from {store_url!r};
const home = {str(fake_home)!r};
const turns = aggregateEvents(readEventTailLines(200, home), readConfig(home), 5);
const tA1 = turns.find(x => x.conversationId === 'conv-A' && x.turnId === 'turn-A1');
const tA2 = turns.find(x => x.conversationId === 'conv-A' && x.turnId === 'turn-A2');
const tB1 = turns.find(x => x.conversationId === 'conv-B' && x.turnId === 'turn-B1');
if (!tA1 || !tA2 || !tB1) throw new Error('Missing expected turns: ' + JSON.stringify(turns.map(t => t.key)));
if (tA1.routingPlan.tasks[0].status !== 'done' || tA1.routingPlan.tasks[0].evidence !== 'Late A1 finished') {{
  throw new Error('Turn A1 late update missing: ' + JSON.stringify(tA1.routingPlan));
}}
if (tA2.routingPlan.tasks[0].status !== 'planned' || tA2.routingPlan.tasks[0].evidence !== '') {{
  throw new Error('Turn A2 was polluted by Turn A1 late update: ' + JSON.stringify(tA2.routingPlan));
}}
if (tB1.routingPlan.tasks[0].status !== 'planned') {{
  throw new Error('Turn B1 was polluted: ' + JSON.stringify(tB1.routingPlan));
}}
console.log('V4_CONC_AND_LATE_UPDATE_OK');
"""
        r_js = subprocess.run([NODE_BIN, "--input-type=module", "-e", check_js], capture_output=True, text=True, timeout=15)
        assert r_js.returncode == 0, f"Store isolation check failed:\n{r_js.stdout}\n{r_js.stderr}"
        assert "V4_CONC_AND_LATE_UPDATE_OK" in r_js.stdout
        print("[PASS] v4.0 concurrent cross-process active_turns lock & late update_task turn isolation verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_v4_subagent_suppression_and_fully_idle_recovery() -> None:
    """Verify:
    1. Internal subagents (no USER_INPUT, empty lastUserInput, parent [Message]) are
       skipped across PreInvocation, PostToolUse, and Stop (0 Codex calls, 0 event noise).
    2. Image-only user turns (empty lastUserInput WITH USER_INPUT step) are NOT skipped.
    3. Parent Stop with `fullyIdle: False`:
       - Defers (`waiting_background`) while a launched subagent has not replied yet;
       - Runs Codex review once all launched subagents have sent their reply [Message]
         (even if `fullyIdle` is still False while the subagent winds down its final step);
       - Runs Codex review when only an `IsDaemon=True` command was launched.
    """
    tmp = Path(tempfile.mkdtemp(prefix="codex_v4_subagent_"))
    try:
        fake_home = tmp / "codex_home"
        fake_home.mkdir()
        call_count_file = tmp / "codex_calls.txt"

        fake_codex = tmp / "fake_codex.py"
        fake_codex.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
cnt_path = Path({str(call_count_file)!r})
n = int(cnt_path.read_text()) if cnt_path.exists() else 0
cnt_path.write_text(str(n + 1))
args = sys.argv[1:]
out_file = args[args.index("-o") + 1]
Path(out_file).write_text(json.dumps({{
    "verdict": "PASS",
    "summary": "Reviewed parent turn cleanly",
    "codex_thoughts": [],
    "routing": {{"best_owner": "antigravity", "reason": "ok", "handoff_task": ""}},
    "blocking_issues": [],
    "non_blocking_notes": []
}}), encoding="utf-8")
print(json.dumps({{"type": "turn.completed"}}))
""",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)

        env = {
            **os.environ,
            "CODEX_SUPERVISOR_HOME": str(fake_home),
            "CODEX_SUPERVISOR_BIN": str(fake_codex),
            "CODEX_SUPERVISOR_NO_UI": "1",
        }
        art = tmp / "art"
        art.mkdir()

        def run_hook(mode: str, payload: dict) -> dict:
            r = subprocess.run(
                ["python3", str(HOOK_SCRIPT), mode],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            assert r.returncode == 0, f"{mode} failed: {r.stderr}"
            return json.loads(r.stdout)

        def calls() -> int:
            return int(call_count_file.read_text()) if call_count_file.exists() else 0

        def stop_at_count(base: dict, expected: int) -> None:
            assert run_hook("stop", {**base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False}) == {"decision": ""}
            assert calls() == expected, f"{base['conversationId']}: expected {expected} Codex calls, got {calls()}"

        def turn_events(base: dict, event_type: str) -> list[dict]:
            events = map(json.loads, (fake_home / "events.jsonl").read_text(encoding="utf-8").splitlines())
            return [ev for ev in events if ev.get("conversationId") == base["conversationId"] and ev["type"] == event_type]

        def assert_board(base: dict, review_status: str, phase: str) -> None:
            store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
            js = f"import {{ aggregateEvents, DEFAULT_POLICY }} from {store_url!r};\n" + r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
const [path, conversationId, reviewStatus, phase] = process.argv.slice(1);
const turns = aggregateEvents(readFileSync(path, 'utf8').trim().split('\n'), {});
const matching = turns.filter(turn => turn.conversationId === conversationId);
assert.equal(matching.length, 1, conversationId);
const [turn] = matching;
assert.deepEqual([turn.routingStatus, turn.reviewStatus, turn.phase], ['direct', reviewStatus, phase], conversationId);
"""
            res = subprocess.run(
                [NODE_BIN, "--input-type=module", "-e", js, str(fake_home / "events.jsonl"),
                 base["conversationId"], review_status, phase],
                capture_output=True, text=True, timeout=15,
            )
            assert res.returncode == 0, res.stderr

        def stop_and_assert_board(base: dict, reviewed: bool) -> None:
            stop_at_count(base, int(reviewed))
            assert len(turn_events(base, "review_start")) == int(reviewed)
            assert_board(base, "pass" if reviewed else "waiting_background", "pass" if reviewed else "waiting")

        def assert_pending(base: dict, *, subagents=(), tasks=(), launches=0) -> None:
            event = turn_events(base, "waiting_background")[-1]
            assert event["reason"] == "pending_background_work", event
            assert event["pendingSubagents"] == list(subagents), event
            assert event["pendingTasks"] == list(tasks), event
            assert event["unresolvedLaunches"] == launches, event
            assert event["detail"] == "等待后台子任务回传结果", event

        def message(sender: str, body: str) -> dict:
            return {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content":
                    f"[Message] timestamp=2026-12-14T00:36:00Z sender={sender} priority=HIGH content={body}"}

        def append_steps(base: dict, *records: dict) -> None:
            path = Path(base["transcriptPath"])
            next_step = len(path.read_text(encoding="utf-8").splitlines()) + 1
            with path.open("a", encoding="utf-8") as transcript:
                for step, record in enumerate(records, next_step):
                    transcript.write(json.dumps({**record, "step_index": step}) + "\n")

        def start_turn(name: str, *records: dict) -> dict:
            transcript = tmp / f"{name}.jsonl"
            transcript.touch()
            base = {"conversationId": name, "artifactDirectoryPath": str(art / name),
                    "transcriptPath": str(transcript), "lastUserInput": "Check the work"}
            append_steps(base, {"source": "USER_EXPLICIT", "type": "USER_INPUT",
                                "content": "<USER_REQUEST>Check the work</USER_REQUEST>"}, *records)
            run_hook("pre-invocation", {**base, "invocationNum": 0})
            return base

        def tool_call(name: str, **args: object) -> dict:
            return {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "",
                    "tool_calls": [{"name": name, "args": args}]}

        interim_reply = {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Waiting for the result."}
        final_reply = {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Here is the final result."}

        # 1. Subagent conversation -> skipped on PreInvocation, PostToolUse, Stop
        sub_tr = tmp / "subagent_transcript.jsonl"
        sub_tr.write_text(
            json.dumps({
                "step_index": 0,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-14T00:35:07Z sender=conv-parent-1 priority=MESSAGE_PRIORITY_HIGH content=Inspect URLs",
            }) + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Reported to caller."}) + "\n",
            encoding="utf-8",
        )
        sub_base = {
            "conversationId": "sub-browser-1",
            "artifactDirectoryPath": str(art / "sub"),
            "transcriptPath": str(sub_tr),
            "lastUserInput": "",
        }
        r_pre_sub = run_hook("pre-invocation", {**sub_base, "invocationNum": 0})
        assert r_pre_sub == {}, f"Subagent PreInvocation should not inject: {r_pre_sub}"
        r_ptu_sub = run_hook("post-tool-use", {**sub_base, "toolCall": {"id": "tc1", "name": "webview_browser", "args": {}}})
        assert r_ptu_sub == {}
        r_stop_sub = run_hook("stop", {**sub_base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": True})
        assert r_stop_sub == {"decision": ""}
        assert calls() == 0, f"Subagent Stop must NOT invoke Codex! calls={calls()}"
        assert not (fake_home / "events.jsonl").exists(), "Subagent should not emit events"

        # 2. Parent conversation: Stage A (waiting for 2 subagents) -> Stage B (only 1 replied) -> Stage C (both replied, fullyIdle still False!)
        parent_tr = tmp / "parent_transcript.jsonl"
        parent_records = [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Check these two X links</USER_REQUEST>"},
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "",
                "tool_calls": [
                    {"name": "invoke_subagent", "args": {"TypeName": "\"browser\"", "Role": "\"X Inspector 1\""}},
                    {"name": "invoke_subagent", "args": {"TypeName": "\"browser\"", "Role": "\"X Inspector 2\""}},
                ],
            },
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": 'Created the following subagent:\n{\n  "conversationId": "sub-a"\n}'},
            {"step_index": 4, "source": "MODEL", "type": "GENERIC", "content": 'Created the following subagent:\n{\n  "conversationId": "sub-b"\n}'},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "正在打开浏览器查看..."},
        ]
        parent_tr.write_text("\n".join(json.dumps(x) for x in parent_records) + "\n", encoding="utf-8")
        p_base = {
            "conversationId": "conv-parent-1",
            "artifactDirectoryPath": str(art / "parent"),
            "transcriptPath": str(parent_tr),
            "lastUserInput": "Check these two X links",
        }
        run_hook("pre-invocation", {**p_base, "invocationNum": 0})

        # Stage A: both sub-a and sub-b pending -> fullyIdle=False MUST defer!
        r_wait1 = run_hook("stop", {**p_base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False})
        assert r_wait1 == {"decision": ""}
        assert calls() == 0, "Should defer while both subagents are still pending"
        assert_pending(p_base, subagents=("sub-a", "sub-b"))

        # Stage B: only sub-a replied -> sub-b still pending -> fullyIdle=False MUST still defer!
        append_steps(p_base, message("sub-a", "COMPLETED / TASK_COMPLETED\n\nPost 1 summary"),
                     {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "收到第一篇，等待第二篇..."})
        r_wait2 = run_hook("stop", {**p_base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False})
        assert r_wait2 == {"decision": ""}
        assert calls() == 0, "Should still defer while sub-b has not replied"
        assert_pending(p_base, subagents=("sub-b",))

        for notification in (
            message("sub-b", "收到，我会检查这两篇帖子。"),
            message("sub-b", "收到。"),
            message("sub-b", "DONE\n收到，我会检查这两篇帖子。"),
            message("sub-b", "DONE\n第二篇还在查。"),
            message("sub-b", "DONE\n第一篇报道了市场动态，第二篇还在查。"),
            message("sub-b", "DONE\n## 第二篇尚未查完"),
            message("sub-b", "DONE\n### Still checking post 2"),
            message("sub-b", "DONE\n- 第二篇还在查"),
            message("sub-b", "DONE\n### 处理中 ###"),
            message("sub-b", "DONE\n1. 进行中"),
            message("sub-b", "DONE\n第二篇检查进行中。"),
            message("sub-b", "DONE\n结果稍后发"),
            message("sub-b", "DONE\n第一篇核对结果：作者与观点已提取。\n发布时间与互动数据已记录。\n第二篇尚未查完。"),
            message("sub-b", "首篇已读完，第二篇尚未查完。"),
            message("sub-b", "DONE with post 1."),
            message("sub-b", "DONE with post 1, still checking post 2."),
            message("sub-b", "DONE: first post finished; second post still remaining"),
            message("sub-b", "DONE：第一篇好了，第二篇还没查完"),
            message("sub-b", "DONE\n第一篇已读完，第二篇尚未查完。"),
            message("sub-b", "DONE\n\n第一篇已读完，第二篇尚未查完。"),
            message("sub-b", "DONE\nPost 1 is done, still checking post 2."),
            message("sub-b", "COMPLETED\nFirst post read.\nSecond post is not yet done."),
            message("sub-b", "COMPLETED\nFirst post read; second post is not done yet."),
            message("sub-b", "COMPLETED\n### Status\n---\n> First post read.\nSecond post is still in progress."),
            message("sub-b", "Task completed\nFirst post read.\nStill checking the second post."),
            message("sub-b", "仍在处理，结果稍后发"),
            message("sub-b", "DONE\n仍在处理，结果稍后发"),
            message("sub-b", "仍在处理，已完成第一篇，结果稍后发"),
            message("sub-b", "still working, will send results shortly"),
            message("other-subagent-999", "DONE"),
            message("system", "COMPLETED"),
        ):
            append_steps(p_base, notification, interim_reply)
            stop_at_count(p_base, 0)
            assert_pending(p_base, subagents=("sub-b",))

        # Stage C: sub-b ALSO replied (plus BROWSER_HOST_FACTS), parent emits final answer while sub-b is still winding down (fullyIdle=False)
        append_steps(p_base, message("system", "[BROWSER_HOST_FACTS subagent=sub-b]"), interim_reply)
        stop_at_count(p_base, 0)
        append_steps(p_base, message("sub-b", "COMPLETED\n已收到两篇帖子的完整正文，以下是两篇的核对结果。"),
                     final_reply)
        stop_at_count(p_base, 1)
        stop_at_count(p_base, 1)

        # 3. Image-only user turn (empty lastUserInput, HAS USER_INPUT step) + IsDaemon=True command -> MUST still review!
        img_tr = tmp / "img_daemon_transcript.jsonl"
        img_records = [
            {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n\n</USER_REQUEST>\n<ADDITIONAL_METADATA>The user attached an image</ADDITIONAL_METADATA>"},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"npm run dev\"", "IsDaemon": "true"}}]},
            {"step_index": 3, "source": "MODEL", "type": "GENERIC", "content": "Tool is running as a background task with task id: conv/task-daemon"},
            {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "截图问题已排查，开发服务已后台启动。"},
        ]
        img_tr.write_text("\n".join(json.dumps(x) for x in img_records) + "\n", encoding="utf-8")
        img_base = {
            "conversationId": "conv-img-daemon",
            "artifactDirectoryPath": str(art / "img"),
            "transcriptPath": str(img_tr),
            "lastUserInput": "",
        }
        run_hook("pre-invocation", {**img_base, "invocationNum": 0})
        run_hook("stop", {**img_base, "terminationReason": "NO_TOOL_CALL", "fullyIdle": False})
        assert calls() == 2, f"Expected image-only turn with IsDaemon=True to be reviewed, got calls={calls()}"

        call_count_file.unlink()
        unresolved_base = start_turn("unresolved-subagent", tool_call("invoke_subagent"), interim_reply)
        for sender in ("other-subagent-999", "system"):
            append_steps(unresolved_base, message(sender, "DONE"), interim_reply)
            stop_at_count(unresolved_base, 0)
            assert_pending(unresolved_base, launches=1)
        append_steps(unresolved_base,
                     {"source": "MODEL", "type": "GENERIC", "content": 'Created the following subagent:\n{\n  "conversationId": "sub-img"\n}'},
                     message("sub-img", "Saved image path: /Users/example/image.jpg"), final_reply)
        stop_at_count(unresolved_base, 1)

        call_count_file.unlink()
        launch_text = "Tool is running as a background task with task id: "
        task_base = start_turn("background-task", {
            "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "",
            "tool_calls": [
                {"name": "schedule", "args": {"IsDaemon": True}},
                {"name": "run_command", "args": {"IsDaemon": False}},
            ],
        }, {"source": "MODEL", "type": "GENERIC", "content": launch_text + "conv/task-daemon"},
            {"source": "MODEL", "type": "GENERIC", "content": launch_text + "conv/task-42"}, interim_reply)
        stop_at_count(task_base, 0)
        assert_pending(task_base, tasks=("conv/task-42",))
        for notification in (
            message("conv/task-42", 'Task id "conv/task-42" is still running'),
            message("conv/task-99", 'Task id "conv/task-99" finished with result: unrelated'),
            message("system", 'Task id "conv/task-42" finished with result: unrelated sender'),
            message("conv/task-42", 'Task id "conv/task-99" exited with code 0'),
            tool_call("manage_task", Action="kill", TaskId="conv/task-99"),
        ):
            append_steps(task_base, notification, interim_reply)
            stop_at_count(task_base, 0)
        append_steps(task_base, message("conv/task-42", 'Task id "conv/task-42" finished with result:\nSuccess'), final_reply)
        stop_at_count(task_base, 1)

        kill_base = start_turn("killed-workflow", tool_call("run_workflow"),
                               {"source": "MODEL", "type": "GENERIC", "content": launch_text + "conv/task-43"}, interim_reply)
        stop_at_count(kill_base, 1)
        append_steps(kill_base, tool_call("manage_task", Action="kill", TaskId="conv/task-43"), final_reply)
        stop_at_count(kill_base, 2)

        # 4. Exact Antigravity production envelope (Created At/Completed At + <SYSTEM_MESSAGE> wrapper) + send_message follow-up
        call_count_file.unlink()
        env_base = start_turn(
            "real-envelope-browser",
            tool_call("invoke_subagent", TypeName='"browser"', Role='"X Post Inspector"'),
            {
                "source": "MODEL",
                "type": "GENERIC",
                "content": (
                    "Created At: 2026-12-14T08:35:07+08:00\n"
                    "Completed At: 2026-12-14T08:35:08+08:00\n"
                    'Created the following subagent:\n{\n  "conversationId":  "sub-real-1"\n}'
                ),
            },
            interim_reply,
        )
        stop_at_count(env_base, 0)
        # Wrapped progress message must keep pending
        append_steps(
            env_base,
            {
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                    "<SYSTEM_MESSAGE>\n"
                    "[Message] timestamp=2026-12-14T00:36:10Z sender=sub-real-1 priority=MESSAGE_PRIORITY_HIGH "
                    "content=仍在处理，已完成第一篇，结果稍后发\n"
                    "</SYSTEM_MESSAGE>"
                ),
            },
            interim_reply,
        )
        stop_at_count(env_base, 0)
        # A strict terminal header can precede article quotes that sound like progress.
        append_steps(
            env_base,
            {
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": (
                    "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                    "<SYSTEM_MESSAGE>\n"
                    "[Message] timestamp=2026-12-14T00:36:32Z sender=sub-real-1 priority=MESSAGE_PRIORITY_HIGH "
                    'content=COMPLETED / TASK_COMPLETED\nPR/issue progress: both posts were checked.\n'
                    'Article quotes: "working on" and "still running".\n'
                    "Other quotes: “working on”, 「尚未完成」, 『第二篇还在查』, and `progress update`.\n"
                    "> still working\n"
                    "### Post 1: https://x.com/example/status/1\n---\n***\n___\n"
                    "```\n仍在处理\n```\n"
                    "~~~~text\nwill check\n```\n~~~\nstill waiting\n~~~~\n"
                    "Both X posts are ready.\n"
                    "</SYSTEM_MESSAGE>"
                ),
            },
            final_reply,
        )
        stop_at_count(env_base, 1)
        stop_at_count(env_base, 1)
        events = [json.loads(line) for line in (fake_home / "events.jsonl").read_text().splitlines()]
        env_events = [event["type"] for event in events if event.get("conversationId") == env_base["conversationId"]]
        assert env_events.count("review_start") == 1, f"Expected one review: {env_events}"
        assert "routing_plan" not in env_events, f"Review must work without plan_tasks: {env_events}"

        for name, summary in (
            ("reported-actor", "第一篇报道当地监管机构正在处理消费者投诉，第二篇讨论了市场。"),
            ("unattributed-actor", "当地监管机构正在处理消费者投诉。"),
            ("reported-investigation", "第一篇报道了一项正在进行的调查，第二篇讨论了市场。"),
            ("reported-english", "The article reports that the regulator is still processing complaints."),
        ):
            call_count_file.unlink()
            summary_base = start_turn(
                f"article-summary-{name}", tool_call("invoke_subagent", TypeName='"browser"'),
                {"source": "MODEL", "type": "GENERIC", "content":
                 'Created the following subagent:\n{\n  "conversationId": "sub-summary"\n}'},
                interim_reply,
            )
            stop_at_count(summary_base, 0)
            append_steps(summary_base, message("sub-summary", f"COMPLETED\n两篇均已核对。{summary}"), final_reply)
            stop_at_count(summary_base, 1)
            stop_at_count(summary_base, 1)
            assert len(turn_events(summary_base, "review_start")) == 1
            assert not turn_events(summary_base, "routing_plan")

        call_count_file.unlink()
        sub_log = tmp / "子任务 log #1.jsonl"
        sub_log.touch()
        sub_log_base = {"transcriptPath": str(sub_log)}
        sub_sender = "sub-with-log"
        send = tool_call("send_message", Recipient='"structured-child"')
        append_steps(sub_log_base, send, tool_call("webview_browser"))
        structured_base = start_turn(
            "structured-child", tool_call("invoke_subagent"),
            {"source": "MODEL", "type": "GENERIC", "content": "Created the following subagent:\n" +
             json.dumps({"logAbsoluteUri": sub_log.as_uri(), "conversationId": sub_sender}, indent=2)},
            message(sub_sender, "COMPLETED\nThe page has been inspected."), final_reply,
        )
        stop_at_count(structured_base, 0)
        assert_pending(structured_base, subagents=(sub_sender,))
        assert not turn_events(structured_base, "review_start")
        append_steps(sub_log_base, send, final_reply)
        append_steps(structured_base, message(sub_sender, "COMPLETED\nFinal results ready."), final_reply)
        stop_at_count(structured_base, 1)
        stop_at_count(structured_base, 1)
        assert len(turn_events(structured_base, "review_start")) == 1

        for name, body, reviewed in (
            ("reported-comma-cn", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，案件尚未完成。", True),
            ("reported-comma-en", "COMPLETED\nPost 1 reports, local regulators are still investigating complaints, and the case is not yet finished.", True),
            ("reported-first", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但第一篇尚未核对完。", False),
            ("reported-first-noun", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但第一篇报道尚未核对完。", False),
            ("reported-first-noun-still-checking", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但第一篇报道还在核对中。", False),
            ("reported-first-noun-currently-checking", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但第一篇报道正在核对。", False),
            ("reported-first-attribution", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但第一篇报道指出该调查尚未结束。", True),
            ("reported-remaining-investigation", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，还有一项调查尚未完成。", True),
            ("reported-remaining", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但还有一篇尚未查完。", False),
            ("reported-remaining-task", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但还有一项任务尚未完成。", False),
            ("reported-remaining-verification", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但还有一项尚未核对完。", False),
            ("reported-remaining-ongoing", "COMPLETED\n第一篇报道，当地监管机构仍在处理投诉，但还有一项正在核对。", False),
            ("reported-remaining-investigation-en", "COMPLETED\nPost 1 reports, local regulators are handling complaints, and there is still an investigation pending and not yet finished.", True),
            ("reported-remaining-task-en", "COMPLETED\nPost 1 reports, local regulators are handling complaints, but there is still a task not yet finished.", False),
            ("reported-remaining-verification-en", "COMPLETED\nPost 1 reports, local regulators are handling complaints, but there is still one to verify.", False),
            ("reported-sibling-inline", "DONE\n第一篇报道了市场动态，第二篇还在查。", False),
            ("reported-sibling", "DONE\n第一篇报道，当地监管机构仍在处理投诉，第二篇尚未查完。", False),
            ("reported-self-cn", "DONE\n第一篇报道，当地监管机构仍在处理投诉，但我还在查第二篇。", False),
            ("reported-self-en", "DONE\nPost 1 reports that regulators are investigating, and I am still checking post 2.", False),
        ):
            call_count_file.unlink(missing_ok=True)
            reported_base = start_turn(
                name, tool_call("invoke_subagent", TypeName='"browser"'),
                {"source": "MODEL", "type": "GENERIC", "content":
                 'Created the following subagent:\n{"conversationId": "sub-reported"}'},
                message("sub-reported", body), final_reply,
            )
            for _ in range(2):
                stop_and_assert_board(reported_base, reviewed)
                if not reviewed:
                    assert_pending(reported_base, subagents=("sub-reported",))

        for parent_conv_id, final_send_to_parent in (
            ("cross-recipient-final-to-parent", True),
            ("cross-recipient-first-to-parent", False),
        ):
            call_count_file.unlink(missing_ok=True)
            child_log = tmp / f"{parent_conv_id}-child.jsonl"
            child_log.touch()
            sender = f"sub-{parent_conv_id}"
            body = "COMPLETED\nFinal result."
            recipients = ("other-conv", parent_conv_id) if final_send_to_parent else (parent_conv_id, "other-conv")
            append_steps(
                {"transcriptPath": str(child_log)},
                tool_call("send_message", Recipient=json.dumps(recipients[0]), Message=json.dumps(body)),
                tool_call("webview_browser"),
                tool_call("send_message", Recipient=json.dumps(recipients[1]), Message=json.dumps(body)),
            )
            delivery_base = start_turn(
                parent_conv_id, tool_call("invoke_subagent", TypeName='"browser"'),
                {"source": "MODEL", "type": "GENERIC", "content": "Created the following subagent:\n" +
                 json.dumps({"logAbsoluteUri": child_log.as_uri(), "conversationId": sender})},
                *(() if final_send_to_parent else (message(sender, body),)), final_reply,
            )
            stop_and_assert_board(delivery_base, False)
            assert_pending(delivery_base, subagents=(sender,))
            if final_send_to_parent:
                append_steps(delivery_base, message(sender, body), final_reply)
                stop_and_assert_board(delivery_base, True)
            stop_and_assert_board(delivery_base, final_send_to_parent)

        for name, first_body, final_body in (
            ("same-batch", "COMPLETED\nFirst batch.", "COMPLETED\nFinal batch."),
            ("undelivered-send", "COMPLETED\nFirst results.", "COMPLETED\nFinal results."),
            ("identical-sends", "COMPLETED\nResults ready.", "COMPLETED\nResults ready."),
            ("compact-send", "COMPLETED\nFirst results include the requested article summaries and author details.",
             "COMPLETED\nFinal results include the requested article summaries and author details."),
        ):
            call_count_file.unlink(missing_ok=True)
            child_log = tmp / f"{name}-child.jsonl"
            child_log.touch()
            child_base = {"transcriptPath": str(child_log)}
            sender = f"sub-{name}"
            def child_send(body: str) -> dict:
                return tool_call("send_message", Recipient=json.dumps(name),
                                 Message=json.dumps(body[:49] if name == "compact-send" else body))

            first_send = child_send(first_body)
            browser_work = tool_call("webview_browser")
            final_send = child_send(final_body)
            if name == "same-batch":
                first_send["tool_calls"].extend(browser_work["tool_calls"])
                append_steps(child_base, first_send)
            else:
                append_steps(child_base, first_send, browser_work, final_send)
            delivery_base = start_turn(
                name, tool_call("invoke_subagent", TypeName='"browser"'),
                {"source": "MODEL", "type": "GENERIC", "content": "Created the following subagent:\n" +
                 json.dumps({"logAbsoluteUri": child_log.as_uri(), "conversationId": sender})},
                message(sender, first_body), final_reply,
            )
            stop_and_assert_board(delivery_base, False)
            assert_pending(delivery_base, subagents=(sender,))
            if name == "same-batch":
                append_steps(child_base, final_send)
            append_steps(delivery_base, message(sender, final_body), final_reply)
            stop_and_assert_board(delivery_base, True)
            stop_and_assert_board(delivery_base, True)

        call_count_file.unlink()
        for name, extra in (
            ("omitted", {}),
            ("missing-file", {"transcriptPath": str(tmp / "not-created.jsonl")}),
        ):
            missing_base = {"conversationId": f"transcript-{name}", "lastUserInput": "Check the work",
                            "artifactDirectoryPath": str(art / name), **extra}
            run_hook("pre-invocation", {**missing_base, "invocationNum": 0})
            stop_at_count(missing_base, 0)
            event = turn_events(missing_base, "waiting_background")[-1]
            assert event["reason"] == "missing_transcript", event
            assert event["detail"] == "缺少会话记录，无法确认后台任务状态", event
            assert not {"pendingSubagents", "pendingTasks", "unresolvedLaunches"}.intersection(event), event
            assert not turn_events(missing_base, "review_start")

        # Follow-up send_message to sub-real-1 in a new turn must re-arm waiting until follow-up result arrives
        followup_base = start_turn(
            "followup-send-message",
            tool_call("send_message", Recipient='"sub-real-1"', Message='"Also check comments"'),
            interim_reply,
        )
        stop_at_count(followup_base, 0)
        for notification in (
            message("other-subagent-999", "[BROWSER_HOST_FACTS subagent=sub-real-1]"),
            message("system", "[BROWSER_HOST_FACTS subagent=other-subagent-999]"),
            message("sub-real-1", "Comments extracted."),
            message("system", "[BROWSER_HOST_FACTS subagent=sub-real-1]"),
            message("sub-real-1", "收到，我会检查评论。"),
            message("sub-real-1", "Here are the first comments.\n\nStill checking the rest."),
        ):
            append_steps(followup_base, notification, interim_reply)
            stop_at_count(followup_base, 0)
        append_steps(followup_base,
                     message("sub-real-1", "Comments extracted.\n> still working on the backlog"), final_reply)
        stop_at_count(followup_base, 1)
        stop_at_count(followup_base, 1)

        for index, delivery in enumerate((
            "Saved image path: /Users/example/mockup.jpg",
            "Generated image path: /Users/example/mockup.jpg",
            "Image path: /Users/example/mockup.jpg",
            "/Users/example/mockup.jpg",
            "`/Users/example/mockup.jpg`",
        )):
            call_count_file.unlink()
            image_base = start_turn(
                f"image-delivery-{index}", tool_call("invoke_subagent", TypeName='"image-generator"'),
                {"source": "MODEL", "type": "GENERIC", "content":
                 'Created the following subagent:\n{\n  "conversationId": "sub-img"\n}'}, interim_reply,
            )
            append_steps(image_base, message("sub-img", delivery + "\n\nStill working on the second image."), interim_reply)
            stop_at_count(image_base, 0)
            append_steps(image_base, message("sub-img", delivery), final_reply)
            stop_at_count(image_base, 1)
            stop_at_count(image_base, 1)

        # Compact-truncated send_message in subagent transcript + truncated parent SYSTEM_MESSAGE must still match & review once!
        call_count_file.unlink()
        trunc_log = tmp / "sub_trunc_transcript.jsonl"
        long_prefix = "COMPLETED / TASK_COMPLETED\n\nBoth X (Twitter) posts were accessible without a full login wall and extracted cleanly."
        trunc_log.write_text(
            json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "webview_browser", "args": {}}]}) + "\n"
            + json.dumps({
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{
                    "name": "send_message",
                    "args": {"Message": json.dumps(long_prefix)[:-1] + "\\n \n<truncated 19285 bytes>"},
                }],
            }) + "\n",
            encoding="utf-8",
        )
        trunc_base = start_turn(
            "compact-truncated-delivery",
            tool_call("invoke_subagent", TypeName='"browser"'),
            {
                "source": "MODEL",
                "type": "GENERIC",
                "content": (
                    "Created At: 2026-12-14T08:35:07+08:00\nCompleted At: 2026-12-14T08:35:08+08:00\n"
                    f'Created the following subagent:\n{{\n  "conversationId": "sub-trunc",\n  "logAbsoluteUri": "{trunc_log.as_uri()}"\n}}'
                ),
            },
            interim_reply,
        )
        stop_at_count(trunc_base, 0)
        append_steps(
            trunc_base,
            message("sub-trunc", long_prefix + "\n<truncated 18000 bytes>\nTail of summary."),
            final_reply,
        )
        stop_at_count(trunc_base, 1)
        stop_at_count(trunc_base, 1)

        print("[PASS] v4.0.1 subagent hook suppression & fullyIdle post-subagent-reply recovery verified")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_board_orthogonal_routing_and_review_states() -> None:
    store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
    js = f"import {{ aggregateEvents, DEFAULT_POLICY }} from {store_url!r};\n" + r"""
import assert from 'node:assert/strict';

const start = { type: 'turn_start' };
const plan = { type: 'routing_plan', tasks: [{ id: 't1' }] };
const emptyPlan = { type: 'routing_plan', tasks: [] };
const pending = {
  type: 'waiting_background', reason: 'pending_background_work', detail: 'still active',
  pendingSubagents: ['sub-a'], pendingTasks: ['job-b'], unresolvedLaunches: '2',
};
const missing = { type: 'waiting_background', reason: 'missing_transcript' };
const legacy = { type: 'waiting_background', pendingSubagents: ['unverified'] };
const review = { type: 'review_start' };
const pass = { type: 'review_verdict', verdict: 'PASS' };
const block = { type: 'review_verdict', verdict: 'BLOCK' };
const error = { type: 'review_error', error: 'failure' };
const abort = { type: 'turn_aborted', reason: 'non-normal-stop' };
const background = { subagents: ['sub-a'], tasks: ['job-b'], unresolvedLaunches: 2 };

const check = (events, expected, waitingDetail = '', pendingBackground = null) => {
  const [turn] = aggregateEvents(events.map(ev => JSON.stringify({ ...ev, turnId: 'turn1' })), {});
  assert.deepEqual([turn.routingStatus, turn.reviewStatus, turn.phase, turn.waitingReason], expected);
  assert.equal(turn.waitingDetail, waitingDetail);
  assert.deepEqual(turn.pendingBackground, pendingBackground);
};

check([start], ['direct', 'not_started', 'gemini', null]);
check([start, pending], ['direct', 'waiting_background', 'waiting', 'pending_background_work'], 'still active', background);
check([{ type: 'waiting_background', reason: 'pending_background_work' }],
  ['direct', 'waiting_background', 'waiting', 'pending_background_work'],
  '等待后台子任务回传结果', { subagents: [], tasks: [], unresolvedLaunches: 0 });
check([start, pending, missing], ['direct', 'unknown', 'unknown', 'missing_transcript'], '缺少会话记录，无法确认后台任务状态');
check([start, pending, legacy], ['direct', 'unknown', 'unknown', 'unknown'], '等待原因未记录，无法确认后台任务状态');
check([start, pending, start], ['direct', 'not_started', 'gemini', null]);
check([start, pending, review], ['direct', 'reviewing', 'codex', null]);
check([start, missing, review, pass], ['direct', 'pass', 'pass', null]);
check([start, pending, pass], ['direct', 'pass', 'pass', null]);
check([start, plan], ['planned', 'not_started', 'gemini', null]);
check([start, pending, plan], ['planned', 'waiting_background', 'waiting', 'pending_background_work'], 'still active', background);
check([start, plan, pending, review], ['planned', 'reviewing', 'codex', null]);
check([start, review, plan], ['planned', 'reviewing', 'codex', null]);
check([start, plan, review, block], ['planned', 'block', 'block', null]);
check([start, plan, review, block, emptyPlan], ['direct', 'block', 'block', null]);
check([start, pending, error], ['direct', 'error', 'error', null]);
check([start, pending, abort], ['direct', 'aborted', 'idle', null]);
check([start, pending, { type: 'tool_use', tool: 'read_file' }], ['direct', 'not_started', 'gemini', null]);
"""
    result = subprocess.run([NODE_BIN, "--input-type=module", "-e", js], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, f"Board state aggregation failed:\n{result.stderr}"
    print("[PASS] Board routing and review states stay orthogonal")


def test_sidecar_dual_status_ui_rendering() -> None:
    """Verify full event chain: events -> store.mjs aggregateEvents -> app.js rendered HTML & statusBar."""
    store_url = (ROOT / "sidecars" / "codex_board" / "store.mjs").as_uri()
    app_js_path = ROOT / "sidecars" / "codex_board" / "app.js"
    css_text = (ROOT / "sidecars" / "codex_board" / "styles.css").read_text(encoding="utf-8")
    assert ".dim-strip" in css_text and ".badge-wait" in css_text and ".state-waiting" in css_text and ".state-unknown" in css_text

    harness = f"""
import fs from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {{ aggregateEvents, DEFAULT_POLICY }} from {store_url!r};

const els = {{}};
const listeners = {{}};
function mkEl(id) {{
  return {{
    id, textContent: '', innerHTML: '', className: '', disabled: false, checked: false,
    dataset: {{}},
    classList: {{ _s: new Set(), toggle(k, v) {{ if (v === undefined) {{ if (this._s.has(k)) this._s.delete(k); else this._s.add(k); }} else if (v) this._s.add(k); else this._s.delete(k); }}, contains(k) {{ return this._s.has(k); }} }},
    addEventListener(ev, fn) {{ listeners[id + ':' + ev] = fn; }},
    querySelectorAll() {{ return []; }},
  }};
}}
const ids = ['app','modelLabel','effortLabel','modelBtn','pickerPanel','refreshModelsBtn','closePickerBtn','effortGrid','modelSourceBadge','modelGrid','pickerToast','ptabRouting','ptabReview','ptabRules','scopeBar','tabCurrent','tabAll','countCurrent','countAll','prevTurnBtn','nextTurnBtn','pagerLabel','statusBar','statusText','mainContent'];
for (const id of ids) els[id] = mkEl(id);

let currentResponse = {{ unchanged: false, etag: 'e0', hasConversationId: true, totalAllTurns: 0, totalCurrentTurns: 0, turns: [] }};
const ctx = {{
  document: {{ getElementById: (id) => els[id] || (els[id] = mkEl(id)), addEventListener: () => {{}} }},
  navigator: {{ clipboard: {{ writeText: async () => {{}} }} }},
  URLSearchParams,
  Date, Math, Number, String, Boolean, Array, Object, Set, Map, JSON, RegExp, Error, Promise,
  setInterval: () => 1, clearInterval: () => {{}}, setTimeout: () => 1, clearTimeout: () => {{}},
  AbortController: class {{ constructor() {{ this.signal = {{}}; }} abort() {{}} }},
  window: {{
    location: {{ search: '?conversationId=conv-ui' }},
    sidecar: {{
      conversationId: 'conv-ui',
      fetch: async () => ({{ ok: true, async json() {{ return currentResponse; }} }}),
    }},
  }},
}};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({str(app_js_path)!r}, 'utf-8'), ctx);

async function renderEvents(events, view = 'review', extra = {{}}) {{
  const turns = aggregateEvents(events.map((e) => JSON.stringify({{ conversationId: 'conv-ui', turnId: 't1', ...e }})), {{ model: 'gpt-6.2-sol', effort: 'high' }}, 5);
  currentResponse = {{
    unchanged: false,
    etag: 'e-' + Math.random(),
    hasConversationId: true,
    totalAllTurns: turns.length,
    totalCurrentTurns: turns.length,
    turns,
    setup: {{ hasCodexBin: true, hasAuth: true, codexHome: '/tmp/fake-home' }},
    ...extra,
  }};
  listeners[view === 'routing' ? 'ptabRouting:click' : (view === 'rules' ? 'ptabRules:click' : 'ptabReview:click')]();
  listeners['tabCurrent:click']();
  await new Promise((r) => setTimeout(r, 15));
  return {{ html: els.mainContent.innerHTML, status: els.statusText.textContent, cls: els.app.className }};
}}

(async () => {{
  // 1. Direct + Not started
  let r = await renderEvents([{{ type: 'turn_start', userPrompt: '你好' }}]);
  assert(r.html.includes('未拆单（直达）') && r.html.includes('审查未启动'), r.html);

  // 2. Direct + Confirmed waiting_background
  r = await renderEvents([
    {{ type: 'turn_start', userPrompt: '看两条 X 帖子' }},
    {{ type: 'waiting_background', reason: 'pending_background_work', pendingSubagents: ['sub-1'], detail: '等待浏览器子代理回传' }},
  ]);
  assert(r.cls === 'app state-waiting', r.cls);
  assert(r.html.includes('未拆单（直达）') && r.html.includes('等待后台子任务') && r.html.includes('1 个子代理'), r.html);
  assert(r.status.includes('等待后台子任务'), r.status);

  // 3. Direct + Missing transcript -> MUST show 状态未知, NEVER 等待后台子任务!
  r = await renderEvents([
    {{ type: 'turn_start', userPrompt: '无记录回合' }},
    {{ type: 'waiting_background', reason: 'missing_transcript' }},
  ]);
  assert(r.cls === 'app state-unknown', r.cls);
  assert(r.html.includes('状态未知（缺记录）') && !r.html.includes('等待后台子任务'), r.html);
  assert(r.status.includes('状态未知'), r.status);

  // 4. Direct + Codex reviewing simultaneously on BOTH Review and Routing tabs!
  const reviewingEvs = [
    {{ type: 'turn_start', userPrompt: '看两条 X 帖子' }},
    {{ type: 'waiting_background', reason: 'pending_background_work', pendingSubagents: ['sub-1'] }},
    {{ type: 'review_start', mode: 'CHAT', model: 'gpt-6.2-sol', effort: 'high' }},
  ];
  r = await renderEvents(reviewingEvs, 'review');
  assert(r.cls === 'app state-codex', r.cls);
  assert(r.html.includes('未拆单（直达）') && r.html.includes('Codex 审查中'), r.html);
  r = await renderEvents(reviewingEvs, 'routing');
  assert(r.html.includes('未拆单（直达）') && r.html.includes('Codex 审查中'), r.html);

  // 5. Planned (2 tasks) + PASS simultaneously!
  r = await renderEvents([
    {{ type: 'turn_start', userPrompt: '架构+UI' }},
    {{ type: 'routing_plan', tasks: [{{ id: 't1', title: '架构', domain: 'architecture', owner: 'codex' }}, {{ id: 't2', title: 'UI', domain: 'ui_design', owner: 'antigravity' }}] }},
    {{ type: 'review_start', mode: 'CHAT', model: 'gpt-6.2-sol', effort: 'high' }},
    {{ type: 'review_verdict', verdict: 'PASS', summary: '全部通过', durationSec: 9.2 }},
  ]);
  assert(r.cls === 'app state-pass', r.cls);
  assert(r.html.includes('已拆单 · 2 项') && r.html.includes('已审查 · PASS'), r.html);

  // 6. Error distinct from not_started & pass
  r = await renderEvents([
    {{ type: 'turn_start', userPrompt: '异常测试' }},
    {{ type: 'review_error', error: 'timeout' }},
  ]);
  assert(r.cls === 'app state-error', r.cls);
  assert(r.html.includes('审查异常') && !r.html.includes('审查未启动'), r.html);

  // 7. Aborted distinct from error
  r = await renderEvents([
    {{ type: 'turn_start', userPrompt: '中止测试' }},
    {{ type: 'turn_aborted', reason: 'USER_CANCELED' }},
  ]);
  assert(r.html.includes('审查未启动（已中止）') && r.html.includes('USER_CANCELED'), r.html);

  // 8. Setup onboarding banner shown across views when CLI or auth is missing, hidden once configured
  for (const tab of ['review', 'routing', 'rules']) {{
    r = await renderEvents([], tab, {{
      setup: {{ hasCodexBin: false, hasAuth: false, codexHome: '/tmp/fake-home' }},
      policy: {{ ...DEFAULT_POLICY, includeGitContext: false }},
    }});
    assert(r.html.includes('首次使用配置引导') && r.html.includes('缺少 Codex CLI') && r.html.includes('npm i -g @openai/codex') && r.html.includes('CODEX_HOME=~/.config/codex-supervisor codex login'), `${{tab}}: ${{r.html}}`);
  }}
  r = await renderEvents([], 'review', {{
    setup: {{ hasCodexBin: true, hasAuth: false, codexHome: '/tmp/fake-home' }},
  }});
  assert(r.html.includes('首次使用配置引导') && r.html.includes('待登录 Codex') && !r.html.includes('npm i -g @openai/codex'), r.html);
  r = await renderEvents([], 'review', {{
    setup: {{ hasCodexBin: true, hasAuth: true, codexHome: '/tmp/fake-home' }},
  }});
  assert(!r.html.includes('首次使用配置引导'), r.html);

  // 9. Rules view renders chkIncludeGitContext default unchecked and checked when enabled
  r = await renderEvents([], 'rules', {{
    setup: {{ hasCodexBin: true, hasAuth: true, codexHome: '/tmp/fake-home' }},
    policy: {{ ...DEFAULT_POLICY, includeGitContext: false }},
  }});
  assert(r.html.includes('id="chkIncludeGitContext"') && !r.html.includes('id="chkIncludeGitContext" checked'), r.html);
  r = await renderEvents([], 'rules', {{
    setup: {{ hasCodexBin: true, hasAuth: true, codexHome: '/tmp/fake-home' }},
    policy: {{ ...DEFAULT_POLICY, includeGitContext: true }},
  }});
  assert(r.html.includes('id="chkIncludeGitContext" checked'), r.html);

  console.log('SIDECAR_DUAL_STATUS_UI_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    res = subprocess.run([NODE_BIN, "--input-type=module", "-e", harness], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, f"Dual-status UI test failed:\nstdout={res.stdout}\nstderr={res.stderr}"
    assert "SIDECAR_DUAL_STATUS_UI_OK" in res.stdout
    print("[PASS] Sidecar dual-dimension routing & review status UI rendering verified")


if __name__ == "__main__":
    test_portable_launchers_and_setup_status()
    test_include_git_context_privacy_and_redaction()
    test_hook_emits_turn_ids()
    test_model_config_closed_loop()
    test_sidecar_store_and_auto_effort()
    test_sidecar_polling_race_and_css()
    test_v4_repair_boundaries_and_replay_safety()
    test_v4_router_mcp_and_delegation_separation()
    test_v4_pinned_policy_and_strict_context_isolation()
    test_v4_concurrent_active_turns_and_late_update_isolation()
    test_v4_subagent_suppression_and_fully_idle_recovery()
    test_board_orthogonal_routing_and_review_states()
    test_sidecar_dual_status_ui_rendering()
    print("ALL REGRESSION TESTS PASSED!")
