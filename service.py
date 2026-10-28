"""List, approved commands, and a watch that does not send commands."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

if __package__:
    from .client import ApiError, SwitchBot, redact
    from .policy import (
        DAILY_CAP_LIMIT,
        DEFAULT_COMMANDS,
        DEFAULT_MAX_STATUS,
        DEVICE_ID,
        MAX_STATUS_HI,
        SAFETY_COMMANDS,
        calls_per_tick,
        curtain_motion,
        curtain_position_allowed,
        deliver_looks_like_schedule,
        is_safety_type,
        min_gap_seconds,
        prepare_command,
        schedule_refusal,
        watch_kind,
    )
    from .safety import (
        approval_question,
        clear_stash,
        one_call_rule_key,
        plugin_data_dir,
        reason_fits,
        remember_command,
        single_use_rule_key,
        take_command,
        unattended_reason,
        unattended_refusal,
    )
else:
    from client import ApiError, SwitchBot, redact
    from policy import (
        DAILY_CAP_LIMIT,
        DEFAULT_COMMANDS,
        DEFAULT_MAX_STATUS,
        DEVICE_ID,
        MAX_STATUS_HI,
        SAFETY_COMMANDS,
        calls_per_tick,
        curtain_motion,
        curtain_position_allowed,
        deliver_looks_like_schedule,
        is_safety_type,
        min_gap_seconds,
        prepare_command,
        schedule_refusal,
        watch_kind,
    )
    from safety import (
        approval_question,
        clear_stash,
        one_call_rule_key,
        plugin_data_dir,
        reason_fits,
        remember_command,
        single_use_rule_key,
        take_command,
        unattended_reason,
        unattended_refusal,
    )

TOOLSET = "switchbot_control"
# The sender is its own toolset, so a surface can keep the reads and drop the command.
COMMAND_TOOLSET = "switchbot_control_command"
JOB_NAME = "switchbot-control"
DEFAULT_SCHEDULE = "*/5 * * * *"
SCRIPT_NAME = "switchbot-control-watch.py"
# Hermes runs this file with its own Python, from HERMES_HOME/scripts, and delivers
# stdout as the cron message. Empty stdout sends nothing. The backslash-n below
# is the newline escape the generated file contains. The script binds the profile
# secret scope before the watch reads SWITCHBOT_TOKEN and SWITCHBOT_SECRET.
# Every other key from the profile .env is dropped from the process and from that scope.
WATCH_SCRIPT = '''"""switchbot-control watch. Hermes delivers stdout and sends nothing when it is empty."""
import os
import sys
from hermes_constants import get_hermes_home
from agent.secret_scope import build_profile_secret_scope, set_secret_scope

home = get_hermes_home()
loaded = build_profile_secret_scope(home)
keep_names = ("SWITCHBOT_TOKEN", "SWITCHBOT_SECRET", "SWITCHBOT_API_BASE")
kept = {name: loaded[name] for name in keep_names if name in loaded}
runtime = ("HERMES_HOME", "PATH", "HOME", "PYTHONPATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "VIRTUAL_ENV")
for name in loaded:
    if name not in kept and name not in runtime:
        os.environ.pop(name, None)
set_secret_scope(kept, profile_home=str(home))
plugin = home / "plugins" / "switchbot-control"
if not (plugin / "service.py").is_file():
    print(
        "switchbot-control is not installed under plugins/switchbot-control, so the watch did not run.",
        file=sys.stderr,
    )
    raise SystemExit(1)
sys.path.insert(0, str(plugin))
import service

text = service.watch_stdout()
if text:
    sys.stdout.write(text)
    if not text.endswith("\\n"):
        sys.stdout.write("\\n")
'''
_READING_KEYS = ("temperature", "humidity", "openState", "power", "weight", "electricCurrent", "voltage")
FAILURE_REMIND_SECONDS = 24 * 3600
_PROFILE_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")


_REMEMBERED_PROFILE: str | None = None


def remember_profile_name(reported: Any) -> None:
    """Store the public ctx.profile_name. An unusable value is forgotten.

    ``HERMES_PROFILE``, ``HERMES_HOME``, and a directory named custom are not read.
    """
    global _REMEMBERED_PROFILE
    if isinstance(reported, str):
        name = reported.strip()
        if name and len(name) <= 64 and set(name) <= _PROFILE_CHARS and not name.startswith("."):
            _REMEMBERED_PROFILE = name
            return
    _REMEMBERED_PROFILE = None


def _profile_name() -> str:
    """Printed profile. default when register did not capture a usable name."""
    if not _REMEMBERED_PROFILE:
        return "default"
    return _REMEMBERED_PROFILE


def hermes_cron(verb: str) -> str:
    """``hermes cron <verb>``, with ``-p <name>`` when the profile is not default."""
    name = _profile_name()
    if name and name != "default":
        return f"hermes -p {name} cron {verb}"
    return f"hermes cron {verb}"


@dataclass
class Deps:
    token: str
    secret: str
    data_dir: Path | None = None
    safety_devices: bool = False
    daily_cap: int = DAILY_CAP_LIMIT
    warn_remaining: int = 1000
    max_status_reads: int = DEFAULT_MAX_STATUS
    temperature_high_c: float | None = None
    temperature_low_c: float | None = None
    humidity_high_pct: float | None = None
    plug_weight_watts: float | None = None
    config_problem: str = ""
    now: Callable[[], float] = time.time
    transport: Any = None
    approver: Callable[[str, str], tuple[bool, str]] | None = None
    cron_module: Any = None


def dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def fail(code: str, message: str, next_step: str, **extra: Any) -> str:
    body = {
        "ok": False, "error": code, "error_type": code,
        "message": message, "next_step": next_step, "moved": False,
    }
    body.update(extra)
    return dumps(body)


_COMMAND_CATALOG = tuple(sorted(
    set(DEFAULT_COMMANDS) | set(SAFETY_COMMANDS) | {"setPosition", "setAll", "SetChannel"},
))


def _fold_device_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return unicodedata.normalize("NFKC", value).strip()


# One whitelist command, said the way a person says it. Ambiguous words such as 開けて are not here.
_COMMAND_ALIASES = {
    "on": "turnOn",
    "turn_on": "turnOn",
    "switch_on": "turnOn",
    "つけて": "turnOn",  # ja-alias
    "付けて": "turnOn",  # ja-alias
    "点灯": "turnOn",  # ja-alias
    "オン": "turnOn",  # ja-alias
    "off": "turnOff",
    "turn_off": "turnOff",
    "switch_off": "turnOff",
    "消して": "turnOff",  # ja-alias
    "消灯": "turnOff",  # ja-alias
    "オフ": "turnOff",  # ja-alias
}


def _canonical_command(name: Any) -> str | None:
    if not isinstance(name, str):
        return None
    text = unicodedata.normalize("NFKC", name).strip()
    alias = _COMMAND_ALIASES.get(text.lower())
    if alias:
        return alias
    exact = [item for item in _COMMAND_CATALOG if item == text]
    if len(exact) == 1:
        return exact[0]
    matches = [item for item in _COMMAND_CATALOG if item.lower() == text.lower()]
    if len(matches) == 1:
        return matches[0]
    return None


def _integral_token(token: str) -> int | None:
    text = token.strip()
    if text.isdigit():
        return int(text)
    if text.endswith(".0") and text[:-2].isdigit():
        return int(text[:-2])
    return None


def _fold_parameter(command: str, parameter: str | None) -> str | None:
    if parameter is None:
        return None
    text = unicodedata.normalize("NFKC", parameter).strip()
    if command in DEFAULT_COMMANDS or command in SAFETY_COMMANDS:
        if text.lower() == "default":
            return "default"
        return text
    if command == "setPosition":
        parts = text.split(",")
        if len(parts) == 3 and parts[0] == "0" and parts[1] in {"0", "1", "ff"}:
            position = _integral_token(parts[2])
            if position is not None:
                return f"0,{parts[1]},{position}"
        return text
    if command == "setAll":
        parts = text.split(",")
        if len(parts) == 4 and parts[3] in {"on", "off"}:
            temperature = _integral_token(parts[0])
            if temperature is not None:
                return f"{temperature},{parts[1]},{parts[2]},{parts[3]}"
        return text
    if command == "SetChannel":
        channel = _integral_token(text)
        if channel is not None:
            return str(channel)
        return text
    return text


def _shown(deps: Deps, text: str) -> str:
    return redact(text, deps.token, deps.secret)


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(lo, min(hi, value))


def _optional_number(value: Any, label: str) -> tuple[float | None, str]:
    if value is None:
        return None, ""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, ""
        try:
            return float(text), ""
        except ValueError:
            return None, f"{label} is not a number, so no API call was made."
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{label} is not a number, so no API call was made."
    return float(value), ""


def deps_from_config(get_config: Callable[[str, Any], Any], *, token: str, secret: str, **kw: Any) -> Deps:
    try:
        data = plugin_data_dir()
    except Exception:
        data = None
    parsed = [
        _optional_number(get_config("temperature_high_c", ""), "temperature_high_c"),
        _optional_number(get_config("temperature_low_c", ""), "temperature_low_c"),
        _optional_number(get_config("humidity_high_pct", ""), "humidity_high_pct"),
        _optional_number(get_config("plug_weight_watts", ""), "plug_weight_watts"),
    ]
    problems = [problem for _value, problem in parsed if problem]
    return Deps(
        token=token,
        secret=secret,
        data_dir=data,
        safety_devices=get_config("safety_devices", False) is True,
        daily_cap=_clamp_int(get_config("daily_cap", DAILY_CAP_LIMIT), DAILY_CAP_LIMIT, 1, DAILY_CAP_LIMIT),
        warn_remaining=_clamp_int(get_config("warn_remaining", 1000), 1000, 0, DAILY_CAP_LIMIT),
        max_status_reads=_clamp_int(get_config("max_status_reads", DEFAULT_MAX_STATUS), DEFAULT_MAX_STATUS, 1, MAX_STATUS_HI),
        temperature_high_c=parsed[0][0],
        temperature_low_c=parsed[1][0],
        humidity_high_pct=parsed[2][0],
        plug_weight_watts=parsed[3][0],
        config_problem=" ".join(problems),
        **kw,
    )


def _unexpected(args: dict, allowed: set[str], message: str) -> str | None:
    if set(args) - allowed:
        return fail("bad_args", message, message)
    return None


def _client(deps: Deps) -> SwitchBot:
    if not deps.token.strip() or not deps.secret.strip():
        raise ApiError(
            "missing_key",
            "SWITCHBOT_TOKEN and SWITCHBOT_SECRET are not both set.",
            next_step=(
                "Set both for this profile. hermes plugins install asks for them. "
                "Then call switchbot_devices with no arguments. No API call was made."
            ),
        )
    return SwitchBot(deps.token, deps.secret, deps.transport, deps.now)


def _usage_path(deps: Deps) -> Path:
    if deps.data_dir is None:
        raise ApiError(
            "no_data_dir",
            "Plugin data is not available, so no API call was made.",
            next_step="The daily counter has to be written before a call. Fix plugin data and try again.",
        )
    return deps.data_dir / "usage.json"


def _utc_day(deps: Deps) -> str:
    return datetime.fromtimestamp(deps.now(), timezone.utc).date().isoformat()


def _read_usage(deps: Deps) -> dict:
    path = _usage_path(deps)
    if not path.exists():
        return {"utc_date": _utc_day(deps), "count": 0, "warned": False}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ApiError(
            "bad_usage",
            "The daily counter could not be read, so no API call was made.",
            next_step="Leave usage.json in place or remove that file, then try again. The cap was not bypassed.",
        ) from None
    if not isinstance(loaded, dict):
        raise ApiError("bad_usage", "The daily counter is not a count, so no API call was made.", next_step="Replace usage.json with a JSON object that has an integer count, or delete it.")
    count = loaded.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        raise ApiError("bad_usage", "The daily counter is not a count, so no API call was made.", next_step="Replace usage.json with a JSON object that has an integer count, or delete it.")
    if loaded.get("utc_date") != _utc_day(deps):
        return {"utc_date": _utc_day(deps), "count": 0, "warned": False}
    loaded["warned"] = loaded.get("warned") is True
    return loaded


def _write_usage(deps: Deps, usage: dict) -> None:
    path = _usage_path(deps)
    tmp = path.with_name("usage.json.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(usage), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        raise ApiError(
            "bad_usage",
            "The daily counter could not be written, so no API call was made.",
            next_step="Fix permissions on the plugin data directory and try again.",
        ) from None


def _call(deps: Deps, method: str, path: str, body: dict | None = None) -> dict:
    client = _client(deps)
    usage = _read_usage(deps)
    if usage["count"] >= deps.daily_cap:
        raise ApiError(
            "daily_cap",
            f"The UTC-day counter is {usage['count']}, which is the cap of {deps.daily_cap}.",
            next_step="No further API call was made today. The counter resets on the next UTC date.",
        )
    usage["count"] += 1
    _write_usage(deps, usage)
    return client.request(method, path, body)


def _near_cap(deps: Deps) -> str | None:
    usage = _read_usage(deps)
    remaining = deps.daily_cap - usage["count"]
    if remaining > deps.warn_remaining:
        return None
    if usage.get("warned") is True:
        return None
    usage["warned"] = True
    _write_usage(deps, usage)
    return f"Approaching the daily cap: {remaining} calls left out of {deps.daily_cap} on this UTC date."


def _public(deps: Deps, payload: dict) -> str:
    text = dumps(payload)
    return redact(text, deps.token, deps.secret)


def _summary_item(item: dict) -> dict:
    return {
        "deviceId": item.get("deviceId"),
        "deviceType": item.get("deviceType") or item.get("remoteType"),
        "deviceName": item.get("deviceName"),
        "remote": "remoteType" in item and "deviceType" not in item,
    }


def _configured(deps: Deps) -> str | None:
    if deps.config_problem:
        return fail("bad_config", deps.config_problem, "Fix the plugin config. No API call was made.")
    return None


_DEVICES_EXTRA = (
    "switchbot_devices accepts only device_id, so drop other arguments and call again, for example device_id BOT1."
)
_DEVICE_ID_BAD = (
    "device_id must be letters, digits, and hyphens, at most 64 characters, so use an id from the account list, "
    "for example device_id BOT1."
)


def devices(deps: Deps, args: dict) -> str:
    args = dict(args or {})
    bad = _unexpected(args, {"device_id"}, _DEVICES_EXTRA) or _configured(deps)
    if bad:
        return bad
    device_id = args.get("device_id")
    if device_id is not None:
        device_id = _fold_device_id(device_id)
        if device_id is None or not DEVICE_ID.fullmatch(device_id):
            return fail("bad_device", _DEVICE_ID_BAD, _DEVICE_ID_BAD)
    try:
        listed = _call(deps, "GET", "/v1.1/devices")
        body = listed.get("body")
        if not isinstance(body, dict) or not isinstance(body.get("deviceList"), list) or not isinstance(body.get("infraredRemoteList"), list):
            return fail("bad_list", "The list response did not contain both device lists.", "Nothing was reported as an inventory.")
        inventory = [_summary_item(item) for item in body["deviceList"] if isinstance(item, dict)]
        remotes = [_summary_item(item) for item in body["infraredRemoteList"] if isinstance(item, dict)]
        status = None
        if device_id:
            status_body = _call(deps, "GET", f"/v1.1/devices/{device_id}/status").get("body")
            if not isinstance(status_body, dict) or not status_body:
                return _shown(deps, fail(
                    "empty_status",
                    "The API returned statusCode 100 with an empty body, so this plugin does not report a device state.",
                    "Confirm the device id. An unknown id did this on the live API.",
                    devices=inventory,
                    infrared_remotes=remotes,
                ))
            status = {key: status_body.get(key) for key in ("deviceId", "deviceType", *_READING_KEYS) if key in status_body}
        warning = _near_cap(deps)
    except ApiError as exc:
        return _shown(deps, fail(exc.code, exc.message, exc.next_step))
    payload = {
        "ok": True,
        "moved": False,
        "devices": inventory,
        "infrared_remotes": remotes,
        "device_count": len(inventory),
        "infrared_count": len(remotes),
        "status": status,
        "calls_today": _read_usage(deps)["count"],
        "daily_cap": deps.daily_cap,
    }
    if warning:
        payload["notify"] = True
        payload["message"] = warning
    return _public(deps, payload)


def _find(listed: dict, device_id: str) -> dict | None:
    body = listed.get("body")
    if not isinstance(body, dict):
        return None
    for key in ("deviceList", "infraredRemoteList"):
        rows = body.get(key)
        if not isinstance(rows, list):
            continue
        for item in rows:
            if isinstance(item, dict) and item.get("deviceId") == device_id:
                return item
    return None


_COMMAND_EXTRA = (
    "switchbot_command accepts only device_id, command, and parameter, so drop other arguments and call again, "
    "for example command turnOn."
)
_COMMAND_MISSING = (
    "device_id and command are required, so pass both, for example device_id BOT1 and command turnOn."
)
_COMMAND_BAD = (
    "command must be a documented command such as turnOn, pause, or Pause, so pass one of those, "
    "for example command turnOn."
)
_PARAMETER_BAD = (
    "parameter must be a string such as default or 0,ff,0, so pass one of those, for example parameter default."
)


def command_plan(deps: Deps, args: dict) -> str | dict[str, str]:
    args = dict(args or {})
    bad = _unexpected(args, {"device_id", "command", "parameter"}, _COMMAND_EXTRA) or _configured(deps)
    if bad:
        return bad
    if "device_id" not in args or "command" not in args:
        return fail("bad_args", _COMMAND_MISSING, _COMMAND_MISSING)
    device_id = _fold_device_id(args.get("device_id"))
    name = _canonical_command(args.get("command"))
    parameter = args.get("parameter")
    if device_id is None or not DEVICE_ID.fullmatch(device_id):
        return fail("bad_device", _DEVICE_ID_BAD, _DEVICE_ID_BAD)
    if name is None:
        return fail("bad_command", _COMMAND_BAD, _COMMAND_BAD)
    if parameter is not None and not isinstance(parameter, str):
        return fail("bad_command", _PARAMETER_BAD, _PARAMETER_BAD)
    parameter = _fold_parameter(name, parameter if isinstance(parameter, str) else None)
    prepared = prepare_command(name, parameter)
    if isinstance(prepared, str):
        return fail("bad_command", prepared, prepared)
    command_name, command_parameter = prepared
    if command_name in SAFETY_COMMANDS and not deps.safety_devices:
        return fail(
            "safety_off",
            f"'{command_name}' is a lock or door command, and safety_devices is off.",
            "Leave it off unless you intend to allow it. When it is on, each lock or door command asks again. always does not cover the next one. Nothing was sent.",
        )
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return fail(
            "host_isolation",
            "Commands are refused while HERMES_PLUGIN_HOST_PROCESS is 1. Nothing was sent.",
            "Set plugins.isolation to in_process. A watch in this process also fails, because the cron mark is not visible. No API call was made.",
        )
    try:
        listed = _call(deps, "GET", "/v1.1/devices")
    except ApiError as exc:
        return _shown(deps, fail(exc.code, exc.message, exc.next_step))
    item = _find(listed, device_id)
    if item is None:
        return fail(
            "unknown_device",
            "That device id is not in the account list, so no command was sent.",
            "List the devices and use one of those ids. The command POST was not made.",
        )
    device_type = str(item.get("deviceType") or item.get("remoteType") or "")
    device_name = str(item.get("deviceName") or "unnamed")
    if command_name == "setPosition" and not curtain_position_allowed(device_type):
        return fail(
            "bad_command",
            f"setPosition is sent only for Curtain and Curtain3. This device is {device_type or 'unknown'}. Nothing was sent.",
            "Blind Tilt and Roller Shade are refused. No command POST was made.",
        )
    if is_safety_type(device_type) and not deps.safety_devices:
        return fail(
            "safety_off",
            f"'{device_type}' is a lock, keypad, garage, or door, and safety_devices is off.",
            "No command was sent. When the flag is on, each lock or door command asks again. always does not cover the next one.",
        )
    text = approval_question(
        device_id,
        command_name,
        device_name=device_name,
        device_type=device_type,
        parameter=command_parameter,
        effect=curtain_motion(device_type, command_name, command_parameter),
    )
    return {
        "device_id": device_id,
        "command_name": command_name,
        "command_parameter": command_parameter,
        "device_type": device_type,
        "device_name": device_name,
        "text": text,
    }


def command(deps: Deps, args: dict, **kwargs: Any) -> str:
    raw = dict(args or {})
    closed = _closed_turn()
    if closed:
        return closed
    planned = command_plan(deps, raw)
    if isinstance(planned, str):
        return planned
    device_id = planned["device_id"]
    command_name = planned["command_name"]
    command_parameter = planned["command_parameter"]
    device_type = planned["device_type"]
    text = planned["text"]
    try:
        if deps.approver is not None:
            approved, why = deps.approver(device_id, command_name)
        else:
            if not reason_fits(text) or "\n" in text or "`" in text:
                return fail(
                    "not_approved",
                    "BLOCKED: the approval question would be cut off, so it was not sent. "
                    "The command text was not shortened.",
                    "No command POST was made.",
                    retryable=False,
                )
            approved, why = take_command(
                raw,
                (str(kwargs.get("session_id") or ""), str(kwargs.get("task_id") or "")),
                (device_id, command_name, command_parameter, text),
            )
    except Exception:
        return fail(
            "not_approved",
            "BLOCKED: the approval check failed, so no command was sent.",
            "No command POST was made.",
        )
    if not approved:
        if "target changed" in (why or ""):
            return dumps({
                "ok": False,
                "isError": True,
                "error": "changed",
                "error_type": "changed",
                "message": why,
                "next_step": "No command POST was made.",
                "moved": False,
            })
        extra: dict[str, Any] = {}
        if (why or "").startswith("BLOCKED: the approval question would be cut off"):
            extra["retryable"] = False
        return fail("not_approved", why or "The command was not approved.", "No command POST was made.", **extra)
    try:
        result = _call(
            deps,
            "POST",
            f"/v1.1/devices/{device_id}/commands",
            {"command": command_name, "parameter": command_parameter, "commandType": "command"},
        )
    except ApiError as exc:
        return _shown(deps, fail(exc.code, exc.message, exc.next_step))
    try:
        warning = _near_cap(deps)
    except ApiError:
        return _public(deps, {
            "ok": True,
            "moved": False,
            "accepted": True,
            "device_id": device_id,
            "device_type": device_type,
            "command": command_name,
            "statusCode": result.get("statusCode"),
            "message": (
                "The API accepted the command (HTTP 200, statusCode 100, message success). "
                "The daily counter could not be updated after that POST. "
                "The command may have reached the device."
            ),
            "notify": False,
        })
    message = (
        "The API accepted the command (HTTP 200, statusCode 100, message success). "
        "This plugin did not read the device afterward, so it does not claim the device moved."
    )
    if warning:
        message = warning + " " + message
    return _public(deps, {
        "ok": True,
        "moved": False,
        "accepted": True,
        "device_id": device_id,
        "device_type": device_type,
        "command": command_name,
        "statusCode": result.get("statusCode"),
        "message": message,
        "notify": bool(warning),
    })


def _reading(device_type: str, body: dict) -> dict:
    row = {"deviceType": device_type}
    for key in _READING_KEYS:
        if key in body and not isinstance(body[key], (dict, list)):
            row[key] = body[key]
    return row


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _alerts(previous: dict | None, current: dict, deps: Deps) -> list[str]:
    notes: list[str] = []
    kind = watch_kind(str(current.get("deviceType") or ""))
    if kind == "meter":
        checks = (
            ("temperature", deps.temperature_high_c, "at or above", True),
            ("temperature", deps.temperature_low_c, "at or below", False),
            ("humidity", deps.humidity_high_pct, "at or above", True),
        )
        for field, limit, word, high in checks:
            if limit is None:
                continue
            now = _number(current.get(field))
            if now is None:
                continue
            crossed = now >= limit if high else now <= limit
            before = _number((previous or {}).get(field))
            already = before is not None and (before >= limit if high else before <= limit)
            if crossed and not already:
                notes.append(f"{field} is {now}, {word} {limit}")
    elif kind == "contact" and previous is not None:
        old = previous.get("openState")
        new = current.get("openState")
        if isinstance(old, str) and isinstance(new, str) and old != new:
            notes.append(f"openState changed from {old} to {new}")
    elif kind == "plug":
        if previous is not None:
            old = previous.get("power")
            new = current.get("power")
            if isinstance(old, str) and isinstance(new, str) and old != new:
                notes.append(f"power changed from {old} to {new}")
        if deps.plug_weight_watts is not None:
            now = _number(current.get("weight"))
            before = _number((previous or {}).get("weight"))
            if now is not None and now >= deps.plug_weight_watts and not (before is not None and before >= deps.plug_weight_watts):
                notes.append(f"weight is {now}, at or above {deps.plug_weight_watts}")
    return notes


def _watch_fail_path(deps: Deps) -> Path | None:
    if deps.data_dir is None:
        return None
    return deps.data_dir / "watch_fail.json"


def _count(loaded: dict, key: str) -> int:
    value = loaded.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _read_watch_counts(deps: Deps) -> tuple[int, int]:
    loaded = _read_watch_fail(deps)
    return _count(loaded, "streak"), _count(loaded, "empty")


def _read_watch_fail(deps: Deps) -> dict:
    path = _watch_fail_path(deps)
    if path is None or not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _write_watch_counts(deps: Deps, streak: int, empty: int, notified_at: float | None = None) -> None:
    path = _watch_fail_path(deps)
    if path is None:
        return
    row: dict[str, Any] = {"streak": streak, "empty": empty}
    if notified_at is not None:
        row["notified_at"] = notified_at
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("watch_fail.json.tmp")
        tmp.write_text(json.dumps(row), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


def _notify_watch_failure(deps: Deps, payload: str, *, advance: bool = True) -> str:
    try:
        body = json.loads(payload)
    except json.JSONDecodeError:
        body = {"ok": False, "moved": False, "message": payload}
    if not isinstance(body, dict):
        body = {"ok": False, "moved": False, "message": payload}
    loaded = _read_watch_fail(deps)
    streak = _count(loaded, "streak")
    now = deps.now()
    last = loaded.get("notified_at")
    if isinstance(last, bool) or not isinstance(last, (int, float)):
        last = None
    # A streak stays quiet for 24 hours after its last notice, then notifies again.
    # A missing time, or one in the future, notifies now.
    if not advance:
        body["notify"] = True
        text = str(body.get("message") or "")
        body["message"] = (
            text
            + " This check did not update the cron failure record, so the owner's next cron run can still report it."
            + " This plugin cannot tell whether Hermes delivered a notice."
        )
        return _public(deps, body)
    notify = streak == 0 or last is None or not 0 <= now - last < FAILURE_REMIND_SECONDS
    body["notify"] = notify
    text = str(body.get("message") or "")
    body["message"] = (
        text
        + " This plugin cannot tell whether Hermes delivered a notice."
        + " If one was not delivered, the streak stays quiet until the next 24-hour notice."
        + f" {hermes_cron('list')} shows a run whose result was not delivered."
    )
    _write_watch_counts(deps, streak + 1, 0, now if notify else last)
    return _public(deps, body)


_cron_reader: Callable[[], Any] | None = None
_deps_getter: Callable[[], Deps] | None = None


def bind_cron_reader(reader: Callable[[], Any] | None) -> None:
    """Bind the public cron mark. ``ctx.current_cron_execution`` returns None off cron."""
    global _cron_reader
    _cron_reader = reader


def unattended() -> str | None:
    """A phrase for this turn, ``plugin_host``, or None when a person can be asked."""
    return unattended_reason(_cron_reader)


def _closed_turn() -> str | None:
    """JSON refusal before any SwitchBot HTTP, or None."""
    reason = unattended()
    if reason == "plugin_host":
        return fail(
            "host_isolation",
            "Commands are refused while HERMES_PLUGIN_HOST_PROCESS is 1. Nothing was sent.",
            "Set plugins.isolation to in_process. A watch in this process also fails, because the cron mark is not visible. No API call was made.",
        )
    if reason:
        return fail(
            "unattended",
            unattended_refusal(reason),
            "Ask for the command in an interactive chat. Nothing was sent.",
            retryable=False,
        )
    return None


def command_available() -> bool:
    """check_fn for switchbot_command. Hidden on cron, hermes -q, webhook, and the plugin host."""
    return unattended() is None


def bind_deps_getter(getter: Callable[[], Deps] | None) -> None:
    global _deps_getter
    _deps_getter = getter


def cron_mark() -> str:
    """``cron`` on a cron turn, ``manual`` off cron, ``unknown`` when that cannot be known.

    A real None from the public reader is a manual turn. A missing reader is
    not the same as manual: the watch must not advance.
    """
    reader = _cron_reader
    if reader is None:
        return "unknown"
    try:
        value = reader()
    except Exception:
        return "unknown"
    if value is None:
        return "manual"
    return "cron"


_LEFTOVER_ALLOWED = frozenset({
    "switchbot_devices",
    "switchbot_watch",
    "tool_search",
    "tool_describe",
    "tool_call",
    "switchbot_command",
})
LEFTOVER_WATCH_BLOCK = (
    "BLOCKED: this watch cron turn may call only switchbot_devices, switchbot_watch, "
    "tool_search, tool_describe, and tool_call. "
    "Other tools stay closed until the next schedule switches that job to the script. "
    "Nothing was sent."
)


def _hook_cron():
    reader = _cron_reader
    if reader is None:
        return None
    try:
        return reader()
    except Exception:
        return None


def _saved_watch_job_id_from_home() -> str:
    """Job id schedule stored. The person's ~/.hermes is not opened."""
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        return ""
    path = Path(home)
    if _user_hermes_home(path):
        return ""
    file = path / "plugin-data" / "switchbot-control" / "cron_job.json"
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(raw, dict) or not isinstance(raw.get("job_id"), str):
        return ""
    text = raw["job_id"].strip()
    if not text or text.startswith("-") or any(ch.isspace() for ch in text):
        return ""
    return text


