"""The public approval line for one SwitchBot command.

Hermes asks the person. yolo, approvals off, cron, and unattended sessions
are Hermes's gate. This module does not read them.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

PLUGIN_NAME = "switchbot-control"
# Discord cuts an approval reason at 300 characters. Telegram measures the HTML-escaped form.
# A question that would be cut is not sent.
REASON_BUDGET = 300


def reason_fits(text: str) -> bool:
    if len(text) > REASON_BUDGET:
        return False
    escaped = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return len(escaped) <= REASON_BUDGET


def approval_question(device_id: str, command: str, *, device_name: str, device_type: str, parameter: str, effect: str = "") -> str:
    """The question, with the command and parameter unchanged."""
    return (
        f"Send SwitchBot command {command} to {device_name} "
        f"(id {device_id}, type {device_type}) with parameter {parameter}. "
        + (f"{effect} " if effect else "")
        + "This can move a physical device."
    )


def one_call_rule_key(device_id: str, command: str, parameter: str) -> str:
    """Hermes stores session and always under this key. The same plan matches; another does not."""
    body = json.dumps(
        {"command": command, "device_id": device_id, "parameter": parameter},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "switchbot_command:" + hashlib.sha256(body.encode()).hexdigest()[:16]


_LOCK = threading.Lock()
_STASH_TTL = 600
_STASH: dict[tuple, tuple[tuple[str, str, str, str], float]] = {}


def _ids(kwargs: dict) -> tuple[str, str]:
    return (str(kwargs.get("session_id") or ""), str(kwargs.get("task_id") or ""))


def _stash_key(payload: dict, ids: tuple[str, str]) -> tuple:
    fields = {str(key): payload[key] for key in payload}
    return ("switchbot_command", json.dumps(fields, sort_keys=True, default=str), ids[0], ids[1])


def clear_stash(ids: tuple[str, str]) -> None:
    """Drop previews for this session and task. Other rooms stay until they are answered."""
    with _LOCK:
        for key in [k for k in _STASH if k[2:] == ids]:
            del _STASH[key]


def remember_command(payload: dict, ids: tuple[str, str], plan: tuple[str, str, str, str]) -> None:
    with _LOCK:
        _STASH[_stash_key(payload, ids)] = (plan, time.monotonic())


def take_command(payload: dict, ids: tuple[str, str], plan: tuple[str, str, str, str]) -> tuple[bool, str]:
    """Pop this call's plan. Missing, stale, or different means do not post."""
    with _LOCK:
        found = _STASH.pop(_stash_key(payload, ids), None)
    if found is None:
        return False, "BLOCKED: the SwitchBot command was not approved. Nothing was sent."
    stored, made = found
    if time.monotonic() - made > _STASH_TTL:
        return False, "BLOCKED: the approval is too old. Nothing was sent."
    if stored != plan:
        return False, "The target changed after the preview. Nothing was sent."
    return True, ""


def plugin_data_dir() -> Path:
    try:
        from plugins.plugin_storage import plugin_data_dir as read_dir
    except Exception as exc:
        raise RuntimeError("plugin_data_dir is not available") from exc
    path = read_dir(PLUGIN_NAME)
    if not isinstance(path, Path):
        path = Path(path)
    return path


Approver = Callable[[str, str], tuple[bool, str]]
