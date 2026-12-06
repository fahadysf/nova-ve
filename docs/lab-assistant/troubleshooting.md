# Troubleshooting

The assistant panel, approval cards, console banner and API results show why a request stopped. MCP tool errors can include a `reason` and a message in the tool result. Use the reason to find the next step below.

## Provider and setup

| What you see | What to do |
| --- | --- |
| Assistant missing or `assistant_disabled` | Ask an administrator to enable the canvas assistant. |
| `assistant_unconfigured` | Set a usable provider endpoint and model, then test the connection. |
| **Test connection** times out or cannot reach the endpoint | Check that the backend can reach the URL and that it uses the provider's expected protocol and path. |
| Provider rejects the key (401 or 403) or reports 404 | For 401 or 403, check the credential for that origin. For 404, check the endpoint, protocol and exact model name. |
| Provider HTTP 429 | Wait for the provider's rate limit or check the provider account's quota. |
| **Tool calling: not supported**, or the banner says the provider rejected tool calls | The assistant can answer from lab data alone. Choose a provider and model that accept tool calls for live inspection or Review and Autonomous tools. `tools_unsupported` also blocks recording summaries when the server already knows the model rejects tools. |
| **Tool calling: unknown**, or one answer says it could not use tools | Run the test again. The assistant can retry tools on the next question when the rejection was inconclusive. See [Models without tool calling](../user-guides/lab-assistant.md#models-without-tool-calling). |
| `usage_limit` (429) | Wait for the next UTC day or ask an administrator to raise **Daily limit / user (-1 unlimited)**. See [budget settings](setup.md#advanced-parameters). |
| `busy` (429) or `assistant_busy` | Wait for a current answer to finish or stop it, then try again. The backend also limits concurrent answers. |
| `turn_limit` (409) | Start a new conversation. |
| `tools_disabled`, `console_disabled`, `feature_disabled` or `html5_disabled` | Check **Let the assistant use tools**, **Let the assistant read node consoles**, the instance's console snippets setting and your account's HTML5 console right. Logs and saved recordings can still be available when only live console access is off. |
| `mode_not_allowed` or `not_in_mode` | Your role or current mode does not allow the request or tool. Switch to Review for an approval request if you have access. Ask an administrator to check role settings if the selector offers only Observe. |
| `origin_not_allowed` or a browser CORS error | Check the allowed origins. If you just added the origin in settings, the backend needs a restart to update browser preflight. |
| `/mcp` returns 403 `role_not_allowed` | The account behind the token has a role that the MCP endpoint does not allow. Ask an administrator to check **Allowed roles** in [MCP server settings](setup.md#mcp-server). |
| `route_not_permitted` (403) or `session_required` | For a refused `api_get` path, use a dedicated MCP tool if there is one. For a session-only action, sign in and use the relevant UI or session route. See [MCP scopes](../reference/mcp.md#create-a-personal-access-token). |

## Console runs and screen reads

| Reason | Meaning and next step |
| --- | --- |
| `no_profile` | The template lacks a supported console profile for commands. Open your own console to let the assistant read its screen. See [Console profiles](../reference/console-profiles.md). |
| `node_stopped`, `console_not_telnet`, `console_unavailable`, `node_not_local` or `console_not_local` | Check that the node is running on the controller with a supported local text console. |
| `not_opened` | The built-in console did not connect before the wait expired. Keep the assistant panel open in the lab, check that the node is running, then retry. You can also open the built-in console yourself and ask again. |
| `console_in_use` | Another viewer or run holds the console. Retry after the viewer closes it or the run finishes. |
| `user_typing` or `user_busy` | Finish or clear the pending input and return the console to its idle prompt. |
| `console_not_idle` | Open the node's console, bring it to a visible idle prompt, and retry with the console open. |
| `unsafe_line` | The prompt probe or console wake saw a question, pager, sign-in prompt or possible pending input. Handle it in the console, then retry from the idle prompt. |
| `run_in_progress` | Wait for your other console command run to finish. |
| `login_required` or `login_failed` | Save or check the node's console sign-in. A rejected sign-in stops the run before it types anything further. |
| `privilege_required` | Enter privileged mode in your open console or close it and check the saved **Enable secret** for a hidden session. |
| `command_not_allowed` | The profile rejected at least one command. Use a supported read-only or diagnostic command. Review mode has a separate workflow for configuration. |
| `config_unsupported`, `save_unsupported` or `snapshot_unsupported` | The profile lacks the required workflow. Check its [configuration and snapshot support](../reference/console-profiles.md#configuration-lines). |
| `wrong_device` or `nested_session` | Return to the node's own console prompt. Close a session launched from inside the console before retrying. |
| `unexpected_paging` or `console_needs_answer` | Exit the pager or answer the device's prompt yourself, then try again. |
| `redaction_unavailable` | The screen was withheld because redaction failed. Retry and ask an administrator to check profile loading if the error persists. |
| `no_active_run` or `not_your_run` | The console banner refers to an ended run, or you lack permission to stop it. Reload a stale banner. The run's user or an administrator can stop a live run. |
| `console_disconnected`, `console_unreachable` or `console_unresponsive` | Check the node and reconnect to its console. If a restore was underway, check its approval card before retrying. |
| `stopped_by_user` | Someone stopped the run. Check the result for any effects before trying again. |
| `time_budget` | A multi-node command request ran out of time. Retry the remaining nodes in smaller groups. |

A screen read can also return `open: false` when your console is disconnected. The assistant can open the built-in console and retry the read while you have its panel open in that lab.

A graphical console can open in the browser while the tool reports `not_opened`. The tool detects attachment through the text console relay.

## Approvals and Autonomous sessions

| Reason or state | Meaning and next step |
| --- | --- |
| `plan_stale` or `plan_changed` | The lab or node changed, or a newer review replaced the version you saw. Choose **Check again** where offered, or ask for a fresh proposal, and review it before approving. |
| `too_many_plans` | Apply or discard some open requests before asking for more. |
| `plan_expired` or `plan_unavailable` | The request expired, was discarded or was replaced. Ask for a new request. |
| `turn_running` (409) | The answer that proposed the console configuration is still running. Wait for the answer to finish, then approve. |
| `confirm_required` | Read and accept the second confirmation to proceed. |
| `grant_expired` / **Expired** | The Autonomous session ran out of time. Review outstanding cards or opt in again. |
| `budget_exhausted` / **Exhausted** | Another change would exceed the change or console-line budget. Review the card or start a new session. |
| `autonomy_disabled`, `account_changed`, `role_not_allowed`, `lab_changed` / **Revoked** | A setting, permission, account or lab changed. Check access and the open lab before opting in again. |
| `grant_missing`, `grant_ended` or `grant_stopped` | This conversation has no live grant. Use Review or turn on Autonomous for this conversation. |
| `snapshot_failed` or `snapshot_required` | A needed snapshot or checkpoint failed before the change was typed. Check the node, console and profile. Review the pending card. A practice fault still needs a restorable checkpoint when you retry it. |
| `other_lab`, `node_removal`, `wipe`, `external_attach`, `tasks_need_review` or `not_eligible` | The action requires your approval. Review its card and confirm only if you want the change. |
| `halted` | An earlier problem stopped automatic changes for this answer. Check that result and the remaining cards. |
| `apply_uncertain` or `outcome_unknown` | The response could not confirm whether the change happened. Inspect the lab or device before making another request. |

If a conversation, approval card or Autonomous session disappeared, see [what a backend restart clears](../user-guides/lab-assistant.md#backend-restarts).