def leftover_watch_cron() -> bool:
    """True on a model turn of this watch, including a 0.1.x job not switched yet.

    The no-agent script runs in another process and does not enter this hook.
    A match is the job name ``switchbot-control`` or the id in cron_job.json.
    """
    current = _hook_cron()
    if current is None:
        return False
    if str(getattr(current, "job_name", "") or "") == JOB_NAME:
        return True
    job_id = str(getattr(current, "job_id", "") or "")
    saved = _saved_watch_job_id_from_home()
    return bool(job_id) and job_id == saved


def on_pre_tool_call(tool_name: str = "", args: dict | None = None, **kwargs: Any):
    """Approve one command after the same preview the handler will check. Reads stay silent.

    A list GET may run so the line can name the device. The command POST does not.
    The no-agent script does not enter this hook. A leftover 0.1.x model turn of
    this job may call the watch tools and the three bridge tools. Every other
    tool is blocked on that turn. switchbot_command on a cron turn still falls
    through to the unattended refusal below.
    """
    if leftover_watch_cron() and tool_name not in _LEFTOVER_ALLOWED:
        return {"action": "block", "message": LEFTOVER_WATCH_BLOCK}
    if tool_name != "switchbot_command":
        return None
    clear_stash((str(kwargs.get("session_id") or ""), str(kwargs.get("task_id") or "")))
    # Hermes reads a stored always before its cron, -q, and unattended refusals.
    # block is resolved before that gate, so the command is not sent.
    reason = unattended()
    if reason == "plugin_host":
        return {
            "action": "block",
            "message": "BLOCKED: commands are refused while HERMES_PLUGIN_HOST_PROCESS is 1. Nothing was sent.",
        }
    if reason:
        return {"action": "block", "message": unattended_refusal(reason)}
    payload = dict(args) if isinstance(args, dict) else {}
    if set(payload) - {"device_id", "command", "parameter"}:
        return None
    getter = _deps_getter
    if getter is None:
        return {
            "action": "block",
            "message": "BLOCKED: the SwitchBot account could not be read, so nothing was sent.",
        }
    try:
        deps = getter()
    except Exception:
        return {
            "action": "block",
            "message": "BLOCKED: the SwitchBot account could not be read, so nothing was sent.",
        }
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
        return {
            "action": "block",
            "message": "BLOCKED: commands are refused while HERMES_PLUGIN_HOST_PROCESS is 1. Nothing was sent.",
        }
    planned = command_plan(deps, payload)
    if isinstance(planned, str):
        return None
    text = planned["text"]
    if not reason_fits(text) or "\n" in text or "`" in text:
        return {
            "action": "block",
            "message": (
                "BLOCKED: the approval question would be cut off, so it was not sent. "
                "The command text was not shortened."
            ),
        }
    remember_command(
        payload,
        (str(kwargs.get("session_id") or ""), str(kwargs.get("task_id") or "")),
        (planned["device_id"], planned["command_name"], planned["command_parameter"], text),
    )
    plan = (planned["device_id"], planned["command_name"], planned["command_parameter"])
    # Lock and door plans ask every time. always then cannot skip the next call.
    # one_call_rule_key is a hashlib.sha256 digest. single_use_rule_key appends a uuid.
    lock_or_door = planned["command_name"] in SAFETY_COMMANDS or is_safety_type(planned["device_type"])
    rule_key = single_use_rule_key(*plan) if lock_or_door else one_call_rule_key(*plan)
    return {"action": "approve", "message": text, "rule_key": rule_key}


