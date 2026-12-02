# Console profiles

A console profile describes how nova-ve drives one platform family's serial console, and which ad hoc commands may run on it. The [lab assistant](../user-guides/lab-assistant.md) and the [console command tools](mcp.md#run-commands-on-a-console) use it. The server checks every command against the profile before it types anything, so neither a model nor a browser decides that a command is safe.

Profiles ship with nova-ve as YAML files in `backend/console_profiles/`. Two ship today:

| Profile id | Platforms |
| --- | --- |
| `ios` | Cisco IOS, IOS-XE, IOL and IOSv |
| `vyos` | VyOS |

## Name a profile in a template

Add `console_profile` to a node template, beside `console_type`:

```yaml
console_type: telnet
console_profile: vyos
```

The value must match `^[a-z0-9][a-z0-9-]{0,63}$`. A malformed value rejects the template. An id that names no shipped profile is logged and kept, and the node is treated as having no profile. A node without a profile, or whose console is not telnet, supports no console commands. The profile comes from the server-side template, never from the node's own data or the caller.

An imported or edited template that overrides a shipped template of the same type and name keeps the shipped template's `console_profile` unless it sets the key itself. Set `console_profile:` with no value to turn console commands off for the override.

## Profile fields

A profile is a strict, versioned document: unknown keys are errors, and lists and patterns are bounded. Patterns are regular expressions matched on the server against device output, so they must compile and stay simple. A prompt or mode pattern matches one whole console line. A verb pattern matches one whole normalized command, with outer whitespace removed and inner whitespace collapsed.

