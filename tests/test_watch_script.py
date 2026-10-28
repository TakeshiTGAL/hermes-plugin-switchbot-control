"""Script stdout is empty when nothing changed, and present when there is news.

The scheduled script does not share the scheduler's cron identity.
watch_stdout still fetches. A chat watch does not advance the cron files.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import service
from test_plugin import TOKEN, Router, deps


def _meter(tmp_path, temperature: float):
    router = Router()
    router.add("/METER1/status", 200, {
        "statusCode": 100,
        "message": "success",
        "body": {"deviceId": "METER1", "deviceType": "Meter", "temperature": temperature, "humidity": 40},
    })
    router.add("/v1.1/devices", 200, {
        "statusCode": 100,
        "message": "success",
        "body": {
            "deviceList": [{"deviceId": "METER1", "deviceType": "Meter"}],
            "infraredRemoteList": [],
        },
    })
    return deps(tmp_path, router, temperature_high_c=20.0)


def test_watch_stdout_prints_a_new_alert_and_is_empty_when_quiet(tmp_path):
    plugin = _meter(tmp_path, 25.0)
    text = service.watch_stdout(plugin)
    assert "temperature is 25.0, at or above 20.0" in text
    assert TOKEN not in text
    assert service.watch_stdout(plugin) == ""
    chat = json.loads(service.watch(plugin, {}, advance=False))
    assert chat["notify"] is False
    assert (tmp_path / "watch.json").is_file()


def test_watch_stdout_reports_a_stopped_server(tmp_path):
    def down(method, url, headers, body, timeout, read_limit):
        raise OSError("down")

    plugin = deps(tmp_path, down)
    text = service.watch_stdout(plugin)
    assert "did not finish" in text
    assert TOKEN not in text


def test_schedule_again_edits_the_existing_job_and_unschedule_removes_the_script(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    seen = {}

    class Jobs:
        def list_jobs(self, include_disabled=True):
            return [{"id": "old-model", "name": "switchbot-control"}]

        def create_job(self, **kwargs):
            raise AssertionError(kwargs)

        def edit_job(self, job_id, **kwargs):
            seen["id"] = job_id
            seen.update(kwargs)
            return {"id": job_id, "schedule_display": kwargs["schedule"]}

        def remove_job(self, job_id):
            seen["removed"] = job_id

    out = json.loads(service.schedule(deps(tmp_path, cron_module=Jobs()), "*/5 * * * *", "local"))
    assert out["ok"] is True
    assert "0 tokens" in out["message"]
    assert seen["id"] == "old-model"
    assert seen["no_agent"] is True
    assert seen["script"] == service.SCRIPT_NAME
    script = home / "scripts" / service.SCRIPT_NAME
    body = script.read_text(encoding="utf-8")
    assert "watch_stdout" in body
    assert "build_profile_secret_scope" in body
    assert "os.environ.pop" in body
    assert "SWITCHBOT_API_BASE" in body
    assert "cron.jobs" not in body
    assert "no_agent" not in body
    assert "[SILENT]" not in body
    gone = json.loads(service.unschedule(deps(tmp_path, cron_module=Jobs())))
    assert gone["ok"] is True
    assert seen["removed"] == "old-model"
    assert not script.exists()


def test_loopback_base_is_the_only_override():
    import client

    assert client.request_base("") == client.HOST
    assert client.request_base("https://evil.example/v1.1") == client.HOST
    assert client.request_base("http://user:pass@127.0.0.1:9") == client.HOST
    assert client.request_base("http://127.0.0.1.evil.example:9") == client.HOST
    assert client.request_base("http://127.0.0.1:9") == "http://127.0.0.1:9"


def test_request_base_reads_the_bound_profile_scope():
    scope = pytest.importorskip("agent.secret_scope")
    import client

    token = scope.set_secret_scope({"SWITCHBOT_API_BASE": "http://127.0.0.1:9"})
    try:
        assert client.request_base() == "http://127.0.0.1:9"
    finally:
        scope.reset_secret_scope(token)
    token = scope.set_secret_scope({"SWITCHBOT_API_BASE": "https://evil.example/v1.1"})
    try:
        assert client.request_base() == client.HOST
    finally:
        scope.reset_secret_scope(token)


def _python_with_hermes() -> str | None:
    done = subprocess.run(
        [sys.executable, "-c", "import hermes_constants"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if done.returncode == 0:
        return sys.executable
    return None


def test_script_stdout_is_empty_or_the_watch_text(tmp_path):
    python = _python_with_hermes()
    if python is None:
        pytest.skip("this interpreter cannot import hermes_constants")
    home = tmp_path / "home"
    plugin = home / "plugins" / "switchbot-control"
    plugin.mkdir(parents=True)
    (home / ".env").write_text(
        "SWITCHBOT_TOKEN=scope-token\nSWITCHBOT_SECRET=scope-secret\nCANARY_ENV=canary-value\n",
        encoding="utf-8",
    )
    (plugin / "service.py").write_text(
        "import os\n"
        "def watch_stdout():\n"
        "    from agent.secret_scope import get_secret\n"
        "    if os.environ.get('CANARY_ENV'):\n"
        "        return 'env-leak'\n"
        "    if get_secret('CANARY_ENV', ''):\n"
        "        return 'scope-leak'\n"
        "    if not get_secret('SWITCHBOT_TOKEN', ''):\n"
        "        return 'token-missing'\n"
        "    return ''\n",
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CANARY_ENV"] = "canary-value"
    old = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = str(home)
    try:
        assert service.write_watch_script() is None
    finally:
        if old is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old
    script = home / "scripts" / service.SCRIPT_NAME
    quiet = subprocess.run([python, str(script)], capture_output=True, text=True, env=env, timeout=30)
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout == ""
    (plugin / "service.py").write_text("def watch_stdout():\n    return 'hello meter'\n", encoding="utf-8")
    loud = subprocess.run([python, str(script)], capture_output=True, text=True, env=env, timeout=30)
    assert loud.returncode == 0, loud.stderr
    assert loud.stdout == "hello meter\n"
    (plugin / "service.py").unlink()
    missing = subprocess.run([python, str(script)], capture_output=True, text=True, env=env, timeout=30)
    assert missing.returncode != 0
    assert missing.stdout == ""


def test_default_home_schedule_lists_a_no_agent_job_and_unschedule_removes_it(tmp_path, monkeypatch):
    user = tmp_path / "user"
    home = user / ".hermes"
    data = home / "plugin-data" / "switchbot-control"
    data.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("HERMES_HOME", str(home))
    hermes = Path(sys.executable).parent / "hermes"
    if not hermes.is_file():
        pytest.skip("hermes is not next to this interpreter")
    monkeypatch.setenv("HERMES_CRON_BIN", str(hermes))
    plugin = deps(data)
    out = json.loads(service.schedule(plugin, "*/5 * * * *", "local"))
    assert out["ok"] is True, out
    script = home / "scripts" / service.SCRIPT_NAME
    assert script.is_file()
    env = os.environ.copy()
    listed = subprocess.run(
        [str(hermes), "cron", "list"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    assert listed.returncode == 0, listed.stderr
    shown = listed.stdout + listed.stderr
    assert "switchbot-control" in shown
    assert "no-agent" in shown
    gone = json.loads(service.unschedule(plugin))
    assert gone["ok"] is True, gone
    assert not script.exists()
    after = subprocess.run(
        [str(hermes), "cron", "list"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    assert after.returncode == 0, after.stderr
    quiet = after.stdout + after.stderr
    assert "switchbot-control" not in quiet
    assert "No scheduled jobs" in quiet


def test_failed_cron_keeps_stderr_and_unschedule_removes_the_script(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    fake = tmp_path / "fake-cron"
    fake.write_text("#!/bin/sh\necho cron-broke-stderr >&2\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("HERMES_CRON_BIN", str(fake))
    plugin = deps(tmp_path / "data")
    out = json.loads(service.schedule(plugin, "*/5 * * * *", "local"))
    assert out["ok"] is False
    assert "TypeError" not in out["message"]
    assert "cron-broke-stderr" in out["message"]
    script = home / "scripts" / service.SCRIPT_NAME
    assert script.is_file()
    gone = json.loads(service.unschedule(plugin))
    assert gone["ok"] is False
    assert "TypeError" not in gone["message"]
    assert "cron-broke-stderr" in gone["message"]
    assert "The watch script was removed." in gone["message"]
    assert "The cron job was not removed." in gone["next_step"]
    assert not script.exists()


def test_leftover_model_turn_blocks_other_tools(tmp_path, monkeypatch):
    home = tmp_path / "home"
    folder = home / "plugin-data" / "switchbot-control"
    folder.mkdir(parents=True)
    (folder / "cron_job.json").write_text(json.dumps({"job_id": "saved-job"}), encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))

    class Mark:
        def __init__(self, job_id, job_name):
            self.job_id = job_id
            self.job_name = job_name

    previous = service._cron_reader
    try:
        service.bind_cron_reader(lambda: Mark("watch-job", "switchbot-control"))
        blocked = service.on_pre_tool_call("terminal", {"command": "id"})
        assert blocked["action"] == "block"
        assert "only switchbot_devices" in blocked["message"]
        assert service.on_pre_tool_call("switchbot_watch", {}) is None
        assert service.on_pre_tool_call("switchbot_devices", {}) is None
        assert service.on_pre_tool_call("tool_search", {}) is None
        assert service.on_pre_tool_call("tool_describe", {}) is None
        assert service.on_pre_tool_call("tool_call", {}) is None
        command = service.on_pre_tool_call(
            "switchbot_command", {"device_id": "BOT1", "command": "turnOn"},
        )
        assert command["action"] == "block"
        assert "even after always" in command["message"]
        service.bind_cron_reader(lambda: Mark("saved-job", "renamed-by-hand"))
        renamed = service.on_pre_tool_call("terminal", {"command": "id"})
        assert renamed["action"] == "block"
        service.bind_cron_reader(lambda: Mark("note-job", "daily-note"))
        assert service.on_pre_tool_call("terminal", {"command": "id"}) is None
        service.bind_cron_reader(lambda: None)
        assert service.on_pre_tool_call("terminal", {"command": "id"}) is None
    finally:
        service.bind_cron_reader(previous)
