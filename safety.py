"""The public approval line for one SwitchBot command.

Hermes asks the person. yolo and approvals off are Hermes's gate, and this
module does not read them. Hermes checks a stored always before its own
cron, single-query, and unattended refusals, so this module refuses those
turns from the public cron mark and the session ContextVars, before any
API call.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import threading
import time
import uuid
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


def single_use_rule_key(device_id: str, command: str, parameter: str) -> str:
    """A key no later call repeats, so session and always cover only this call."""
    return one_call_rule_key(device_id, command, parameter) + ":once-" + uuid.uuid4().hex[:16]


# The same platforms Hermes treats as unattended on v0.21.6: webhook, msgraph_webhook, api_server.
UNATTENDED_PLATFORMS = frozenset({"webhook", "msgraph_webhook", "api_server"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _context_value(name: str) -> Any:
    """The value of a ContextVar with this name, if this turn set one.

    Hermes binds cron and the session platform on ContextVars and does not copy
    them into the process environment. An unset var is absent here.
    """
    try:
        current = contextvars.copy_context()
    except Exception:
        return None
    for var, value in current.items():
        if getattr(var, "name", None) == name:
            return value
    return None


def session_flag(name: str) -> str:
    """ContextVar first, including an explicit empty string. Otherwise the process environment."""
    value = _context_value(name)
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "1" if value else ""
    return str(os.environ.get(name) or "")


def _flag_on(name: str) -> bool:
    return session_flag(name).strip().lower() in _TRUTHY


def unattended_reason(cron_reader: Callable[[], Any] | None) -> str | None:
    """Why this turn cannot ask a person, or None.

    ``plugin_host`` is the isolation process. A missing cron reader is not cron:
    register binds ``ctx.current_cron_execution`` on Hermes 0.21.6 and later.
    A reader that raises is cron, so a command is not sent.
    """
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return "plugin_host"
    if _flag_on("HERMES_CRON_SESSION"):
        return "a cron job"
    if cron_reader is not None:
        try:
            mark = cron_reader()
        except Exception:
            return "a turn whose cron mark could not be read"
        if mark is not None:
            return "a cron job"
    if _flag_on("HERMES_SINGLE_QUERY_SESSION") or _flag_on("finite_turn"):
        return "a single-query run (hermes -q)"
    platform = session_flag("HERMES_SESSION_PLATFORM").strip().lower()
    if platform in UNATTENDED_PLATFORMS:
        return f"an unattended {platform} session"
    if _flag_on("unattended_turn"):
        return "an unattended session"
    return None


def unattended_refusal(reason: str) -> str:
    return (
        f"BLOCKED: {reason} cannot send a SwitchBot command, even after always. "
        "Nothing was sent."
    )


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
