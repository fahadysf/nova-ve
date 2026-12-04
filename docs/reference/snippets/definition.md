# YAML definition

A snippet definition is a YAML mapping with `version: 1`. Administrators can paste a single definition into the editor or import a YAML file containing up to 64 documents separated by `---`. Each uploaded file or editor submission can contain up to 64 KiB of UTF-8 text. The library holds up to 256 custom definitions.

Use named keys and indent lists and mappings with spaces. The parser rejects unknown keys, duplicate keys, anchors, aliases, explicit tags, and overly complex documents. Use `true` and `false` for booleans. Quote values that should stay strings, such as an interface name made entirely of digits.

## Top-level fields

| Field | Required | Format and purpose |
| --- | --- | --- |
| `version` | Yes | The integer `1`. |
| `id` | Yes | Stable identifier matching `^[a-z0-9][a-z0-9-]{0,63}$`. The names `export` and `import` are reserved. Use a new ID when copying a built-in definition. |
| `name` | Yes | Display name, 1 to 80 characters. |
| `description` | No | Display description, up to 500 characters. |
| `console` | Yes | `primary` or `second`. The chosen role needs a built-in Telnet console on the node. |
| `images` | No | 1 to 64 image-name filters. Omit to match every image. [Image filters](#image-filters) |
| `variables` | No | Up to 32 named inputs used in command text. [Variables](#variables) |
| `prompt` | Yes | Pattern for the target idle prompt. [Console patterns](#console-patterns) |
| `modes` | No | Up to 16 named patterns for other console states. [Console patterns](#console-patterns) |
| `errors` | Yes | 1 to 32 patterns for lines that signal command failure. [Console patterns](#console-patterns) |
| `pager` | No | Pattern for the pagination prompt. A match stops the run. |
| `require_echo` | No | Boolean, default `false`. Use `true` when captures need a recognizable echo to establish the beginning of a response. [Capture options](#capture-options) |
| `limits` | No | Time and output limits. [Limits](#limits) |
| `steps` | Yes | 1 to 64 command or wait steps, in order. [Steps](#steps) |
| `restore` | No | Up to 16 commands to restore console settings after the main steps finish. [Restore](#restore) |

The server computes a revision from the validated definition. Comments and YAML whitespace outside field values leave the revision stable when the parsed definition is identical. Preview and run requests use that revision to catch edits made since the operator selected the snippet. [HTTP API](api.md)

## Image filters

The server compares each filter with the node's whole image name, ignoring case. One matching filter is enough. An omitted or null `images` field matches all images. An explicit list needs at least one entry and rejects duplicates.

| Filter form | Example | Matches |
| --- | --- | --- |
| Glob | `csr1000v*` | Image names starting with `csr1000v`. A glob starts with an ASCII letter or digit and can be up to 128 characters. After the first character, it accepts ASCII letters, digits, `.`, `_`, `:`, `-`, and glob characters such as `*`, `?`, and `[0-9]`. |
| Regular expression | `'regex:/csr[0-9]+.*/'` | The full image name. This example accepts `csr1000v-17.03`. |

Inside `regex:/…/`, a repetition can apply to a single character or a character class. Each alternative can have up to two repetitions, and a pattern can contain up to eight alternative paths. The parser rejects lookarounds, backreferences, and disabling case-insensitive matching. Image regexes skip names longer than 512 characters.

Image filters group choices in the lab and node pickers. An operator can still preview and run a snippet on a nonmatching image, subject to the console checks. Headless snippet tools require an image match. [Run behavior](execution.md)

## Variables

`variables` maps names to declarations. Names start with a letter and use letters, digits, or underscores, up to 32 characters. Reference a declared name as `{{name}}` in a step or restore command. Substitution is a single literal pass, limited to command text.

| Key | Applies to | Validation |
| --- | --- | --- |
| `type` | All | Required. Use `integer`, `float`, or `string`. |
| `description` | All | Optional field help, up to 200 characters. |
| `default` | All | Optional. Must pass the same validation as an entered value. A declaration with no default or a null default requires an input. |
| `min`, `max` | `integer`, `float` | Optional inclusive numerical bounds. `min` must be at most `max` when both are set. |
| `min_length`, `max_length` | `string` | Optional character counts. `min_length` accepts 0–64 and `max_length` accepts 1–64. String values always need at least one character. |
| `pattern` | `string` | Optional whole-value regular expression applied after the built-in string checks. |

An `integer` is a whole number, and a `float` accepts integers and finite decimals. Supply numbers as numbers. The server rejects booleans and numeric magnitudes greater than 2⁵³. A `string` is one ASCII token of 1 to 64 characters. It starts with an ASCII letter or digit, and the following characters can also include `.`, `_`, `:`, `/` and `-`. The server refuses missing required inputs, undeclared inputs, or commands that exceed 256 characters after substitution. [Example with an interface variable](examples.md#ios-xe-capture-one-interfaces-configuration)

## Console patterns

`prompt`, `modes`, `errors`, `pager`, and `ends_with` match one whole normalized console line at a time. The runner strips terminal control formatting and normalizes line endings before matching. Use single-quoted YAML strings to preserve escapes such as `\t` or `\.`. Patterns can be up to 512 characters. Matching skips lines longer than 512 characters.

- Use a prompt pattern that distinguishes the idle state from alternative modes. Prompt classification in manual runs checks `prompt`, then `pager`, then `modes`. Include trailing spaces in the pattern when the device prints them.
- When drafting a snippet with console access, the assistant probes a live node to suggest a `prompt` pattern and checks the draft against the observed line. The probe sends only Enter, with an initial Ctrl-R to redraw a silent Cisco IOS console. For other devices, open the console at a visible idle prompt. See [Work with consoles and tasks](../../lab-assistant/index.md#work-with-consoles-and-tasks).
- Mode names start with a lowercase letter and contain lowercase letters, digits, underscores, or hyphens, up to 32 characters. The name `prompt` is reserved. Use `login` for a credential prompt and `exec` for a prompt that lacks the privilege the snippet needs. Those two states refuse start.
- Match actual error lines from the device. For example, `'^% Invalid input.*$'` detects the IOS-style invalid-input line. A pattern that matches ordinary output can stop a successful command.
- Keep expressions bounded. The parser rejects nested unbounded repetitions such as `(a+)+`, adjacent repetitions of the same atom such as `a*a*`, and more than 16 repetitions in a pattern. Image regexes have [additional restrictions](#image-filters).

## Steps

Each step contains exactly one of `command` and `wait`. Optional settings on a command control when it runs and what it saves.

| Key | Format and purpose |
| --- | --- |
| `command` | One line of 1 to 256 printable ASCII characters, before and after substitution. Use one device CLI command per step. Commands can change device state. Review the preview and confirm the intended prompt and target. |
| `wait` | An integer from 1 to 60 seconds. The run sends nothing during the wait. Use this as an unconditional delay. |
| `when_mode` | For a command, a name declared under `modes`. The runner skips the command unless its current mode matches. For example, run an exit command from `config` to return to the expected idle prompt. |
| `capture` | Optional artifact name for a command response, matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`. Use a distinct name for each capture in a definition. The download is named `<capture>.txt`. |
| `ends_with` | Optional full-line pattern on a captured command. The runner saves through the last matching line and drops material after it. A response without a matching line fails as incomplete. |

The next manual command starts after the console returns to the expected idle prompt and the runner confirms it. The runner checks again before sending the next command, including after a wait.

### Capture options

By default the runner collects a substantive response after dispatch and uses the quiet returning prompt to finish it. It strips leading recognized command echo and surrounding prompt redraws. A console that redraws the idle prompt with no response yields no artifact. With `require_echo: true`, the capture also needs a recognizable command echo and reports `echo_missing` when that boundary is absent.

Use `ends_with` when the device emits a stable completion marker such as IOS-XE's `end` on a running configuration. The capture still needs the returning prompt in addition to the marker. Earlier published artifacts remain available if a later step fails. [Execution and failures](execution.md)

## Limits

| Key | Default | Allowed values |
| --- | --- | --- |
| `step_timeout` | 30 seconds | Integer 1–300. Used when waiting for the console to be idle and when waiting for a command response. |
| `run_timeout` | 120 seconds | Integer 1–900. Must be at least `step_timeout`. |
| `max_output_bytes` | 1,048,576 | Integer 4,096–4,194,304. The runner applies this per response to the length of its normalized text buffer. |
| `settle_seconds` | 0.5 seconds | Finite number 0.1–5. The returning prompt must stay quiet for this long within the response timeout. |

## Restore

A restore entry has a required `command` and an optional `label` of up to 80 characters. The command uses the same substitution and ASCII rules as a main step. The label identifies the setting in run history if restoration could not be confirmed.

Restore entries run in order after the main steps finish successfully. They have separate 10-second idle and response waits within the run deadline. The runner stops the restore list at the first unconfirmed or failed entry and lists remaining settings as unresolved. These commands set chosen values. For example, restoring terminal length to `24` assumes that `24` is the intended session setting. [Execution and failures](execution.md)

See [complete YAML examples](examples.md) for definitions you can copy into the editor.
