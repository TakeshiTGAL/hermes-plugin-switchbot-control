"""Exercise Hermes's real pre_tool_call dispatcher with this plugin's hook."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import safety
from service import bind_cron_reader, bind_deps_getter, command, on_pre_tool_call
from test_plugin import COMMAND_OK, Router, deps

ROOT = Path(__file__).resolve().parents[1]
HERMES_SRC = Path(os.environ.get("HERMES_SRC") or ROOT.parent / "hermes-agent-ref")


def _patch_execute_tool(monkeypatch, replacement) -> None:
    import model_tools

    fn = model_tools.handle_function_call
    if "_execute_tool" not in fn.__globals__:
        raise AssertionError(
            "handle_function_call has no global _execute_tool; a patch would not see the handler"
        )
    monkeypatch.setitem(fn.__globals__, "_execute_tool", replacement)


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
    _patch_execute_tool(monkeypatch, lambda *_a, **_k: called.append("handler") or "{}")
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


def _drive(monkeypatch, plugin):
    import model_tools

    def execute(_name, function_args, _original, ids, **_kwargs):
        return command(
            plugin,
            function_args,
            session_id=getattr(ids, "session_id", "") or "",
            task_id=getattr(ids, "task_id", "") or "",
        )

    _patch_execute_tool(monkeypatch, execute)
    return model_tools


def test_always_then_cron_webhook_and_query_send_nothing(hermes, tmp_path, monkeypatch):
    """The public dispatcher. always is stored, then cron, -q, and webhook post nothing."""
    import contextvars

    from tools.terminal_tool import set_approval_callback

    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    model_tools = _drive(monkeypatch, plugin)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    for name in ("HERMES_CRON_SESSION", "HERMES_SINGLE_QUERY_SESSION", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    set_approval_callback(lambda *_args, **_kwargs: "always")
    try:
        first = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
            session_id="s1", task_id="t1",
        )
        assert "BLOCKED" not in str(first)
        sent = len(_posts(router))
        assert sent >= 1
        for env_name, env_value in (
            ("HERMES_CRON_SESSION", "1"),
            ("HERMES_SINGLE_QUERY_SESSION", "1"),
            ("HERMES_SESSION_PLATFORM", "webhook"),
        ):
            monkeypatch.setenv(env_name, env_value)
            blocked = model_tools.handle_function_call(
                "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
                session_id="s1", task_id="t1",
            )
            monkeypatch.delenv(env_name, raising=False)
            assert "BLOCKED" in str(blocked)
            assert len(_posts(router)) == sent
        # The platform mark lives on a ContextVar. The process environment stays empty.
        platform = contextvars.ContextVar("HERMES_SESSION_PLATFORM")
        token = platform.set("webhook")
        try:
            assert os.environ.get("HERMES_SESSION_PLATFORM") in (None, "")
            blocked = model_tools.handle_function_call(
                "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
                session_id="s1", task_id="t1",
            )
        finally:
            platform.reset(token)
        assert "BLOCKED" in str(blocked)
        assert len(_posts(router)) == sent
        set_approval_callback(lambda *_args, **_kwargs: "deny")
        other = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOff"},
            session_id="s1", task_id="t1",
        )
        assert "BLOCKED" in str(other)
        assert len(_posts(router)) == sent
    finally:
        set_approval_callback(None)


def test_lock_unlock_always_does_not_cover_the_next_call(hermes, tmp_path, monkeypatch):
    from tools.terminal_tool import set_approval_callback

    router = Router()
    router.add("/commands", 200, COMMAND_OK)
    router.add("/v1.1/devices", 200, {
        "statusCode": 100,
        "message": "success",
        "body": {
            "deviceList": [{"deviceId": "LOCK1", "deviceType": "Smart Lock", "deviceName": "Front"}],
            "infraredRemoteList": [],
        },
    })
    plugin = deps(tmp_path, router, approver=None, safety_devices=True)
    bind_deps_getter(lambda: plugin)
    model_tools = _drive(monkeypatch, plugin)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    monkeypatch.delenv("HERMES_SESSION_PLATFORM", raising=False)
    set_approval_callback(lambda *_args, **_kwargs: "always")
    args = {"device_id": "LOCK1", "command": "unlock"}
    try:
        first_key = on_pre_tool_call("switchbot_command", args, session_id="s1", task_id="t1")["rule_key"]
        safety._STASH.clear()
        opened = model_tools.handle_function_call(
            "switchbot_command", args, session_id="s1", task_id="t1",
        )
        assert "BLOCKED" not in str(opened)
        assert len(_posts(router)) == 1
        set_approval_callback(lambda *_args, **_kwargs: "deny")
        second_key = on_pre_tool_call("switchbot_command", args, session_id="s1", task_id="t2")["rule_key"]
        safety._STASH.clear()
        assert second_key != first_key
        again = model_tools.handle_function_call(
            "switchbot_command", args, session_id="s1", task_id="t2",
        )
        assert "BLOCKED" in str(again)
        assert len(_posts(router)) == 1
        import contextvars
        platform = contextvars.ContextVar("HERMES_SESSION_PLATFORM")
        token = platform.set("webhook")
        try:
            hooked = model_tools.handle_function_call(
                "switchbot_command", args, session_id="s1", task_id="t3",
            )
        finally:
            platform.reset(token)
        assert "BLOCKED" in str(hooked)
        assert "even after always" in str(hooked)
        assert len(_posts(router)) == 1
    finally:
        set_approval_callback(None)


def test_another_plugin_block_sends_nothing(hermes, tmp_path, monkeypatch):
    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    model_tools = _drive(monkeypatch, plugin)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")

    def veto(**_kwargs):
        return {"action": "block", "message": "BLOCKED: another plugin refused this call."}

    hermes.get_plugin_manager()._hooks["pre_tool_call"].append(veto)
    blocked = model_tools.handle_function_call(
        "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
        session_id="s1", task_id="t1",
    )
    assert "another plugin" in str(blocked)
    assert _posts(router) == []


def test_yolo_and_approvals_off_send_in_chat_and_not_on_cron(hermes, tmp_path, monkeypatch):
    import inspect

    from gateway.session_context import reset_session_vars, set_session_vars
    from tools.approval import enable_session_yolo, get_current_session_key
    from tools.terminal_tool import set_approval_callback

    import service

    for key in (
        "HERMES_CRON_SESSION",
        "HERMES_SINGLE_QUERY_SESSION",
        "HERMES_SESSION_PLATFORM",
        "HERMES_PLUGIN_HOST_PROCESS",
    ):
        monkeypatch.delenv(key, raising=False)
    assert service.cron_mark() != "cron"
    try:
        from cron.execution_identity import current_cron_execution

        assert current_cron_execution() is None
    except ImportError:
        pass

    def _bind_cron_session(active: bool) -> None:
        if "cron_session" not in inspect.signature(set_session_vars).parameters:
            if active:
                monkeypatch.setenv("HERMES_CRON_SESSION", "1")
            else:
                monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
        else:
            set_session_vars(session_key="s1", session_id="s1", cron_session="1" if active else "")

    router = NamedRouter("Coffee")
    plugin = _plugin(tmp_path, router)
    model_tools = _drive(monkeypatch, plugin)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    set_session_vars(session_key="s1", session_id="s1")
    # deny is the backstop so a missed bypass cannot wait on a prompt.
    set_approval_callback(lambda *_args, **_kwargs: "deny")
    enable_session_yolo(get_current_session_key())
    try:
        sent = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
            session_id="s1", task_id="t1",
        )
        assert "BLOCKED" not in str(sent)
        assert len(_posts(router)) >= 1
        count = len(_posts(router))
        _bind_cron_session(True)
        blocked = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
            session_id="s1", task_id="t1",
        )
        assert "BLOCKED" in str(blocked)
        assert len(_posts(router)) == count

        _bind_cron_session(False)
        (tmp_path / "config.yaml").write_text("approvals:\n  mode: off\n", encoding="utf-8")
        off = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOff"},
            session_id="s1", task_id="t-off",
        )
        assert "BLOCKED" not in str(off)
        # NamedRouter records a POST once itself and once in Router.__call__.
        assert len(_posts(router)) == count * 2
        _bind_cron_session(True)
        still = model_tools.handle_function_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOff"},
            session_id="s1", task_id="t-off",
        )
        assert "BLOCKED" in str(still)
        assert len(_posts(router)) == count * 2
    finally:
        set_approval_callback(None)
        reset_session_vars()


def test_watch_cron_does_not_narrow_tools_and_still_blocks_the_command(hermes, monkeypatch):
    """A leftover model turn of this job blocks other tools and still cannot send a command.

    The no-agent script does not enter this hook. Another cron job and a chat stay open.
    """
    import service
    from cron.execution_identity import current_cron_execution, enter_cron_execution, exit_cron_execution

    previous = service._cron_reader
    bind_cron_reader(current_cron_execution)
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    monkeypatch.delenv("HERMES_PLUGIN_HOST_PROCESS", raising=False)

    def _enter(job_id: str, name: str):
        return enter_cron_execution(
            {"id": job_id, "name": name},
            "exec-" + job_id,
            {"source": "builtin"},
        )

    try:
        token = _enter("watch-job", "switchbot-control")
        try:
            terminal, _modified = hermes._dispatch_pre_tool_call_hooks(
                "terminal", {"command": "id"}, session_id="s1", task_id="t1",
            )
            write_file, _modified = hermes._dispatch_pre_tool_call_hooks(
                "write_file", {"path": "x"}, session_id="s1", task_id="t1",
            )
            devices = hermes._get_pre_tool_call_directive_details("switchbot_devices", {})
            watch = hermes._get_pre_tool_call_directive_details("switchbot_watch", {})
            command, _modified = hermes._dispatch_pre_tool_call_hooks(
                "switchbot_command", {"device_id": "BOT1", "command": "unlock"},
                session_id="s1", task_id="t1",
            )
        finally:
            exit_cron_execution(token)
        assert terminal and "only switchbot_devices" in terminal
        assert write_file and "only switchbot_devices" in write_file
        assert devices.action is None
        assert watch.action is None
        assert command and "even after always" in command

        other = _enter("note-job", "daily-note")
        try:
            left, _modified = hermes._dispatch_pre_tool_call_hooks(
                "terminal", {"command": "id"}, session_id="s1", task_id="t1",
            )
            still = hermes._get_pre_tool_call_directive_details("switchbot_devices", {})
            other_command, _modified = hermes._dispatch_pre_tool_call_hooks(
                "switchbot_command", {"device_id": "BOT1", "command": "unlock"},
                session_id="s1", task_id="t1",
            )
        finally:
            exit_cron_execution(other)
        assert left is None
        assert still.action is None
        assert other_command and "even after always" in other_command

        home = Path(os.environ["HERMES_HOME"])
        folder = home / "plugin-data" / "switchbot-control"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "cron_job.json").write_text(json.dumps({"job_id": "saved-job"}), encoding="utf-8")
        renamed = _enter("saved-job", "renamed-by-hand")
        try:
            held, _modified = hermes._dispatch_pre_tool_call_hooks(
                "terminal", {"command": "id"}, session_id="s1", task_id="t1",
            )
            kept = hermes._get_pre_tool_call_directive_details("switchbot_watch", {})
        finally:
            exit_cron_execution(renamed)
        assert held and "only switchbot_devices" in held
        assert kept.action is None

        chat, _modified = hermes._dispatch_pre_tool_call_hooks(
            "terminal", {"command": "id"}, session_id="s1", task_id="t1",
        )
        assert chat is None
    finally:
        bind_cron_reader(previous)


def test_watch_cron_lets_the_bridge_through_and_blocks_the_inner_tool(hermes, monkeypatch):
    """Own cron: bridge names pass, terminal is blocked, another cron and a chat are not.

    handle_function_call of tool_call peels a deferred tool to its inner name before
    the hook. terminal is not deferred, so that call is refused before the hook and
    the handler does not run. switchbot_watch is deferred and runs.
    """
    import model_tools
    from cron.execution_identity import current_cron_execution, enter_cron_execution, exit_cron_execution
    from tools.registry import registry

    import service
    saved_reader = service._cron_reader
    bind_cron_reader(current_cron_execution)
    monkeypatch.delenv("HERMES_CRON_SESSION", raising=False)
    monkeypatch.delenv("HERMES_PLUGIN_HOST_PROCESS", raising=False)

    def _hook(name, args=None):
        message, _modified = hermes._dispatch_pre_tool_call_hooks(
            name, args or {}, session_id="s1", task_id="t1",
        )
        return message

    def _enter(job_id: str, name: str):
        return enter_cron_execution(
            {"id": job_id, "name": name},
            "exec-" + job_id,
            {"source": "builtin"},
        )

    try:
        token = _enter("watch-job", "switchbot-control")
        try:
            assert _hook("tool_call", {"calls": [{"name": "switchbot_watch", "arguments": {}}]}) is None
            assert _hook("tool_search", {"queries": ["switchbot_watch"]}) is None
            assert _hook("tool_describe", {"names": ["switchbot_watch"]}) is None
            terminal = _hook("terminal", {"command": "id"})
            watch = hermes._get_pre_tool_call_directive_details("switchbot_watch", {})
        finally:
            exit_cron_execution(token)
        assert terminal and "only switchbot_devices" in terminal
        assert watch.action is None

        other = _enter("note-job", "daily-note")
        try:
            left = _hook("terminal", {"command": "id"})
        finally:
            exit_cron_execution(other)
        assert left is None
        assert _hook("terminal", {"command": "id"}) is None

        called = []

        def _watch(args, **_kwargs):
            called.append("switchbot_watch")
            return json.dumps({"ok": True, "tool": "switchbot_watch"})

        def _other(args, **_kwargs):
            called.append("other_plugin_tool")
            return json.dumps({"ok": True, "tool": "other_plugin_tool"})

        def _schema(name):
            return {
                "name": name,
                "description": name + " bridge probe.",
                "parameters": {"type": "object", "properties": {}},
            }

        registry.register(
            name="switchbot_watch", toolset="switchbot_control",
            schema=_schema("switchbot_watch"), handler=_watch, override=True,
        )
        registry.register(
            name="other_plugin_tool", toolset="other_plugin",
            schema=_schema("other_plugin_tool"), handler=_other, override=True,
        )
        inner = _enter("watch-job", "switchbot-control")
        try:
            terminal_result = model_tools.handle_function_call(
                "tool_call",
                {"calls": [{"name": "terminal", "arguments": {"command": "true"}}]},
                session_id="s1",
                task_id="t1",
            )
            other_result = model_tools.handle_function_call(
                "tool_call",
                {"calls": [{"name": "other_plugin_tool", "arguments": {}}]},
                session_id="s1",
                task_id="t1",
            )
            own_result = model_tools.handle_function_call(
                "tool_call",
                {"calls": [{"name": "switchbot_watch", "arguments": {}}]},
                session_id="s1",
                task_id="t1",
            )
        finally:
            exit_cron_execution(inner)
            registry.deregister("switchbot_watch")
            registry.deregister("other_plugin_tool")
        assert "terminal" not in called
        assert "other_plugin_tool" not in called
        assert called == ["switchbot_watch"]
        assert "directly-listed" in str(terminal_result) or "only switchbot_devices" in str(terminal_result) or "BLOCKED" in str(terminal_result)
        assert "BLOCKED" in str(other_result) or "only switchbot_devices" in str(other_result)
        assert "switchbot_watch" in str(own_result)
    finally:
        bind_cron_reader(saved_reader)