def _is_cron_turn() -> bool:
    """True only when Hermes says this turn is cron."""
    return cron_mark() == "cron"


_WATCH_ARGS = "switchbot_watch takes no arguments, so call it with an empty object, for example {}."


def watch(deps: Deps, args: dict, *, advance: bool = True, from_script: bool = False) -> str:
    unexpected = _unexpected(args or {}, set(), _WATCH_ARGS)
    if unexpected:
        body = json.loads(unexpected)
        body["notify"] = False
        return dumps(body)
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1" and not from_script:
        return fail(
            "plugin_host",
            "plugins.isolation is host, so this process cannot see Hermes's cron mark. "
            "This check cannot watch devices in this shape. "
            "This check did not report the devices as unchanged and did not update the cron watch.",
            "Set plugins.isolation to in_process for an in-process watch. "
            "The scheduled script runs outside this process.",
            notify=True,
        )
    bad = _configured(deps)
    if bad:
        return _notify_watch_failure(deps, bad, advance=advance)
    try:
        listed = _call(deps, "GET", "/v1.1/devices")
        body = listed.get("body")
        if not isinstance(body, dict) or not isinstance(body.get("deviceList"), list):
            return _notify_watch_failure(
                deps,
                fail("bad_list", "The list response did not contain deviceList.", "No status call was made."),
                advance=advance,
            )
        chosen = []
        for item in body["deviceList"]:
            if not isinstance(item, dict):
                continue
            device_type = str(item.get("deviceType") or "")
            device_id = item.get("deviceId")
            if watch_kind(device_type) and isinstance(device_id, str) and DEVICE_ID.fullmatch(device_id):
                chosen.append((device_id, device_type))
        chosen.sort()
        skipped = max(0, len(chosen) - deps.max_status_reads)
        chosen = chosen[: deps.max_status_reads]
        path = None if deps.data_dir is None else deps.data_dir / "watch.json"
        previous: dict = {}
        previous_faults: dict = {}
        previous_list_gap = False
        previous_bad = False
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("devices"), dict):
                    previous = loaded["devices"]
                    if isinstance(loaded.get("faults"), dict):
                        previous_faults = {
                            key: value for key, value in loaded["faults"].items() if isinstance(key, str)
                        }
                    previous_list_gap = loaded.get("list_gap") is True
                else:
                    previous_bad = True
            except (OSError, json.JSONDecodeError):
                previous_bad = True
        readings: dict[str, dict] = {}
        faults: dict[str, int | str] = {}
        alert_notes: list[str] = []
        quiet_notes: list[str] = []
        numeric_power_changed = False
        if previous_bad:
            if advance:
                alert_notes.append(
                    "watch.json could not be read, so this tick does not say that nothing changed. "
                    "New readings are stored as the baseline."
                )
            else:
                alert_notes.append(
                    "watch.json could not be read, so this check does not say that nothing changed. "
                    "This check did not update the cron watch."
                )
        for device_id, device_type in chosen:
            remaining = deps.daily_cap - _read_usage(deps)["count"]
            if remaining < 1:
                alert_notes.append(f"Stopped before {device_id}: the daily cap has no calls left.")
                break
            try:
                status_body = _call(deps, "GET", f"/v1.1/devices/{device_id}/status").get("body")
            except ApiError as exc:
                if exc.code != "api_error" or not isinstance(exc.status_code, int) or isinstance(exc.status_code, bool):
                    raise
                if exc.status_code == 161:
                    note = f"{device_id} is offline (statusCode 161). It was not stored."
                elif exc.status_code == 171:
                    note = f"{device_id} hub is offline (statusCode 171). It was not stored."
                else:
                    note = f"{device_id} status failed (statusCode {exc.status_code}). It was not stored."
                faults[device_id] = exc.status_code
                if previous_faults.get(device_id) == exc.status_code:
                    quiet_notes.append(note)
                else:
                    alert_notes.append(note)
                continue
            if not isinstance(status_body, dict) or not status_body:
                note = f"{device_id} returned an empty status body, so it was not stored as a reading."
                faults[device_id] = "empty"
                if previous_faults.get(device_id) == "empty":
                    quiet_notes.append(note)
                else:
                    alert_notes.append(note)
                continue
            current = _reading(device_type, status_body)
            prior = None if previous_bad or not isinstance(previous.get(device_id), dict) else previous.get(device_id)
            if prior is not None and watch_kind(device_type) == "plug":
                old_power, new_power = prior.get("power"), current.get("power")
                old_number, new_number = _number(old_power), _number(new_power)
                if (
                    old_number is not None
                    and new_number is not None
                    and not isinstance(old_power, str)
                    and not isinstance(new_power, str)
                    and old_number != new_number
                ):
                    numeric_power_changed = True
            alert_notes.extend(f"{device_id}: {note}" for note in _alerts(prior, current, deps))
            readings[device_id] = current
        if path is not None and advance:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                stored = {} if previous_bad else dict(previous)
                stored.update(readings)
                if len(stored) > 200:
                    kept = dict(readings)
                    for key, value in stored.items():
                        if len(kept) >= 200:
                            break
                        kept.setdefault(key, value)
                    stored = kept
                payload = {"devices": stored, "faults": faults}
                if not chosen and previous and not previous_bad:
                    payload["list_gap"] = True
                tmp = path.with_name("watch.json.tmp")
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                alert_notes.append("The readings could not be written to watch.json.")
        warning = _near_cap(deps)
    except ApiError as exc:
        return _notify_watch_failure(deps, _shown(deps, fail(exc.code, exc.message, exc.next_step)), advance=advance)
    if not chosen and previous and not previous_bad:
        gap_note = (
            f"The device list has no meter, contact sensor, or plug. "
            f"The previous watch file still has {len(previous)} device row(s). "
            "This is not a normal empty account."
        )
        if previous_list_gap:
            quiet_notes.append(gap_note)
        else:
            alert_notes.append(gap_note)
    notes = alert_notes + quiet_notes
    streak_before = _read_watch_counts(deps)[0] if advance else 0
    recovered = bool(advance and streak_before > 0)
    empty_notice = False
    if not chosen and not notes:
        _streak, empty_count = _read_watch_counts(deps)
        empty_notice = empty_count == 0
        if advance:
            _write_watch_counts(deps, 0, empty_count + 1)
        if empty_notice:
            message = (
                "No meter, contact sensor, or plug was in the device list. "
                "An empty list can also mean Cloud Services is off. "
                "This notice is sent once for this empty stretch. "
                "Later quiet ticks are not a healthy watch."
            )
        else:
            message = (
                "No meter, contact sensor, or plug was in the device list. "
                "An empty list can also mean Cloud Services is off. "
                "This empty stretch was already announced. "
                "A quiet tick is not a healthy watch."
            )
    elif notes:
        if advance:
            _write_watch_counts(deps, 0, 0)
        message = " ".join(notes)
    else:
        if advance:
            _write_watch_counts(deps, 0, 0)
        verb = "Stored" if advance else "Read"
        if numeric_power_changed:
            message = (
                "A numeric power field is not compared. "
                f"{verb} {len(readings)} readings. No meter threshold or contact openState change was reported. "
                "Plug Mini on/off is not watched."
            )
        else:
            message = (
                f"{verb} {len(readings)} readings. No meter threshold, contact openState change, "
                "or plain Plug on/off string change. A numeric power field is not compared. "
                "Plug Mini on/off is not watched."
            )
    if skipped:
        message += f" {skipped} matching devices were not read because max_status_reads is {deps.max_status_reads}."
    if recovered:
        message += " The previous watch failure has cleared. This tick succeeded."
    if warning:
        message = warning + " " + message
    if not advance and (alert_notes or empty_notice):
        message += " This check did not update the cron watch, so the owner's next cron run can still report it."
    return _public(deps, {
        "ok": True,
        "moved": False,
        "notify": bool(alert_notes or warning or empty_notice or recovered),
        "message": message,
        "readings": len(readings),
        "calls_today": _read_usage(deps)["count"],
    })


