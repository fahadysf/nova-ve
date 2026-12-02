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
| `config` | no | Which configuration lines may be typed, and how a configuration run commits and backs out. See [Configuration lines](#configuration-lines). Without it, the profile allows no configuration. |

### Flows

`flows` holds eight lists, all optional.

| Flow | Form | Use |
| --- | --- | --- |
| `ready` | Steps | Bring the console to the idle `prompt`, for example by answering a setup dialog or entering privileged mode. |
| `login` | Steps | Sign in at a login prompt. |
| `paging_off`, `paging_restore` | Commands | Turn paging off before a run and back on after it. |
| `config_enter`, `config_exit` | Commands with `expect` | Enter configuration mode from the idle prompt, and return to it. |
| `save` | Commands with `expect` | Save the running configuration, starting and ending at the idle prompt. |
| `export` | Commands | Print the running configuration. |

A step has `when` (a mode name), `send` and optional `secret` and `optional`. The server sends `send` only while the console's last line is in mode `when`. `send` is literal text, empty for Enter alone, or exactly one of `{{username}}`, `{{password}}` and `{{enable_secret}}`. A step that sends a password or enable secret must set `secret: true`, which keeps the keystrokes out of recordings, logs and results. `optional: true` on a variable step means the value may be missing. If the device asks for it anyway, the flow stops and nothing is typed.

A command is plain text, or a mapping `{send: <text>, expect: ready|config}` in the flows that take `expect`. `expect` names the prompt the command must end at: `ready` (the idle `prompt`, the default) or `config` (the `config` mode, which `modes` must then declare). A command that ends anywhere else fails the run. The loader checks the shape of each flow: `config_enter` must end at `config`, and `config_exit` and `save` must end at `ready`.

```yaml
flows:
  ready:
    - {when: exec, send: enable}
    - {when: password, send: "{{enable_secret}}", secret: true, optional: true}
  login:
    - {when: login, send: "{{username}}"}
    - {when: password, send: "{{password}}", secret: true}
  paging_off: [terminal length 0]
  config_enter: [{send: configure, expect: config}]
  config_exit: [exit]
  save: [{send: configure, expect: config}, {send: save, expect: config}, exit]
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

## Configuration lines

The `config` section decides which lines may be typed in configuration mode. The server checks every line of a request before it types anything: if one line is refused, nothing is typed, and the result names each refused line and why.

| Key | Required | Meaning |
| --- | --- | --- |
| `allow` | no | One to 32 patterns. When set, a line must fully match one of them. When absent, any line that no other rule refuses is allowed. |
| `deny` | no | Up to 32 patterns. A line that fully matches one is refused, even when an allow pattern matches it too. |
| `forbidden_chars` | no | One character class, such as `'[;&\|]'`. A line that contains any of its characters is refused. |
| `commit` | no | Commands that make the typed lines take effect, run in configuration mode after the last line. Every command must expect `config`. Leave it out for a platform that applies each line as it is typed. |
| `discard` | yes | Commands that leave configuration mode without keeping uncommitted changes, ending at `ready`. A failed run types them. |
| `errors` | no | Up to 32 patterns for lines that report a configuration error. When set, they replace the profile's `errors` for every step in or around configuration mode: entering and leaving it, the lines, `commit`, `save` and `discard`. Turning paging off and back on keeps the profile's `errors`. Use them to tell real errors from information that looks alike. |
| `max_lines` | no | The most lines one request may hold, 1 to 50 (default 50). |
| `max_line_chars` | no | The longest line after normalizing, 16 to 256 characters (default 240). |

A profile with `config` must declare a `config` mode and both `config_enter` and `config_exit`. Paging, configuration and save flows plus `max_lines` must stay within 64 steps.

Each line is normalized like a command, then checked in this order:

1. A line with control characters or non-ASCII text, an empty line, or one longer than `max_line_chars` is refused. Control characters are always refused, whatever the profile says.
2. A line with a quoted value that holds a tab or repeated spaces is refused, because normalizing would change the value. A line is never changed in any other way than collapsing whitespace between words.
3. A line that contains `{{` or `}}` is refused.
4. A line that contains a character of `forbidden_chars` is refused.
5. A line that fully matches a `deny` pattern is refused. Deny patterns are also matched against the line with its quotes removed, because the VyOS shell removes them before VyOS sees the words: `delete system login 'user'` is `delete system login user`.
6. When `allow` is set, a line that fully matches no `allow` pattern is refused.

A request may hold at most 100 lines, or twice `max_lines` if that is more; a longer request is refused before any line is checked.

The shipped profiles use these rules:

| Profile | Rules |
| --- | --- |
| `ios` | Any line except, in any abbreviation IOS accepts: `do`, `end`, `boot …` and `config-…` such as `config-register` (also after `no` or `default`); commands that read free text up to a delimiter or `quit`: banners (`ba`, `ban` and every `banner` form, so write `bandwidth` in full), `macro …`, `menu …`, `certificate …` and its abbreviations down to `c <hex>`, and `crypto pki import …` and `crypto key import …`; copies off the device: `archive …`, `tftp-server …` and any line with a `tftp:`, `ftp:`, `sftp:`, `scp:`, `rcp:`, `http:` or `https:` URL; sign-in changes that can lock the console out: `aaa …` (`aaa new-model`, or an authentication list without a local fallback) and `no username …`; commands that ask a question: `crypto key generate rsa` without `modulus`, `crypto pki authenticate …` and `key config-key …`; prompt changes: `prompt …` and `service prompt …`; `line con …` and `line 0`; `tclsh`, `shell …` (also `sh` followed by words), `alias …`, `kron …`, `event …`; and `crypto key zeroize …`. `?` is forbidden, because it prints help and leaves the line pending. No commit; `discard` is `end`. Every `% ` line is an error, such as `% Invalid input`, `% Duplicate …` or `% Command rejected …`, except these known information lines: `% Generating …`, `% The key modulus …`, `% Key pair was generated …`, `% You already have RSA keys …` and `% Interface … IP address … removed due to enabling VRF …`. Any parenthesised prompt, such as `R1(config-if)#` or `R1(dhcp-config)#`, is configuration mode. |
| `vyos` | Only `set` with at least one path word, `delete` with at least two, and `comment` with a path and a quoted text. A quoted value may only end the line. Path words must not start with `-`. These lines are refused: `system image` and `system console`; settings that run a program as root: `system task-scheduler`, `container`, `set service event-handler …`, and any `set` line with the word `script`, `scripts`, a word ending in `-script` or `-scripts` (`transition-script`, `alert-script`, `extended-scripts`), `hook`, `hooks`, `openvpn-option`, `script-extensions`, `sysctl` or `salt-minion`; `set service https api …`, which takes configuration from anyone holding its key; copies off the device: `commit-archive` and any line containing `://`; `delete system login`, `delete system login user [X]`, `delete system login user X authentication …` and `set system login user X authentication otp …`, which lock the console out; `set service tftp-server …` and `set service config-sync …`, which serve or push configuration off the device; and a word starting with `#`, which starts a shell comment. Creating users and setting their passwords stays allowed; the run record redacts the passwords. The characters `` $ ` \ ; & \| < > ! * ? ~ { } ( ) [ ] `` are forbidden, because the VyOS shell would expand or interpret them. `commit` is `commit`; `discard` is `exit discard`. Errors: `Invalid command`, `Incomplete command` and `Ambiguous command`, `Set failed`, `Delete failed`, `Comment failed`, `Commit failed`, `Save failed`, `Configuration path: […] is not valid` and `[[…]] failed`. |

### How a configuration run works

A configuration run follows the same rules as a command run: the same console checks, sign-in, one run per user, and use of your own open console only while it sits at its idle prompt. It then:

1. turns paging off and runs `config_enter`;
2. types each line, waits for a configuration-mode prompt, and checks the answer for errors;
3. runs `commit`, then `config_exit`;
4. if a save was requested, runs `save` from the idle prompt;
5. restores paging.

A line error, a commit error, a line that leaves configuration mode, or a line that asks a question stops the run. A question is a line in the profile's `confirm` mode, such as `[confirm]` or `[yes/no]`. The line fails with `needs_confirmation`, and while backing out the run answers no (`no` at `[yes/no]`, `n` at `[confirm]`) so the console is not left waiting. Command runs do not use the `confirm` mode, so a `show` output line that ends in `[confirm]` does not end them. The remaining lines are not sent, `discard` runs and paging is restored. A step that outlives `limits.step_timeout`, or a run that outlives `limits.run_timeout`, is stopped with the profile's interrupt key first, except a commit or save: the run never interrupts one, and waits for its prompt instead. A run cancelled by its caller backs out the same way. If the console shows an unknown prompt that ends in `)#`, `discard` still runs.

