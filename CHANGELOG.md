# Changelog

## 0.2.2

schedule writes `HERMES_HOME/scripts/switchbot-control-watch.py` and creates the job with `hermes cron create --no-agent --script` when `HERMES_HOME` is `HOME/.hermes`, the same as when `HERMES_HOME` points somewhere else. unschedule removes that job and that script in both places.

## 0.2.1

Cron failures pass `ApiError` `next_step` as a keyword and keep the cron command's stderr. unschedule still removes the watch script when that command fails, and the message says the job was not removed. The watch script keeps `SWITCHBOT_TOKEN`, `SWITCHBOT_SECRET`, and `SWITCHBOT_API_BASE`, and drops every other profile `.env` key from the process and from the secret scope before it reads the token. A job made by 0.1.x keeps its model turn until the next schedule. On that turn, pre_tool_call allows `switchbot_devices`, `switchbot_watch`, `tool_search`, `tool_describe`, and `tool_call`, and blocks every other tool. A saved job id is included. Another cron job and a chat stay unchanged. `switchbot_command` on a cron turn is still refused before a request, even after always.

## 0.2.0

Each watch run costs 0 tokens. The unmanned run holds no tools. schedule writes `HERMES_HOME/scripts/switchbot-control-watch.py` and creates the job with `hermes cron create --no-agent --script`. An existing model job is switched with `hermes cron edit --script --no-agent`. Empty stdout sends nothing. unschedule removes the job and the script. The watch cron no longer narrows tools in `pre_tool_call`. `switchbot_command` on a cron turn, `hermes -q`, and a webhook is still refused before a request, even after always. Lock and door commands still ask every time. The script reads `SWITCHBOT_TOKEN` and `SWITCHBOT_SECRET` only after it binds the profile secret scope. It does not print those values. A loopback `SWITCHBOT_API_BASE` is read with `get_secret` on each request. Any other value is ignored.

## 0.1.8

On the switchbot-control cron job, pre_tool_call allows switchbot_devices, switchbot_watch, tool_search, tool_describe, and tool_call, and blocks every other tool. Another cron job and a chat stay unchanged. switchbot_command on any cron turn is still refused before a request, even after always. The cron prompt tells the model to call switchbot_watch, and to find it with tool_search and call it through tool_call when it is not in the tool list. It does not contain [SILENT] or "Do not search". switchbot_watch notices meters, contact sensors, and plugs.

## 0.1.7

On the switchbot-control cron job, pre_tool_call blocks every tool except switchbot_devices and switchbot_watch. Another cron job and a chat stay unchanged. switchbot_command on any cron turn is still refused before a request, even after always. Schedule saves the job id from hermes cron create under the profile plugin-data directory, so a renamed job with that id is still that watch. hermes cron create still has no per-job toolset flag, so the job uses the profile cron toolsets.

## 0.1.6

The watch cron prompt tells a quiet tick to reply with `[SILENT]`. Unschedule, when no job is left, says that no cron job was found. After uninstall, `hermes switchbot-control unschedule` is gone with the plugin, and the watch cron stays until `hermes cron remove`. A watch job uses the profile cron toolsets, because hermes cron create has no per-job toolset flag. switchbot_command stays hidden on that turn and cannot send a command, even after always.

## 0.1.5

A cron job, `hermes -q`, and a webhook no longer send a SwitchBot command after always. Hermes applies a stored always before its own unattended denial, so this plugin refuses those turns before the request. Lock and door commands ask every time, so always does not cover the next one. Scheduling uses the `hermes cron` command instead of `cron.jobs`.

## 0.1.4

The manifest lists the pre_tool_call hook that a device command already registers. Hermes shows that one approve line. Listing devices and the watch still return nothing from the hook.

## 0.1.3

The first request is `hermes switchbot-control devices` after install. It lists the account, asks for no approval, and sends no command.

`on` is turnOn, and so are the Japanese aliases つけて and 点灯. `off` is turnOff, and so are 消して and 消灯. The approval and the POST use that whitelist command. 開けて is still refused, and the reply names turnOn. One command is still one approval. <!-- ja-alias -->

A missing token names the install step and says to call `switchbot_devices` with no arguments. No API call is made.

The skill maps these asks, 機器を一覧して, 電気をつけて, and 温度は？ to those tools, and tells tool_search to use English. <!-- ja-alias -->

## 0.1.2

Scheduling to telegram (and the other chat platforms) works again on Hermes main, which no longer lists those names in `_KNOWN_DELIVERY_PLATFORMS` until plugins are discovered. Hermes v0.22.2 was not affected.

With Tool Search left at its default, this plugin's tools are hidden, so the skill no longer sets requires_toolsets and stays in the model's skill list.

A unique command in any letter case, and a position written as 10.0 or fullwidth digits, are accepted. Extra arguments, a missing command, and a position outside the range are refused with a fix and an example, and the caller's value is not copied into the message.

setPosition refuses a first value other than 0, and an empty value gets the usual 0,ff,0 through 0,ff,100 message. The refusal says to send 0, then the mode (0, 1, or ff), then a position from 0 to 100, for example 0,ff,40. Nothing is sent.

The first sentence Tool Search shows now uses the words a person would ask with. A sentence that starts by describing the mechanism is not found, and the model falls through to the built-in web_search.

## 0.1.1

`SWITCHBOT_TOKEN` and `SWITCHBOT_SECRET` were read from `os.environ` on each call. One Hermes process can serve more than one profile, so that read can use another profile's token and secret. Each call now reads them with `agent.secret_scope.get_secret`. An HTTP proxy set in the environment is not used for API requests.