def watch_stdout(deps: Deps | None = None) -> str:
    """Watch text for the no-agent script. Empty when there is nothing to send.

    The script process does not share the scheduler's cron identity, so this
    entry does not read ``current_cron_execution``. ``switchbot_watch`` keeps
    that gate, so a chat does not advance ``watch.json``.
    """
    if deps is None:
        deps = _script_deps()
    raw = watch(deps, {}, advance=True, from_script=True)
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(body, dict) or not body.get("notify"):
        return ""
    return str(body.get("message") or "").strip()


def _script_deps() -> Deps:
    from agent.secret_scope import get_secret

    settings = _profile_settings()

    def get_config(key: str, default: Any = None) -> Any:
        if key in settings:
            return settings[key]
        return default

    return deps_from_config(
        get_config,
        token=get_secret("SWITCHBOT_TOKEN") or "",
        secret=get_secret("SWITCHBOT_SECRET") or "",
    )


def _profile_settings() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        return {}
    plugins = cfg.get("plugins") if isinstance(cfg, dict) else None
    entries = plugins.get("entries") if isinstance(plugins, dict) else None
    if not isinstance(entries, dict):
        return {}
    entry = entries.get(JOB_NAME)
    if not isinstance(entry, dict):
        return {}
    settings = entry.get("settings")
    if isinstance(settings, dict):
        return settings
    legacy = entry.get("config")
    return legacy if isinstance(legacy, dict) else {}


