"""Wake an idle TUI agent by typing a one-line prompt into its tmux pane.

Shared by every harness whose interactive TUI accepts typed input (Antigravity,
Codex). The pane is recorded by ``procmap`` when the harness hooks fire.

Also hosts the shared 3-layer empty-wakeup guard used by both Herdr and tmux:
1. Pre-wake unread verification against ``bus.db`` (skip if already read/acked).
2. Busy-state skip (``working`` etc.) + detached 2s delayed recheck so active
   turns let PreInvocation/Stop hooks deliver without queuing a duplicate prompt.
3. Cross-process 3s per-pane debounce to coalesce burst messages.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .. import procmap
from ..security import fence_peer_message
from .base import DoorbellResult

WAKE_TEXT = "[agent-bus] 你有新的跨 agent 消息，请调用 bus_inbox 查看并处理。"
MAX_WAKE_CHARS_SINGLELINE = 1500
MAX_WAKE_CHARS_MULTILINE = 3000


def format_wake_text(
    agent_info: Optional[Dict[str, Any]] = None,
    message_content: str = "",
    *,
    multiline: bool = False,
    max_chars: Optional[int] = None,
) -> str:
    """Format a human-visible wakeup prompt carrying the peer message body.

    Falls back to ``WAKE_TEXT`` when ``message_content`` is empty so legacy
    callers and tests keep identical behavior.
    """
    raw = str(message_content or "").strip()
    if not raw:
        return WAKE_TEXT

    info = agent_info or {}
    from_agent = str(info.get("from_agent") or "agent-bus")
    to_agent = str(info.get("agent_id") or "agent")
    topic = str(info.get("topic") or "general")
    trust = str(info.get("trust") or "unverified")
    verified = bool(info.get("sender_verified"))
    message_id = str(info.get("message_id") or "")

    limit = max_chars if max_chars is not None else (
        MAX_WAKE_CHARS_MULTILINE if multiline else MAX_WAKE_CHARS_SINGLELINE
    )
    truncated = len(raw) > limit
    body = raw[:limit].rstrip()
    if truncated:
        body += " ...[已截断，完整内容请调用 bus_inbox 查看]"

    if multiline:
        fenced = fence_peer_message(
            from_agent=from_agent,
            to_agent=to_agent,
            topic=topic,
            trust=trust,
            verified=verified,
            message_id=message_id,
            content=body,
        )
        return fenced + "\n请调用 bus_inbox 标记已读并处理。"

    # Single-line safe for TUI prompt injection (tmux send-keys / herdr agent prompt):
    # strip control characters and collapse newlines so no stray Enter is ever typed.
    lines = [ln.strip() for ln in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    compact = " ⏎ ".join(ln for ln in lines if ln)
    compact = re.sub(r"[\x00-\x1f\x7f]+", " ", compact).strip()
    short_id = message_id[:8] if message_id else "-"
    return (
        f"[agent-bus PEER DATA | from={from_agent} topic={topic} id={short_id} trust={trust}] "
        f"{compact} （请调用 bus_inbox 标记已读并处理）"
    )
# Approval/permission dialog: must never type into it.
BLOCKED_STATES = re.compile(r"approv|permission|confirm|ask", re.I)
# Active turn: PreInvocation/Stop hooks will inject the message; typing now
# would queue a duplicate wakeup prompt that runs empty after the turn ends.
BUSY_STATES = re.compile(r"work|busy|run|think|tool|exec|stream", re.I)

DEBOUNCE_SECONDS = 3.0
RECHECK_DELAY_SECONDS = 2.0
WAKE_DEBOUNCE_DIR = Path.home() / ".agent-bus" / "doorbells" / ".wake-debounce"
DEFAULT_DB_PATH = Path.home() / ".agent-bus" / "bus.db"


def _pane_key(entry: Dict[str, Any], backend: str) -> Optional[str]:
    if backend == "herdr":
        herdr = entry.get("herdr") or {}
        pane = str(herdr.get("pane") or "").strip()
        if not pane:
            return None
        sess = str(herdr.get("session") or "").strip()
        return f"herdr:{sess}:{pane}" if sess else f"herdr:{pane}"
    tmux = entry.get("tmux") or {}
    pane = str(tmux.get("pane") or "").strip()
    if not pane:
        return None
    sock = str(tmux.get("socket") or "").strip()
    return f"tmux:{sock}:{pane}" if sock else f"tmux:{pane}"


def _debounce_path(pane_key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", pane_key)
    return WAKE_DEBOUNCE_DIR / f"{safe}.ts"


def is_debounced(pane_key: str, now: Optional[float] = None) -> bool:
    if DEBOUNCE_SECONDS <= 0:
        return False
    path = _debounce_path(pane_key)
    if not path.is_file():
        return False
    cur = time.time() if now is None else now
    try:
        raw = path.read_text(encoding="utf-8").strip()
        last = float(raw) if raw else path.stat().st_mtime
    except (OSError, ValueError):
        return False
    return (cur - last) < DEBOUNCE_SECONDS


def record_wake(pane_key: str, now: Optional[float] = None) -> None:
    cur = time.time() if now is None else now
    try:
        WAKE_DEBOUNCE_DIR.mkdir(parents=True, exist_ok=True)
        path = _debounce_path(pane_key)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(f"{cur:.6f}\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def has_unread_message(agent_info: Dict[str, Any]) -> bool:
    """Return False if bus.db confirms the target message/inbox is already read.

    Fails open (returns True) if no DB path applies or bus.db cannot be queried,
    so legitimate wakeups are never silently dropped.
    """
    explicit_db = agent_info.get("db_path")
    message_id = str(agent_info.get("message_id") or "").strip()
    agent_id = str(agent_info.get("agent_id") or "").strip()

    if explicit_db:
        db_path = Path(str(explicit_db))
    elif message_id:
        db_path = DEFAULT_DB_PATH
    else:
        return True

    if not db_path.is_file():
        return True

    now = time.time()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.DatabaseError:
        return True

    try:
        if message_id:
            row = conn.execute(
                "SELECT status, read_at, acked_at, expires_at FROM messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is not None:
                status, read_at, acked_at, expires_at = row
                if read_at is not None or acked_at is not None:
                    return False
                if status in ("read", "acked", "expired"):
                    return False
                if expires_at is not None and float(expires_at) <= now:
                    return False
                return True
        if agent_id:
            row = conn.execute(
                """
                SELECT COUNT(*) FROM messages
                WHERE to_agent = ?
                  AND read_at IS NULL AND acked_at IS NULL
                  AND status NOT IN ('read', 'acked', 'expired')
                  AND (expires_at IS NULL OR expires_at > ?)
                """,
                (agent_id, now),
            ).fetchone()
            return bool(row and int(row[0]) > 0)
        return True
    except sqlite3.DatabaseError:
        return True
    finally:
        conn.close()


def _schedule_recheck(
    backend: str,
    agent_info: Dict[str, Any],
    delay: float = RECHECK_DELAY_SECONDS,
) -> None:
    """Spawn a detached short-lived process to recheck after ``delay`` seconds."""
    session_id = str(agent_info.get("session_id") or "").strip()
    if not session_id:
        return
    payload = {
        "backend": backend,
        "session_id": session_id,
        "agent_id": str(agent_info.get("agent_id") or ""),
        "from_agent": str(agent_info.get("from_agent") or ""),
        "topic": str(agent_info.get("topic") or "general"),
        "trust": str(agent_info.get("trust") or "unverified"),
        "sender_verified": bool(agent_info.get("sender_verified")),
        "message_id": str(agent_info.get("message_id") or ""),
        "db_path": str(agent_info.get("db_path") or DEFAULT_DB_PATH),
        "message_content": str(agent_info.get("message_content") or "")[: MAX_WAKE_CHARS_MULTILINE + 200],
        "delay": float(delay),
    }
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    if src_root not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root
    try:
        subprocess.Popen(
            [sys.executable, "-m", "agent_bus.doorbells.tmux_wake", "--recheck", json.dumps(payload)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except OSError:
        pass


def tmux_wake(entry: Dict[str, Any], message_text: Optional[str] = None) -> DoorbellResult:
    tmux = entry.get("tmux") or {}
    if not tmux.get("pane"):
        return DoorbellResult(ok=True, pushed=False, method="file")
    state = str(entry.get("state") or "")
    if BLOCKED_STATES.search(state):
        # The hook still delivers it at the next invocation.
        return DoorbellResult(ok=True, pushed=False, method="file")
    if BUSY_STATES.search(state):
        return DoorbellResult(ok=True, pushed=False, method="hook-pending")
    text = message_text or WAKE_TEXT
    base = ["tmux"] + (["-S", tmux["socket"]] if tmux.get("socket") else [])
    try:
        for tail in (
            ["send-keys", "-t", tmux["pane"], "-l", text],
            ["send-keys", "-t", tmux["pane"], "Enter"],
        ):
            subprocess.run(base + tail, check=True, capture_output=True, timeout=5)
        return DoorbellResult(ok=True, pushed=True, method="tmux")
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(ok=True, pushed=False, method="file", error="tmux wake failed: %s" % exc)


def wake_mapped_session(
    agent_info: Dict[str, Any],
    wake_fn: Callable[..., DoorbellResult],
    *,
    backend: str = "tmux",
    allow_recheck: bool = True,
    message_content: str = "",
) -> DoorbellResult | None:
    """Look up live session mapping, apply 3-layer guard, and invoke ``wake_fn``."""
    session_id = agent_info.get("session_id")
    entry = procmap.find_by_session(str(session_id)) if session_id else None
    if not entry:
        return None
    pane_key = _pane_key(entry, backend)
    if not pane_key:
        return None

    # Layer 1: skip if the message/inbox was already consumed by a hook.
    if not has_unread_message(agent_info):
        return DoorbellResult(ok=True, pushed=False, method="already-read")

    state = str(entry.get("state") or "")
    if BLOCKED_STATES.search(state):
        return None

    # Layer 2: skip immediate push while busy; schedule a 2s delayed recheck.
    if BUSY_STATES.search(state):
        if allow_recheck:
            recheck_info = dict(agent_info)
            if message_content:
                recheck_info["message_content"] = message_content
            _schedule_recheck(backend, recheck_info)
        return DoorbellResult(ok=True, pushed=False, method="hook-pending")

    # Layer 3: coalesce bursts within 3s per pane.
    if is_debounced(pane_key):
        return DoorbellResult(ok=True, pushed=False, method="debounced")

    if message_content:
        text = format_wake_text(agent_info, message_content, multiline=False)
        woken = wake_fn(entry, message_text=text)
    else:
        woken = wake_fn(entry)
    if woken.pushed:
        record_wake(pane_key)
    return woken if (woken.pushed or woken.error) else None


def ring_via_tmux(agent_info: Dict[str, Any], message_content: str = "") -> DoorbellResult | None:
    """Wake the agent's pane if known; None when there is nothing to report."""
    return wake_mapped_session(agent_info, tmux_wake, backend="tmux", message_content=message_content)


