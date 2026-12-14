#!/usr/bin/env python3
"""Antigravity lifecycle hooks for Codex Supervisor v4.0.

Events handled:
- pre-invocation: snapshots pinned routing_policy.json & opt-in git baseline for the
  turn, records canonical (conversationId, turnId) in active_turns.json for the
  router MCP server, injects compact policy updates ONLY when policyHash changes,
  and emits turn_start.
- post-tool-use: emits redacted tool_use events and observes actual Codex MCP
  delegations (deduped by toolCallId) separately from agent-reported plans.
- stop: runs read-only post-turn Codex audit using pinned maxRepairRounds
  (default 5; 0 = first BLOCK terminal; 5 = up to 5 automatic repairs / 6
  reviews), replay-safe against duplicate callbacks.
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

CODEX_HOME = Path(
    os.environ.get("CODEX_SUPERVISOR_HOME")
    or os.environ.get("CODEX_HOME")
    or Path.home() / ".config" / "codex-supervisor"
).absolute()
DEFAULT_MAX_REPAIR_ROUNDS = 5
REVIEW_TIMEOUT_SEC = int(os.environ.get("CODEX_SUPERVISOR_TIMEOUT", "180"))
MAX_DIFF_CHARS = 40000
MAX_UNTRACKED_TOTAL_CHARS = 12000
MAX_UNTRACKED_FILE_BYTES = 18000
MAX_EVENTS_BYTES = 5 * 1024 * 1024

HOOK_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = HOOK_DIR / "review_schema.json"
EVENTS_PATH = CODEX_HOME / "events.jsonl"
EVENTS_LOCK_PATH = CODEX_HOME / "events.lock"
POLICY_PATH = CODEX_HOME / "routing_policy.json"
ACTIVE_TURNS_PATH = CODEX_HOME / "active_turns.json"
ACTIVE_TURNS_LOCK_PATH = CODEX_HOME / "active_turns.lock"
ACTIVE_TURNS_THREAD_LOCK = threading.Lock()
LOG_DIR = CODEX_HOME / "logs"

FILE_EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "write_to_file",
}
NOISY_UI_TOOLS = {"update_focus", "update_steps"}

SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{16,}\b"),
]
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
TRUNCATED_MARKER_RE = re.compile(r"\n?<truncated \d+ bytes>")
SUBAGENT_MSG_RE = re.compile(r"\[Message\][^\n]*\bsender=([^\s]+)")
CREATED_SUBAGENT_RE = re.compile(
    r"^Created the following subagent:\s*(?=\{)",
    re.MULTILINE,
)
BACKGROUND_MSG_RE = re.compile(
    r"^\[Message\][^\n]*?\bsender=(\S+)[^\n]*?\scontent=(.*?)(?:\n</SYSTEM_MESSAGE>\s*)?\Z",
    re.MULTILINE | re.DOTALL,
)
BACKGROUND_TASK_RE = re.compile(
    r"^Tool is running as a background task with task id:\s*(\S+)",
    re.MULTILINE,
)
COMMAND_SYNC_DONE_RE = re.compile(
    r"^(?:Command exited with code|Background daemon started)",
    re.MULTILINE,
)
TASK_TERMINAL_RE = re.compile(
    r'^Task id "([^"]+)"\s+(?:finished with result|was cance(?:l|ll)ed|failed|exited|completed)\b',
    re.IGNORECASE,
)
SUBAGENT_REMAINING_CN = r"(?:还有|仍有|尚有)"
SUBAGENT_VERIFICATION_CN = (
    r"(?:尚未|还没|还未)(?:查完|读完|看完|核对|检查|读取|抓取)|"
    r"(?:还在|仍在|正在)(?:查|看|读|核对|抓取)|待(?:查|核对|检查)|未(?:查完|读完|核对完)"
)
SUBAGENT_REMAINING_EN = r"\bthere\s+(?:is|are)\s+still\s+"
SUBAGENT_VERIFICATION_EN = r"\bto\s+(?:check|read|fetch|inspect|verify)\b"
SUBAGENT_PROGRESS_RE = re.compile(
    rf"{SUBAGENT_REMAINING_CN}.*(?:{SUBAGENT_VERIFICATION_CN})|"
    rf"{SUBAGENT_REMAINING_EN}.*{SUBAGENT_VERIFICATION_EN}|"
    r"(?:还没|还未|尚未)(?:完成|查完|读完|看完|处理完|做完|跑完|整理完|写完|结束|拿到|获取|核对|检查|读取|处理|好)|"
    r"(?:剩余(?:任务|工作|帖子|部分|项|步骤|未|待)|(?:还有|仍有|尚有)[^\n。；;]{0,10}(?:未|没|待|剩余))|"
    r"稍后(?:发|发送|回传|补充|更新|汇报|提供|给你|再)|(?:任务|检查)进行中|"
    r"未(?:完成|查完|读完|核对完)|待(?:完成|查|核对|处理)|继续(?:查|处理|核对)|请稍等|进度(?:更新|汇报)|"
    r"我会(?:检查|查看|处理|继续|跟进|去查)|"
    r"\b(?:still\s+(?:working|running|checking|reading|fetching|loading|processing|investigating|waiting|pending)|"
    r"in\s+progress|working\s+on|progress\s+update|will\s+(?:send|check|follow\s+up|finish|reply|report)|"
    r"remaining|not\s+(?:yet|done|finished)|eta)\b|"
    r"^[ \t]*(?:(?:处理中|进行中)\b|进度[：:]|running\b|progress\s*:)",
    re.IGNORECASE | re.MULTILINE,
)
SUBAGENT_PROGRESS_PREFIX = r"(?:且|但|但是|不过|而|而且|同时|然而|目前|现在|当前|这边|我|我们|它|另外)"
SUBAGENT_TASK_ORDINAL = r"第[一二三四五六七八九十\d]+[篇个项条步张页]"
SUBAGENT_ONGOING_RE = re.compile(
    rf"^(?:\s*(?:{SUBAGENT_PROGRESS_PREFIX}|{SUBAGENT_TASK_ORDINAL}|"
    r"其余|剩余|后面|下一[篇个项条步张页]?|另一[篇个项条步张页]?|本轮|任务|子任务|帖子|文章|链接|图片|文件|页面|评论|结果|报道|报导|新闻|原帖|博文|报告|资料))*\s*"
    r"(?:还在|仍在|正在)(?:查|看|读|处理|跑|做|等|核对|整理|拉取|获取|加载|生成|执行|抓取|解析|检索)"
)
SUBAGENT_REPORTED_SPEECH_RE = re.compile(
    rf"^(?:{SUBAGENT_PROGRESS_PREFIX}\s*)*(?:据\s*|"
    rf"(?:(?:{SUBAGENT_TASK_ORDINAL}|这两篇|两篇|这篇|该篇|该|这|上文|原文|其中)\s*)?"
    r"(?:新闻|报道|报导|媒体|帖子|文章|博文|原帖|来源|消息|文中|作者|报告|文献|研究|资料)?\s*)"
    r"(?:(?:报道|报导)(?!\s*(?:尚未|还没|还未|未|还在|仍在|正在|待|暂未|已|已经|也已|均已))|"
    r"提到|提及|指出|讨论|讲述|介绍|写到|写道|显示|称|表示|说明|描述|摘要|转述|引用)|"
    r"\b(?:reports?|mentions?|says?|states?|discusses?|describes?|notes?|explains?|quotes?|summarizes?|covers?)"
    r"\s+(?:that|how|an?|the|\w+\s+(?:is|are|was|were))\b|"
    r"^(?:(?:post|article|report|source)\s+\d+|(?:the|this)\s+(?:post|article|report|source))"
    r"\s+(?:reports|mentions|says|states|discusses|describes|notes|explains|quotes|summarizes|covers)$",
    re.IGNORECASE,
)
SUBAGENT_REPORTED_SCOPE_EXIT_RE = re.compile(
    r"^(?:(?:但|但是|不过|而|而且|同时|另外|然而|目前|现在|当前|这边)\s*)*"
    rf"(?:我|我们|这边|{SUBAGENT_TASK_ORDINAL}|其余|剩余|"
    r"下一[篇个项条步张页]?|另一[篇个项条步张页]?|任务|子任务|结果|"
    rf"{SUBAGENT_REMAINING_CN}\s*(?:[一二三四五六七八九十两几\d]+\s*[篇张页]|"
    r"(?:[一二三四五六七八九十两几\d]+|部分|一些|不少)?\s*(?:个|项|条|步)?\s*"
    r"(?:任务|子任务|帖子|文章|报道|新闻|链接|图片|文件|页面|评论|步骤|子项)|"
    rf".*(?:{SUBAGENT_VERIFICATION_CN}))|"
    r"请稍等|稍后发|还在查|仍在处理|尚未查完)|"
    r"^(?:(?:and|but|however|while|meanwhile)\s+)*"
    r"(?:I|we|post\s*\d+|the\s+(?:first|second|next|other|remaining)\s+\w+|remaining\s+\w+|"
    r"another\s+(?:post|article|item|task|page|link)|"
    rf"{SUBAGENT_REMAINING_EN}(?:(?:(?:a|an|one|another|\d+)\s+)?"
    r"(?:(?:post|article|item|task|page|link|image|file)s?|work)\b|"
    rf".*{SUBAGENT_VERIFICATION_EN}))\b",
    re.IGNORECASE,
)
SUBAGENT_ACK_PROGRESS_RE = re.compile(r"^收到\s*(?:我会|我将|开始|马上去|这就去|稍后|去查|处理)")
SUBAGENT_BODY_MARKUP_RE = re.compile(r"^(?:>|(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$)")
SUBAGENT_BODY_LIST_HEADING_RE = re.compile(r"^(?:#{1,6}\s+|(?:[-*+]|\d+\.)\s+)+|\s+#+$")
SUBAGENT_BODY_QUOTE_RE = re.compile(r'"(?:\\.|[^"\\])*"|“[^”]*”|「[^」]*」|『[^』]*』|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)')
SUBAGENT_BODY_FENCE_RE = re.compile(r"^(`{3,}|~{3,})(.*)$")
SUBAGENT_TERMINAL_HEADER_RE = re.compile(
    r"(?:COMPLETED(?:\s*/\s*TASK_COMPLETED)?|TASK_COMPLETED|BLOCKED(?:\s*/\s*[A-Z][A-Z0-9_]*)?|FAILED|DONE)",
    re.IGNORECASE,
)
SUBAGENT_ARTIFACT_RE = re.compile(
    r"^(?:(?:(?:Saved|Generated) )?Image path:[ \t]*\S|"
    r"(`?)/(?:Users|tmp|var|home|opt)/[^\s`]+\.(?:png|jpe?g|webp|gif|svg|pdf|json|md|txt)\1(?=\s|$))",
    re.IGNORECASE,
)
SUBAGENT_COMPLETION_RE = re.compile(
    r"^(?:任务已完成|全部完成|已完成全部|task completed|all tasks completed)\b", re.IGNORECASE,
)
BROWSER_HOST_FACTS_RE = re.compile(r"^\[BROWSER_HOST_FACTS\s+subagent=([^\s\]]+)\]")

DEFAULT_POLICY: dict[str, Any] = {
    "version": 1,
    "revision": 1,
    "maxRepairRounds": DEFAULT_MAX_REPAIR_ROUNDS,
    "serializeFileWrites": True,
    "skipSimpleChatSplit": True,
    "includeGitContext": False,
    "agents": {
        "antigravity": {"id": "antigravity", "label": "Antigravity (Gemini)", "enabled": True, "available": True},
        "codex": {"id": "codex", "label": "Codex CLI", "enabled": True, "available": True},
        "claude": {"id": "claude", "label": "Claude Code", "enabled": False, "available": False},
    },
    "domains": [
        {"id": "ui_design", "icon": "🎨", "label": "UI / 视觉设计", "primary": "antigravity", "fallback": "codex"},
        {"id": "product_design", "icon": "📋", "label": "产品方案", "primary": "antigravity", "fallback": "codex"},
        {"id": "architecture", "icon": "🏛️", "label": "系统架构", "primary": "codex", "fallback": "antigravity"},
        {"id": "security_audit", "icon": "🛡️", "label": "安全与审计", "primary": "codex", "fallback": "antigravity"},
        {"id": "coding", "icon": "💻", "label": "代码实现", "primary": "claude", "fallback": "codex"},
    ],
}


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def redact(text: str) -> str:
    s = str(text or "")
    for pat in SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s


def emit_stdout(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def ensure_codex_home() -> None:
    try:
        if not CODEX_HOME.exists():
            CODEX_HOME.mkdir(parents=True, exist_ok=True)
        os.chmod(CODEX_HOME, 0o700)
    except OSError:
        pass


def atomic_write_json(path: Path, obj: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            f.flush()
        os.chmod(tmp, 0o600)
        tmp.replace(path)
        os.chmod(path, 0o600)
    except OSError:
        pass


def emit_event(event: dict[str, Any]) -> None:
    """Append a versioned, secret-redacted event line under an exclusive file lock."""
    ensure_codex_home()
    payload = {"v": 2, "ts": now_iso(), **event}
    raw_line = redact(json.dumps(payload, ensure_ascii=False)) + "\n"
    lock_fd = None
    try:
        lock_fd = os.open(str(EVENTS_LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if EVENTS_PATH.exists() and EVENTS_PATH.stat().st_size > MAX_EVENTS_BYTES:
            rotated = EVENTS_PATH.with_suffix(".jsonl.1")
            try:
                EVENTS_PATH.replace(rotated)
            except OSError:
                pass
        fd = os.open(str(EVENTS_PATH), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, raw_line.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except Exception:
        pass
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except OSError:
                pass


def append_review_log(entry: dict[str, Any]) -> None:
    ensure_codex_home()
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(LOG_DIR, 0o700)
        log_file = LOG_DIR / "reviews.jsonl"
        line = redact(json.dumps(entry, ensure_ascii=False)) + "\n"
        fd = os.open(str(log_file), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def is_agent_usable(agents: dict[str, Any], aid: str) -> bool:
    info = agents.get(aid) or {}
    return bool(info.get("enabled") and info.get("available"))


def resolve_domain_owner(dom: dict[str, Any], agents: dict[str, Any]) -> str:
    primary = str(dom.get("primary") or "antigravity")
    fallback = str(dom.get("fallback") or ("codex" if primary == "antigravity" else "antigravity"))
    if is_agent_usable(agents, primary):
        return primary
    if fallback != primary and is_agent_usable(agents, fallback):
        return fallback
    for cand in ("antigravity", "codex", "claude"):
        if is_agent_usable(agents, cand):
            return cand
    return "unroutable"


def load_effective_policy() -> dict[str, Any]:
    """Load routing_policy.json merged with defaults and env overrides."""
    pol = json.loads(json.dumps(DEFAULT_POLICY))
    try:
        if POLICY_PATH.exists():
            raw = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("revision"), int) and raw["revision"] >= 1:
                    pol["revision"] = raw["revision"]
                mr = raw.get("maxRepairRounds")
                if isinstance(mr, int) and 0 <= mr <= 10:
                    pol["maxRepairRounds"] = mr
                if isinstance(raw.get("serializeFileWrites"), bool):
                    pol["serializeFileWrites"] = raw["serializeFileWrites"]
                if isinstance(raw.get("skipSimpleChatSplit"), bool):
                    pol["skipSimpleChatSplit"] = raw["skipSimpleChatSplit"]
                pol["includeGitContext"] = bool(raw.get("includeGitContext", False))
                raw_agents = raw.get("agents")
                if isinstance(raw_agents, dict):
                    for aid in ("antigravity", "codex", "claude"):
                        inc = raw_agents.get(aid)
                        if isinstance(inc, dict):
                            avail = False if aid == "claude" else True
                            pol["agents"][aid]["available"] = avail
                            pol["agents"][aid]["enabled"] = bool(inc.get("enabled")) if avail else False
                raw_domains = raw.get("domains")
                if isinstance(raw_domains, list):
                    inc_map = {d["id"]: d for d in raw_domains if isinstance(d, dict) and isinstance(d.get("id"), str)}
                    for d in pol["domains"]:
                        inc = inc_map.get(d["id"])
                        if inc:
                            p = inc.get("primary")
                            f = inc.get("fallback")
                            if p in ("antigravity", "codex", "claude"):
                                d["primary"] = p
                            if f in ("antigravity", "codex", "claude") and f != d["primary"]:
                                d["fallback"] = f
    except Exception:
        pass

    env_override = None
    env_raw = os.environ.get("CODEX_SUPERVISOR_MAX_ROUNDS", "").strip()
    if env_raw:
        try:
            n = int(env_raw)
            if 0 <= n <= 10:
                env_override = n
        except ValueError:
            pass

    effective_max = env_override if env_override is not None else int(pol["maxRepairRounds"])
    resolved_domains = []
    for d in pol["domains"]:
        owner = resolve_domain_owner(d, pol["agents"])
        resolved_domains.append({**d, "effectiveOwner": owner})
    pol["domains"] = resolved_domains
    pol["effectiveMaxRepairRounds"] = effective_max
    pol["envOverrideMaxRounds"] = env_override

    canonical = json.dumps(
        {
            "maxRepairRounds": effective_max,
            "serializeFileWrites": pol["serializeFileWrites"],
            "skipSimpleChatSplit": pol["skipSimpleChatSplit"],
            "includeGitContext": pol["includeGitContext"],
            "agents": {k: {"enabled": v["enabled"], "available": v["available"]} for k, v in pol["agents"].items()},
            "domains": [{"id": d["id"], "primary": d["primary"], "fallback": d["fallback"], "owner": d["effectiveOwner"]} for d in resolved_domains],
        },
        sort_keys=True,
    )
    pol["policyHash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return pol


def format_policy_injection(pol: dict[str, Any]) -> str:
    enabled = [k for k, v in pol["agents"].items() if v.get("enabled") and v.get("available")]
    unavailable = [k for k, v in pol["agents"].items() if not (v.get("enabled") and v.get("available"))]
    dom_pairs = ", ".join(f"{d['id']}->{d['effectiveOwner']}" for d in pol["domains"])
    return (
        f"[Multi-Agent Routing Policy rev {pol['revision']} ({pol['policyHash']}) — supersedes prior routing policy]\n"
        f"- Active agents: {', '.join(enabled) or 'none'} | Disabled/unconnected: {', '.join(unavailable) or 'none'}\n"
        f"- Effective domain mapping: {dom_pairs}\n"
        f"- Preferences (advisory): serializeFileWrites={pol['serializeFileWrites']}, "
        f"skipSimpleChatSplit={pol['skipSimpleChatSplit']}, includeGitContext={pol['includeGitContext']}, "
        f"maxRepairRounds={pol['effectiveMaxRepairRounds']}\n"
        f"- For composite or specialist tasks, publish the plan via `codex-supervisor_router` (`plan_tasks` with `conversation_id`), "
        f"pass the returned `conversationId` + `turnId` to `update_task`, and delegate Codex-owned subtasks via `codex-supervisor_codex` (`codex`)."
    )


def _read_active_turns_unlocked(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = {"byConv": {}, "byTurn": {}}
    try:
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("byConv"), dict):
                    data["byConv"] = raw["byConv"]
                if isinstance(raw.get("byTurn"), dict):
                    data["byTurn"] = raw["byTurn"]
    except Exception:
        data = {"byConv": {}, "byTurn": {}}
    return data


def record_active_turn(conv_id: str, turn_id: str, policy: dict[str, Any]) -> None:
    """Persist the pinned per-turn policy snapshot keyed strictly by (conversationId, turnId).

    Serializes read-merge-prune-replace inside a dedicated cross-process flock
    (plus in-process thread lock) so concurrent registrations across
    conversations never overwrite each other's snapshots.
    """
    ensure_codex_home()
    ACTIVE_TURNS_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ACTIVE_TURNS_PATH.with_suffix(".lock")

    with ACTIVE_TURNS_THREAD_LOCK:
        lock_fd = None
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.chmod(lock_path, 0o600)
            except OSError:
                pass
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

            data = _read_active_turns_unlocked(ACTIVE_TURNS_PATH)
            ts = now_iso()
            entry = {
                "conversationId": conv_id,
                "turnId": turn_id,
                "ts": ts,
                "policyRevision": int(policy.get("revision", 1)),
                "policy": policy,
            }
            data["byConv"][conv_id] = entry
            data["byTurn"][f"{conv_id}::{turn_id}"] = entry

            if len(data["byConv"]) > 30:
                items = sorted(data["byConv"].items(), key=lambda kv: str(kv[1].get("ts", "")), reverse=True)[:30]
                data["byConv"] = dict(items)
            if len(data["byTurn"]) > 80:
                items = sorted(data["byTurn"].items(), key=lambda kv: str(kv[1].get("ts", "")), reverse=True)[:80]
                data["byTurn"] = dict(items)
            atomic_write_json(ACTIVE_TURNS_PATH, data)
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass


def read_configured_settings(review_mode: str = "CHAT") -> tuple[str, str]:
    """Return (model, effective_reasoning_effort) from config.toml."""
    model = "gpt-6.1-sol"
    effort = "medium"
    effort_mode = "fixed"
    cfg = CODEX_HOME / "config.toml"
    try:
        if cfg.exists():
            for line in cfg.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if stripped.startswith("# codex_supervisor_effort_mode="):
                    val = stripped.split("=", 1)[1].strip()
                    if val in ("auto", "fixed"):
                        effort_mode = val
                    continue
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "model" and v:
                    model = v
                elif k == "model_reasoning_effort" and v in ("low", "medium", "high"):
                    effort = v
    except Exception:
        pass
    env_model = os.environ.get("CODEX_SUPERVISOR_MODEL", "").strip()
    if env_model:
        model = env_model
    env_effort = os.environ.get("CODEX_SUPERVISOR_EFFORT", "").strip()
    if env_effort in ("low", "medium", "high"):
        return model, env_effort
    if effort_mode == "auto":
        return model, ("low" if review_mode == "CHAT" else "high")
    return model, effort


def run_git(cwd: str, args: list[str], timeout: int = 8) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def find_repo_root(payload: dict[str, Any]) -> str | None:
    candidates: list[str] = []
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        candidates.append(cwd)
    ws = payload.get("workspacePaths")
    if isinstance(ws, list):
        for p in ws:
            if isinstance(p, str) and p and p not in candidates:
                candidates.append(p)
    for path in candidates:
        if not os.path.isdir(path):
            continue
        try:
            res = run_git(path, ["rev-parse", "--show-toplevel"])
            if res.returncode == 0:
                root = res.stdout.strip()
                if root:
                    return root
        except Exception:
            continue
    return None


def git_head(repo_root: str) -> str:
    try:
        res = run_git(repo_root, ["rev-parse", "HEAD"])
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def compute_repo_fingerprint(repo_root: str) -> tuple[str, str, list[str], bool]:
    h = hashlib.sha256()
    head = git_head(repo_root)
    h.update(f"HEAD:{head}\n".encode("utf-8"))

    status_res = run_git(repo_root, ["status", "--porcelain=v1", "-uall"])
    status_text = status_res.stdout if status_res.returncode == 0 else ""
    has_dirty = bool(status_text.strip())
    h.update(b"STATUS:\n")
    h.update(status_text.encode("utf-8", errors="replace"))

    diff_res = run_git(repo_root, ["diff", "HEAD"] if head else ["diff"])
    h.update(b"\nDIFF:\n")
    h.update((diff_res.stdout if diff_res.returncode == 0 else "").encode("utf-8", errors="replace"))

    untracked_res = run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
    untracked = [
        line.strip()
        for line in (untracked_res.stdout if untracked_res.returncode == 0 else "").splitlines()
        if line.strip()
    ]
    h.update(b"\nUNTRACKED:\n")
    for rel in sorted(untracked):
        full = Path(repo_root) / rel
        try:
            st = full.stat()
            if st.st_size <= 256 * 1024:
                file_hash = hashlib.sha256(full.read_bytes()).hexdigest()
                h.update(f"{rel}:{st.st_size}:{file_hash}\n".encode("utf-8"))
            else:
                h.update(f"{rel}:{st.st_size}:{int(st.st_mtime_ns)}\n".encode("utf-8"))
        except OSError:
            h.update(f"{rel}:missing\n".encode("utf-8"))

    return h.hexdigest(), head, untracked, has_dirty


def get_state_path(payload: dict[str, Any]) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir:
        base = Path(art_dir) / "scratch"
        base.mkdir(parents=True, exist_ok=True)
        return base / "codex_supervisor_state.json"
    base = CODEX_HOME / "state"
    base.mkdir(parents=True, exist_ok=True)
    conv_id = str(payload.get("conversationId") or "default")
    conv_hash = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:12]
    return base / f"codex_supervisor_state_{conv_hash}.json"


def load_state(state_path: Path) -> dict[str, Any]:
    try:
        if state_path.exists():
            return json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    atomic_write_json(state_path, state)


def _unquote_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if (
            (s.startswith('"') and s.endswith('"'))
            or (s.startswith("[") and s.endswith("]"))
            or s in ("true", "false")
        ):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return s.strip('"')
        return s
    return val


def is_subagent_conversation(payload: dict[str, Any]) -> bool:
    """Detect internal subagent conversations (browser, image-generator, research, etc.).

    Subagents have no direct user prompt (`lastUserInput` is empty and their
    transcript contains zero USER_INPUT/USER_EXPLICIT steps, starting instead
    with a parent `[Message] ... sender=<id>`). Skipping hooks on subagents
    prevents wasted Codex calls, prevents policy injection into sandboxed
    subagents, and prevents a subagent's own Stop hook from keeping the parent's
    `fullyIdle` flag False when the parent replies to the user.
    """
    if payload.get("isSubagent") is True or payload.get("parentConversationId"):
        return True

    if str(payload.get("lastUserInput") or "").strip():
        return False

    tpath = payload.get("transcriptPath")
    if not isinstance(tpath, str) or not tpath:
        return False
    if not os.path.isfile(tpath):
        # Brand-new subagent PreInvocation before step 1 is flushed has empty lastUserInput
        return True

    has_user_input = False
    has_parent_message = False
    parsed_records = 0
    try:
        if os.path.getsize(tpath) == 0:
            return True
        with open(tpath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                parsed_records += 1
                if rec.get("source") == "USER_EXPLICIT" or rec.get("type") == "USER_INPUT":
                    has_user_input = True
                    break
                if rec.get("type") == "SYSTEM_MESSAGE":
                    m = SUBAGENT_MSG_RE.search(str(rec.get("content") or ""))
                    if m and m.group(1).strip().lower() != "system":
                        has_parent_message = True
    except OSError:
        return False

    if has_user_input:
        return False
    if has_parent_message:
        return True
    # Fail open if a non-empty transcript could not be parsed; otherwise a valid
    # transcript with zero USER_INPUT and empty lastUserInput is an internal subagent.
    return parsed_records > 0


def subagent_body_reports_progress(body_lines: list[str]) -> bool:
    """Check all prose lines for progress, ignoring code and quoted content."""
    fence = ""
    for line in body_lines:
        line = line.strip()
        delimiter = SUBAGENT_BODY_FENCE_RE.match(line)
        if fence:
            if delimiter and delimiter[1].startswith(fence) and not delimiter[2]:
                fence = ""
            continue
        if delimiter and (delimiter[1][0] == "~" or "`" not in delimiter[2]):
            fence = delimiter[1]
            continue
        if not line or SUBAGENT_BODY_MARKUP_RE.match(line):
            continue
        line = SUBAGENT_BODY_LIST_HEADING_RE.sub("", line)
        line = SUBAGENT_BODY_QUOTE_RE.sub(" ", line)
        for clause in re.split(r"[。；;！？!?]+", line):
            previous_ack = False
            in_reported_clause = False
            for subclause in re.split(r"[，,]+", clause):
                subclause = subclause.strip()
                if SUBAGENT_REPORTED_SPEECH_RE.search(subclause):
                    in_reported_clause = True
                    previous_ack = False
                    continue
                if in_reported_clause:
                    if not SUBAGENT_REPORTED_SCOPE_EXIT_RE.match(subclause):
                        continue
                    in_reported_clause = False
                if (
                    SUBAGENT_ONGOING_RE.match(subclause)
                    or SUBAGENT_PROGRESS_RE.search(subclause)
                    or SUBAGENT_ACK_PROGRESS_RE.match(("收到 " if previous_ack else "") + subclause)
                ):
                    return True
                previous_ack = subclause == "收到"
    return False


def read_subagent_planner_records(log_path: str) -> list[list[dict[str, Any]]]:
    """Read named tool calls in planner batch order."""
    planner_records = []
    try:
        if not os.path.isfile(log_path):
            return []
        with open(log_path, encoding="utf-8", errors="replace") as transcript:
            for line in transcript:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "PLANNER_RESPONSE":
                    continue
                calls = record.get("tool_calls")
                if not isinstance(calls, list):
                    continue
                named_calls = [call for call in calls if isinstance(call, dict) and call.get("name")]
                if named_calls:
                    planner_records.append(named_calls)
    except (OSError, ValueError):
        return []
    return planner_records


def _decode_transcript_message(raw_val: Any) -> tuple[str | None, bool]:
    """Decode a send_message Message arg, handling Antigravity compact truncation."""
    if not isinstance(raw_val, str):
        return None, False
    truncated = bool(TRUNCATED_MARKER_RE.search(raw_val))
    if not truncated:
        decoded = _unquote_arg(raw_val)
        return (decoded.strip() if isinstance(decoded, str) else None), False
    head = TRUNCATED_MARKER_RE.split(raw_val, maxsplit=1)[0]
    if head.startswith('"'):
        inner = head[1:]
        # Drop any incomplete trailing escape sequence (e.g. lone '\' or partial '\u12')
        inner = re.sub(r"(?:\\u[0-9a-fA-F]{0,3}|\\)$", "", inner)
        if inner.endswith('"') and not inner.endswith('\\"'):
            inner = inner[:-1]
        try:
            return json.loads('"' + inner + '"').strip(), True
        except json.JSONDecodeError:
            return inner.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\").strip(), True
    return head.strip(), True


def subagent_transcript_has_post_message_work(
    log_path: str, delivered_body: str = "", received_index: int = 0, *, recipient: str = "",
    planner_records: list[list[dict[str, Any]]] | None = None,
) -> bool:
    """Check for tool work in or after the delivered message's planner batch."""
    if planner_records is None:
        planner_records = read_subagent_planner_records(log_path)
    sent_messages: list[tuple[int, str | None, bool]] = []
    for step_idx, calls in enumerate(planner_records):
        for call in calls:
            if call["name"] == "send_message":
                args = call.get("args")
                call_recipient = _unquote_arg(args.get("Recipient")) if isinstance(args, dict) else None
                if recipient and isinstance(call_recipient, str) and call_recipient and call_recipient.strip() != recipient:
                    continue
                msg, was_trunc = _decode_transcript_message(args.get("Message")) if isinstance(args, dict) else (None, False)
                sent_messages.append((step_idx, msg, was_trunc))

    delivered_body = delivered_body.strip()
    delivered_trunc = bool(TRUNCATED_MARKER_RE.search(delivered_body))
    delivered_head = TRUNCATED_MARKER_RE.split(delivered_body, maxsplit=1)[0].strip() if delivered_trunc else delivered_body

    def _msg_matches(sent_msg: str | None, sent_trunc: bool) -> bool:
        if not delivered_body or sent_msg is None:
            return False
        if sent_msg == delivered_body:
            return True
        if sent_trunc or delivered_trunc:
            common = min(len(sent_msg), len(delivered_head))
            return common >= 40 and sent_msg[:common] == delivered_head[:common]
        return len(sent_msg) >= 40 and delivered_body.startswith(sent_msg)

    matches = [
        ordinal for ordinal, (_, message, was_trunc) in enumerate(sent_messages, 1)
        if _msg_matches(message, was_trunc)
    ]
    matched_step_idx = None
    if matches:
        ordinal = received_index if received_index in matches else matches[0]
        matched_step_idx = sent_messages[ordinal - 1][0]
    elif sent_messages:
        if 1 <= received_index <= len(sent_messages):
            step_idx, message, _ = sent_messages[received_index - 1]
            if not delivered_body or message is None:
                matched_step_idx = step_idx
        elif received_index <= 0:
            if not delivered_body:
                matched_step_idx = sent_messages[-1][0]
            elif sent_messages[0][1] is None:
                matched_step_idx = sent_messages[0][0]

    return any(
        call["name"] != "send_message"
        for calls in planner_records[matched_step_idx if matched_step_idx is not None else 0:]
        for call in calls
    )


