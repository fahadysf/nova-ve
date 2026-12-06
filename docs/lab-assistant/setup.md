# Setting up

Open **System → Settings → MCP & AI Lab Assistant** as an administrator. The assistant and MCP have independent switches and both are off by default. **Save MCP & Assistant settings** applies the settings immediately. The status badges report **MCP: Enabled** or **Disabled** and **Assistant: Ready**, **Needs provider** or **Disabled**. **Ready** means the assistant is enabled and the backend has an endpoint and model from saved settings or environment fallbacks. Unsaved form edits leave the badge as it was. Use **Test connection** to verify the provider.

**After the first save, change these settings in the form.** The backend stores the non-secret values submitted by the form in `system-settings.json`. Those saved values override the corresponding `MCP_*` and `LAB_ASSISTANT_*` variables in the backend environment. The API key is stored separately in the vault. See [Backend environment fallbacks](#backend-environment-fallbacks).

## MCP server

| Setting | Default | What it controls |
| --- | --- | --- |
| **Enable remote MCP access** | Off | Enables the Streamable HTTP endpoint at `/mcp`. |
| **Allowed roles** | Admin, Editor, User | Choose any of these roles, including none, for external MCP access. Account and token permissions still apply. |
| **Allowed browser origins (comma-separated, optional)** | Empty | List exact HTTP or HTTPS origins, with a port where needed. Enter origins without a path, query, fragment or credentials. An empty list permits clients that send no `Origin` header. A browser origin must be on the list. The endpoint checks the updated list immediately. Restart the backend to update its browser CORS preflight configuration. |

The MCP panel shows **Active requests**, **Subscriptions** and **Failed** for the backend process, along with the token policy. Counters reset when the process restarts. Users create [personal access tokens](../reference/mcp.md#create-a-personal-access-token) in **Account → Profile → MCP** and choose scopes for the operations their clients need.

## AI Lab Assistant Provider

| Setting | Default | What it controls |
| --- | --- | --- |
| **Enable the canvas AI Lab Assistant** | Off | Shows the in-app Assistant panel. Sending a request requires a usable provider. |
| **Provider preset (auto-fills defaults — all fields remain customizable)** | No preset configured. With an empty URL, the form initially highlights OpenRouter. | OpenRouter, Anthropic (Claude), OpenAI, Google Gemini, Meta (Muse) and Ollama (Local) fill in their protocol, endpoint, model and temperature defaults when selected. **Custom Endpoint** lets you enter your own values. Select a suggested model to fill the **Model** field. |
| **Endpoint Base URL** | Empty | HTTP or HTTPS provider URL, with any required API path. Exclude credentials, a query and a fragment. The server adds the protocol's request suffix if needed. |
| **Model** | Empty | Provider's model identifier, up to 160 characters. Supply the exact model name. For Ollama, install the selected model on its server first, for example with `ollama pull qwen3.5:9b`. |
| **API Key** | Empty | Enter a key if the endpoint requires it, such as a Meta Model API key for Meta (Muse). A local Ollama endpoint can be used without a key. **Show** and **Hide** control only the text you just typed. A saved key is write-only. The form shows its source and a masked hint. **Clear key** removes a vault key. |

Keys saved here are encrypted at rest in the account-bound vault, with `0700` directory and `0600` file permissions. The key is kept out of the settings file and logs. Leaving the field blank keeps the saved key. When changing the base URL to a different origin (scheme, host or port), enter a new key or clear the stored vault key first. **Test connection** uses the key you type for the test and reuses a stored key only on the saved origin. See [backend environment fallbacks](#backend-environment-fallbacks) for keys set in the backend environment.

### Advanced parameters

Open **Advanced parameters (protocol, temperature, token limits)** for these fields.

| Setting | Default | Range and effect |
| --- | --- | --- |
| **API Protocol** | **OpenAI-compatible (/chat/completions)** | Select this or **Anthropic Messages (/messages)**. Some known endpoints restrict the available protocols. Both protocols support tool calling when the model accepts it. |
| **Temperature** | 0.2 before choosing a preset | 0.0–2.0 for OpenAI-compatible and 0.0–1.0 for Anthropic Messages in the form. The field is disabled and the request omits temperature for provider-managed sampling. |
| **Max output tokens** | 6,144 | 256–32,768 per model call. |
| **Daily limit / user (-1 unlimited)** | 100,000 | 1,000–10,000,000 tokens per user per UTC day, or `-1` for unlimited. Input and output tokens count on each model call, including calls carrying tool results. When the remaining budget cannot cover a request, the assistant returns `429 usage_limit`. See [what a backend restart clears](../user-guides/lab-assistant.md#backend-restarts). |

### Test connection

Enter an endpoint and model, then select **Test connection**. The test uses the values in the form without saving them. It makes a small model request and, if that succeeds, sends a second request with a tool definition. It reports **Tool calling: supported** when that second request is accepted, **not supported** on HTTP 400 or 422, and **unknown** on an inconclusive result, such as a timeout. A model that rejects tools can still answer from lab data. Saving or testing these settings clears any remembered tool-call rejection so the assistant can try tools again. See [provider troubleshooting](troubleshooting.md#provider-and-setup).

## Assistant tools and modes

| Setting | Default | Range and effect |
| --- | --- | --- |
| **Let the assistant use tools** | On | Lets a model use nova-ve tools. With tools off, the assistant answers from the lab summary and can still draft builds, edits and layouts for confirmation. |
| **Let the assistant read node consoles** | Off | With tools on, lets accounts with HTML5 console permission open built-in consoles, read open screens, run allowed console commands and request console configuration in write modes. The separate screen-read tool, prompt probes and command runs require console snippets, which are enabled by default (`NOVA_VE_CONSOLE_SNIPPETS_ENABLED`). See [what goes to the provider](security.md#what-is-sent-to-the-model-provider). |
| **Review mode roles** | Admin, Editor, User | Choose which roles can use Review. The mode requires tools. |
| **Maximum tool calls per answer (1–100)** | 24 | Whole number from 1 to 100. At the limit the assistant answers from what it gathered. |
| **Allow Autonomous mode** | Off | Allows eligible users to opt in for one conversation with an open lab. Requires tools. Turning off Autonomous, the assistant or its tools ends all live grants and stops their answers. |
| **Autonomous mode roles** | Admin | Choose which roles may opt in. The role also needs Review. The server rechecks the account and its permissions before applying changes. |
| **Maximum minutes (5–60)** | 30 | Whole number from 5 to 60. Caps the time per Autonomous session. |
| **Maximum changes (1–50)** | 20 | Whole number from 1 to 50. Caps the changes per Autonomous session. |
| **Maximum console lines (0–1000)** | 200 | Whole number from 0 to 1,000. Counts each configuration line and one extra line for a save. With zero, an otherwise eligible console write exceeds the budget, leaves an approval card and ends the grant. |

Users can lower the Autonomous limits at opt-in. See [Autonomous guardrails](security.md#autonomous-guardrails).

## Backend environment fallbacks

The backend uses the environment for settings without a saved value. A vault key takes precedence over `LAB_ASSISTANT_API_KEY`. The environment key is used only for the origin of the environment's `LAB_ASSISTANT_BASE_URL`.

| Settings | Backend environment variables |
| --- | --- |
| MCP access | `MCP_ENABLED`, `MCP_ALLOWED_ROLES`, `MCP_ALLOWED_ORIGINS` |
| Assistant and provider | `LAB_ASSISTANT_ENABLED`, `LAB_ASSISTANT_PROVIDER`, `LAB_ASSISTANT_PROTOCOL`, `LAB_ASSISTANT_BASE_URL`, `LAB_ASSISTANT_MODEL`, `LAB_ASSISTANT_API_KEY` |
| Model parameters and daily budget | `LAB_ASSISTANT_TEMPERATURE`, `LAB_ASSISTANT_MAX_TOKENS`, `LAB_ASSISTANT_DAILY_LIMIT` |
| Tool and Review settings | `LAB_ASSISTANT_TOOLS_ENABLED`, `LAB_ASSISTANT_CONSOLE_ENABLED`, `LAB_ASSISTANT_MAX_TOOL_CALLS`, `LAB_ASSISTANT_REVIEW_ROLES` |
| Autonomous mode | `LAB_ASSISTANT_AUTONOMOUS_ENABLED`, `LAB_ASSISTANT_AUTONOMOUS_ROLES`, `LAB_ASSISTANT_AUTONOMOUS_MAX_MINUTES`, `LAB_ASSISTANT_AUTONOMOUS_MAX_PLANS`, `LAB_ASSISTANT_AUTONOMOUS_MAX_CONFIG_LINES` |

`LAB_ASSISTANT_PROTOCOL` accepts `openai_compat` or `anthropic`, and `LAB_ASSISTANT_PROVIDER` accepts the preset IDs `openrouter`, `anthropic`, `openai`, `gemini`, `meta`, `ollama` or `custom`.

Use JSON arrays for the role lists and `MCP_ALLOWED_ORIGINS`.

## Fixed request limits

These limits apply to the canvas assistant. `GET /api/lab-assistant/status` reports the request size, turns per conversation and the per-user concurrency limit, alongside the current number of active requests.

| Limit | Value |
| --- | --- |
| Request size | 4,000 characters per message |
| Turns per conversation | 20 |
| Active requests | One per user, up to four across the backend process |