The result reports each line as `ok`, `error`, `unknown` (typed, but the run ended before the device confirmed it) or `not_sent`. `committed` and `saved` are unknown when a commit or save was typed but never confirmed. `rolled_back` says whether the typed lines were undone. A profile with a commit flow rolls back uncommitted lines through `discard`; after a commit that failed, `rolled_back` is unknown, because parts of it may have been committed.

The result's `prompt` is the device prompt the run started at, so it shows which device received the lines. If a later prompt names another host, for example because a session to another device opened on the console, the run stops with `prompt_changed` and types no more lines. It backs out only from a configuration or idle prompt it recognizes, without interrupt or redisplay keys. An IOS `hostname X` line (or an abbreviation such as `hostn X`) or a VyOS `set system host-name X` line may change the host to the name it sets. A caller that knows which device it means can pass the expected host name: if the idle prompt names another host when the run starts, the run is refused with `wrong_device` before it types any command of its own.

A console waiting for an answer to a question (`[confirm]` or `[yes/no]`) when a run starts is refused with `console_needs_answer`: answer the question in the console, then try again. The server never answers it. On IOS each line takes effect as it is typed, so after a failure lines reported as `ok` stay applied and `rolled_back` is false; `discard` only leaves configuration mode.

The run's revision, stored in the run record and the audit log, hashes the lines together with a random value chosen for each run, so it cannot be used to test guesses at a secret. The run record lists each line with everything after its first word redacted, as the line would be redacted when echoed at a configuration prompt. Step labels and failure messages name a line by its number, never by its text. Wherever the device's answer repeats a line or part of it, as in IOS `% Ambiguous command: "…"`, it is replaced with `[redacted]` in the line's output and in the run's message, on top of the profile's patterns. Replaced are the line's text from each word after the first to the end (at least 6 characters) and each quoted value in it (at least 3 characters). When the echo of a long line is garbled because IOS scrolled it sideways, the echo is dropped from the line's output. The result itself holds the lines as the caller sent them; store or show its redacted copy instead. A console recording made during the run records the redacted lines as keystrokes. The device's echo of each line is kept in the recording as the console showed it: the assistant's recording tools redact it when they read it, but the recording download and viewer in the web UI show it unredacted, as they show anything typed on a console.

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