def inspect_background_work(turn_records: list[dict[str, Any]], parent_conv_id: str = "") -> dict[str, Any]:
    """Identify async results still pending for this turn.

    Pair background tool output with the planner batch in call order, including
    daemons, so a daemon result cannot consume a non-daemon call's slot.
    Once IDs are known, only matching completion or cancellation clears work.
    """
    pending_subagents: set[str] = set()
    host_delivered_subagents: set[str] = set()
    subagent_logs: dict[str, str] = {}
    received_msg_counts: dict[str, int] = {}
    subagent_planner_records: dict[str, list[list[dict[str, Any]]]] = {}
    pending_tasks: set[str] = set()
    unresolved_subagent_launches = 0
    background_calls: list[bool] = []

    for rec in turn_records:
        rtype = str(rec.get("type") or "")
        if rtype == "PLANNER_RESPONSE":
            tcalls = rec.get("tool_calls")
            if not isinstance(tcalls, list):
                continue
            background_calls.clear()
            for tc in tcalls:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "")
                targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}

                if tname == "invoke_subagent":
                    unresolved_subagent_launches += 1
                elif tname == "send_message":
                    recip = str(_unquote_arg(targs.get("Recipient")) or "").strip()
                    if recip:
                        pending_subagents.add(recip)
                        host_delivered_subagents.discard(recip)
                elif tname == "manage_subagents":
                    action = str(_unquote_arg(targs.get("Action")) or "").strip()
                    if action == "kill_all":
                        pending_subagents.clear()
                        host_delivered_subagents.clear()
                        unresolved_subagent_launches = 0
                    elif action == "kill":
                        cids = _unquote_arg(targs.get("ConversationIds"))
                        if isinstance(cids, list):
                            for cid in cids:
                                pending_subagents.discard(str(cid).strip())
                                host_delivered_subagents.discard(str(cid).strip())
                elif tname in {"run_command", "run_workflow", "schedule"}:
                    is_daemon = _unquote_arg(targs.get("IsDaemon"))
                    background_calls.append(tname != "run_workflow" and str(is_daemon).lower() == "true")
                elif tname == "manage_task":
                    action = str(_unquote_arg(targs.get("Action")) or "").strip()
                    if action == "kill":
                        task_id = str(_unquote_arg(targs.get("TaskId")) or "").strip()
                        pending_tasks.discard(task_id)

        elif rtype == "GENERIC":
            content = str(rec.get("content") or "")
            subagent_launch = CREATED_SUBAGENT_RE.search(content)
            task_launch = BACKGROUND_TASK_RE.search(content)
            if subagent_launch:
                try:
                    launch, _ = json.JSONDecoder().raw_decode(content, subagent_launch.end())
                except json.JSONDecodeError:
                    continue
                cid = launch.get("conversationId")
                if isinstance(cid, str) and cid:
                    pending_subagents.add(cid)
                    if unresolved_subagent_launches > 0:
                        unresolved_subagent_launches -= 1
                    uri = launch.get("logAbsoluteUri")
                    if isinstance(uri, str) and uri:
                        try:
                            parsed = urlparse(uri)
                        except ValueError:
                            continue
                        if parsed.scheme == "file" and parsed.netloc.lower() in {"", "localhost"}:
                            path = unquote(parsed.path)
                            if os.path.isabs(path):
                                subagent_logs[cid] = path
            elif task_launch:
                is_daemon = background_calls.pop(0) if background_calls else False
                if not is_daemon:
                    pending_tasks.add(task_launch.group(1))
            elif background_calls and COMMAND_SYNC_DONE_RE.search(content):
                background_calls.pop(0)

        elif rtype == "SYSTEM_MESSAGE":
            message = BACKGROUND_MSG_RE.search(str(rec.get("content") or ""))
            if not message:
                continue
            sender, body = message.groups()
            body = body.strip()
            if body:
                received_msg_counts[sender] = received_msg_counts.get(sender, 0) + 1
            if sender == "system":
                host_facts = BROWSER_HOST_FACTS_RE.match(body)
                if host_facts:
                    host_delivered_subagents.add(host_facts.group(1))
            if sender in pending_tasks:
                terminal = TASK_TERMINAL_RE.match(body)
                if terminal and terminal.group(1) == sender:
                    pending_tasks.discard(sender)
            if sender != "system" and sender in pending_subagents and body:
                log_path = subagent_logs.get(sender)
                if log_path:
                    if log_path not in subagent_planner_records:
                        subagent_planner_records[log_path] = read_subagent_planner_records(log_path)
                    if subagent_transcript_has_post_message_work(
                        log_path, body, received_msg_counts[sender], recipient=parent_conv_id,
                        planner_records=subagent_planner_records[log_path],
                    ):
                        continue
                lines = body.splitlines()
                first_line = lines[0].strip()
                if subagent_body_reports_progress(lines):
                    continue
                if (
                    SUBAGENT_TERMINAL_HEADER_RE.fullmatch(first_line)
                    or SUBAGENT_ARTIFACT_RE.match(first_line)
                    or SUBAGENT_COMPLETION_RE.match(first_line)
                    or sender in host_delivered_subagents
                ):
                    pending_subagents.discard(sender)
                    host_delivered_subagents.discard(sender)

    return {
        "pending": bool(pending_subagents or pending_tasks or unresolved_subagent_launches),
        "pendingSubagents": sorted(pending_subagents),
        "pendingTasks": sorted(pending_tasks),
        "unresolvedSubagentLaunches": unresolved_subagent_launches,
    }


