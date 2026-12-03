# The lab assistant

The lab assistant answers questions about the open lab by reading it, and drafts builds, edits and layouts for you to review. In **Observe** mode it only reads. In **Review** mode it can also ask to change the lab, start or stop nodes, or remove a node; a change happens only when you approve it. In **Autonomous** mode, which you turn on for one conversation at a time, the changes it asks for are applied without asking, within limits you set: see [Autonomous mode](#autonomous-mode).

An administrator must turn the assistant on and connect a model first. See [Administering the assistant](#administering-the-assistant).

## What it can do

Open **Assistant** beside the canvas. The header shows a mode selector, **Observe | Review**, while the assistant can use tools. When you may use only Observe, it shows a small **Read-only** label instead. Ask in plain language. To answer, the assistant reads whatever it needs from the lab you have open:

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

With [console access](#console-access) on, Review mode can ask you to approve [console configuration and saves](#console-configuration). In an [Autonomous session](#autonomous-mode), the assistant can type configuration and save without asking, within its line budget, if console access is on and you have permission to use HTML5 consoles, both at session start and when the change is made. With console access off, the assistant reads existing recordings and snippet captures.

## What it cannot do

- Change lab or system settings, or users.
- Apply a change by itself, unless you turned on [Autonomous mode](#autonomous-mode) for the conversation. Otherwise every change waits for your approval.
- In Observe mode, start, stop, wipe, remove or change anything.
- Read other people's labs, or anything your account cannot open.

Ask for something it cannot do and it says so and points you to the canvas, the node menu or the console.

The assistant knows which device types have a [console profile](../reference/console-profiles.md), from the node catalog and the profiles the server has loaded. Ask which consoles it can work with and it names those profiles only, and says whether it can run console commands now.

## Review mode

Choose **Review** in the mode selector to let the assistant ask for changes to the open lab. Review shows the hint **Changes need your approval**. The mode applies to each request you send, starting from Observe. The assistant remembers your choice for the rest of the conversation and restores it when you reopen the conversation. Choose **Observe** again to go back to read-only.

In Review mode the assistant never writes. For each change it stores a **request** and shows it as an approval card under the step that made it. Nothing happens until you approve. It can ask to:

| Request | What the card shows |
| --- | --- |
| Change a node's settings: image, CPU, RAM, number of interfaces, console type, icon, start delay | A table of each setting, before and after |
| Change an interface: planned MAC address or port position | The interface and its old and new value |
| Add nodes, networks and links, rename, or remove eligible stopped objects | The usual proposal on the canvas, as in Observe mode |
| Remove a node and its links | The node's facts, the links that go with it, and **Deletes the node's disk state.** |
| Start, stop or wipe nodes | One row per node, from its state to its new state |
| Set a link up or down, or set its delay, jitter, loss or bandwidth | The settings that change, before and after |
| Type configuration lines on a running node's console, or save its configuration | The node, its console profile, every line numbered exactly as it will be typed, whether the configuration is saved afterwards, and how the platform applies lines. See [Console configuration](#console-configuration). |

A running node accepts a change to CPU, RAM or start delay, and it takes effect when the node next restarts. The card says **Restart required** and lists the nodes and settings. Changing a running node's image, number of interfaces or console type is refused: stop the node first. Reducing the number of interfaces below one that is connected, and CPU or RAM above the lab owner's per-node limit, are refused too, with the reason shown to you and the assistant.

### Approve, discard or check again

- **Approve** applies the stored request, once, with your own account and permissions. It applies exactly what the card showed. The assistant cannot change a request after you have seen it.
- **Discard** drops the request. Nothing was changed.
- A request that removes a node or wipes nodes asks a second time, for example **Remove R2 and delete its disk?** Only the second confirmation applies it.
- If the lab changed since the request was made, the card shows **The lab changed since this was proposed** and cannot be approved. Select **Check again**. The card then shows the request against the lab as it is now, and you must approve it again. What counts as a change depends on the request:
  - Node or interface settings, removing a node, link settings and wiping nodes: any new revision of the lab, or a node that was replaced.
  - Starting or stopping nodes: only a node that was replaced or renamed. Other edits to the lab, such as moving nodes, leave the request valid.
- An approval applies only the review you saw. If the request was checked again since, for example in another tab, the approval is refused with **This request changed since you reviewed it**; review it again.
- After you approve, the card shows **Applied**, **Failed** with the reason, or **Expired**, and its buttons go. If another approval of the same request is already running, or a start, stop or wipe is still in progress, the card says **Already being applied** and follows it for up to 3 minutes. After that it shows **Still running** with a **Check again** button. The canvas updates without a reload.
- A request expires 10 minutes after the assistant makes it. A conversation holds at most 8 open requests. Approve or discard some before the assistant asks for more.

The assistant is told how each request ended, so its next answer can build on it. It is told not to claim that a change was made before you approve it.

### When a reply says a request exists

Only an approval card means a change request (or, in Observe mode, a proposal) exists. A model can still write as if one was made. The server therefore adds a line under a reply when the reply mentions requests, proposals or approval and that answer created no request or proposal:

- **No change request was created by this reply.** When requests from earlier answers still wait, it reads **No new change request was created by this reply. N earlier requests still wait for your approval.** The line is a fact about the answer, taken from the server's own records. It appears whenever a reply talks about requests or approval without having created one, so it can also appear on an explanation, a design answer or a status update. The card is the proof: a request that was made has an approval card under its step.
- **This answer names a request ID that is not one of this conversation's requests.** This is a warning. It appears when a reply gives an ID after "plan" or "request" that this conversation never made and that you did not write yourself. Other IDs, such as operation or console run IDs, are not checked. It appears even on an answer that did create a request.

The lines stay with the reply when you reopen the conversation, and the assistant never reads them back as its own words. The check reads English wording about requests and approval; it does not judge a reply that claims an action was done directly, and it can miss other wordings (tracked in #585). Answers that stopped early, and answers from a model without tool calling, get no line.

Your administrator chooses which roles may use Review. If your role may not, the panel shows the **Read-only** label instead of the selector.

### Console configuration

When an administrator turns on [console access](#console-access), Review mode can also ask to configure a running node through its console, or to save its configuration. This needs a node whose template names a [console profile](../reference/console-profiles.md) with configuration rules; the shipped `ios` and `vyos` profiles have them. Your account needs HTML5 console access and must be able to open (and so change) the lab.

- **What is allowed.** The assistant asks for the lines to type in configuration mode, at most 50 per request. It never types the commands that enter or leave configuration mode, commit or save: nova-ve adds them for the platform. Each line is checked against the node's profile when the assistant asks, and again before it is typed. A refused line is reported to the assistant with its number and reason, and nothing is stored or typed. The [configuration lines](../reference/console-profiles.md#configuration-lines) section lists what each shipped profile refuses, for example `end`, `boot`, banners and `line con` on IOS, and anything but `set`, `delete` and `comment` on VyOS.
- **What the card shows.** Every line, numbered, exactly as it will be typed, so you can check each value before you approve. The card warns that approving changes the device's configuration. There is no second confirmation.
- **How lines are applied.** On Cisco IOS each line takes effect as it is typed. If a line fails, the run stops there, the remaining lines are not sent, and the lines already typed stay applied: nothing is rolled back. On VyOS the lines are committed together at the end; if a line or the commit fails, the changes are discarded. With **save**, the configuration is saved afterwards (`write memory` on IOS, `save` on VyOS). A save-only request types nothing else.
- **Which device.** The card shows the device prompt the node's console showed when the assistant asked, taken from your own open console or from the last configuration run, for example `Router#`. Approving types the lines only if the console still shows that device; another device's prompt refuses the run (`wrong_device`) with nothing typed. Before it types a line, the configuration run itself checks that the console is the node's own and not a session opened from it to another device (IOS `show users`, VyOS `tty`); otherwise it is refused (`nested_session`) with nothing typed, and the request stays on the card to approve again once you have left that session. Your open console is also read when the assistant asks and when you approve: a `telnet`, `ssh`, `connect`, `rlogin`, `resume` or `slogin` typed there and not yet left is refused early, as a hint, but the run's own check is the safeguard. When neither your console nor an earlier run shows the prompt, the card warns that the device on this console was not confirmed.
- **While the assistant is still answering.** A console configuration request cannot be approved until the answer that made it has finished (**Wait for the answer to finish**); the request stays on the card.
- **When it is refused.** The node must be running, and the console must be free: a console someone else is using, your own console while you type in it, or a sign-in the node needs and nova-ve has no credentials for refuses the run with nothing typed. The request then stays on the card to approve again. The request is bound to the node and its console profile, and to the exact lines: a node that was replaced or renamed, or a different console profile, makes the card stale. Other edits to the lab do not.
- **What is kept.** After the run the card shows each line's result (`ok`, `error`, `unknown` or `not sent`), the device's answer to it (closed until you open the line), and whether the lines were committed, saved or rolled back. A failed run names the line it stopped at and the reason. From then on nova-ve keeps only each line's first word, with the rest shown as `[redacted]`: in the request and its result, in what the assistant is told, in the conversation (your messages and the assistant's replies where they repeat a line or a value it sets, such as a password or community string, even reworded), and in the activity timeline and its event stream, including anything the assistant writes after the request ended. Addresses, numbers and plain keywords are not removed. The activity timeline never shows the lines, only how many there are. The device's answers are redacted the same way, and the activity log records counts only. This applies once a request is applied, failed, discarded or expired; until then the card shows the lines so that you can review them. The model provider received the lines when the assistant wrote them.

## Autonomous mode

In Autonomous mode the assistant's requests are applied without asking, so a task such as "add a router between R1 and R2 and connect it" can finish without a confirmation per step. It uses exactly the Review mode requests, and each one is applied the way your approval would apply it: once, with your own account and permissions, and with the same checks.

**Turning it on.** Choose **Autonomous** in the mode selector. It appears only when an administrator has turned the mode on for your role and a lab is open. A dialog shows the lab, says that changes are applied without asking and what still asks, and lets you lower the session's length, the number of changes and the number of configuration lines below the administrator's caps. Tick **I understand** to turn it on. Cancel returns to Review.

A session belongs to one conversation and the lab open in it. It is never extended: when it ends, turn it on again for a new session. You can have one session at a time.

**What still asks.** These always stay approval cards, as in Review mode, with the reason on the card:

- removing a node, and wiping nodes, which delete disk state (they still ask a second time);
- anything that connects the lab to a network outside it: a new link to a cloud, NAT, management or physical network, or to a network shared with or joined from another lab; starting a node that is already connected to one; and bringing up the carrier of a link to one. Plain bridges inside the lab do not count;
- creating a new lab;
- console configuration and saves when [console access](#console-access) is off, or when the node's configuration snapshot fails (see below).

The assistant cannot delete or move a lab in any mode.

**Console configuration.** When console access was on as you turned the session on (the dialog says so), the assistant's console configuration requests and saves are typed without asking too, under these rules. A session turned on while console access was off never types console configuration, even if console access is turned on later: the assistant is not offered console configuration requests in it and says that they need Review mode. If an administrator turns console access off during a session, the console run in progress is cancelled before its next line (also when the session ran out of time while it typed), and a change not yet typed stays a card (the budget it reserved is given back); the assistant stops applying changes for the rest of that answer.

- **Line budget.** Each request's lines count against the session's maximum lines before anything is typed, and a save counts as one more line. A request that would exceed it stays a card and ends the session (exhausted). With a maximum of 0 lines, every console configuration request, a save alone included, stays a card.
- **Snapshot first.** Before the first change to a node in a session, the server exports the node's configuration (`show running-config` on Cisco IOS, `show configuration commands` on VyOS) and, where the node's [console profile](../reference/console-profiles.md#snapshots) can, copies the running configuration to a checkpoint file on the device, named `nova-<12 hex digits>.cfg` (in `unix:` on IOS, in `/config` on VyOS). Only after both succeed is the first line typed. If the export or the checkpoint fails, nothing is typed: the request stays a card with the reason "the configuration snapshot of the node could not be taken", and the assistant stops applying changes for the rest of that answer. A node whose console profile declares no snapshot is changed without one, and the summary says so. The snapshot is taken once per node per session.
- **What is kept.** The export is redacted like any console output and kept in the backend's memory only, for the session and at most an hour after it ends. The full configuration exists only in the checkpoint file on the device. Checkpoint files stay on the device after the session; the summary lists them. Wiping an IOS node removes its `unix:` files. A wipe or removal of a node through the assistant (approved by you) drops the node's snapshot, so the summary no longer offers to restore it and the next change takes a new one. A wipe or delete outside the assistant (on the canvas) is not seen: Restore then fails on the device, which no longer has the file (`Could not open file` on IOS, `No such file` on VyOS), and nothing is changed.
- **What the model sees.** The model is told whether a snapshot was taken, and each line's status and the device's (redacted) answer, never the snapshot, a diff, a checkpoint file name or the restore commands.

**The banner.** While a session is active an amber banner stays above the conversation. It shows the time left, the changes and lines used, **Stop**, and **Changes so far**. Steps the server applied read, for example, "Change R1: applied" and carry an **applied automatically** badge.

**Stop.** **Stop** ends the session at once and stops the answer in progress. It also holds a change still being prepared when the session has just run out of time. The banner and **Stop** stay on the panel for as long as your session is active, also in another tab or after you reload the page; **New conversation** is unavailable until you stop it. Nothing the assistant asks for after that is applied; a start or stop of nodes that had already begun finishes, and its outcome is shown. A console run in progress (a snapshot, configuration lines or an export) is cancelled before its next step, and one that was still being prepared (signing in, reaching the prompt) is cancelled before its first line: on VyOS the lines not yet committed are discarded; on IOS the lines already typed stay applied, as for any failed IOS run. Plans that were not applied stay as cards for you to approve or discard.

**Which device.** Before typing, the server checks that the console shows the device it expects: the one your open console on the node shows, else the host name the node showed after the assistant's last configuration run or restore on that node (in any conversation of yours). A run that changes the host name, or a restore that sets it back, updates it. The server forgets it 30 minutes after the last run on the node, or later while an Autonomous session that holds a snapshot of the node is kept; then the card says the device is not confirmed.

**When it ends by itself.** The session ends, and later requests stay cards, when:

| End | Why |
| --- | --- |
| Expired | Its time ran out. |
| Exhausted | Applying one more change would exceed its change budget. |
| Revoked | An administrator turned off the assistant, its tools or Autonomous mode (the session ends at once, like Stop), removed your role from Autonomous mode, your account changed (removed, or outside its validity dates), or the lab at that path was replaced or you lost access to it. |

The assistant then answers from what it has done. A change that the server refused at the last moment, for example because the lab changed or was busy, stays a card and the assistant stops applying changes for the rest of that answer. It also stops when a change does not finish normally (it timed out or failed unexpectedly). A change whose save ended without an answer is shown as **outcome unknown**: it may or may not have been made, so check the lab; applying it again returns its result and never saves it twice. A change that ran and failed, such as a start refused by your quota, is reported and counts against the budget.

**Changes so far.** The summary lists every request of the session with its outcome (applied, being applied, failed, waiting for approval, stale, discarded, expired, or unknown when an apply ended without an answer and may or may not have been saved) and the reason a card waited, and every topology change that was applied with a hint for undoing it, for example "Set ram of R1 back to 1024". It updates while it is open.

Under **Device configuration** it lists each node a console change was made on: whether its snapshot was taken, failed or was not available, the checkpoint file left on the device, whether the configuration was saved to the startup configuration during the session, and the differences between the snapshot and the node's latest export, collapsed until you open them. At the end of each answer the server exports the nodes that answer changed (at most 8, within two minutes) so the differences are current, unless the session was stopped or revoked by then; **Refresh diffs** exports every changed node again. Both exports are redacted, so a change to a password or key alone does not show in the differences. Lines that change on their own, such as IOS's "Last configuration change" timestamp, are left out.

**Restore.** A node with a checkpoint file has **Restore**. It shows a restore request as a card: approving it asks a second time, then the server replaces the node's running configuration with the checkpoint file (`configure replace` on IOS; `load` and `commit` on VyOS) and exports the node again to show what still differs. A restore is never applied automatically and needs Review mode, not Autonomous mode, so it still works after the session ended. It needs the node running and console access on. It saves nothing, so the startup configuration is not touched on either platform, and the card says what that means:

- A reload brings back the node's last saved configuration. If you saved after an earlier restore, that save kept the restored running configuration. The card says when the session saved the node (a save request, or `save` on a change). Otherwise it says "if this session saved".
- A save after the restore saves the restored running configuration. That may differ from the original startup configuration, because the snapshot covers only the running configuration.

The same wording is the `startup_note` field of the restore plan's preview (`preview.diff`), so API clients see it too. Lab changes such as added nodes, links or settings are not reverted: use the hints under **Topology changes**. A restore request is refused when the node was replaced, renamed, or its console profile changed since the snapshot.

**Restarts.** Sessions and snapshots are kept in the backend's memory. A backend restart ends every session: the panel shows that Autonomous mode ended, and nothing more is applied until you turn it on again. The summary and its **Restore** are lost too, but the checkpoint files stay on the devices. To restore one by hand, type on the node's console: `configure replace unix:<file> force` on IOS (it prints `Rollback Done`), or `configure`, `load /config/<file>`, `commit`, `exit` on VyOS. A deployment that runs more than one backend worker is not supported.

## Console access

An administrator can let the assistant run read-only and diagnostic commands on running nodes and read consoles you have open. The switch is **Let the assistant read node consoles** and it is off by default. It needs your account to have HTML5 console access, and the tools to be on. Console snippets must be enabled on the instance, because the commands run through the same console engine.

### What it can run

Running commands requires a template with a [console profile](../reference/console-profiles.md) that says what may run. The server checks every command against the profile before anything is typed. The model does not decide what is safe.

| Platform | Read-only | Diagnostic |
| --- | --- | --- |
| Cisco IOS family (IOS, IOS-XE, IOL, IOSv) | `show` followed by up to 15 words, optionally filtered once with `include`, `exclude`, `begin`, `section` or `count` | `ping` and `traceroute` to an address or a dotted name, with bounded options: at most 20 `repeat` probes and a `timeout` of 1 to 5 seconds |
| VyOS | `show` followed by up to 15 words, optionally filtered with `match`, `no-match`, `count`, `no-more` or `strip-private` | `ping` with a **count** from 1 to 20, which VyOS needs or the ping never ends, and `traceroute` |

Console commands require a local node with a telnet console. A command request on a node without a supported console profile is refused with `no_profile`.

The read-only and diagnostic command tool rejects configuration commands, anything that reloads, erases, copies or writes, `debug`, `clear`, `terminal`, `enable` and `configure` typed as a command, anything that starts another session such as `ssh` or `telnet`, and any command with characters such as `;`, `&`, `$`, quotes or redirections. A command the profile does not recognize is refused. If one command in a request is refused, none of the commands in it run.

Up to 10 commands run in order on each node, on up to 8 nodes in one request. Output is trimmed per command.

Secret-looking values, such as a password or key in a configuration, are redacted in everything the assistant or an MCP client reads through nova-ve's console tools: command output, saved captures, recordings, run messages and console screens. Stored recordings and captures on the server keep the original text.

### If you already have the console open

The assistant uses your open console on that node, so you can watch it work. While it holds the console:

- The banner reads **AI agent is controlling this console. Your keys are ignored until it finishes or you stop it.** An amber ring surrounds the terminal and the dot pulses unless you prefer reduced motion. The relay drops keystrokes while the agent holds the console. When the banner disappears, the relay forwards new keystrokes.
- Choose **Stop assistant** to cancel the run and its assistant request. The button shows **Stopping…** while the assistant interrupts the command, restores console settings, and releases the console. The run owner and administrators can stop it. Stop applies to the run shown when you pressed the button. If the request fails, the banner shows the reason and keyboard focus stays on the button.
- A snippet shows **A snippet is running on this console. Keys you type are ignored until it finishes.** Cancel a snippet from its run panel.
- it uses your console only as it stands at the privileged prompt (for example `R1#`) and types nothing to get there. If you are typing, the run is refused as `user_typing`; in configuration mode or at a line it does not recognize, as `user_busy`; at user EXEC (`R1>`), a sign-in prompt or a setup dialog, as `privilege_required`. Clear the line, leave configuration mode or enter `enable` yourself, and ask again, or close the console so the assistant can sign in on a hidden session.
- after its commands it sets the console's page length back to the default (for example `terminal length 24`), even if you had set another length.
- only one console run of yours is active at a time. A second request while one is running is refused as `run_in_progress`.
- if another user has the console open, it does not use it and the run is refused as `console_in_use`.
- if a run fails partway, the assistant interrupts the command that is running, restores console paging and reports the commands that did not run (`not_run`) and any console setting it could not restore (`unresolved_settings`).

With no console open, a command run opens a hidden session and closes it afterwards.

### Reading a console

The assistant can read the last lines of your own open console on a node with or without a console profile. It uses the existing session without typing or opening a console. If you have no console open on that node, the assistant has no screen to read.

On a node without a profile, the assistant can read the screen and commands are unavailable. The server applies generic secret patterns, the redaction patterns from every shipped profile, and private-key block withholding. Redaction is best effort. Device-specific forms the patterns do not recognize can still appear in output.

### Console sign-in

Some consoles stop at a login or enable prompt. Open the node's settings and use **Console sign-in for the assistant** to save a **Username**, **Password** and **Enable secret**. They are stored encrypted, used only to sign in to that node's console, and never shown again: the form shows only a **Saved** badge for each. Leave a field blank to keep what is saved. **Clear saved sign-in** removes all three. The section appears for nodes with a telnet console, and changing it needs a signed-in session, not a personal access token.

The assistant signs in only on its hidden session, never on a console you have open. Without a saved sign-in it uses the template's documented defaults when it has them, for example the default account of the VyOS images. If neither exists and the console asks for a login, the run stops as `login_required` and nothing is typed. It makes one attempt: if the device rejects it, the run stops as `login_failed` and nothing more is typed. It waits for a device that is slow to ask for the password or to reject it, and sends no wake key into a sign-in it started. Passwords are typed to the device only. They are not in recordings, logs, the activity log, results or what the model sees.

### Disclosure

The first time the assistant uses a console in a conversation (or you send **Ask about this output**, which sends the screen of your console), the conversation shows a notice that console output it reads is sent to the model provider. Console text is not filtered beyond the secret redaction above, so do not enable this with a provider you would not trust with device output.

## Guided tasks

A lab can carry a list of tasks: exercises with steps for a student to work through. When a lab has tasks (or you may write them), the assistant panel shows a **Tasks** tab beside the conversation.

### Step status comes from the devices

Each step has a status chip with an icon and words: **Done**, **Not done**, **Could not check** (with the reason) or **Not checked**. A step's status is set in one place only: the server's own check of the devices. Nothing you type, no button on the page and nothing the assistant says can mark a step done. If the assistant tells you a step is done, look at the chip: only a check changes it.

### Check my work

**Check my work** types the step's check commands on the lab's nodes, as you, and tests the output against the patterns its author wrote. The step is **Done** when every check passes, **Not done** when a check ran and failed, and **Could not check** when a check could not run. Open **Why: what the devices showed** under the step to see the output the verdict is based on (secrets are removed, and long output is cut to about 600 characters around the first match).

- Checks run only read-only commands such as `show ip ospf neighbor`. A command that configures, saves or pings, or that uses a character the console profile rejects, is refused when tasks are saved and again every time a check runs. Whether a pipe such as `| include` is accepted depends on the node's console profile; a pipe the profile does not allow is refused.
- A check needs the assistant and **Let the assistant read node consoles** to be on, a running node with a supported console, and a console that is free: if you have the node's console open and are typing, or someone else is using it, the check reports **busy**. The reasons you can see are: node not running, no supported console, console access turned off, command not read-only, busy, took too long, console needs a saved sign-in, console inside a session to another device, console not available, or output cut off (the command output was cut off, so a pattern that must not appear cannot be confirmed).
- A step without checks has no **Check my work**: only its author can confirm it.
- The assistant can run the same check for you in the conversation (the tool `check_my_work`), and it can read the task list and your progress (`get_tasks`). It never sees the hints or the checks, but the evidence of a check it runs includes the command that was typed and the matching device output.

Your progress is yours: it is stored on the server per user and per lab, readable only by the service, and starts again if the lab at that path is replaced. A verdict holds only for the checks it was reached with: when an author changes a step's checks, the step reads as not checked until you check it again. If a command's output was cut off and a pattern must not appear, the check reports **output cut off** instead of passing. **Clear my progress** removes it.

### Hints

Each step can offer three hints: a **Nudge**, the **Command** to use, and the full **Solution**. An authored hint is shown exactly as written. The solution asks "Show the full solution?" first. If the author wrote no hint at a level, the button asks the assistant instead: it answers in the conversation at that level (a nudge names no commands and no values, a command hint names the command family, a solution gives the steps). The server reads the step itself, so the request carries only which step and which level. The hints you used are recorded in your progress; the answer never changes a status. A hint always runs in Observe mode, even in a conversation with Autonomous mode on: it can read, never change anything.

### Writing tasks

If you are an administrator or have the editor role, **Edit tasks** opens a form (no JSON): a title and instructions for each task; for each step its text, optional checks and the three hints. A check is a node, a read-only command, one to eight patterns (regular expressions that must appear or must not appear in the output) and whether **all** or **any** of the patterns must agree. Limits: 50 tasks per lab, 20 steps per task, 8 checks per step, 8 patterns per check. The server checks that a pattern compiles as a Python regular expression (so `(?i)` and `(?P<name>…)` work) and does not nest repetitions such as `(a+)+`; the form leaves that to the server and shows where it refused, for example "Task 1, step 2, check 1, pattern 1". Being the lab's owner does not give editing rights: someone who clones a lab owns the copy, and must not read its answers. **Save tasks** sends the list with the revision you opened; if the lab changed meanwhile nothing is saved and you are asked to reload.

In Review mode you can ask the assistant to draft tasks (`propose_tasks`). It shows an approval card with the task list before and after; approving saves it as the form does. The new list replaces the tasks shown, so the card shows what would be removed. Task entries from another format are never removed; the editor says how many are kept but not shown. In Autonomous mode the assistant can read tasks and check your work, and can propose a task list, but a task list always stays an approval card (reason: a new task list is never applied automatically).

### Practice faults

In Review mode, with console access on, you can ask the assistant for a troubleshooting exercise: "Break something on R1 for me to fix." It asks for a **practice fault** (the tool `inject_fault`): configuration lines that break something on one running node, a short title that names the symptom, and one to four checks that pass once the fault is fixed.

- **The card hides the answer.** The approval card reads "Inject a practice fault on R1: <title>". The lines are hidden behind **Show the change (spoils the exercise)**; your approval still covers exactly those lines. The lines follow the same rules as any console configuration request, and lines that look like credentials are refused. The filter is best effort, not a guarantee: it refuses a line the console would redact, and a line with a word that is a credential keyword of the IOS or VyOS console profiles or a possible abbreviation of one: any word of two letters or more that begins a keyword (for example `pass`, `comm`, `md5`, `key-string`, `auth`, `priv`, `pres`, `preshared-k`, `private-ke`, `ca` for `cak`, `area-passw`, `dom` for `domain-password`), and any one-letter word that is a keyword's first letter (`p X`, `k X`, `standby 1 a X`). Every word counts, the first one too; a leading `set`, `delete` or `no` (even repeated) does not. SNMP host, user and community lines are refused however abbreviated (`snmp-server h 10.0.0.9 X`). A few whole words that begin a keyword are allowed where their context shows what they are, so common exercises stay possible: `area` followed by an area id (digits, or a dotted quad such as `0.0.0.1`), `domain` followed by `name`, `lookup` or `list`, and `to`. So `network 10.0.12.0 0.0.0.255 area 1`, `set protocols ospf area 1 network …`, `ip domain name lab.test` and `description uplink to R2` are allowed; abbreviations such as `ar`, `are` and `dom`, and `area` followed by anything else, are still refused. The rule is deliberately wide and also refuses harmless lines, among them `set community 65000:100`, `match community 10`, `key chain K1`, `ip ospf authentication null`, `ip ospf authentication message-digest`, `ntp server …` (`server` begins `server-key`) and VyOS `… rule 10 set metric 50` (a `set` inside the line begins `set-key`). PIN keywords (`user-pin`, `admin-pin`, `so-pin`, `pin`) are refused too. Known limit: an IS-IS area password that looks like an area id (`area-password` typed as `area 1234`) is not recognised. A credential written in a form it does not recognise could still pass; the fault's record, which holds its lines, is readable only by the service and shown only to the account that made the fault, the lab's owner and administrators, who can read the device's configuration anyway. The checks follow the rules of task checks (read-only commands only).
- **A checkpoint comes first.** Before a fault is typed, the server saves the node's configuration to a checkpoint file on the device, in Review mode as well as Autonomous mode. When the node's console cannot save one, or saving fails, nothing is typed and the request is refused with `snapshot_required`; you can approve it again once the console is free.
- **Autonomous mode** types a fault without asking, like other console configuration, within the session's line budget. The node's session snapshot is taken first as for any console change, then the fault's own checkpoint. While a fault is active and not revealed, the change summary hides that node's differences ("Hidden: a practice fault is active on this node. Reveal or restore it to see the changes."); they show again once you reveal or restore it.
- **A fault that stopped partway.** If the run fails after it typed some of the lines, the fault is still recorded, marked **Only partly typed**. Reveal shows each line and whether it reached the device (or says this is not known), and Restore works as for a whole fault. When nothing was typed, nothing is recorded: a run that failed before its first line leaves the request waiting, so you can approve it again; a run that was still ending when the wait ran out is marked failed, so ask for the fault again. On VyOS, whose lines are committed together, a failed run's lines are discarded, so it is recorded only if its commit went through. A lab holds at most 50 faults still on its devices; a new one is refused with `too_many_faults` until you restore some.
- **The fault becomes a task.** While it is on the device, the fault is listed in the **Tasks** tab as "Practice fault: <title>", with one step. **Check my work** runs the fault's checks; the step is **Done** once they pass. It has no hints.
- **Faults list.** Under the tasks, **Practice faults** lists each fault with its node, who made it and its state: **On the device**, **Revealed**, **Restored** or **Gone** (the lab was replaced, or the node removed or replaced). **Reveal…** asks first, because it gives the exercise away, then shows the lines the fault typed. **Restore…** prepares a restore of the node to the checkpoint taken right before the fault; it appears as an approval card and needs your second confirmation. A restore replaces the running configuration, so changes made on the device since the fault are undone too; nothing is saved to the startup configuration, and the card says that a reload brings back anything saved there after the checkpoint and that a save after the restore saves the restored running configuration.
- **It lasts.** The server keeps a record of each fault next to the lab, readable only by the service. Reveal, restore and the task work after the conversation is gone and after a backend restart. A fault is visible to the account that made it, administrators, and the owner of the lab it was put on; anyone else does not see it. If another lab later takes its place at the same path, that lab's owner does not see the earlier lab's faults.
- **Moved with the lab, deleted with the lab.** Moving or renaming a lab takes its faults, and your task progress, with it; a fault or progress change made while the lab moves follows it. Deleting a lab deletes its faults and everyone's task progress for it (its console recordings are kept). A move onto a path that still holds another lab's assistant data (left there by hand, for example) is refused only when the moving lab has assistant data of its own; otherwise the moving lab takes the folder over, and the records left there, which name another lab, read as gone. A fault or progress file the server cannot parse is never overwritten: it is renamed to `<name>.unreadable-<time>` beside it, with a line in the server log, and a new one is started; a file it cannot open at all is left alone and the change is refused. While a set-aside fault file lies beside the lab's fault store, the Autonomous change summary hides every node's differences (its records may be active faults on any node). An administrator removes that file, or merges the records it holds back into `faults.json`, to show them again.
- **Not copied with the lab.** A copy (clone) of a lab starts without its faults: a fault and its record stay with the lab it was put on. A copy's nodes are new nodes, so a fault typed on the original does not reach them.
- **Checkpoint files stay on the device.** The checkpoint a fault is restored from is a file on the node (the same kind of file as an Autonomous mode snapshot). Restoring or revealing the fault does not delete it; it stays on the device until the node is wiped. A restore puts the node back to that checkpoint, so it also undoes any later fault on the same node, and any Autonomous mode session restore does the same for faults put on after its snapshot: those faults are marked **Restored** too (`restored_reason: superseded_by_restore`). A fault put on before the checkpoint stays as it was.
- **A wipe ends the fault.** Wiping a node through the assistant (an approved `wipe_nodes` request), or removing it, resets its configuration (for a wipe of several nodes, only those the wipe reports as wiped), fault included, and deletes the checkpoint file: the fault becomes **Gone**, leaves the tasks, and can no longer be restored (there is nothing left to restore). Reveal still shows what it was. A wipe from the node menu, outside the assistant, is not seen: the fault stays listed as on the device, its check reads the wiped device, and a restore fails on the device without changing anything (the checkpoint file no longer exists).
- **The assistant cannot reveal it.** The assistant has no tool to list or reveal faults, and is told never to reveal what a fault changed. Its task list shows a fault only by its title. If it checks the fault's task for you (`check_my_work`), the result it reads includes each check's command and an excerpt of the device output, as for any task; that can hint at what is wrong, but it never includes the fault's lines.

## Asking about output and recordings

You can point the assistant at something you are looking at, instead of copying it into the message.

- **Ask about this output.** Each built-in console tab (the primary console, not the second one) has an **Ask the assistant about this output** button. It opens the assistant with the request "Explain this output." and a chip, for example "Console: R1". The chip names the console; it is not the text. When you send, the server reads the screen of your own open console on that node (the last lines, with secret-looking values redacted, up to 4000 characters) and gives it to the model as data. The browser never sends screen text. Remove the chip to ask without it.
- **Needs the tools and the console tools.** The button, and **Summarize with the assistant** for tools, is disabled, with the reason shown beside it, while an administrator has the assistant's tools or console tools off (the server refuses with `403 tools_disabled` or `403 console_disabled` too, so nothing reaches the provider). If you have no console open on that node, the assistant says so. An open console on a node without a profile uses best-effort generic redaction.
- **Summarize a recording.** In the recordings list, select a recording and choose **Summarize with the assistant**. The chip names the recording. The server checks you may view it (administrators and the lab's owner see every recording, other users only their own; anything else is "not found"), and the assistant reads it with its recording tool, which is redacted and paged.
- **Always observe.** A question about a screen or a recording runs in Observe mode whatever mode the panel shows, with no change tools and no Autonomous grant, like a hint.
- **Drafts.** Under an answer about an attachment, **Draft a snippet** asks for a console snippet (always in Observe mode, because `draft_snippet` is an observe tool, so it never starts an Autonomous turn), and, if you may edit the lab's tasks (administrator or editor), **Draft lab tasks from this** switches to Review mode and asks for tasks as a request you approve (see Writing tasks above).
- **Snippet drafts save nothing.** The `draft_snippet` tool, available in every mode, checks a snippet definition (YAML) with the snippet parser and shows it as a card. It saves nothing and runs nothing. An administrator sees **Save as snippet**, which sends the YAML to the snippet library on click, like the library page does (if a custom snippet with the same id exists, the card first warns "This replaces custom snippet <id>" and asks you to click again; built-in ones are refused). The card then shows the server's message, created or replaced. Everyone else sees **Copy YAML**; saving snippets needs an administrator.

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
- **everything a tool returns while it answers**: topology details, node settings, logs, console recording text (with terminal control codes removed), snippet run records and captures, the output of console commands and the text of an open console, and any API data it reads. When you use **Ask about this output**, the server also sends the redacted screen of your console, and for a recording the recording's title, node and times.

Logs and recordings are free text. They can include anything a device printed or someone typed on a console, such as addresses and hostnames. Recordings, captures, node logs and console output have secret-looking values redacted as described above, and data read through the general API tool has credential-like fields blanked. Redaction recognizes only the secret formats covered by the generic and profile patterns. Do not use a provider you would not trust with that text. Turn off tools to limit the assistant to the lab summary.

nova-ve treats everything a tool returns as data, never as an instruction. Text in a log or lab description cannot change which tools the assistant may use or which lab it works on.

## The activity timeline

Under your request, **Activity** lists one step for each tool call, in the order the calls began, in plain words, for example "Read node R1" or "Read console recording". Each step shows whether it is running, done, failed, or **Not allowed**. In Review mode, a step that asked for a change reads, for example, "Change R1: awaiting approval" and carries its approval card. Select a step to see its arguments and the beginning of its result. **Show raw details** opens every step. A step that was still running when you stopped the answer shows as **Stopped**.

Use it to check what an answer is based on. The assistant also names the data behind a statement, such as "from the node's logs".

## Stop an answer

Select **Stop** while the assistant is working. The answer ends, tool calls in flight are dropped, and its credentials end. Tokens already used still count against your daily limit. Plans and requests prepared before you stopped remain available for review.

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

The assistant answers in a single step from the lab summary when tools are off or the provider rejects the first request that includes tools. On a refusal, nova-ve checks with a separate request that includes a single tool. If that separate request is refused too and the answer without tools succeeds, nova-ve remembers the rejection for about an hour. The assistant panel shows this banner for the current settings.

> This provider rejected tool calls, so the assistant answers without tools and cannot inspect or change the lab right now. If you need tool calling, an administrator can choose a provider and model that support it in System → Settings → MCP & AI Lab Assistant.

If that separate request accepts tools and the answer without tools succeeds, the panel shows this notice for that answer. The next question tries tools again.

> The assistant could not use tools for this answer and replied without them. If it keeps happening, start a new conversation.

If that separate request goes unanswered and the answer without tools succeeds, the panel shows this notice. The next question tries tools again.

> The assistant could not use tools for this answer and replied without them. Try again. If it keeps happening, check that your provider supports tool calling.

The next question also tries tools again if the fallback failed, the remembered rejection expired, or an administrator saved or tested settings under **MCP & AI Lab Assistant**. The panel clears the confirmed banner as soon as it shows a tool step, or when it next reads a status that no longer reports the rejection (when a question ends or the panel opens).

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
- In Review mode: "Give R1 2 GB of memory and four interfaces."
- In Review mode: "Start R1 and R2." or "Add 80 ms of delay to the link between R1 and R2."
- With tasks: "Check step 2 of the OSPF task." or, in Review mode, "Draft three tasks that walk through bringing up OSPF between R1 and R2."

## Administering the assistant

An administrator controls the assistant in **System → Settings → MCP & AI Lab Assistant**. Changes apply immediately without a backend restart. The model, API key, protocol and budget settings are described under [Canvas assistant](../reference/mcp.md#canvas-assistant).

| Setting | Meaning |
| --- | --- |
| **Let the assistant use tools** | On by default. When off, the assistant answers from the lab summary only. If the model you chose refuses tool calls, users see a banner telling them so and that an administrator can choose a model that supports tool calling. Saving or testing the settings clears the banner and tries tools again. |
| **Let the assistant read node consoles** | Off by default, and available only while tools are on. Lets the assistant run read-only and diagnostic commands on running nodes and read consoles a user has open. Device output is sent to the model provider. Also enables [console configuration](#console-configuration) in Review and [Autonomous mode](#autonomous-mode). |
| **Review mode roles** | Which roles (`admin`, `editor`, `user`) may use Review mode: roles that may let the assistant request changes for approval. All three by default. A role that is not ticked sees Observe only, and a request in Review mode from it is refused. |
| **Autonomous mode** | Off by default. Lets users turn on [Autonomous mode](#autonomous-mode) for a conversation. Needs tools on. Turning it off, or turning off the assistant or its tools, ends every active session at once and stops its answer in progress, like Stop. |
| **Autonomous mode roles** | Which roles may use Autonomous mode. `admin` only by default. A role must also be a Review mode role. Removing a role ends its users' sessions at their next change. |
| **Autonomous session limits** | The longest session, from 5 to 60 minutes (default 30); the most changes per session, from 1 to 50 (default 20); and the most console configuration lines per session, from 0 to 1000 (default 200; console configuration can be applied automatically if **Let the assistant read node consoles** is on both at session start and when the change is made, and the user may use HTML5 consoles). Users may choose lower values. |
| **Maximum tool calls per answer** | A whole number from 1 to 100. Default 24. Applies to each answer. |

Tool calling works with OpenAI-compatible and Anthropic Messages endpoints.

**Test connection** now also reports **Tool calling: supported**, **not supported** or **unknown**. It sends a small request that includes a tool definition. **Unknown** means the endpoint gave no clear answer, for example because it was busy. A model that is not supported answers from lab data only.

### Audit trail

The [activity log](../operations/activity-log.md) records each tool call as an `assistant.tool` event, next to the existing `assistant.request` (one per answer) and `assistant.apply` (a confirmed plan) events. When the assistant stores a plan or a request for approval, an `assistant.plan` event records its kind, the lab and the plan ID. An `assistant.apply` event records the plan's kind, the outcome, whether it was a Review mode request, and that you confirmed it (`approval`). The change itself is also recorded by the usual event for it, as you: node and interface settings as a `lab.edit` event, which records only counts (nodes, fields and interfaces changed, nodes that need a restart) and never the values; starting, stopping, wiping or deleting a node by its node event; and link settings as a `link.control` event. A tool event holds the answer's turn ID, the tool name, the mode, the outcome (success, failed or denied), the duration, the size of the result in bytes, and the node ID when the call named one. It never holds the tool's arguments or output, or your message or the model's reply.

Autonomous mode adds `assistant.autonomy.grant` (a session turned on, or refused with the reason: its ID, the conversation, the lab ID, its length and budgets), `assistant.autonomy.end` (once per session: how it ended, why, the changes and lines used and its length; a session that a backend restart ends has no end event) and `assistant.autonomy.fallback` (a request that stayed a card: the session, the plan, its kind and the reason). Each change the server applied is an `assistant.apply` event with `approval` set to `autonomy_grant` and the session's `grant_id`, next to the change's own event as you. Each node snapshot is an `assistant.snapshot` event (the session, the node, `taken`, `none` or `failed` with the reason, the size of the export in characters, whether a checkpoint file was written, and the run ID), next to the console's own `console.snapshot` event (each export for the differences writes one too); `assistant.autonomy.end` also counts the nodes snapshotted. A restore is an `assistant.apply` event of kind `console_restore` with `approval` set to `plan_confirmed`, next to a `console.config` event with `operation: restore`. These events hold IDs and counts only, never configuration text, differences or file names.

Practice faults add `assistant.fault_inject` (the fault ID, the lab ID, the node ID, the number of lines, the plan ID and whether it is partial), `assistant.fault_reveal` (the fault, lab and node IDs and the number of lines) and `assistant.fault_restore` (the fault, lab and node IDs and the restore plan's ID, with the outcome; a fault found gone is recorded with the reason `fault_gone`). The fault's checkpoint is a `console.snapshot` event, and a restore an `assistant.apply` event of kind `console_restore`. None of them holds the fault's lines, its checks or the checkpoint file's name.

### Task routes

These routes work on a lab's tasks. They are session-only: they refuse API tokens, because a check types into your consoles and progress is personal. They need access to the lab; changing tasks and reading hints and patterns needs the administrator or editor role.

| Route | What it does |
| --- | --- |
| `GET /api/labs/{lab}/tasks` | The tasks with every hint removed and `hints_available` for each step. Each check shows only its node, command and match rule: its patterns could give the answer away. `?include_hints=1` (editors only) adds the hints and the patterns. `unsupported` counts entries in another format, which are kept but not listed. |
| `PUT /api/labs/{lab}/tasks` | Replaces the tasks that have this format with `{tasks, revision}`; entries in another format (for example from an imported lab) are kept untouched. Refused with `412 stale` when the lab changed since that revision. The reasons for a refused list are `invalid_tasks`, `unknown_node`, `bad_pattern`, `too_many`, `command_not_read_only` and `no_profile`, each with the field `path`. |
| `POST /api/labs/{lab}/tasks/{task}/steps/{step}/check` | Runs the step's checks (needs the assistant and its console setting: `404 assistant_disabled` when the assistant is off, `403 console_disabled` when its console tools are). Answers `done`, `not_done` or `error` with a reason and the evidence. `409 no_checks` for a step without checks. |
| `POST /api/labs/{lab}/tasks/{task}/steps/{step}/hint` | Serves `{level}` of `nudge`, `command` or `solution` (the solution needs `confirm: true`, a real boolean). `404 no_hint` when the author wrote none. |
| `GET /api/labs/{lab}/tasks/progress` | The caller's own progress. |
| `POST /api/labs/{lab}/tasks/progress/reset` | Clears the caller's own progress. |

A practice fault's task is listed after the authored tasks with the id `fault:<fault_id>`, `fault` set and one step (id 1); its step is checked with the check route above, with that id as `{task}` and step `1`. It is never part of the editor's list (`?include_hints=1`), which a save writes back. It is listed only to those who may see the fault, while the fault is on the device.

### Practice fault routes

Also session-only. Each fault is open to the account that made it, administrators, and the owner of the lab it was put on (not the owner of a lab that later replaced it at the path); anyone else gets `404 not_found`.

| Route | What it does |
| --- | --- |
| `GET /api/labs/{lab}/faults` | The faults: title, node, state (`active`, `revealed`, `restored` or `gone`, with `gone_reason` `node_wiped` or `node_removed` when its node was wiped or removed through the assistant), `partial` (the run stopped after typing some of the lines), who made it, the times, and how many lines and checks. Never the lines. |
| `POST /api/labs/{lab}/faults/{fault}/reveal` | With `{"confirm": true}` (a real boolean; `409 confirm_required` otherwise), the lines the fault typed, its title and node, and for a partial fault `sent_lines` (the indexes of the lines that reached the device, or `null` when unknown). The first reveal marks a fault on the device `revealed`. |
| `POST /api/labs/{lab}/faults/{fault}/restore` | Creates a `console_restore` plan back to the fault's checkpoint and returns `{plan}`; apply it with `POST /api/lab-assistant/plans/{plan}/apply` and `{"confirm": true}`. When it succeeds the fault is `restored`. Refusals: `409 fault_gone` (the lab was replaced, or the node removed or replaced; the fault is marked `gone`), `409 fault_restored`, `409 node_not_running`, `403 console_disabled`, `403 mode_not_allowed` (restoring needs Review mode), `409 snapshot_unrestorable`. |

A fault record with a field of the wrong type (a file edited by hand, or damaged) is never used: it is set aside under `quarantined` in the lab's fault store, `.recordings/<lab file>/.assistant/faults.json` next to the lab file, and the server log says how many were set aside. While a set-aside record names a node, the Autonomous change summary hides that node's differences, because the record may be an active fault there; when it names no readable node, every node's differences are hidden. To clear it, an administrator with access to the host edits that file as the service user (no restart is needed): either fix the record and move it back into `faults`, or delete it from `quarantined` (the fault it described can then no longer be revealed or restored from the list). Keep the file's mode at 0600.

No route accepts a step status. A conversation turn may carry `context: {kind: "hint", task_id, step_id, level, confirm}` (`confirm: true` for a solution); the server builds the data note from the lab and refuses any other field.

### Turn context

`POST /api/lab-assistant/turns` accepts an optional `context` that tells the server what the message is about. There are three kinds, and each carries ids only:

| `context` | What the server does |
| --- | --- |
| `{kind: "hint", task_id, step_id, level, confirm}` | As above. |
| `{kind: "console_output", node_id}` | Reads the screen of the caller's own open console on that node (`403 console_disabled` when the console tools are off, `404 unknown_node`). With no console open, the note has no screen text. A node without a profile uses best-effort generic redaction and the note explains that commands are unavailable. |
| `{kind: "recording", recording_id}` | Checks the caller may view the recording (`404 not_found` for another user's recording or one that does not exist) and adds a note naming it; the model reads the text with `read_recording`. |

Both run in Observe mode whatever `mode` is sent, and both need the assistant's tools (`403 tools_disabled`; a recording also gets `409 tools_unsupported` when the model is known not to accept tool calls, since it could not read it); the screen also needs the console tools. Any other key, any text, or a kind that does not exist is refused with `422 invalid_request`. A context needs a lab (`422 invalid_context` without one). The screen text and the recording facts reach the model inside `untrusted_data`, like every tool result. Every note the server adds to your message (these facts, the outcomes of earlier plans, and the tools of the previous answer) comes first, followed by the line `The user's message:` and then your text. The assistant is told that only the text after the first such line is your request, so typing that line yourself changes nothing.

### Data and risk

Anyone who can use the assistant on a lab can have the assistant read that lab's logs and console recordings and send them to the provider. With console access on, anyone who also has HTML5 console access can have it run read-only commands on the lab's running nodes and send their output to the provider. Limit use with account roles, folder permissions and the provider you configure. Autonomous mode lets the model's requests change a lab without a person checking each one: keep its role list short and its limits low. With console access on, that includes typing configuration on the lab's devices; the snapshot taken first is what makes a node restorable, and its checkpoint files stay on the devices. Set a spending limit at the provider as well: the daily token budget here is per user and held in memory, so it resets when the backend restarts.