| Field | Required | Meaning |
| --- | --- | --- |
| `version` | yes | The schema version, `1`. |
| `id` | yes | The profile id, as above. |
| `name` | yes | A display name, up to 80 characters. |
| `console` | yes | Which declared console the profile drives: `primary` or `second`. |
| `prompt` | yes | The idle prompt that means the console is ready to take a command. |
| `modes` | yes | One to 16 named console states, each a pattern for its last line. Names match `^[a-z][a-z0-9_-]{0,31}$`; `prompt` is reserved. Flow steps refer to these names. Typical modes are `exec`, `config`, `login`, `password` and `setup`. |
| `pager` | no | A pattern for the "more" prompt of a pager. |
| `errors` | yes | One to 32 patterns for lines that report a command error. |
| `flows` | yes | The keystrokes that move the console between states. See below. |
| `verbs` | yes | Which commands may run. See below. |
| `redact` | no | Up to 32 patterns for secrets in output. See [Redaction](#redaction). |
| `limits` | yes | `step_timeout` (1 to 300 seconds), `run_timeout` (1 to 900 seconds, at least `step_timeout`), `max_output_bytes` (4096 to 4194304) and `per_command_chars` (256 to 262144). |
| `defaults` | no | A documented `username`, `password` or `enable_secret` to try when the user saved none. Printable ASCII, up to 64 characters. |

### Flows

`flows` holds eight lists, all optional.

| Flow | Form | Use |
| --- | --- | --- |
| `ready` | Steps | Bring the console to the idle `prompt`, for example by answering a setup dialog or entering privileged mode. |
| `login` | Steps | Sign in at a login prompt. |
| `paging_off`, `paging_restore` | Commands | Turn paging off before a run and back on after it. |
| `config_enter`, `config_exit`, `save`, `export` | Commands | Enter and leave configuration mode, save, and print the running configuration. |

A step has `when` (a mode name), `send` and optional `secret` and `optional`. The server sends `send` only while the console's last line is in mode `when`. `send` is literal text, empty for Enter alone, or exactly one of `{{username}}`, `{{password}}` and `{{enable_secret}}`. A step that sends a password or enable secret must set `secret: true`, which keeps the keystrokes out of recordings, logs and results. `optional: true` on a variable step means the value may be missing. If the device asks for it anyway, the flow stops and nothing is typed.

```yaml
flows:
  ready:
    - {when: exec, send: enable}
    - {when: password, send: "{{enable_secret}}", secret: true, optional: true}
  login:
    - {when: login, send: "{{username}}"}
    - {when: password, send: "{{password}}", secret: true}
  paging_off: [terminal length 0]
```

### Verbs

`verbs` classifies commands. Each command is normalized and then classified in this order, and deny always beats allow:

1. A command with control characters, non-ASCII text or more than 256 characters is refused.
2. A command is **blocked** when it contains a character outside letters, digits, space and `. _ : / + - |`, or when its first word is a blocked word. A blocked word also blocks any abbreviation of it, because IOS accepts unique prefixes.
3. A command that fully matches a `deny` pattern is blocked, even when an allow pattern also matches it.
4. A command that fully matches a `read_only` pattern is read-only. A full match of a `diagnostic` pattern makes it diagnostic.
5. A command with a pipe that matches no pattern is blocked.
6. Anything else is classed as configuration and is never sent by the assistant.

When a command is refused, the reason names the rule that refused it: a character, a blocked word, the profile's deny list, or a pipe.

| Key | Meaning |
| --- | --- |
| `read_only` | One to 32 patterns for commands that only display state. |
| `diagnostic` | Up to 32 patterns for commands such as `ping` and `traceroute`. Bound them so a run ends: cap the probe count and the timeout, and require the options a platform needs to stop, for example the `count` of a VyOS ping. |
| `deny` | Up to 32 patterns for commands that are always blocked: commands that print secrets redaction cannot recognize, write files, or run without end. Match the abbreviations the platform accepts, for example `(?i)^sh(ow?)? tec[a-z-]*( .*)?$` for every form of `show tech-support`. |
| `blocked_words` | One to 128 lowercase first words that are never sent, matching `^[a-z][a-z0-9-]{0,31}$`, with no repeats. |

Write patterns narrowly. For example, allow `show` with a bounded number of plain words and at most one display filter, because other pipes can write files or start processes.

The shipped profiles deny these commands:

| Profile | Denied |
| --- | --- |
| `ios` | `show tech-support`, `show crypto isakmp key`, `show snmp community`, `show snmp host`, `show snmp group`, `show vtp password`, `show archive config differences` or `incremental-diffs` with a file argument, any command with the word `to-file`, `redirect`, `append`, `tee` or `format`, and any command with a URL (`tftp://…`) or file system prefix (`flash:`, `nvram:…`). |
| `vyos` | `show log tail`, `show log follow`, `show log file` with a path that contains `/` or `..`, `show tech-support`, `show snmp community` and `show snmp community-mapping`, `show pki … private`, `show pki openvpn shared-secret`, `show wireguard keypairs privkey`, `show vpn ike secrets` and `show configuration json`. In JSON, SNMP community names are object keys on lines of their own, where redaction cannot recognize them. |

## Redaction

Command output and the console text the assistant reads pass through redaction before anyone sees them, in two passes:

1. Every private key block becomes one `[redacted private key]` line, from its `-----BEGIN … PRIVATE KEY-----` line (any key type) or `-----BEGIN OpenVPN Static key V1-----` line through the matching END line. A block without its END line is withheld to the end of the text. An END line whose BEGIN line is missing, for example because it scrolled out of a console tail, withholds every line before it. This pass applies to every profile and needs no pattern.
2. The profile's `redact` patterns run on each line on its own. Each pattern replaces every match on the line: group 1 is kept, and the rest of the match becomes `[redacted]`. A line longer than 2048 characters is withheld whole.

Where the node's profile is unknown, the server applies the patterns of every shipped profile together, plus built-in patterns for Linux and container consoles: `NAME=value` and `export NAME=value` where a `_`-separated part of the name is a secret word (`DB_PASSWORD`, `AWS_SECRET_ACCESS_KEY`, `psk`, `wpa_passphrase`, but not `KEYBOARD`), `/etc/shadow` password hashes, and JSON keys with underscores such as `"pre_shared_key"`.

Write patterns that do not depend on where a line starts, so they also catch echoed commands such as `R1(config)#snmp-server community …` and prefixed lines such as the `+` and `-` lines of a configuration diff. The shipped profiles use three forms:

| Form | Example pattern | Result |
| --- | --- | --- |
| Keyword and value | `(?i)^(.*?\b(secret\|password)[ \t]+)\S.*$` | `enable secret [redacted]` |
| `Name: value` table | `(?i)^(.*?\b(password\|community name)[ \t]*:[ \t]*)\S.*$` | `VTP Password: [redacted]` |
| JSON | `(?i)("(password\|key)"[ \t]*:[ \t]*")([^"\\]\|\\.)*` | `"password": "[redacted]"` |
| Command at a configuration prompt | `^([ \t]*+[A-Za-z0-9_.-]++\(config[^)]*+\)#[ \t]*+\S++[ \t]++)\S.*$` | `R1(config)#enable [redacted]` |

IOS accepts abbreviated commands, so a command echoed at a configuration prompt, such as `pass …` or `snmp-server comm …`, escapes keyword patterns. The shipped profiles keep the prompt and the first word of such a line and redact the rest. The `ios` profile does the same for the command column of `show archive log config`, the `CMD: '…'` lines of `show history all` and `logged command:` log messages.

Redaction runs on the server for every line of output, so keep patterns linear. Anchor a pattern at the line start where you can, use possessive quantifiers (`*+`, `++`) where backtracking cannot help, and put a cheap lookahead in front of a long list of keywords, such as `(?=[cps])` for words that start with `c`, `p` or `s`. A shipped test checks that every pattern handles a hostile 2048-character line in under 0.5 ms.

When a command prints secrets that no line pattern can recognize, such as a table of pre-shared keys, add the command to `deny` instead.

## Revisions

Each profile has a revision, a hash of its parsed content that changes whenever its rules change.