def detect_pending_background_work(turn_records: list[dict[str, Any]]) -> bool:
    return bool(inspect_background_work(turn_records)["pending"])


def extract_turn_from_transcript(payload: dict[str, Any]) -> dict[str, Any]:
    parent_conv_id = str(payload.get("conversationId") or "").strip()
    fallback_prompt = str(payload.get("lastUserInput") or "").strip()
    fallback_id = "input:" + hashlib.sha256(fallback_prompt.encode("utf-8")).hexdigest()[:12]
    result: dict[str, Any] = {
        "turn_id": fallback_id,
        "user_prompt": fallback_prompt,
        "assistant_replies": [],
        "latest_reply": "",
        "tool_events": [],
        "edited_files": False,
        "delegated_to_codex": False,
        "last_reply_step": "",
        "has_transcript": False,
        "has_pending_background_work": False,
        "pending_background_info": None,
    }

    tpath = payload.get("transcriptPath")
    if not isinstance(tpath, str) or not tpath or not os.path.isfile(tpath):
        return result

    records: list[dict[str, Any]] = []
    try:
        with open(tpath, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        records.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return result

    if not records:
        return result

    result["has_transcript"] = True
    user_idx = -1
    for i in range(len(records) - 1, -1, -1):
        rec = records[i]
        if rec.get("source") == "USER_EXPLICIT" or rec.get("type") == "USER_INPUT":
            user_idx = i
            break

    if user_idx >= 0:
        urec = records[user_idx]
        step_id = str(urec.get("step_index") or user_idx)
        raw_content = str(urec.get("content") or "")
        m = USER_REQ_RE.search(raw_content)
        extracted_prompt = m.group(1).strip() if m else raw_content.strip()
        user_prompt = fallback_prompt or extracted_prompt
        result["user_prompt"] = user_prompt
        result["turn_id"] = f"step:{step_id}:" + hashlib.sha256(user_prompt.encode("utf-8")).hexdigest()[:8]
        turn_records = records[user_idx + 1 :]
    else:
        turn_records = records[-12:]

    replies: list[str] = []
    tool_events: list[str] = []
    edited_files = False
    delegated_to_codex = False
    last_reply_step = ""

    for rec in turn_records:
        rtype = str(rec.get("type") or "")
        if rtype == "PLANNER_RESPONSE":
            content = str(rec.get("content") or "").strip()
            if content:
                replies.append(content)
                last_reply_step = str(rec.get("step_index") or "")
            tcalls = rec.get("tool_calls")
            if isinstance(tcalls, list):
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "")
                    targs = tc.get("args") or {}
                    if tname in FILE_EDIT_TOOLS:
                        edited_files = True
                    if is_codex_delegation_call(tname, targs):
                        delegated_to_codex = True
                    if tname not in NOISY_UI_TOOLS:
                        summary_arg = summarize_tool_args(tname, targs)
                        tool_events.append(f"{tname}({summary_arg})" if summary_arg else tname)

    result["assistant_replies"] = replies
    result["latest_reply"] = replies[-1] if replies else ""
    result["tool_events"] = tool_events[-20:]
    result["edited_files"] = edited_files
    result["delegated_to_codex"] = delegated_to_codex
    result["last_reply_step"] = last_reply_step
    bg_info = inspect_background_work(turn_records, parent_conv_id=parent_conv_id)
    result["has_pending_background_work"] = bg_info["pending"]
    result["pending_background_info"] = bg_info
    return result


