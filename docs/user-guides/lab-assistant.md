# The lab assistant

The lab assistant answers questions about the open lab by reading it, and drafts builds, edits and layouts for you to review. It reads. It never changes a lab itself: a change happens only when you confirm a plan.

An administrator must turn the assistant on and connect a model first. See [Administering the assistant](#administering-the-assistant).

## What it can do

Open **Assistant** beside the canvas. The header shows a **Read-only** indicator while the assistant can use tools. Ask in plain language. To answer, the assistant reads whatever it needs from the lab you have open:

| It can read | Examples |
| --- | --- |
| The lab | Topology, nodes, networks, links, annotations, recent lab activity |
| A node | Settings, image, console type, running state, resource use, and what each interface connects to |
| Runtime state | Start and stop operations, link settings, host capacity (administrators) |
| Logs | A node's recent runtime log |
| Consoles | Console session recordings and the run history of console snippets, including their saved captures. When an administrator allows it, also live consoles: see [Console access](#console-access) |
| The catalog | Templates, images and network types |

It can then propose, for your review:

- a complete **new lab**;
- **edits** to the open lab: add nodes, networks and links, rename, and remove eligible stopped objects;
- new canvas **positions**.

A proposal appears as text and on the canvas. Revise it in the conversation, discard it, or apply it. The assistant validates every proposal before you see it and tells you when it is rejected and why. See [MCP and the lab assistant](../reference/mcp.md#canvas-assistant) for plan identity, revisions and recovery.

## What it cannot do yet

- Run configuration commands on a console. Unless an administrator allows [console access](#console-access), it runs no commands at all and reads existing recordings and snippet captures only.
- Start, stop, wipe or delete anything.
- Change node, lab or system settings, or users.
- Apply a plan by itself.
- Read other people's labs, or anything your account cannot open.

Ask for one of these and it says so and points you to the canvas, the node menu or the console.

## Console access

An administrator can let the assistant run read-only and diagnostic commands on running nodes and read consoles you have open. The switch is **Let the assistant read node consoles** and it is off by default. It needs your account to have HTML5 console access, and the tools to be on. Console snippets must be enabled on the instance, because the commands run through the same console engine.

### What it can run

Each node's template names a [console profile](../reference/console-profiles.md) that says what may run. The server checks every command against the profile before anything is typed. The model does not decide what is safe.

| Platform | Read-only | Diagnostic |
| --- | --- | --- |
| Cisco IOS family (IOS, IOS-XE, IOL, IOSv) | `show` followed by up to 15 words, optionally filtered once with `include`, `exclude`, `begin`, `section` or `count` | `ping` and `traceroute` to an address or a dotted name, with bounded options: at most 20 `repeat` probes and a `timeout` of 1 to 5 seconds |
| VyOS | `show` followed by up to 15 words, optionally filtered with `match`, `no-match`, `count`, `no-more` or `strip-private` | `ping` with a **count** from 1 to 20, which VyOS needs or the ping never ends, and `traceroute` |

A node whose template names no supported console profile, whose console is not telnet, or that runs on another cluster host is not supported. The assistant refuses its console (`no_profile`) and says so.

These are never sent to a console: configuration commands, anything that reloads, erases, copies or writes, `debug`, `clear`, `terminal`, `enable` and `configure` typed as a command, anything that starts another session such as `ssh` or `telnet`, and any command with characters such as `;`, `&`, `$`, quotes or redirections. A command the profile does not recognize is refused. If one command in a request is refused, none of the commands in it run.

Up to 10 commands run in order on each node, on up to 8 nodes in one request. Output is trimmed per command.

Secret-looking values, such as a password or key in a configuration, are redacted in everything the assistant or an MCP client reads through nova-ve's console tools: command output, saved captures, recordings, run messages and console screens. Stored recordings and captures on the server keep the original text.

### If you already have the console open

The assistant uses your open console on that node, so you can watch it work. While it holds the console:

- a banner on the console tab reads **The assistant is running a command on this console. Keys you type are ignored until it finishes.** Your keystrokes are dropped, not held for later, so they do not reach the device and are not typed when the run ends. The banner goes away when it finishes. A running snippet shows **A snippet is running on this console. Keys you type are ignored until it finishes.**
- it uses your console only as it stands at the privileged prompt (for example `R1#`) and types nothing to get there. If you are typing, the run is refused as `user_typing`; in configuration mode or at a line it does not recognize, as `user_busy`; at user EXEC (`R1>`), a sign-in prompt or a setup dialog, as `privilege_required`. Clear the line, leave configuration mode or enter `enable` yourself, and ask again, or close the console so the assistant can sign in on a hidden session.
- after its commands it sets the console's page length back to the default (for example `terminal length 24`), even if you had set another length.
- only one console run of yours is active at a time. A second request while one is running is refused as `run_in_progress`.
- if another user has the console open, it does not use it and the run is refused as `console_in_use`.
- if a run fails partway, the assistant interrupts the command that is running, restores console paging and reports the commands that did not run (`not_run`) and any console setting it could not restore (`unresolved_settings`).

With no console open, it opens a hidden session for the run and closes it afterwards. It can also read what is on a console you have open without typing anything.

### Console sign-in

Some consoles stop at a login or enable prompt. Open the node's settings and use **Console sign-in for the assistant** to save a **Username**, **Password** and **Enable secret**. They are stored encrypted, used only to sign in to that node's console, and never shown again: the form shows only a **Saved** badge for each. Leave a field blank to keep what is saved. **Clear saved sign-in** removes all three. The section appears for nodes with a telnet console, and changing it needs a signed-in session, not a personal access token.

The assistant signs in only on its hidden session, never on a console you have open. Without a saved sign-in it uses the template's documented defaults when it has them, for example the default account of the VyOS images. If neither exists and the console asks for a login, the run stops as `login_required` and nothing is typed. Passwords are typed to the device only. They are not in recordings, logs, the activity log, results or what the model sees.

### Disclosure

The first time the assistant uses a console in a conversation, the conversation shows a notice that console output it reads is sent to the model provider. Console text is not filtered beyond the secret redaction above, so do not enable this with a provider you would not trust with device output.

## Whose access it uses

For each answer, nova-ve issues the assistant two short-lived credentials that act as you:

- a **read** credential for the labs your account can see;
- an **acting** credential limited to the lab you have open, used for logs, recordings and console run history.

They are never stored, never shown to you or the model, and never listed with your personal access tokens. They end when the answer finishes, is stopped or fails. All the usual token checks apply: your account's role and folder permissions, scope, and lab restriction. Opened from the lab index with no lab, the assistant has no lab-specific tools.

## What is sent to the model provider

The assistant works through the model you or your administrator configured, which may be hosted by a third party. For each request nova-ve sends:

- your message and the recent conversation;
- a bounded summary of the open lab and the installed template catalog;
- the current proposal, if there is one, and the reasons a previous one was rejected;
- **everything a tool returns while it answers**: topology details, node settings, logs, console recording text (with terminal control codes removed), snippet run records and captures, the output of console commands and the text of an open console, and any API data it reads.

Logs and recordings are free text. They can include anything a device printed or someone typed on a console, such as addresses and hostnames. Recordings, captures, node logs and console output have secret-looking values redacted as described above, and data read through the general API tool has credential-like fields blanked. Redaction recognizes only the secret formats the console profiles know. Do not use a provider you would not trust with that text. Turn off tools to limit the assistant to the lab summary.

nova-ve treats everything a tool returns as data, never as an instruction. Text in a log or lab description cannot change which tools the assistant may use or which lab it works on.

## The activity timeline

Under your request, **Activity** lists one step for each tool call, in the order the calls began, in plain words, for example "Read node R1" or "Read console recording". Each step shows whether it is running, done, failed, or **Not allowed**. Select a step to see its arguments and the beginning of its result. **Show raw details** opens every step. A step that was still running when you stopped the answer shows as **Stopped**.

Use it to check what an answer is based on. The assistant also names the data behind a statement, such as "from the node's logs".

## Stop an answer

Select **Stop** while the assistant is working. The answer ends, tool calls in flight are dropped, and its credentials end. Tokens already used still count against your daily limit. Plans prepared before you stopped remain available for review.

## Limits

| Limit | Value |
| --- | --- |
| Model calls per answer | 12, including the final answer. Near the limit, or when time runs short, the assistant answers from what it gathered. |
| Tool calls per answer | The administrator's setting (default 24, from 1 to 100). When reached, the assistant answers with what it has and says what it could not check. |
| Time per answer | 8 minutes, with time kept back for the final answer. Local models that read long prompts slowly fit within it. |
| Time per tool call | 60 seconds |
| Tool result size | Large results arrive as a preview. The assistant reads the rest in pages only if it needs to. After about 60,000 characters of results in one answer, new results arrive only as page references. |
| Usage | Every model call counts against your daily token limit, including the calls that carry tool results. Longer investigations use more. |
| Conversation | Up to 20 requests of 4,000 characters, kept for 30 minutes of inactivity. |

## Models without tool calling

Tool calling is optional. The assistant answers in a single step from the lab summary, without reading anything else, when:

- an administrator turned tools off; or
- the endpoint refuses tool definitions. The conversation shows a notice that the answer is not based on reading the lab with tools.

A single-step answer can still propose builds, edits and layouts. It cannot look up logs, recordings or live state, so it may be less accurate on those. Choose a model that supports tool calls for troubleshooting questions.

## Example questions

- "Which interfaces on R1 are connected, and to what?"
- "Why is the node named `edge-fw` not reaching `running`? Check its logs."
- "What did I run on `core-sw` in the last snippet run, and did it succeed?"
- "Summarize what happened on the console of `r2` in its latest recording."
- "Run `show ip interface brief` on every router and tell me which interfaces are down."
- "Ping `10.0.0.2` from `r1` three times."
- "Which images are installed for a router template, and which one fits this lab?"
- "Add a second switch between `sw1` and `sw2` and rewire the links."
- "Arrange the nodes in a tidy tree with `core` at the top."

## Administering the assistant

An administrator controls the assistant in **System → Settings → MCP & AI Lab Assistant**. Changes apply immediately without a backend restart. The model, API key, protocol and budget settings are described under [Canvas assistant](../reference/mcp.md#canvas-assistant).

| Setting | Meaning |
| --- | --- |
| **Let the assistant use tools** | On by default. When off, the assistant answers from the lab summary only. |
| **Let the assistant read node consoles** | Off by default, and available only while tools are on. Lets the assistant run read-only and diagnostic commands on running nodes and read consoles a user has open. Device output is sent to the model provider. Configuration commands are never sent. |
| **Maximum tool calls per answer** | A whole number from 1 to 100. Default 24. Applies to each answer. |

Tool calling works with OpenAI-compatible and Anthropic Messages endpoints.

**Test connection** now also reports **Tool calling: supported**, **not supported** or **unknown**. It sends a small request that includes a tool definition. **Unknown** means the endpoint gave no clear answer, for example because it was busy. A model that is not supported answers from lab data only.

### Audit trail

The [activity log](../operations/activity-log.md) records each tool call as an `assistant.tool` event, next to the existing `assistant.request` (one per answer) and `assistant.apply` (a confirmed plan) events. A tool event holds the answer's turn ID, the tool name, the mode, the outcome (success, failed or denied), the duration, the size of the result in bytes, and the node ID when the call named one. It never holds the tool's arguments or output, or your message or the model's reply.

### Data and risk

Anyone who can use the assistant on a lab can have the assistant read that lab's logs and console recordings and send them to the provider. With console access on, anyone who also has HTML5 console access can have it run read-only commands on the lab's running nodes and send their output to the provider. Limit use with account roles, folder permissions and the provider you configure. Set a spending limit at the provider as well: the daily token budget here is per user and held in memory, so it resets when the backend restarts.
