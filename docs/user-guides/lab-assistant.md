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
| Consoles | Console session recordings and the run history of console snippets, including their saved captures |
| The catalog | Templates, images and network types |

It can then propose, for your review:

- a complete **new lab**;
- **edits** to the open lab: add nodes, networks and links, rename, and remove eligible stopped objects;
- new canvas **positions**.

A proposal appears as text and on the canvas. Revise it in the conversation, discard it, or apply it. The assistant validates every proposal before you see it and tells you when it is rejected and why. See [MCP and the lab assistant](../reference/mcp.md#canvas-assistant) for plan identity, revisions and recovery.

## What it cannot do yet

- Run commands on a console, including read-only commands. It reads existing recordings and snippet captures only.
- Start, stop, wipe or delete anything.
- Change node, lab or system settings, or users.
- Apply a plan by itself.
- Read other people's labs, or anything your account cannot open.

Ask for one of these and it says so and points you to the canvas, the node menu or the console.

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
- **everything a tool returns while it answers**: topology details, node settings, logs, console recording text (with terminal control codes removed), snippet run records and captures, and any API data it reads.

Logs and recordings are free text. They can include anything a device printed or someone typed on a console, such as addresses, hostnames or credentials. Data read through the general API tool has credential-like fields blanked, but text inside a log, recording or capture is not filtered. Do not use a provider you would not trust with that text. Turn off tools to limit the assistant to the lab summary.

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
- "Which images are installed for a router template, and which one fits this lab?"
- "Add a second switch between `sw1` and `sw2` and rewire the links."
- "Arrange the nodes in a tidy tree with `core` at the top."

## Administering the assistant

An administrator controls the assistant in **System → Settings → MCP & AI Lab Assistant**. Changes apply immediately without a backend restart. The model, API key, protocol and budget settings are described under [Canvas assistant](../reference/mcp.md#canvas-assistant).

| Setting | Meaning |
| --- | --- |
| **Let the assistant use tools** | On by default. When off, the assistant answers from the lab summary only. |
| **Maximum tool calls per answer** | A whole number from 1 to 100. Default 24. Applies to each answer. |

Tool calling works with OpenAI-compatible and Anthropic Messages endpoints.

**Test connection** now also reports **Tool calling: supported**, **not supported** or **unknown**. It sends a small request that includes a tool definition. **Unknown** means the endpoint gave no clear answer, for example because it was busy. A model that is not supported answers from lab data only.

### Audit trail

The [activity log](../operations/activity-log.md) records each tool call as an `assistant.tool` event, next to the existing `assistant.request` (one per answer) and `assistant.apply` (a confirmed plan) events. A tool event holds the answer's turn ID, the tool name, the mode, the outcome (success, failed or denied), the duration, the size of the result in bytes, and the node ID when the call named one. It never holds the tool's arguments or output, or your message or the model's reply.

### Data and risk

Anyone who can use the assistant on a lab can have the assistant read that lab's logs and console recordings and send them to the provider. Limit use with account roles, folder permissions and the provider you configure. Set a spending limit at the provider as well: the daily token budget here is per user and held in memory, so it resets when the backend restarts.