def is_codex_delegation_call(tname: str, targs: Any) -> bool:
    if tname == "call_mcp_tool" and isinstance(targs, dict):
        srv = str(targs.get("ServerName") or "").lower()
        return "codex" in srv and "router" not in srv
    low = tname.lower()
    return "codex" in low and "router" not in low


def load_codex_env() -> dict[str, str]:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(CODEX_HOME)
    env_file = CODEX_HOME / "openai.env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v:
                    env[k] = v
        except Exception:
            pass
    return env


def collect_git_change_context(
    repo_root: str,
    start_head: str,
    current_head: str,
    untracked: list[str],
    had_preexisting_dirty: bool,
) -> str:
    sections: list[str] = []
    if had_preexisting_dirty:
        sections.append(
            "> Note: This repository already had uncommitted WIP changes before this turn began; "
            "focus your audit on changes relevant to the User Request and avoid blaming unrelated pre-existing edits."
        )

    status_res = run_git(repo_root, ["status", "--short"])
    status_out = status_res.stdout.strip() if status_res.returncode == 0 else ""
    if status_out:
        sections.append(f"## git status --short\n```\n{status_out}\n```")

    diff_text = ""
    diff_label = ""
    if current_head:
        if status_out:
            diff_label = "git diff HEAD (staged + unstaged)"
            diff_res = run_git(repo_root, ["diff", "HEAD"])
            diff_text = diff_res.stdout if diff_res.returncode == 0 else ""
        if start_head and start_head != current_head:
            commit_diff_res = run_git(repo_root, ["diff", f"{start_head}..{current_head}"])
            commit_diff = commit_diff_res.stdout if commit_diff_res.returncode == 0 else ""
            if commit_diff:
                if diff_text:
                    diff_text = (
                        f"# Committed changes ({start_head[:8]}..{current_head[:8]})\n"
                        + commit_diff
                        + "\n\n# Uncommitted changes (HEAD..working tree)\n"
                        + diff_text
                    )
                    diff_label = f"git diff {start_head[:8]}..working-tree"
                else:
                    diff_text = commit_diff
                    diff_label = f"git diff {start_head[:8]}..{current_head[:8]}"
    else:
        diff_label = "git diff"
        diff_res = run_git(repo_root, ["diff"])
        diff_text = diff_res.stdout if diff_res.returncode == 0 else ""

    if diff_text:
        truncated = ""
        if len(diff_text) > MAX_DIFF_CHARS:
            diff_text = diff_text[:MAX_DIFF_CHARS]
            truncated = "\n[... diff truncated; inspect remaining files directly in read-only sandbox if needed ...]"
        sections.append(f"## {diff_label}\n```diff\n{diff_text}{truncated}\n```")

    if untracked:
        untracked_blocks: list[str] = []
        used_chars = 0
        for rel in sorted(untracked):
            full = Path(repo_root) / rel
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:2048]:
                untracked_blocks.append(f"### {rel}\n(binary file, {len(raw)} bytes)")
                continue
            if len(raw) > MAX_UNTRACKED_FILE_BYTES:
                text = raw[:MAX_UNTRACKED_FILE_BYTES].decode("utf-8", errors="replace") + "\n[... truncated ...]"
            else:
                text = raw.decode("utf-8", errors="replace")
            if used_chars + len(text) > MAX_UNTRACKED_TOTAL_CHARS:
                untracked_blocks.append(f"### {rel}\n(omitted due to size budget)")
                continue
            used_chars += len(text)
            untracked_blocks.append(f"### {rel}\n```\n{text}\n```")
        if untracked_blocks:
            sections.append("## Untracked new files\n" + "\n\n".join(untracked_blocks))

    return "\n\n".join(sections)


