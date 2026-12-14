# Overview

Open **Assistant** beside the nova-ve canvas to ask about your lab, investigate live state and draft changes. The assistant sends your question to a model configured by your administrator. A model with tool calling can look up topology, node state, logs and recordings as it answers. It uses your permissions and focuses on the open lab, where it proposes and applies changes.

The Model Context Protocol (MCP) endpoint at `/mcp` gives external clients access to nova-ve tools through personal access tokens. The assistant shares many of the MCP read operations and their permission checks and adds its own planning, approval and teaching tools. An MCP client has its own tool list and token scopes. The two features are enabled independently.

## Choose a mode

| Mode | What it can do |
| --- | --- |
| **Observe** | Read lab data, run allowed read-only and diagnostic console commands when enabled, and draft builds, edits and layouts for you to confirm. |
| **Review** | Do everything in Observe and request node settings, interface, lifecycle, link and teaching changes. Approved requests can type configuration or save it on supported consoles when console access is enabled. |
| **Autonomous** | Apply eligible changes in the open lab within a time, change and console-line budget that you accept for one conversation. Console configuration and saves also require console access and your HTML5 console permission at opt-in and at apply time. |

New labs, node removal, node wipes, actions that connect the lab to external networks, task-list changes and console restores always need approval. A console change that cannot be applied automatically can stay on an approval card. See [Autonomous mode](../user-guides/lab-assistant.md#autonomous-mode) for those cases.

## Work with consoles and tasks

With console access enabled and HTML5 console permission, the assistant can use these console tools in any mode.

- `read_console` reads a redacted screen tail from your own open console, even on a node without a console profile.
- `open_console` opens or reconnects a running node's local built-in text console in the current lab page. It requires console snippets and defaults to the primary console. Select `second` to use a supported secondary console. On a newly attached, blank console it may press Enter up to three times, stopping when a line appears. If the console is already attached, it reads the screen without opening a tab or sending keys.
- `run_console_command` and `run_console_commands` run allowed commands using a supported console profile. They can connect in the background when you have no console open.
- `get_console_profile` shows which commands and console operations a profile supports.
- `probe_console_prompt` observes the device's idle prompt for a snippet draft.

An `open_console` result includes `opened`, `already_open`, the number of Enter `presses`, a `screen` with redacted `text`, `profile` and `note`, and a `reason` when applicable. A 15-second attachment timeout returns `opened: false` with `reason: "not_opened"`. If input checks stop the wake after attachment, the result still has `opened: true` and reports the reason. Precondition failures such as `node_stopped` and `console_in_use` before attachment return tool errors.

The assistant can open a console when it needs a screen or a visible prompt. A text console connected through the built-in relay supports attachment detection, screen reads and wake. While the assistant controls console input, keys you type are ignored. Use **Stop assistant** on the console banner to stop a command run. See [Console access](../user-guides/lab-assistant.md#console-access) and [Console profiles](../reference/console-profiles.md).

When drafting a console snippet for a device in the open lab, the assistant uses `probe_console_prompt` on a running node of that type if it has console access. The probe presses Enter up to three times to observe a repeated idle prompt. On a silent Cisco IOS console, it can first press Ctrl-R once to redraw the current line. At a `--More--` pager, Ctrl-R ends the listing. If the prompt stays hidden, bring the console to a visible idle prompt and retry. The probe suggests a pattern that accepts other hostnames of the same form, and the draft tool checks the pattern against the prompt observed in the same answer.

Use **Tasks** for guided steps, hints and **Check my work**, which runs the author's read-only checks on the device. A practice fault gives you a real configuration problem to diagnose. You can reveal the change or request a restore to its checkpoint. See [Guided tasks](../user-guides/lab-assistant.md#guided-tasks).

## Quick start for administrators

1. Open **System → Settings → MCP & AI Lab Assistant** and turn on **Enable the canvas AI Lab Assistant**.
2. Choose a provider, enter its endpoint and model, and supply an API key if needed.
3. Select **Test connection**. Check the connection result and whether the model accepts tool calls.
4. Set the daily budget and choose the tools, console access and modes your users need. Select **Save MCP & Assistant settings**.
5. If external clients need access, separately enable MCP, set its allowed roles and browser origins, and save. Give clients access through scoped personal access tokens.

See [Setting up](setup.md) for each setting and its default.

## Quick start for lab users

1. Open a lab you can access and select **Assistant**.
2. Check the provider shown in the panel (administrators also see its endpoint and model), then start in **Observe**.
3. Ask a question about the topology or a node. Open a step under **Activity** to see what the assistant looked up.
4. If console access is enabled, open a node console and choose **Ask the assistant about this output**, then send the draft with the console attachment.
5. If you need a change and have Review access, choose **Review**, ask for the change and inspect the card before approving.

See [Using the assistant](../user-guides/lab-assistant.md), [MCP clients and tools](../reference/mcp.md), [Security and privacy](security.md) and [Troubleshooting](troubleshooting.md).
