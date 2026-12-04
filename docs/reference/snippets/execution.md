# Execution and capture

A manual snippet sends its resolved commands to the caller's attached HTML5 Telnet console. Use the [YAML definition reference](definition.md) to configure the prompt, capture rules, and time limits.

## Discovery and readiness

| Check | Behavior |
|---|---|
| Instance feature | Console snippets are enabled by default. Setting `NOVA_VE_CONSOLE_SNIPPETS_ENABLED=false` disables discovery, preview, and new runs. The definition library and existing history remain available to authorized users. |
| Image | The lab catalog shows definitions matching at least one node image first. The node picker groups definitions for its console role by the selected node's image. A manual run can use a nonmatching image after reviewing the commands. The mismatch is recorded as `out_of_scope: ["image"]`. |
| Console role | A definition declares `primary` or `second`. The target needs a running node and a Telnet console in that role. |
| Access | Discovery, preview, and start require access to the lab and permission to use HTML5 consoles. |
| Session | Starting requires the caller's attached console session and the current node runtime generation. The runner reserves input for that physical console while it runs. Other built-in HTML5 relays to that endpoint drop keystrokes while the run holds input. Direct external-console clients can still compete for the device console. |
| Idle prompt | The prompt must match the definition, the output must be quiet for the settle window, and there must be no unfinished console input. |
| Limits | The runner allows one active run per user and four active runs per backend process. |

The [preview endpoint](api.md#discover-and-run) renders commands without writing to the console. The lab UI requires a current preview before enabling **Run** on a nonmatching image. Headless automation uses [separate discovery and execution rules](../mcp.md#headless-console-and-configuration), including a required image match.

## Prompt and capture boundaries

1. Before sending a command, the runner waits for the active mode's idle prompt. A conditional `when_mode` step runs only if the console is in that mode.
2. The runner starts a new response buffer and sends the rendered command. It checks complete output lines for configured errors and recognizes a configured pager or unexpected mode at the terminal tail.
3. A returning prompt must occupy the whole current terminal line and stay quiet for `settle_seconds`. For a manual capture in the same mode, the returning prompt text must match the opening prompt, ignoring trailing spaces and tabs. A step that leaves a declared mode uses the definition's target prompt.
4. The manual capture strips leading prompt redraws and recognizable command echoes, including a wrapped echo or one prefixed by the opening prompt. By default the step waits for response text. Blank lines, repeated prompts, and input redraws alone are insufficient. Set `require_echo: true` to require a recognizable opening echo.
5. If `ends_with` is configured, capture through the last response line matching that pattern. A response without the marker fails with `incomplete_capture`. A capture must contain text before it can be published as a UTF-8 `.txt` file.

The runner removes terminal control sequences and normalizes line endings. It keeps prompt-like lines within the response. The quiet interval helps separate output from the ending prompt. The step output cap applies to the normalized response buffer, while published artifact sizes are measured in UTF-8 bytes. If a device prints asynchronous messages, an optional-echo capture can include them. Use a precise prompt and, when the command has a predictable last line, an `ends_with` pattern.

A `wait` step holds the console for the specified number of seconds unless the run ends sooner. The runner checks the prompt again before the next command. A whole-session recording can remain active while the snippet owns input. Snippet captures also work with whole-session recording disabled.

## Restores and cancellation

After the main steps succeed, the runner attempts `restore` commands in order from a verified prompt. It stops the restore sequence at the first unconfirmed or failed restore. A run can report `succeeded` with entries in `unresolved_settings`. Check the restore results before relying on session settings such as pager state.

Cancelling a run requests a stop and releases console input when the run ends. Commands already sent can have changed the device or session. After a failed, cancelled, or interrupted run, check its sent steps and unresolved settings before retrying. Earlier completed captures remain available.

## Troubleshoot a run

Start with the stage that failed. A preview refusal has no run record. A start refusal sends no command. A run failure can leave a partially completed plan.

| Reason or symptom | Meaning and action |
|---|---|
| `feature_disabled` or HTML5 access refused | Check the instance setting and the account's HTML5 console permission. |
| `node_stopped`, `console_unavailable`, or `console_not_telnet` | Start the target and select a supported console role. |
| `no_snippets` or `snippet_ineligible` | Verify the definition is available and names the chosen console role. An image mismatch alone does not remove a snippet from the manual picker. |
| `invalid_variables` | Check the variable values against their declared types, bounds, and patterns. |
| `stale_revision` | Load the latest definition and preview it again. |
| `console_not_attached`, `console_replaced`, or `runtime_changed` | Open a current built-in console and refresh eligibility. The run must use the session and runtime returned for that launch. |
| `console_busy` | Wait for the current run or cancel it. Also check the per-user and instance run limits. |
| `console_not_idle`, `unrecognized_prompt`, or `config_mode` | Check the exact terminal prompt and clear any half-entered command. Use the expected mode or a declared conditional step that leaves the other mode. |
| `login_required` or `privilege_required` | Sign in or enter the required privileged mode interactively, then retry from an idle prompt. |
| `unexpected_paging` | Clear the pager on the console. Verify the pager pattern and the device's session command for continuous output. |
| `command_error` | Read the device message in the run record. Check the command syntax and the definition's `errors` patterns. |
| `echo_missing` | The run requires an echo and could not recognize one at the response boundary. For a manual snippet whose console omits or redraws the echo, use the default optional policy. |
| `incomplete_capture` | The response had no saveable text or did not contain the expected final line. Compare the command's terminal output with `ends_with`. |
| `prompt_timeout` | Check the returning prompt, paging, and actual output. The prompt must settle within the step deadline. A no-output redraw cannot close an optional-echo capture. |
| `run_timeout` or `output_limit` | The run reached its total deadline or the step exceeded its output cap. Narrow the output or adjust supported limits. |
| `console_disconnected`, `console_unresponsive`, or `backend_restarted` | Reopen the console when the connection is healthy. Check any unconfirmed commands before retrying. |

To inspect a console that formats output differently, use a separate [whole-session recording](../../user-guides/console-access.md) to see the full terminal exchange. Check the ready prompt, any echo, where the payload starts, the last useful output line, and the prompt that follows.

## Run history and storage

History stores the rendered plan and variables, dispatch status, failure reason, restores, and published capture metadata. A command can be **unconfirmed** if input left the runner but the console disconnected or the run ended before confirmation. The API's `sent` entries record dispatch, while the run's `plan` includes skipped or unsent steps as well.

The actor, lab owner, and administrators can access the run subject to lab access. The run becomes deletable when it finishes. Editing or deleting a definition preserves runs already saved from it. Runs travel with the lab's recordings sidecar on moves or renames, keyed by the lab ID. Deleting a lab leaves its sidecar on disk, and a new lab with the old filename gets its own history.

The run directory and files use owner-only permissions. `NOVA_VE_RECORDINGS_RETENTION_DAYS` expires old completed runs alongside recordings. The default `0` keeps them until deletion. See [Filesystem layout](../filesystem.md) and [Backups](../../operations/backups.md).

A capture can include passwords, tokens, or other configuration values printed by the device. Treat definitions, saved variables, captures, and exports as sensitive data. The [activity log](../../operations/activity-log.md) records run and library events with metadata such as identifiers, status, and counts. Run history retains command text and captured output.