def build_audit_prompt(
    mode: str,
    turn_info: dict[str, Any],
    git_context: str,
    prior_feedback: str,
    review_number: int,
    repair_count: int,
    max_repairs: int,
) -> str:
    user_prompt = turn_info.get("user_prompt") or "(not provided)"
    latest_reply = turn_info.get("latest_reply") or "(final response not yet flushed in transcript)"
    if len(latest_reply) > 12000:
        latest_reply = latest_reply[:12000] + "\n[... truncated ...]"
    tools_str = "\n".join(f"- {t}" for t in (turn_info.get("tool_events") or [])) or "(none)"
    delegated = bool(turn_info.get("delegated_to_codex"))

    prior_section = ""
    if prior_feedback:
        prior_section = (
            f"\n## Previous Review Feedback (Review #{review_number - 1}, Repairs so far: {repair_count}/{max_repairs})\n"
            f"{prior_feedback}\n"
            "Verify whether the previous blocking issues are now properly resolved.\n"
        )

    delegation_note = (
        "Note: Antigravity ALREADY called/delegated to Codex MCP during this turn. "
        "Do NOT request a redundant handoff unless a concrete blocking defect remains."
        if delegated
        else "Antigravity has NOT yet delegated to Codex MCP in this turn."
    )

    code_section = f"\n## Repository Diff & File Changes\n{redact(git_context)}\n" if git_context else ""

    mode_guidance = {
        "CODE_WITH_DIFF": (
            "Mode: CODE_WITH_DIFF. You have read-only filesystem access to the repo root. "
            "Audit both the code diff AND Antigravity's final reply against the User Request."
        ),
        "CODE_WITHOUT_DIFF": (
            "Mode: CODE_WITHOUT_DIFF (files were edited, but no repository diff is provided). "
            "Audit Antigravity's actions and final reply against the User Request."
        ),
        "CHAT": (
            "Mode: CHAT (conversation, Q&A, architecture, or brainstorming — no code edits). "
            "Audit Antigravity's reply for accuracy, completeness, and safety, AND contribute your own "
            "independent thinking in `codex_thoughts` (alternative ideas, sharper angles, blind spots, or better proposals)."
        ),
    }[mode]

    return f"""You are Codex Supervisor (OpenAI Codex) performing post-turn independent review #{review_number} (prior repairs: {repair_count}/{max_repairs}).
{mode_guidance}

## User Request
{redact(user_prompt)}

## Tools Antigravity Used This Turn
{redact(tools_str)}

## Antigravity's Reply To The User
{redact(latest_reply)}
{code_section}{prior_section}
## Collaboration Context
{delegation_note}

## Rules (Strict — write all Chinese prose cleanly in 中文)
1. **Independent Thoughts (`codex_thoughts`)**: ALWAYS provide 1–4 sharp, genuinely helpful independent thoughts in Chinese.
2. **Task Routing (`routing`)**: Decide who is best suited to own the current/next work (`antigravity`, `codex`, or `collaborate`). Set `handoff_task` ONLY if `verdict == "BLOCK"` and Antigravity should immediately delegate a concrete unfinished task to `codex-supervisor_codex` MCP right now; otherwise leave `handoff_task` as `""`.
3. **Verdict (`PASS` vs `BLOCK`)**:
   - Return `"BLOCK"` ONLY for genuine, high-confidence defects: real bugs, broken logic/types/tests, missing explicit user requirements, concrete factual errors/hallucinations, security/secret leaks, OR an unexecuted mandatory Codex handoff.
   - Do NOT `"BLOCK"` accurate answers or code over style preferences or alternative ideas — put alternative ideas in `codex_thoughts` and return `"PASS"`.
   - When `"verdict"` is `"PASS"`, `blocking_issues` MUST be empty `[]`.
"""


