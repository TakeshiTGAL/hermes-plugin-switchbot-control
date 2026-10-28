"""SwitchBot OpenAPI tools for Hermes. This does not use Home Assistant or BLE."""

import asyncio
import os


def register(ctx) -> None:
    if __package__:
        from .service import (
            COMMAND_TOOLSET,
            DEFAULT_SCHEDULE,
            TOOLSET,
            bind_cron_reader,
            bind_deps_getter,
            command,
            command_available,
            remember_profile_name,
            deps_from_config,
            devices,
            on_pre_tool_call,
            schedule,
            slash_schedule_args,
            unschedule,
            watch,
        )
    else:
        from service import (
            COMMAND_TOOLSET,
            DEFAULT_SCHEDULE,
            TOOLSET,
            bind_cron_reader,
            bind_deps_getter,
            command,
            command_available,
            remember_profile_name,
            deps_from_config,
            devices,
            on_pre_tool_call,
            schedule,
            slash_schedule_args,
            unschedule,
            watch,
        )

    try:
        reported = ctx.profile_name
    except Exception:
        reported = None
    remember_profile_name(reported)

    def _deps():
        from agent.secret_scope import get_secret

        return deps_from_config(
            ctx.get_config,
            token=get_secret("SWITCHBOT_TOKEN") or "",
            secret=get_secret("SWITCHBOT_SECRET") or "",
        )

    def _devices(args, **_kwargs):
        return devices(_deps(), args or {})

    def _command(args, **kwargs):
        return command(_deps(), args or {}, **kwargs)

    def _watch(args, **_kwargs):
        if __package__:
            from . import service as svc
        else:
            import service as svc
        if os.environ.get("HERMES_PLUGIN_HOST_PROCESS") == "1":
            return watch(_deps(), args or {}, advance=False)
        mark = svc.cron_mark()
        if mark == "unknown":
            return svc.fail(
                "cron_mark",
                "This process cannot see Hermes's cron mark. "
                "This check cannot watch devices in this shape. "
                "This check did not report the devices as unchanged and did not update the cron watch.",
                "The cron watch needs Hermes to say whether this turn is cron. "
                "A slash or CLI watch can still read without updating the cron files.",
                notify=True,
            )
        return watch(_deps(), args or {}, advance=mark == "cron")

    ctx.register_tool(
        name="switchbot_devices",
        toolset=TOOLSET,
        schema={
            "name": "switchbot_devices",
            "description": (
                "SwitchBot account: list devices and their status. "
                "Pass device_id to also read that device's status. "
                "An empty status body is not reported as a device state. Does not send a command. "
                "List the home devices and infrared remotes. A meter is the room temperature sensor."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {
                        "type": "string",
                        "description": "Optional. Omit it to list the account. A status read uses an id from that list, for example BOT1.",
                    },
                },
            },
        },
        handler=_devices,
        emoji="🏠",
    )
    try:
        from tools.registry import no_cache_check_fn

        command_check = no_cache_check_fn(command_available)
    except Exception:
        command_check = command_available
    ctx.register_tool(
        name="switchbot_command",
        toolset=COMMAND_TOOLSET,
        check_fn=command_check,
        schema={
            "name": "switchbot_command",
            "description": (
                "SwitchBot: send one command to a named device. "
                "Send one whitelisted SwitchBot command. Hermes shows one pre_tool_call line and asks before the POST. "
                "In an interactive chat, always applies only to this same device id, command, and parameter. "
                "The device name and the device type are not part of that key. "
                "lock, unlock, and deadbolt, and lock, keypad, garage, or door device types, "
                "are refused unless safety_devices is enabled, and then ask every time. "
                "Hermes yolo and approvals off skip that prompt only when a person can answer. "
                "Cron, hermes -q, webhook, and a plugins.isolation host process refuse the command, even after always. "
                "The API accepted the command only when the response is HTTP 200, statusCode 100, and message success. "
                "That does not mean the device was observed to move. "
                "Control a smart home device: turn a light or a plug on or off, turn an air conditioner off, or open the curtains. "
                "The words on and つけて are turnOn. off and 消して are turnOff. 開けて is refused; a curtain uses turnOn to open."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string", "description": "Device id from switchbot_devices, for example BOT1."},
                    "command": {
                        "type": "string",
                        "description": "turnOn, turnOff, or press. on and つけて mean turnOn. off and 消して mean turnOff.",
                    },
                    "parameter": {
                        "type": "string",
                        "description": (
                            "default, or a Curtain or Curtain3 position from 0,ff,0 through 0,ff,100, with mode 0, 1, or ff. "
                            "0 is open and 100 is closed (0=開、100=閉). "
                            "Sent only when the device type is Curtain or Curtain3. "
                            "Blind Tilt's up;60 and Roller Shade's 0 through 100 are refused. setAll, or a channel."
                        ),
                    },
                },
                "required": ["device_id", "command"],
            },
        },
        handler=_command,
        emoji="⏻",
    )
    ctx.register_tool(
        name="switchbot_watch",
        toolset=TOOLSET,
        schema={
            "name": "switchbot_watch",
            "description": (
                "SwitchBot: tell when a meter, contact, or plug changes. "
                "Reports a temperature, humidity, or plug-weight threshold only when config sets one, "
                "and reports contact openState or the plain Plug power field only after it changes. "
                "It does not report Plug Mini on or off. Does not send a command. Takes no arguments. "
                "A chat, slash, or CLI check does not update the cron watch. Only a cron turn writes watch.json and watch_fail.json. "
                "This watch notices meters, contact sensors, and plugs."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
        handler=_watch,
        emoji="👀",
    )

    slash_slot = {"sem": None}

    def _slash_sync(raw_args: str) -> str:
        parts = (raw_args or "").split()
        cmd = parts[0] if parts else "devices"
        if cmd == "devices":
            return _devices({})
        if cmd == "watch":
            return watch(_deps(), {}, advance=False)
        if cmd == "schedule":
            when, deliver = slash_schedule_args(parts)
            return schedule(_deps(), when, deliver)
        if cmd == "unschedule":
            return unschedule(_deps())
        return (
            "Usage: /switchbot-control devices | watch | "
            "schedule <deliver> [schedule] | unschedule. "
            "Put the delivery target first, as in schedule telegram every 10m. "
            "This slash command does not send a device command. "
            "Ask with the switchbot_command tool, which asks for approval."
        )

    async def _slash(raw_args: str) -> str:
        # One slash at a time, so a slow call does not fill the shared default executor.
        sem = slash_slot["sem"]
        if sem is None:
            sem = asyncio.Semaphore(1)
            slash_slot["sem"] = sem
        async with sem:
            return await asyncio.to_thread(_slash_sync, raw_args)

    ctx.register_command(
        "switchbot-control",
        handler=_slash,
        description="List SwitchBot devices or schedule a watch. Commands ask for approval.",
    )

    def _setup(parser) -> None:
        subs = parser.add_subparsers(dest="switchbot_command")
        subs.add_parser("devices", help="List devices and infrared remotes. Does not send a command.")
        subs.add_parser("watch", help="Compare meters, contacts, and plugs. Does not send a command.")
        scheduled = subs.add_parser(
            "schedule",
            help="Create a cron job with hermes cron create. Its prompt calls switchbot_watch, or finds it with tool_search and calls it through tool_call. A cron turn cannot send a command, even after always.",
        )
        scheduled.add_argument("--deliver", default="", help="telegram, discord, slack, local, or platform:chat_id. Required.")
        scheduled.add_argument("--schedule", default=DEFAULT_SCHEDULE, help="No faster than the daily cap allows.")
        kept = "Remove the cron job. Keeps usage.json, watch.json, and watch_fail.json."
        subs.add_parser("unschedule", help=kept, description=kept)

    def _cli(args) -> None:
        cmd = getattr(args, "switchbot_command", None) or "devices"
        deps = _deps()
        if cmd == "watch":
            print(watch(deps, {}, advance=False))
        elif cmd == "schedule":
            print(schedule(deps, args.schedule, args.deliver))
        elif cmd == "unschedule":
            print(unschedule(deps))
        else:
            print(devices(deps, {}))

    ctx.register_cli_command(
        name="switchbot-control",
        help="List SwitchBot devices and schedule a watch.",
        setup_fn=_setup,
        handler_fn=_cli,
        description="Read the SwitchBot OpenAPI. Commands stay on the tool, which asks for approval.",
    )
    try:
        from pathlib import Path
        ctx.register_skill(
            "switchbot-devices",
            Path(__file__).resolve().parent / "skills" / "switchbot-devices" / "SKILL.md",
            description=(
                "SwitchBot devices, meters, and commands. "
                "Before web_search, use tool_search in English to find the SwitchBot tools and tool_call to run them."
            ),
        )
    except Exception:
        import logging
        logging.getLogger(__name__).warning("switchbot skill was not registered", exc_info=True)

    bind_deps_getter(_deps)
    # Hermes before 0.21.6 has no public cron mark. Commands then rely on the session flags.
    bind_cron_reader(getattr(ctx, "current_cron_execution", None))
    ctx.register_hook("pre_tool_call", on_pre_tool_call)


__all__ = ["register"]