def _user_hermes_home(home: Path) -> bool:
    """The person's own Hermes directory is never a place this plugin writes."""
    try:
        return home.resolve() == (Path.home() / ".hermes").resolve()
    except OSError:
        return False


def watch_script_path() -> Path | None:
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        return None
    path = Path(home)
    if _user_hermes_home(path):
        return None
    return path / "scripts" / SCRIPT_NAME


def write_watch_script() -> str | None:
    """Write the relative script Hermes cron will run. None means it is in place."""
    path = watch_script_path()
    if path is None:
        if os.environ.get("HERMES_HOME", "").strip():
            return "HERMES_HOME is the user Hermes directory, so the watch script was not written."
        return "HERMES_HOME is unset, so the watch script was not written."
    payload = WATCH_SCRIPT.encode("utf-8")
    fd = None
    tmp = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".watch-", suffix=".tmp")
        os.write(fd, payload)
        os.close(fd)
        fd = None
        os.replace(tmp, path)
        tmp = ""
    except OSError:
        return "The watch script could not be written, so the job was not changed."
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return None


def remove_watch_script() -> str | None:
    """Delete the watch script. None means it is gone, including when it was already absent."""
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        return None
    path = watch_script_path()
    if path is None:
        return "HERMES_HOME is the user Hermes directory, so the watch script was not removed."
    if not path.is_file():
        return None
    try:
        path.unlink()
    except OSError:
        return "The watch script could not be removed."
    return None


