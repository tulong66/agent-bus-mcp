"""Doorbell driver for OpenAI Codex CLI.

Codex runs sessions inside an app-server daemon, and ``codex queue`` injects a
message into an existing thread (``--resume`` makes the daemon start the turn
if the thread is idle; a busy thread just queues it). No tmux is needed. The
durable file doorbell remains the fallback. We never spawn ``codex exec``: that
would start a *new* session.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any, Dict

from .. import procmap
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell
from .tmux_wake import (
    BLOCKED_STATES,
    BUSY_STATES,
    WAKE_TEXT,
    _schedule_recheck,
    format_wake_text,
    has_unread_message,
    is_debounced,
    record_wake,
)


def codex_queue_wake(
    agent_info: Dict[str, Any],
    *,
    allow_recheck: bool = True,
    message_content: str = "",
) -> DoorbellResult:
    """Apply the 3-layer empty-wakeup guard and wake a Codex thread via ``codex queue``."""
    session_id = str(agent_info.get("session_id") or "").strip()
    exe = shutil.which("codex")
    if not (session_id and exe):
        return DoorbellResult(ok=True, pushed=False, method="file")

    # Layer 1: skip if the message/inbox was already consumed by a hook.
    if not has_unread_message(agent_info):
        return DoorbellResult(ok=True, pushed=False, method="already-read")

    # Layer 2: check live procmap state (if present) so busy/approval turns do not get duplicate queues.
    entry = procmap.find_by_session(session_id)
    state = str((entry or {}).get("state") or "")
    if BLOCKED_STATES.search(state):
        return DoorbellResult(ok=True, pushed=False, method="file")
    if BUSY_STATES.search(state):
        if allow_recheck:
            recheck_info = dict(agent_info)
            if message_content:
                recheck_info["message_content"] = message_content
            _schedule_recheck("codex", recheck_info)
        return DoorbellResult(ok=True, pushed=False, method="hook-pending")

    # Layer 3: coalesce bursts within 3s per thread.
    pane_key = f"codex:{session_id}"
    if is_debounced(pane_key):
        return DoorbellResult(ok=True, pushed=False, method="debounced")

    text = format_wake_text(agent_info, message_content, multiline=True) if message_content else WAKE_TEXT
    try:
        subprocess.run(
            [exe, "queue", "--resume", "--thread", session_id, "--message", text],
            check=True,
            capture_output=True,
            timeout=15,
        )
        record_wake(pane_key)
        return DoorbellResult(ok=True, pushed=True, method="codex-queue")
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(ok=True, pushed=False, method="file", error="codex queue failed: %s" % exc)


class CodexDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        base = super().ring(agent_info, message_content)
        if not base.ok:
            return DoorbellResult(ok=base.ok, pushed=False, method="file", error=base.error)
        return codex_queue_wake(agent_info, allow_recheck=True, message_content=message_content)
