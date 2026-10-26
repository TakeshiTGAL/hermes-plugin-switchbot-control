"""Exercise Hermes's real pre_tool_call dispatcher with this plugin's hook."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import safety
from service import bind_deps_getter, command, on_pre_tool_call
from test_plugin import COMMAND_OK, Router, deps

ROOT = Path(__file__).resolve().parents[1]
HERMES_SRC = Path(os.environ.get("HERMES_SRC") or ROOT.parent / "hermes-agent-ref")


def _list(name: str) -> dict:
    return {
        "statusCode": 100,
        "message": "success",
        "body": {
            "deviceList": [{"deviceId": "BOT1", "deviceType": "Bot", "deviceName": name}],
            "infraredRemoteList": [],
        },
    }


class NamedRouter(Router):
    def __init__(self, name: str):
        super().__init__()
        self.name = name
        self.add("/commands", 200, COMMAND_OK)

    def __call__(self, method, url, headers, body, timeout, read_limit):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body, "timeout": timeout})
        if method == "GET":
            payload = json.dumps(_list(self.name)).encode()
            return 200, {"content-type": "application/json"}, payload
        return Router.__call__(self, method, url, headers, body, timeout, read_limit)


def _load_entry():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "switchbot_control_hook_plugin",
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    module.__path__ = [str(ROOT)]
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_INTERACTIVE", raising=False)
    monkeypatch.delenv("HERMES_GATEWAY_SESSION", raising=False)
    monkeypatch.delenv("HERMES_EXEC_ASK", raising=False)
    monkeypatch.delenv("HERMES_YOLO", raising=False)
    monkeypatch.delenv("HERMES_PLUGIN_HOST_PROCESS", raising=False)
    if not (HERMES_SRC / "hermes_cli" / "plugins.py").is_file():
        pytest.skip("set HERMES_SRC to a Hermes source tree")
    src = str(HERMES_SRC)
    if src not in sys.path:
        sys.path.insert(0, src)
    try:
        import hermes_cli.plugins as hp
    except Exception as exc:
        pytest.skip("Hermes source needs a newer Python: " + str(exc))
    mgr = hp.PluginManager(scope_key=str(tmp_path))
    mgr._discovered = True
    mgr._hooks["pre_tool_call"] = [on_pre_tool_call]
    monkeypatch.setattr(hp, "get_plugin_manager", lambda: mgr)
    monkeypatch.setattr(hp, "_plugin_manager", mgr)
    safety._STASH.clear()
    yield hp
    safety._STASH.clear()


def _assert_blocked_skips_handler(monkeypatch, tool_name, args):
    import agent.tool_executor as executor
    import model_tools

    called = []
    monkeypatch.setattr(model_tools, "_execute_tool", lambda *_a, **_k: called.append("handler") or "{}")
    blocked = model_tools.handle_function_call(tool_name, args, session_id="s1", task_id="t1")
    assert called == []
    assert "BLOCKED" in str(blocked)

    ref = executor._ToolCallRef(tool_name, dict(args), "t1", "c1", [])
    state = executor._ManagedToolResult(
        result=None, args=dict(args), middleware_trace=[], blocked=False, dispatched=False,
    )

    class _Agent:
        session_id = "s1"

    executor._dispatch_authorized_once(
        _Agent(),
        state,
        ref,
        execute=lambda next_args: called.append(next_args) or "ran",
        scope_block=None,
        display_index=None,
        begin_execution=None,
        authorization_gate=None,
    )
    assert called == []
    assert state.blocked is True


def test_other_room_preview_stays(hermes, tmp_path):
    _plugin(tmp_path, NamedRouter("Coffee"))
    args = {"device_id": "BOT1", "command": "turnOn"}
    assert on_pre_tool_call("switchbot_command", args, session_id="room-a", task_id="t1")["action"] == "approve"
    assert any(key[2:] == ("room-a", "t1") for key in safety._STASH)
    other = {"device_id": "BOT1", "command": "turnOff"}
    assert on_pre_tool_call("switchbot_command", other, session_id="room-b", task_id="t2")["action"] == "approve"
    assert any(key[2:] == ("room-a", "t1") for key in safety._STASH)
    assert any(key[2:] == ("room-b", "t2") for key in safety._STASH)


def test_dispatcher_refusal_does_not_call_the_handler(hermes, monkeypatch, tmp_path):
    _plugin(tmp_path, NamedRouter("Coffee"))
    _assert_blocked_skips_handler(
        monkeypatch, "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
    )


def _plugin(tmp_path, router):
    plugin = deps(tmp_path, router, approver=None)
    bind_deps_getter(lambda: plugin)
    return plugin


def test_write_returns_approve(hermes, tmp_path):
    plugin = _plugin(tmp_path, NamedRouter("Coffee"))
    details = hermes._get_pre_tool_call_directive_details(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
    )
    assert details.action == "approve"
    assert details.message
    assert "\n" not in details.message
    assert "`" not in details.message
    assert "turnOn" in details.message
    assert "Coffee" in details.message
    assert "BOT1" in details.message
    assert not any(call["method"] == "POST" for call in plugin.transport.calls)


def test_read_is_silent(hermes):
    devices = hermes._get_pre_tool_call_directive_details("switchbot_devices", {})
    status = hermes._get_pre_tool_call_directive_details("switchbot_devices", {"device_id": "BOT1"})
    watch = hermes._get_pre_tool_call_directive_details("switchbot_watch", {})
    assert devices.action is None
    assert status.action is None
    assert watch.action is None


def test_denied_gate_posts_nothing(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    bare = json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert bare["moved"] is False
    assert not any(call["method"] == "POST" for call in router.calls)
    before = len(router.calls)
    block, _modified = hermes._dispatch_pre_tool_call_hooks(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOff"},
    )
    assert block
    assert "BLOCKED" in block
    assert not any(call["method"] == "POST" for call in router.calls)
    assert len(router.calls) >= before


def test_mismatch_after_preview_posts_nothing(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    shown = hermes._get_pre_tool_call_directive_details(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
    )
    assert shown.action == "approve"
    router.name = "Lamp"
    body = json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert body.get("isError") is True
    assert body.get("error") == "changed"
    assert not any(call["method"] == "POST" for call in router.calls)


def test_no_private_imports():
    pattern = "|".join(
        [
            "tools\\." + "approval",
            "_" + "yolo" + "_active",
            "approval" + "_context",
            "approval" + "_prompt",
            "request_elicitation_consent",
            "prompt_dangerous_approval",
        ]
    )
    proc = subprocess.run(
        ["grep", "-rnE", pattern, "--include=*.py", "."],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    leaked = [line for line in proc.stdout.splitlines() if "/tests/" not in line and not line.startswith("tests/")]
    assert leaked == [], leaked


def _posts(router):
    return [call for call in router.calls if call["method"] == "POST"]


def test_preview_for_one_command_does_not_cover_another(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    assert on_pre_tool_call("switchbot_command", {"device_id": "BOT1", "command": "turnOn"})["action"] == "approve"
    json.loads(command(plugin, {"device_id": "BOT1", "command": "on"}))
    assert _posts(router) == []


def test_preview_from_another_session_is_not_used(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    assert on_pre_tool_call(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOn"}, session_id="other", task_id="t1",
    )["action"] == "approve"
    json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert _posts(router) == []


def test_preview_from_another_task_is_not_used(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    assert on_pre_tool_call(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOn"}, session_id="s1", task_id="other",
    )["action"] == "approve"
    json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert _posts(router) == []


def test_silent_call_rewritten_to_a_write_finds_no_preview(hermes, tmp_path):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    assert on_pre_tool_call("switchbot_command", {"device_id": "BOT1", "command": "turnOn"})["action"] == "approve"
    assert on_pre_tool_call("switchbot_command", {"device_id": "BOT1", "command": "turnOn", "extra": 1}) is None
    json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert _posts(router) == []


def test_old_preview_is_refused(hermes, tmp_path, monkeypatch):
    import time
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    assert on_pre_tool_call("switchbot_command", {"device_id": "BOT1", "command": "turnOn"})["action"] == "approve"
    real = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: real + 601)
    json.loads(command(plugin, {"device_id": "BOT1", "command": "turnOn"}))
    assert _posts(router) == []


def test_register_installs_the_hook():
    plugin = _load_entry()

    class Ctx:
        def __init__(self):
            self.hooks = {}

        def register_tool(self, **kwargs):
            return None

        def register_command(self, *args, **kwargs):
            return None

        def register_cli_command(self, **kwargs):
            return None

        def register_skill(self, *args, **kwargs):
            return None

        def register_hook(self, name, callback):
            self.hooks.setdefault(name, []).append(callback)

        def current_cron_execution(self):
            return None

        def get_config(self):
            return {}

    ctx = Ctx()
    plugin.register(ctx)
    hooked = ctx.hooks.get("pre_tool_call") or []
    assert len(hooked) == 1
    assert hooked[0].__name__ == "on_pre_tool_call"
