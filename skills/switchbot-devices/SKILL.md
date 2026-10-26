---
name: switchbot-devices
description: "SwitchBot devices, meters, and commands. Before web_search, use tool_search in English to find the SwitchBot tools and tool_call to run them."
---

For this kind of request, use tool_search before web_search, then tool_call. Write the tool_search query in English (for example: "SwitchBot devices" or "smart home meter").

- List the devices first. 機器を一覧して → `switchbot_devices` with no arguments. It does not ask for approval and does not send a command. <!-- ja-alias -->
- Turn the light on. 電気をつけて → `switchbot_command` with that device_id and command turnOn. 消して is turnOff. Hermes shows one pre_tool_call line, then one command.
- What is the temperature? 温度は？ → `switchbot_watch` with `{}`, or `switchbot_devices` for one device_id.

The word for open is refused. 開けて is not a command. For a curtain, use turnOn (open) or turnOff (close). A refused call names the next command. Call that once. <!-- ja-alias -->
