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
    (plugin / "service.py").write_text("def watch_stdout():\n    return ''\n", encoding="utf-8")
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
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
    quiet = subprocess.run([python, str(script)], capture_output=True, text=True, env=env)
    assert quiet.returncode == 0, quiet.stderr
    assert quiet.stdout == ""
    (plugin / "service.py").write_text("def watch_stdout():\n    return 'hello meter'\n", encoding="utf-8")
    loud = subprocess.run([python, str(script)], capture_output=True, text=True, env=env)
    assert loud.returncode == 0, loud.stderr
    assert loud.stdout == "hello meter\n"
    (plugin / "service.py").unlink()
    missing = subprocess.run([python, str(script)], capture_output=True, text=True, env=env)
    assert missing.returncode != 0
    assert missing.stdout == ""