def _ensure_watch_script(deps: Deps) -> str | None:
    """None means the script is ready. A test double with no HERMES_HOME skips the file."""
    if deps.cron_module is not None and not os.environ.get("HERMES_HOME", "").strip():
        return None
    return write_watch_script()


def _saved_job_id(deps: Deps) -> str:
    if deps.data_dir is None:
        return ""
    try:
        raw = json.loads((deps.data_dir / "cron_job.json").read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(raw, dict) or not isinstance(raw.get("job_id"), str):
        return ""
    text = raw["job_id"].strip()
    if not text or text.startswith("-") or any(ch.isspace() for ch in text):
        return ""
    return text


def _job_to_switch(jobs: Any, deps: Deps) -> dict | None:
    listed = jobs.list_jobs(include_disabled=True)
    if not isinstance(listed, list):
        return None
    named = next((job for job in listed if isinstance(job, dict) and job.get("name") == JOB_NAME), None)
    if named:
        return named
    saved = _saved_job_id(deps)
    if not saved:
        return None
    return next((job for job in listed if isinstance(job, dict) and job.get("id") == saved), None)


def _cron(deps: Deps):
    """The public ``hermes cron`` command, as a child process."""
    if deps.cron_module is not None:
        return deps.cron_module
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        raise ApiError(
            "no_cron",
            "HERMES_HOME is unset, so hermes cron was not started.",
            next_step="Set HERMES_HOME to an empty profile and run hermes switchbot-control schedule again. No SwitchBot call was made.",
        )
    if _user_hermes_home(Path(home)):
        raise ApiError(
            "no_cron",
            "HERMES_HOME is the user Hermes directory, so hermes cron was not started.",
            next_step="No SwitchBot call was made.",
        )
    try:
        if __package__:
            from .cron_cli import PublicCron
        else:
            import cron_cli
            PublicCron = cron_cli.PublicCron
        return PublicCron(_profile_name())
    except Exception as exc:
        raise ApiError(
            "no_cron",
            f"Hermes cron is not available ({type(exc).__name__}).",
            next_step=(
                f"Create the job with {hermes_cron('create')} --no-agent --script {SCRIPT_NAME}. "
                "A cron turn cannot send switchbot_command, even after always. "
                "No faster than the cap allows."
            ),
        ) from None


def slash_schedule_args(parts: list[str], default: str = DEFAULT_SCHEDULE) -> tuple[str, str]:
    deliver = parts[1] if len(parts) > 1 else ""
    when = " ".join(parts[2:]) if len(parts) > 2 else default
    return when, deliver


# local, origin, and all are plugin destinations, not platform names.
# cli, cron, and api_server are not delivery targets.
_DELIVER_SPECIAL = frozenset({"local", "origin", "all"})
_NEVER_DELIVER = frozenset({"cli", "cron", "api_server"})


def _known_deliver_platforms() -> set[str] | None:
    """Platforms already registered for cron delivery.

    None when that registry cannot be read. A name counts only when its entry
    has a cron delivery env var. An unreadable registry is not a frozen list.
    """
    try:
        from gateway.platform_registry import platform_registry
    except Exception:
        return None
    try:
        listed = list(platform_registry.registered_names())
    except Exception:
        return None
    found: set[str] = set()
    for name in listed:
        text = str(name).strip().lower()
        if not text or text in _NEVER_DELIVER:
            continue
        try:
            entry = platform_registry.get(text)
        except Exception:
            return None
        if entry is not None and getattr(entry, "cron_deliver_env_var", None):
            found.add(text)
    return found


def canonical_deliver(value: str) -> str | None:
    """Return a deliver string Hermes cron can route, or None when a part would be stored and then dropped."""
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(not part for part in parts):
        return None
    known = _known_deliver_platforms()
    if known is None:
        known = set()
    kept: list[str] = []
    for part in parts:
        low = part.lower()
        if low in _DELIVER_SPECIAL or low in known:
            kept.append(low)
            continue
        if low == "bot-chat":
            kept.append("bot-chat")
            continue
        if low.startswith("bot-chat:"):
            name = part.split(":", 1)[1].strip()
            if not name:
                return None
            kept.append("bot-chat:" + name)
            continue
        if ":" in part:
            platform, rest = part.split(":", 1)
            if platform.strip().lower() in known and rest.strip():
                kept.append(platform.strip().lower() + ":" + rest.strip())
                continue
        return None
    return ",".join(kept)


def _remember_job_id(deps: Deps, job_id: Any) -> None:
    """Store the id hermes cron create printed. A failed write leaves the name match in place."""
    if deps.data_dir is None or not isinstance(job_id, str):
        return
    text = job_id.strip()
    if not text or text.startswith("-") or any(ch.isspace() for ch in text):
        return
    path = deps.data_dir / "cron_job.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("cron_job.json.tmp")
        tmp.write_text(json.dumps({"job_id": text}), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        return


def _forget_job_id(deps: Deps) -> None:
    if deps.data_dir is None:
        return
    try:
        (deps.data_dir / "cron_job.json").unlink()
    except FileNotFoundError:
        return
    except Exception:
        return


def schedule(deps: Deps, when: str = DEFAULT_SCHEDULE, deliver: str = "") -> str:
    bad = _configured(deps)
    if bad:
        return bad
    if not deliver.strip():
        return fail(
            "no_deliver",
            "No delivery target was given, so no cron job was created.",
            "Pass a Hermes deliver target such as telegram, discord, slack, or local.",
        )
    if deliver_looks_like_schedule(deliver):
        return fail(
            "deliver_looks_like_schedule",
            f"'{deliver.strip()}' looks like the start of a schedule, not a delivery target, so no cron job was created.",
            "Put the delivery target first, then the schedule: /switchbot-control schedule telegram every 10m, "
            "or /switchbot-control schedule local */5 * * * *. "
            "From the CLI: hermes switchbot-control schedule --deliver telegram --schedule \"every 10m\".",
        )
    accepted = canonical_deliver(deliver)
    if accepted is None:
        return fail(
            "bad_deliver",
            f"The delivery target {deliver.strip()!r} is not a Hermes cron destination, so no cron job was created.",
            "Use local, origin, all, a platform name such as telegram, platform:chat_id, bot-chat, "
            "or a comma combination such as origin,all. cli, cron, and api_server are not delivery targets.",
        )
    deliver = accepted
    floor = min_gap_seconds(deps.max_status_reads, deps.daily_cap)
    refusal = schedule_refusal(when, floor)
    if refusal:
        return fail(
            "schedule_too_fast",
            refusal,
            f"One watch tick can call the API {calls_per_tick(deps.max_status_reads)} times. "
            f"The schedule must be at least {floor} seconds so that stays within {deps.daily_cap} calls per UTC day. Nothing was created.",
        )
    script_problem = _ensure_watch_script(deps)
    if script_problem:
        return fail("no_cron", script_problem, "No cron job was changed. No SwitchBot call was made.")
    try:
        jobs = _cron(deps)
        old = _job_to_switch(jobs, deps)
        if old and old.get("id"):
            editor = getattr(jobs, "edit_job", None)
            if not callable(editor):
                return fail(
                    "no_cron",
                    "The existing job could not be switched to the watch script, so it was left unchanged.",
                    f"Run {hermes_cron('edit')} {old.get('id')} --script {SCRIPT_NAME} --no-agent. No SwitchBot call was made.",
                )
            created = editor(
                old["id"],
                schedule=when,
                deliver=deliver.strip(),
                script=SCRIPT_NAME,
                no_agent=True,
            )
            if not isinstance(created, dict):
                created = {"id": old["id"], "schedule_display": when}
        else:
            created = jobs.create_job(
                schedule=when,
                name=JOB_NAME,
                deliver=deliver.strip(),
                script=SCRIPT_NAME,
                no_agent=True,
            )
        _remember_job_id(deps, created.get("id"))
    except ApiError as exc:
        return _shown(deps, fail(exc.code, exc.message, exc.next_step))
    except Exception as exc:
        return fail("no_cron", f"Could not schedule ({type(exc).__name__}: {exc}).", "No API call was made.")
    target = deliver.strip()
    where = "saved on this machine only. It is not sent to a chat." if target == "local" else (
        f"marked for delivery to {target}. Hermes sends that only when the platform is already configured. "
        "This plugin does not check that the chat exists."
    )
    switched = "Running schedule again switches an existing job with hermes cron edit --script --no-agent. "
    return dumps({
        "ok": True,
        "moved": False,
        "message": (
            f"Scheduled {JOB_NAME} ({created.get('schedule_display') or when}). "
            "Each watch run costs 0 tokens. The unmanned run holds no tools. "
            f"Results are {where} "
            f"The job runs {SCRIPT_NAME} and does not call a model. Empty script output sends nothing. "
            "hermes cron create has no per-job tool list, which does not matter here because this job holds no tools. "
            "The job is created with no_agent=True, which requires a script. "
            "wakeAgent=false is not how this watch stays quiet. "
            + switched
            + "A job made by 0.1.x keeps its model turn until the next schedule. "
            "On that turn, pre_tool_call allows switchbot_devices, switchbot_watch, "
            "tool_search, tool_describe, and tool_call, and blocks every other tool. "
            "A saved job id is included. Another cron job and a chat stay unchanged. "
            "switchbot_watch still reads on demand. A chat does not advance the cron files. "
            "A cron turn cannot send switchbot_command, even after always. "
            "The default every 5 minutes is 288 schedule slots a day, and each one costs 0 tokens. "
            "If a run is still going, Hermes skips the next slot. "
            "Removing this plugin does not remove the job. "
            "While this plugin is installed, remove it with hermes switchbot-control unschedule. "
            "If hermes cron fails, unschedule still removes the watch script and says the job was not removed. "
            f"After uninstall that command is gone, so remove it with {hermes_cron('remove')}. "
            f"{hermes_cron('list')} only shows the job. {hermes_cron('status')} shows one job. "
            + (
                " bot-chat delivery starts one model turn, and the agent can act on that text."
                if "bot-chat" in target.lower() else ""
            )
        ),
        "job_id": created.get("id"),
        "deliver": target,
    })


def unschedule(deps: Deps) -> str:
    job_id = ""
    cron_error: ApiError | None = None
    try:
        jobs = _cron(deps)
        old = _job_to_switch(jobs, deps)
        if old and old.get("id"):
            jobs.remove_job(old["id"])
            job_id = str(old["id"])
            _forget_job_id(deps)
    except ApiError as exc:
        cron_error = exc
    except Exception as exc:
        cron_error = ApiError(
            "no_cron",
            f"Could not remove the job ({type(exc).__name__}: {exc}).",
            next_step=(
                f"Use {hermes_cron('list')} to see it, {hermes_cron('status')} to inspect it, "
                f"then {hermes_cron('remove')}, or hermes switchbot-control unschedule."
            ),
        )
    path = watch_script_path()
    script_existed = path is not None and path.is_file()
    script_problem = remove_watch_script()
    if cron_error is not None:
        message = cron_error.message
        step = cron_error.next_step
        if script_problem:
            message = f"{message} {script_problem}"
            step = f"{step} The watch script is still there."
        elif script_existed:
            message = f"{message} The watch script was removed."
            step = f"{step} The cron job was not removed."
        else:
            message = f"{message} The watch script was already absent."
            step = f"{step} The cron job was not removed."
        return _shown(deps, fail(cron_error.code, message, step))
    if script_problem:
        kept = f" Removed cron job {job_id}." if job_id else ""
        return fail("no_cron", script_problem + kept, "usage.json, watch.json, and watch_fail.json were left in place.")
    if not job_id:
        return dumps({
            "ok": True,
            "moved": False,
            "message": (
                "switchbot-control is not scheduled. No cron job was found. "
                "The watch script was removed if it was present. "
                "usage.json, watch.json, and watch_fail.json were left in place."
            ),
        })
    return dumps({
        "ok": True,
        "moved": False,
        "message": (
            f"Removed cron job {job_id}. The watch script was removed. "
            "usage.json, watch.json, and watch_fail.json were kept. "
            "Removing the plugin does not do this by itself."
        ),
    })