def validate_review_obj(obj: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(obj, dict):
        return None, "review output is not a JSON object"
    verdict = str(obj.get("verdict", "")).upper()
    if verdict not in ("PASS", "BLOCK"):
        return None, f"invalid verdict: {verdict!r}"
    if not isinstance(obj.get("summary"), str):
        return None, "missing summary string"
    if not isinstance(obj.get("codex_thoughts"), list):
        return None, "missing codex_thoughts array"
    if not isinstance(obj.get("blocking_issues"), list):
        return None, "missing blocking_issues array"
    if not isinstance(obj.get("non_blocking_notes"), list):
        return None, "missing non_blocking_notes array"
    routing = obj.get("routing")
    if not isinstance(routing, dict) or routing.get("best_owner") not in ("antigravity", "codex", "collaborate"):
        return None, "invalid routing object"
    if verdict == "BLOCK" and not obj["blocking_issues"] and not routing.get("handoff_task"):
        return None, "BLOCK verdict had neither blocking_issues nor handoff_task"
    obj["verdict"] = verdict
    return obj, ""


def resolve_codex_bin() -> str | None:
    override = os.environ.get("CODEX_SUPERVISOR_BIN")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return os.path.abspath(override)

    home_dir = Path.home()
    paths = [
        os.environ.get("PATH", ""),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(home_dir / ".local" / "bin"),
        str(home_dir / ".npm-global" / "bin"),
        str(home_dir / ".volta" / "bin"),
    ]
    codex_bin = shutil.which("codex", path=os.pathsep.join(filter(None, paths)))
    if codex_bin:
        return os.path.abspath(codex_bin)

    app_bin = "/Applications/Codex.app/Contents/Resources/codex"
    return app_bin if os.path.isfile(app_bin) and os.access(app_bin, os.X_OK) else None


def run_codex_streaming_review(
    cwd_for_codex: str | None,
    prompt: str,
    mode: str,
    conv_id: str,
    turn_id: str,
    model: str,
    effort: str,
) -> tuple[dict[str, Any] | None, str, float]:
    t0 = time.monotonic()
    codex_bin = resolve_codex_bin()
    if codex_bin is None:
        return None, (
            "Codex CLI not found. Install via npm i -g @openai/codex or Codex.app, "
            "or set CODEX_SUPERVISOR_BIN. Then log in with "
            "CODEX_HOME=~/.config/codex-supervisor codex login."
        ), 0.0

    env = load_codex_env()
    with tempfile.NamedTemporaryFile(prefix="codex-review-", suffix=".json", delete=False) as tf:
        out_path = Path(tf.name)

    cmd = [
        codex_bin,
        "exec",
        "--json",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "-m",
        model,
        "-c",
        f'model_reasoning_effort="{effort}"',
        "--output-schema",
        str(SCHEMA_PATH),
        "-o",
        str(out_path),
    ]
    if cwd_for_codex and os.path.isdir(cwd_for_codex):
        cmd.extend(["--cd", cwd_for_codex])
    if mode != "CODE_WITH_DIFF":
        cmd.append("--skip-git-repo-check")
    cmd.append("-")

    proc: subprocess.Popen[str] | None = None
    stderr_chunks: list[str] = []
    turn_failed_msg = ""
    timed_out = False

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd_for_codex,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin and proc.stdout and proc.stderr

        def _drain_stderr() -> None:
            try:
                assert proc and proc.stderr
                for chunk in iter(lambda: proc.stderr.read(4096), ""):
                    if sum(len(c) for c in stderr_chunks) < 8192:
                        stderr_chunks.append(chunk)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            if proc and proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass

        timer = threading.Timer(REVIEW_TIMEOUT_SEC, _kill_on_timeout)
        timer.daemon = True
        timer.start()

        try:
            proc.stdin.write(prompt)
            proc.stdin.close()

            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type", "")
                if etype == "turn.failed":
                    err_obj = ev.get("error") or {}
                    turn_failed_msg = str(err_obj.get("message") or ev.get("message") or "turn.failed")
                elif etype == "item.started":
                    item = ev.get("item") or {}
                    if item.get("type") == "command_execution":
                        cmd_txt = str(item.get("command") or "")[:120]
                        emit_event({
                            "type": "codex_progress",
                            "conversationId": conv_id,
                            "turnId": turn_id,
                            "message": f"Codex 只读核查命令: {cmd_txt}",
                        })
                elif etype == "item.completed":
                    item = ev.get("item") or {}
                    itype = item.get("type", "")
                    if itype == "reasoning":
                        rtxt = str(item.get("text") or "").strip().replace("\n", " ")[:140]
                        if rtxt:
                            emit_event({
                                "type": "codex_progress",
                                "conversationId": conv_id,
                                "turnId": turn_id,
                                "message": f"Codex 思考: {rtxt}",
                            })
                    elif itype == "command_execution":
                        ec = item.get("exit_code")
                        cmd_txt = str(item.get("command") or "")[:80]
                        emit_event({
                            "type": "codex_progress",
                            "conversationId": conv_id,
                            "turnId": turn_id,
                            "message": f"Codex 命令完成 (exit={ec}): {cmd_txt}",
                        })
                elif etype == "error":
                    emsg = str(ev.get("message") or "")
                    if "Reconnecting..." not in emsg and emsg:
                        emit_event({
                            "type": "codex_progress",
                            "conversationId": conv_id,
                            "turnId": turn_id,
                            "message": f"Codex 提示: {emsg[:140]}",
                        })

            proc.wait(timeout=10)
        finally:
            timer.cancel()
            stderr_thread.join(timeout=2)

        dur = time.monotonic() - t0
        if timed_out:
            return None, f"Codex 审查超时 ({REVIEW_TIMEOUT_SEC}s)", dur
        if turn_failed_msg:
            return None, f"Codex turn.failed: {turn_failed_msg[:400]}", dur
        if proc.returncode != 0:
            err_tail = "".join(stderr_chunks).strip()[:500]
            return None, f"codex exec 退出码 {proc.returncode}: {err_tail}", dur

        raw_out = out_path.read_text(encoding="utf-8").strip() if out_path.exists() else ""
        if not raw_out:
            err_tail = "".join(stderr_chunks).strip()[:400]
            return None, f"codex exec 输出为空: {err_tail}", dur

        parsed = json.loads(raw_out)
        valid, verr = validate_review_obj(parsed)
        if verr or valid is None:
            return None, f"审查 JSON 校验失败: {verr}", dur
        return valid, "", dur

    except Exception as exc:
        dur = time.monotonic() - t0
        return None, f"codex review 异常: {exc}", dur
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass


def format_block_reason(review: dict[str, Any], review_number: int, next_repair_idx: int, max_repairs: int) -> str:
    summary = str(review.get("summary", "")).strip()
    issues = review.get("blocking_issues") or []
    thoughts = review.get("codex_thoughts") or []
    routing = review.get("routing") or {}
    handoff = str(routing.get("handoff_task") or "").strip()

    lines = [
        f"[Codex Supervisor 审查未通过 · 第 {review_number} 次审查 · 触发第 {next_repair_idx}/{max_repairs} 次自动返工]",
        f"总结：{summary}" if summary else "",
    ]
    if issues:
        lines.append("")
        lines.append("必须修复的阻断性问题：")
        for idx, item in enumerate(issues, 1):
            loc = item.get("location", "?")
            sev = str(item.get("severity", "high")).upper()
            lines.append(f"{idx}. [{sev}] `{loc}` — {item.get('issue', '')}")
            fix = item.get("suggested_fix", "")
            if fix:
                lines.append(f"   建议修复：{fix}")
    if handoff:
        lines.append("")
        lines.append(f"🔀 自动分工交接指令（{routing.get('best_owner')}）：")
        lines.append(
            f"请立即调用 `codex-supervisor_codex` MCP 的 `codex` 工具把以下子任务委派给 Codex 执行，"
            f"拿到结果后再整合验证：\n{handoff}"
        )
    if thoughts:
        lines.append("")
        lines.append("Codex 补充思路：")
        for t in thoughts[:4]:
            lines.append(f"- {t}")
    lines.append("")
    lines.append("请针对上述阻断问题或交接指令完成修正并重新验证，然后继续回复用户。")
    return "\n".join(lines)


def summarize_tool_args(tool_name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("CommandLine", "Path", "ToolName", "query", "focus", "prompt", "Role"):
        val = args.get(key)
        if val:
            s = str(val).replace("\n", " ").strip()
            return s[:120]
    return ""


def resolve_active_turn_id(payload: dict[str, Any], conv_state: dict[str, Any]) -> str:
    active = str(conv_state.get("active_turn_id") or "").strip()
    if active:
        return active
    return str(extract_turn_from_transcript(payload).get("turn_id") or "turn:unknown")


def handle_pre_invocation(payload: dict[str, Any]) -> None:
    if os.environ.get("CODEX_SUPERVISOR_DISABLE") == "1" or is_subagent_conversation(payload):
        emit_stdout({})
        return

    conv_id = str(payload.get("conversationId") or "default")
    turn_info = extract_turn_from_transcript(payload)
    turn_id = turn_info["turn_id"]

    state_path = get_state_path(payload)
    state = load_state(state_path)
    conv_state = state.get(conv_id, {})

    is_new_turn = (
        payload.get("invocationNum", 0) == 0
        and not conv_state.get("pending_review_continuation")
        and conv_state.get("active_turn_id") != turn_id
    )
    if not is_new_turn:
        emit_stdout({})
        return

    policy = load_effective_policy()
    repo_root = find_repo_root(payload) if policy.get("includeGitContext") else None
    fp, head, had_dirty = "", "", False
    if repo_root:
        try:
            fp, head, _, had_dirty = compute_repo_fingerprint(repo_root)
        except Exception:
            pass

    ws_display = repo_root or (
        payload.get("workspacePaths")[0]
        if isinstance(payload.get("workspacePaths"), list) and payload.get("workspacePaths")
        else ""
    )

    conv_state["active_turn_id"] = turn_id
    conv_state["turn_policy_snapshot"] = policy
    conv_state["repo_root"] = repo_root or ""
    conv_state["turn_start_fingerprint"] = fp
    conv_state["turn_start_head"] = head
    conv_state["had_preexisting_dirty"] = had_dirty
    conv_state["repair_attempts"] = 0
    conv_state["prior_feedback"] = ""
    conv_state["pending_review_continuation"] = False
    conv_state["edited_files_hook"] = False
    conv_state["delegated_codex_hook"] = False
    conv_state["last_blocked_key"] = ""

    # Only inject routing policy system message when effective policy actually changes
    inject_steps: list[dict[str, Any]] = []
    if conv_state.get("last_injected_policy_hash") != policy["policyHash"]:
        inject_steps.append({
            "systemMessage": {
                "systemMessage": format_policy_injection(policy),
            }
        })
        conv_state["last_injected_policy_hash"] = policy["policyHash"]

    state[conv_id] = conv_state
    save_state(state_path, state)
    record_active_turn(conv_id, turn_id, policy)

    emit_event({
        "type": "turn_start",
        "conversationId": conv_id,
        "turnId": turn_id,
        "policyRevision": policy.get("revision", 1),
        "maxRepairRounds": policy.get("effectiveMaxRepairRounds", DEFAULT_MAX_REPAIR_ROUNDS),
        "workspace": os.path.basename(ws_display) if ws_display else "",
        "userPrompt": (turn_info.get("user_prompt") or "")[:300],
    })

    if inject_steps:
        emit_stdout({"injectSteps": inject_steps, "terminationBehavior": ""})
    else:
        emit_stdout({})


def handle_post_tool_use(payload: dict[str, Any]) -> None:
    if os.environ.get("CODEX_SUPERVISOR_DISABLE") == "1" or is_subagent_conversation(payload):
        emit_stdout({})
        return

    tcall = payload.get("toolCall") or {}
    tcall_id = str(tcall.get("id") or "")
    tname = str(tcall.get("name") or "")
    targs = tcall.get("args") or {}
    err = str(payload.get("error") or "")
    conv_id = str(payload.get("conversationId") or "default")

    state_path = get_state_path(payload)
    state = load_state(state_path)
    conv_state = state.get(conv_id, {})
    turn_id = resolve_active_turn_id(payload, conv_state)

    state_changed = False
    if not conv_state.get("active_turn_id"):
        conv_state["active_turn_id"] = turn_id
        state_changed = True
    if tname in FILE_EDIT_TOOLS:
        conv_state["edited_files_hook"] = True
        state_changed = True
    codex_delegated = is_codex_delegation_call(tname, targs)
    if codex_delegated:
        conv_state["delegated_codex_hook"] = True
        state_changed = True
    if state_changed:
        state[conv_id] = conv_state
        save_state(state_path, state)

    if codex_delegated:
        srv = str(targs.get("ServerName") or "") if isinstance(targs, dict) else ""
        sub_tool = str(targs.get("ToolName") or tname) if isinstance(targs, dict) else tname
        detail = ""
        if isinstance(targs, dict):
            nested = targs.get("Arguments")
            if isinstance(nested, dict) and nested.get("prompt"):
                detail = str(nested["prompt"]).replace("\n", " ").strip()[:140]
            else:
                detail = summarize_tool_args(tname, targs)
        emit_event({
            "type": "delegation_observed",
            "conversationId": conv_id,
            "turnId": turn_id,
            "toolCallId": tcall_id,
            "agent": "codex",
            "server": srv or "codex-supervisor_codex",
            "tool": sub_tool,
            "detail": detail,
            "error": err[:140] if err else "",
        })

    if tname and tname not in NOISY_UI_TOOLS:
        detail = summarize_tool_args(tname, targs)
        if tname == "call_mcp_tool" and isinstance(targs, dict):
            srv = targs.get("ServerName", "")
            tool = targs.get("ToolName", "")
            detail = f"{srv}:{tool} {detail}".strip()
        emit_event({
            "type": "tool_use",
            "conversationId": conv_id,
            "turnId": turn_id,
            "toolCallId": tcall_id,
            "tool": tname,
            "detail": detail,
            "error": err[:120] if err else "",
        })

    emit_stdout({})


def handle_stop(payload: dict[str, Any]) -> None:
    if is_subagent_conversation(payload):
        emit_stdout({"decision": ""})
        return

    conv_id = str(payload.get("conversationId") or "default")
    state_path = get_state_path(payload)
    state = load_state(state_path)
    conv_state = state.get(conv_id, {})
    turn_info = extract_turn_from_transcript(payload)
    turn_id = str(conv_state.get("active_turn_id") or turn_info["turn_id"])
    policy_snapshot = conv_state.get("turn_policy_snapshot")
    if not conv_state.get("pending_review_continuation") and turn_info["turn_id"] != turn_id:
        turn_id = turn_info["turn_id"]
        conv_state["active_turn_id"] = turn_id
        conv_state.pop("turn_policy_snapshot", None)
        policy_snapshot = None

    policy = policy_snapshot or {**load_effective_policy(), "includeGitContext": False}
    include_git_context = bool(policy.get("includeGitContext", False))
    max_repairs = int(policy.get("effectiveMaxRepairRounds", DEFAULT_MAX_REPAIR_ROUNDS))
    codex_enabled = is_agent_usable(policy.get("agents") or {}, "codex")

    def finish_turn(passed_key: str | None = None) -> None:
        conv_state["pending_review_continuation"] = False
        conv_state["repair_attempts"] = 0
        conv_state["prior_feedback"] = ""
        conv_state["edited_files_hook"] = False
        conv_state["delegated_codex_hook"] = False
        conv_state["last_blocked_key"] = ""
        if passed_key:
            conv_state["last_passed_key"] = passed_key
        state[conv_id] = conv_state
        save_state(state_path, state)
        emit_stdout({"decision": ""})

    if os.environ.get("CODEX_SUPERVISOR_DISABLE") == "1":
        finish_turn()
        return

    termination_reason = str(payload.get("terminationReason") or "")
    if termination_reason != "NO_TOOL_CALL":
        emit_event({
            "type": "turn_aborted",
            "conversationId": conv_id,
            "turnId": turn_id,
            "reason": termination_reason or "NON_NORMAL_STOP",
        })
        finish_turn()
        return

    if payload.get("fullyIdle") is False:
        waiting = None
        if not turn_info.get("has_transcript"):
            waiting = {
                "reason": "missing_transcript",
                "detail": "缺少会话记录，无法确认后台任务状态",
            }
        elif turn_info.get("has_pending_background_work"):
            bg = turn_info.get("pending_background_info") or {}
            waiting = {
                "reason": "pending_background_work",
                "pendingSubagents": bg.get("pendingSubagents") or [],
                "pendingTasks": bg.get("pendingTasks") or [],
                "unresolvedLaunches": int(bg.get("unresolvedSubagentLaunches") or 0),
                "detail": "等待后台子任务回传结果",
            }
        if waiting is not None:
            emit_event({
                "type": "waiting_background",
                "conversationId": conv_id,
                "turnId": turn_id,
                **waiting,
            })
            emit_stdout({"decision": ""})
            return

    if not codex_enabled:
        emit_event({
            "type": "turn_aborted",
            "conversationId": conv_id,
            "turnId": turn_id,
            "reason": "CODEX_DISABLED_IN_POLICY",
        })
        finish_turn()
        return

    if conv_state.get("edited_files_hook"):
        turn_info["edited_files"] = True
    if conv_state.get("delegated_codex_hook"):
        turn_info["delegated_to_codex"] = True

    repo_root = None
    if include_git_context:
        repo_root = find_repo_root(payload) or (conv_state.get("repo_root") or None)
    git_context = ""
    fp = ""
    mode = "CHAT"

    if repo_root and os.path.isdir(repo_root):
        try:
            fp, current_head, untracked, _ = compute_repo_fingerprint(repo_root)
            start_fp = str(conv_state.get("turn_start_fingerprint") or "")
            start_head = str(conv_state.get("turn_start_head") or "")
            had_dirty = bool(conv_state.get("had_preexisting_dirty", False))
            if (start_fp and fp != start_fp) or (not start_fp and (untracked or run_git(repo_root, ["status", "--porcelain"]).stdout.strip())):
                git_context = collect_git_change_context(
                    repo_root, start_head, current_head, untracked, had_dirty
                )
                if git_context.strip():
                    mode = "CODE_WITH_DIFF"
        except Exception:
            pass

    if mode == "CHAT" and turn_info.get("edited_files"):
        mode = "CODE_WITHOUT_DIFF"

    reply_hash = hashlib.sha256((turn_info.get("latest_reply") or "").encode("utf-8")).hexdigest()[:10]
    review_key = f"{turn_id}:{turn_info.get('last_reply_step', '')}:{reply_hash}:{fp[:10]}"
    # Replay safety: never re-spend a repair budget on an identical duplicate Stop callback
    if conv_state.get("last_passed_key") == review_key:
        finish_turn()
        return
    if conv_state.get("last_blocked_key") == review_key:
        emit_stdout({"decision": ""})
        return

    repair_count = int(conv_state.get("repair_attempts", 0))
    review_number = repair_count + 1
    model, effort = read_configured_settings(mode)

    emit_event({
        "type": "review_start",
        "conversationId": conv_id,
        "turnId": turn_id,
        "mode": mode,
        "reviewNumber": review_number,
        "repairCount": repair_count,
        "maxRepairRounds": max_repairs,
        "round": review_number,
        "maxRounds": max_repairs,
        "model": model,
        "effort": effort,
    })

    prior_feedback = str(conv_state.get("prior_feedback") or "")
    prompt = build_audit_prompt(
        mode, turn_info, git_context, prior_feedback, review_number, repair_count, max_repairs
    )
    if mode == "CODE_WITH_DIFF":
        review, err, dur = run_codex_streaming_review(
            repo_root, prompt, mode, conv_id, turn_id, model, effort
        )
    else:
        with tempfile.TemporaryDirectory(prefix="codex_sup_isolated_") as cwd_for_codex:
            review, err, dur = run_codex_streaming_review(
                cwd_for_codex, prompt, mode, conv_id, turn_id, model, effort
            )
    if err or review is None:
        emit_event({
            "type": "review_error",
            "conversationId": conv_id,
            "turnId": turn_id,
            "mode": mode,
            "reviewNumber": review_number,
            "repairCount": repair_count,
            "maxRepairRounds": max_repairs,
            "error": err,
        })
        append_review_log({
            "ts": now_iso(),
            "conversationId": conv_id,
            "turnId": turn_id,
            "mode": mode,
            "model": model,
            "effort": effort,
            "event": "review_error",
            "reviewNumber": review_number,
            "repairCount": repair_count,
            "maxRepairRounds": max_repairs,
            "durationSec": round(dur, 2),
            "error": err,
        })
        finish_turn()
        return

    verdict = review["verdict"]
    blocking_issues = review.get("blocking_issues") or []
    codex_thoughts = review.get("codex_thoughts") or []
    routing = review.get("routing") or {}
    notes = review.get("non_blocking_notes") or []

    should_block = verdict == "BLOCK" and (bool(blocking_issues) or bool(routing.get("handoff_task")))
    exhausted = should_block and (repair_count >= max_repairs)

    emit_event({
        "type": "review_verdict",
        "conversationId": conv_id,
        "turnId": turn_id,
        "mode": mode,
        "model": model,
        "effort": effort,
        "reviewNumber": review_number,
        "repairCount": repair_count,
        "maxRepairRounds": max_repairs,
        "round": review_number,
        "maxRounds": max_repairs,
        "verdict": "BLOCK" if should_block else "PASS",
        "exhausted": exhausted,
        "durationSec": round(dur, 2),
        "summary": review.get("summary", ""),
        "codex_thoughts": codex_thoughts,
        "routing": routing,
        "blocking_issues": blocking_issues,
        "non_blocking_notes": notes,
    })

    append_review_log({
        "ts": now_iso(),
        "conversationId": conv_id,
        "turnId": turn_id,
        "mode": mode,
        "model": model,
        "effort": effort,
        "event": "review_complete",
        "reviewNumber": review_number,
        "repairCount": repair_count,
        "maxRepairRounds": max_repairs,
        "verdict": "BLOCK" if should_block else "PASS",
        "exhausted": exhausted,
        "durationSec": round(dur, 2),
        "summary": review.get("summary", ""),
        "codex_thoughts": codex_thoughts,
        "routing": routing,
        "blocking_issues": blocking_issues,
        "non_blocking_notes": notes,
    })

    if should_block and not exhausted:
        next_repair_idx = repair_count + 1
        reason = format_block_reason(review, review_number, next_repair_idx, max_repairs)
        conv_state["repair_attempts"] = next_repair_idx
        conv_state["prior_feedback"] = reason
        conv_state["pending_review_continuation"] = True
        conv_state["last_blocked_key"] = review_key
        state[conv_id] = conv_state
        save_state(state_path, state)
        emit_stdout({"decision": "continue", "reason": reason})
        return

    finish_turn(review_key)


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "stop"
    payload = read_stdin_json()
    try:
        if mode == "pre-invocation":
            handle_pre_invocation(payload)
        elif mode == "post-tool-use":
            handle_post_tool_use(payload)
        else:
            handle_stop(payload)
    except Exception as exc:
        conv_id = str(payload.get("conversationId") or "default")
        emit_event({
            "type": "review_error",
            "conversationId": conv_id,
            "turnId": "hook:exception",
            "mode": mode,
            "error": f"hook 内部异常: {exc}",
        })
        emit_stdout({"decision": ""} if mode == "stop" else {})


if __name__ == "__main__":
    main()
