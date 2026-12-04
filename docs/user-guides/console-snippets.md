# Console snippets

A **console snippet** runs a reviewed set of commands on a running node's built-in text console and saves the output of chosen steps as text files — for example the running configuration — without recording the whole session and without any agent inside the node.

In the lab, a snippet uses **your own open console** and reserves its input until the run finishes. See the [Console snippets reference](../reference/snippets/index.md) for YAML fields, complete examples, capture behavior, and API routes.

## What a run needs

The server checks each requirement before it sends anything. [Image filters](#image-matching) control how snippets are grouped.

| Requirement | Where it is set |
|---|---|
| Console snippets are enabled on the instance. They are on by default; `NOVA_VE_CONSOLE_SNIPPETS_ENABLED=false` switches them off for the whole instance. | Backend environment |
| The definition is written for that console (primary or secondary). | Snippet definition |
| The node is running and has a text (telnet) console of that kind. | Node |
| The built-in console is open in your browser. The run uses exactly that session — not another window's. | Lab canvas |
| Your account may use the built-in (HTML5) console. A user without that access cannot discover, preview or start snippets. | Users |
| The console sits at an **idle prompt** with nothing typed. | You |

## Browse and edit in the lab

Open **Snippets** in the lab toolbar. **Matches images in this lab** lists each definition that matches at least one node image. **Other snippets** lists the remaining definitions. Select a snippet and a running node with the required text console, then choose **Open console and preview**. When a matching node is available, it is selected first.

Administrators can use **New snippet** or **Edit** here to open the YAML editor without leaving the lab. Saving refreshes the list and its image groups. Built-in definitions are read-only. Use **Library → Snippets** to import, export or delete definitions.

## Running a snippet

1. Open the node's console and bring it to the prompt the snippet expects. For the shipped Cisco profile that is the privileged EXEC prompt (`hostname#`).
2. Press **Run snippet** in the console's toolbar (tabbed and floating consoles both have it). You can also choose **Run snippet** from the running node's canvas context menu.
3. Choose a snippet. If it has variables, fill them in; declared defaults are prefilled and each field explains what it accepts.
4. Check the exact commands the run will send, shown under **Commands**, then press **Run snippet** to start.

While the run is going:

- The runner reserves input on the built-in console. Keystrokes typed there or in another built-in window for the same console are dropped, and that window cannot start a competing run. Direct external-console clients can still compete for the device console.
- Nothing is sent on trust. Before every command — after a wait, before a restore — the run checks again that the console sits quietly at the expected prompt; if the device has moved on by itself (a mode change, a pager, a login prompt), the run stops without sending.
- A `wait` step lasts its whole duration even if the console prints meanwhile; only cancelling, losing the console or the run's time limit end it early.
- The panel shows which step is running and lets you **cancel**. Closing the panel does not cancel; the toolbar button shows the run and reopens it.
- A whole-session recording, if you started one, keeps recording normally.

When it ends you can download each captured file or open the run in the lab's history. A failed or cancelled run keeps the captures that had already completed and marks the one that did not.

## Image matching

Define image filters in a snippet's `images` list. Each filter matches the whole image name, ignoring case. Prefix a regular expression with `regex:/` and end it with `/`, for example `'regex:/csr[0-9]+.*/'`. Existing glob filters such as `csr1000v*` also work. Omit `images` to match any image. A regex can repeat individual characters or character classes up to twice per alternative, with up to eight alternative paths. Lookarounds and backreferences are unsupported.

On a node's console, snippets for that console role are grouped by whether their filters match the node's image. If you choose a snippet from **Other snippets**, the picker shows an image mismatch hint and waits for the command preview before enabling Run. Verify those commands before running it. Runs on a non-matching image are marked in history and the activity log.

After an upgrade, old template snippet allowlists have no effect. Definition files and run history carry over.

## Why a run is refused

Nothing is sent to the console in any of these cases.

| Message | What to do |
|---|---|
| The console is not at an idle command prompt | Press Enter at the console, or finish the command line you started, so the prompt shows on its own. A run never presses Enter for you: that could submit a half-typed command. |
| Privileged EXEC (enable) access is required | Enter enable mode on the console. |
| The console is at a login prompt | Sign in on the console. |
| The console is paging output (`--More--`) | Press `q` or Space at the console. |
| Another snippet is already running on this console | Wait for it to finish or cancel it. Each user runs one snippet at a time. |
| The console session changed | The console was reloaded or reopened. Refresh and start again. |
| The snippet definition changed | Refresh the preview and start again. |
| The node was stopped or restarted | Start it and run the snippet again. |
| The built-in console is no longer attached | Open the console and run the snippet from it. |

## Why a run fails

A failure is always explicit, and only a fully captured response is ever saved.

| Reason | Meaning |
|---|---|
| Command error | The device answered a step with an error line. The message quotes it. |
| Incomplete capture | The response had no output to save or stopped before the snippet’s expected final line. |
| Command echo missing | The definition requires a recognizable echo of the command before saving its output. |
| Unexpected paging | Output paged although the snippet expected one continuous response. |
| Login required / privilege required | The console dropped to a login or non-privileged prompt during the run. |
| Timeout | A step or the whole run took longer than the snippet's limits. A prompt only counts after a full quiet interval, and that interval has to fit inside the step's time. |
| Output limit | A step produced more output than the snippet allows. |
| Console disconnected | The console session closed during the run. |
| Console stopped accepting input | The device stopped reading its console; the run gives up on the write rather than hanging. |
| Cancelled | You cancelled it. |
| Interrupted | The backend restarted while it was running. |

After the main steps succeed, the runner attempts the definition’s restore commands. The run panel lists settings it could not restore. See [Restores and cancellation](../reference/snippets/execution.md#restores-and-cancellation).

## Run history

Completed runs are kept with the lab and listed in one **Snippet runs** view, reachable from:

- **Snippets → Run history** in the lab toolbar, with node, snippet and status filters;
- a node's context menu (**Snippet runs**) — that node's runs;
- **Lab Management** and **Running Nodes** — a Snippets button per row.

Each run shows the node name as it was, who ran it, when, its status and, for a failure, the reason. It keeps the **rendered plan** (what the run intended) apart from the **sent steps** (what actually reached the console), the values you entered, and every completed capture with a plain-text view and a download. Each step's state is one of:

| State | Meaning |
|---|---|
| **Sent** | The console confirmed the command with a validated prompt. |
| **Failed** | The step ran but failed (an error line, a timeout, paging…). |
| **Unconfirmed** | The command left for the console, but the run ended — cancelled, disconnected or interrupted by a restart — before the console confirmed it. Check the device if it matters. |
| **Not sent** | The run stopped before reaching this step. |
| **Skipped** | A conditional step that did not apply (the console was not in that mode). |

The record is written before every command leaves and again once it is confirmed, so after a restart nothing is shown as sent that was only dispatched.

- **Who sees a run:** the user who ran it, the lab's owner and administrators. Everyone else does not see it at all.
- **Deleting:** any finished run you can see can be deleted; a running one must be cancelled first.
- **Retention:** runs live beside the lab's recordings and follow the same setting — `NOVA_VE_RECORDINGS_RETENTION_DAYS` expires old runs too; zero (the default) keeps them until they are deleted by hand.
- **Lab changes:** runs move with a lab that is renamed or moved. A different lab that later reuses the file name does not inherit them. Deleting a lab leaves its recordings and runs on disk, exactly as it leaves recordings, until the folder itself is removed.
- **Definitions:** editing or deleting a snippet definition never changes past runs.

## Snippet definitions

Administrators manage definitions under **Library → Snippets**. Shipped definitions are read-only; you can view and export them, and create your own. Custom definitions can be created, edited, imported from and exported to YAML, and deleted. A definition that fails validation stays unavailable — the page says why — and never affects other definitions.

<a id="rules"></a>

Start with a complete [example definition](../reference/snippets/examples.md), then use the [YAML reference](../reference/snippets/definition.md) to adjust the image filters, console role, prompt, variables, and captures for your device. Review the rendered commands in the lab before running the snippet.

<a id="verified-profile"></a>

For the shipped Cisco CSR 1000V recipes, see the [IOS-XE example and built-in notes](../reference/snippets/examples.md#ios-xe-capture-one-interfaces-configuration).

For prompt and output problems, see [Execution and capture](../reference/snippets/execution.md). Treat definitions, run history, and capture files as configuration data that can contain secrets.

## What is logged

Runs appear in the [activity log](../operations/activity-log.md) as *snippet started*, *finished*, *cancelled* and *deleted*, plus definition changes. Entries carry metadata only — the snippet, its revision, the node, the status, counts and any image mismatch. Commands, entered values and captured output are never written to the activity log or the backend log.