def run_recheck(
    payload: Dict[str, Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DoorbellResult | None:
    """Delayed recheck entrypoint: wake only if still unread and now idle."""
    delay = float(payload.get("delay") or 0.0)
    if delay > 0:
        sleep_fn(delay)

    backend = str(payload.get("backend") or "tmux")
    message_content = str(payload.get("message_content") or "")
    agent_info = {
        "session_id": payload.get("session_id"),
        "agent_id": payload.get("agent_id"),
        "from_agent": payload.get("from_agent"),
        "topic": payload.get("topic"),
        "trust": payload.get("trust"),
        "sender_verified": payload.get("sender_verified"),
        "message_id": payload.get("message_id"),
        "db_path": payload.get("db_path"),
    }
    if backend == "codex":
        from .codex import codex_queue_wake

        return codex_queue_wake(agent_info, allow_recheck=False, message_content=message_content)
    if backend == "herdr":
        from .herdr_wake import herdr_wake

        wake_fn = herdr_wake
    else:
        wake_fn = tmux_wake

    return wake_mapped_session(
        agent_info,
        wake_fn,
        backend=backend,
        allow_recheck=False,
        message_content=message_content,
    )


def _cli_main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--recheck", required=True)
    args = parser.parse_args()
    try:
        payload = json.loads(args.recheck)
    except json.JSONDecodeError:
        return 1
    run_recheck(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
