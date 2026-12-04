# Console snippets reference

A console snippet is a versioned YAML recipe for running commands against a node's built-in text console. It can send commands, wait between steps, and save selected responses as named text files. The definition specifies the console role, image filters, variables, prompt, and execution limits.

| Page | Use it to |
|---|---|
| [YAML definition](definition.md) | Look up every field, default, limit, and validation rule. |
| [Examples](examples.md) | Start from a complete definition and adapt it to a console. |
| [Execution and capture](execution.md) | Understand image matching, prompt checks, capture boundaries, failures, and run history. |
| [HTTP API](api.md) | Discover snippets, preview and start a run, retrieve artifacts, or manage the definition library. |

For the lab workflow, see [Run a console snippet](../../user-guides/console-snippets.md#running-a-snippet). Administrators can create or edit custom definitions from the lab's **Snippets** panel and manage imports and exports under **Library → Snippets**.

## Choose the console workflow

| Workflow | Use it for |
|---|---|
| Console snippet in the lab | Run a saved recipe on the exact HTML5 console session you have open. Save the output of named steps. |
| [Console recording](../../user-guides/console-access.md) | Record the terminal session, including interactive work and the output of a snippet. |
| [Headless console and configuration](../mcp.md#headless-console-and-configuration) | Use approved automation on a supported node through a scoped personal access token. Headless execution has its own image, command, and approval checks. |

The built-in library includes **Running configuration** and **Interface configuration**, both for Cisco CSR 1000V on the primary console. Administrators can view and export the built-ins and use a new ID for an adapted custom definition. Definitions and captures can contain sensitive configuration. Keep them within the access and storage boundaries described in [Run history and storage](execution.md#run-history-and-storage).
