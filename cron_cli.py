"""Create, list, and remove the watch with the public ``hermes cron`` command.

The private cron module is not imported. Hermes 0.21.6's ``hermes cron create`` has no
per-job toolset flag. The command tool is refused on a cron turn anyway.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

if __package__:
    from .client import ApiError
else:
    from client import ApiError

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CREATED = re.compile(r"Created job: (\S+)")
_JOB_HEAD = re.compile(r"^  (\S+) \[")
_DETAIL = re.compile(r"^    ([A-Za-z][A-Za-z ]*?):\s*(.*)$")


def hermes_binary() -> str:
    override = str(os.environ.get("HERMES_CRON_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("hermes")
    if found:
        return found
    raise ApiError(
        "no_cron",
        "The hermes command was not found, so no cron job was changed.",
        next_step="Install Hermes, then run hermes cron create. No SwitchBot call was made.",
    )


class PublicCron:
    """The same three operations the schedule uses, via a child process."""

    def __init__(self, profile: str = "default", binary: str | None = None) -> None:
        self.profile = profile or "default"
        self.binary = binary or hermes_binary()

    def _argv(self, *parts: str) -> list[str]:
        cmd = [self.binary]
        if self.profile and self.profile != "default":
            cmd.extend(["-p", self.profile])
        cmd.extend(parts)
        return cmd

    def _run(self, *parts: str) -> str:
        try:
            proc = subprocess.run(
                self._argv(*parts),
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except FileNotFoundError as exc:
            raise ApiError(
                "no_cron",
                "The hermes command was not found, so no cron job was changed.",
                next_step="Install Hermes, then run hermes cron create. No SwitchBot call was made.",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ApiError(
                "no_cron",
                "hermes cron did not finish within 60 seconds, so no cron job was changed.",
                next_step="Run hermes cron list and retry. No SwitchBot call was made.",
            ) from exc
        text = _ANSI.sub("", (proc.stdout or "") + "\n" + (proc.stderr or ""))
        if proc.returncode != 0:
            detail = " ".join(text.split())[:240] or f"exit {proc.returncode}"
            raise ApiError(
                "no_cron",
                f"hermes cron failed ({detail}).",
                next_step="No SwitchBot call was made. hermes cron list shows the jobs.",
            )
        return text

    def list_jobs(self, include_disabled: bool = True) -> list[dict]:
        parts = ["cron", "list"]
        if include_disabled:
            parts.append("--all")
        return _parse_list(self._run(*parts))

    def create_job(
        self,
        *,
        prompt: str = "",
        schedule: str,
        name: str,
        deliver: str,
        script: str | None = None,
        no_agent: bool = False,
        enabled_toolsets: list[str] | None = None,
    ) -> dict:
        # enabled_toolsets is accepted so callers share one signature. The CLI cannot set it.
        del enabled_toolsets
        if no_agent:
            script_name = _script_name(script)
            text = self._run(
                "cron", "create", schedule, "--name", name, "--deliver", deliver,
                "--no-agent", "--script", script_name,
            )
        else:
            text = self._run("cron", "create", schedule, prompt, "--name", name, "--deliver", deliver)
        found = _CREATED.search(text)
        if not found:
            raise ApiError(
                "no_cron",
                "hermes cron create did not print a job id, so the watch was not confirmed.",
                next_step="Run hermes cron list. No SwitchBot call was made.",
            )
        job_id = _safe_job_id(found.group(1))
        shown = next((job for job in _parse_list(text) if job.get("id") == job_id), {})
        created = {
            "id": job_id,
            "name": name,
            "schedule_display": shown.get("schedule_display") or schedule,
        }
        if no_agent:
            created["script"] = _script_name(script)
            created["no_agent"] = True
        return created

    def edit_job(
        self,
        job_id: str,
        *,
        schedule: str,
        deliver: str,
        script: str,
        no_agent: bool = False,
    ) -> dict:
        """Switch one job with ``hermes cron edit``. The script name is relative."""
        script_name = _script_name(script)
        parts = [
            "cron", "edit", _safe_job_id(job_id),
            "--schedule", schedule, "--deliver", deliver, "--script", script_name,
        ]
        if no_agent:
            parts.append("--no-agent")
        self._run(*parts)
        edited = {
            "id": _safe_job_id(job_id),
            "schedule_display": schedule,
            "deliver": deliver,
            "script": script_name,
        }
        if no_agent:
            edited["no_agent"] = True
        return edited

    def remove_job(self, job_id: str) -> None:
        self._run("cron", "remove", _safe_job_id(job_id))


def _script_name(value: str | None) -> str:
    text = str(value or "").strip()
    if (
        not text
        or text.startswith("-")
        or text.startswith(".")
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
    ):
        raise ApiError(
            "no_cron",
            "The watch script name was not a file name under HERMES_HOME/scripts, so hermes cron was not started.",
            next_step="No SwitchBot call was made.",
        )
    return text


def _safe_job_id(value: str) -> str:
    text = str(value or "").strip()
    if not text or text.startswith("-") or any(ch.isspace() for ch in text):
        raise ApiError(
            "no_cron",
            "The cron job id was not usable, so it was not passed to hermes cron.",
            next_step="Run hermes cron list and remove the job by its id. No SwitchBot call was made.",
        )
    return text


def _parse_list(text: str) -> list[dict]:
    if "No scheduled jobs" in text:
        return []
    jobs: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        head = _JOB_HEAD.match(line)
        if head:
            if current is not None:
                jobs.append(current)
            current = {"id": head.group(1), "name": "", "schedule_display": ""}
            continue
        if current is None:
            continue
        detail = _DETAIL.match(line)
        if not detail:
            continue
        label, value = detail.group(1), detail.group(2).strip()
        if label == "Name":
            current["name"] = value
        elif label == "Schedule":
            current["schedule_display"] = value
    if current is not None:
        jobs.append(current)
    return jobs
