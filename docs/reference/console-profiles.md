# Console profiles

A console profile describes how nova-ve drives one platform family's serial console, and which ad hoc commands may run on it. The [lab assistant](../user-guides/lab-assistant.md) and the [console command tools](mcp.md#run-commands-on-a-console) use it. The server checks every command against the profile before it types anything, so neither a model nor a browser decides that a command is safe.

Profiles ship with nova-ve as YAML files in `backend/console_profiles/`. Three ship today:

| Profile id | Platforms | Allows |
| --- | --- | --- |
| `ios` | Cisco IOS, IOS-XE, IOL and IOSv | Commands and configuration lines |
| `paloalto` | Palo Alto PAN-OS | Commands only, [read-only](#pan-os) |
| `vyos` | VyOS | Commands and configuration lines |

## Name a profile in a template

Add `console_profile` to a node template, beside `console_type`:

```yaml
console_type: telnet
console_profile: vyos
```

The value must match `^[a-z0-9][a-z0-9-]{0,63}$`. A malformed value rejects the template. An id that names no shipped profile is logged and kept, and the node is treated as having no profile. Running commands requires a supported profile and a telnet console, first or second. The server picks the node's telnet console; a node's two consoles differ in type, so there is at most one. Reading your own open telnet console works without a profile. The profile comes from the server-side template, never from the node's own data or the caller.

An imported or edited template that overrides a shipped template of the same type and name keeps the shipped template's `console_profile` unless it sets the key itself. Set `console_profile:` with no value to turn console commands off for the override.

## Profile fields

A profile is a strict, versioned document: unknown keys are errors, and lists and patterns are bounded. Patterns are regular expressions matched on the server against device output, so they must compile and stay simple. A prompt or mode pattern matches one whole console line. A verb pattern matches one whole normalized command, with outer whitespace removed and inner whitespace collapsed.

| Field | Required | Meaning |
| --- | --- | --- |
| `version` | yes | The schema version, `1`. |
| `id` | yes | The profile id, as above. |
| `name` | yes | A display name, up to 80 characters. |
| `console` | yes | `primary` or `second`. Still required, but it no longer selects anything: every run uses the node's telnet console, whichever it is. |
| `prompt` | yes | The idle prompt that means the console is ready to take a command. |
| `modes` | yes | One to 16 named console states, each a pattern for its last line. Names match `^[a-z][a-z0-9_-]{0,31}$`; `prompt` is reserved. Flow steps refer to these names. Typical modes are `exec`, `config`, `login`, `password` and `setup`. A mode's pattern may name a capture group `host`: the part of a sign-in prompt that names the device's host, which binds a saved sign-in to the node (see the `login` flow). |
| `pager` | no | A pattern for the "more" prompt of a pager. |
| `errors` | yes | One to 32 patterns for lines that report a command error. |
| `flows` | yes | The keystrokes that move the console between states. See below. |
| `verbs` | yes | Which commands may run. See below. |
| `redact` | no | Up to 32 patterns for secrets in output. See [Redaction](#redaction). |
| `redact_local` | no | Up to 16 more such patterns, applied only to nodes that use this profile. For words that are ordinary output on other platforms. |
| `keyless_json` | no | `true` when the platform prints JSON values on lines of their own. See step 2 of [Redaction](#redaction). Default `false`. |
| `limits` | yes | `step_timeout` (1 to 300 seconds), `run_timeout` (1 to 900 seconds, at least `step_timeout`), `max_output_bytes` (4096 to 4194304) and `per_command_chars` (256 to 262144). |
| `defaults` | no | A documented `username`, `password` or `enable_secret` to try when the user saved none. Printable ASCII, up to 64 characters. |
| `config` | no | Which configuration lines may be typed, and how a configuration run commits and backs out. See [Configuration lines](#configuration-lines). Without it, the profile allows no configuration. |
| `snapshot` | no | How the node's configuration is exported, copied to a checkpoint file on the device and restored, for the lab assistant's Autonomous mode. Needs `config`. See [Snapshots](#snapshots). Without it, an ordinary Autonomous console change can proceed without a snapshot. A practice fault requires a restorable checkpoint. |

### Flows

`flows` holds eight lists, all optional.

| Flow | Form | Use |
| --- | --- | --- |
| `ready` | Steps | Bring the console to the idle `prompt`, for example by answering a setup dialog or entering privileged mode. |
| `login` | Steps | Sign in at a login prompt. Where the profile's `login` mode extracts the prompt's host (a `host` group, VyOS and PAN-OS `<hostname> login:`), a sign-in that would type a saved field is typed only at a prompt that names the node itself; a prompt for another device is refused with nothing typed. A profile whose sign-in prompt carries no host (IOS `Username:`) is not bound. The profile's public `defaults` are typed wherever the prompt matches. |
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

1. The classifier accepts one line of printable ASCII with horizontal tabs allowed as whitespace. The raw line is limited to 4,096 characters and the normalized command to 256.
2. A command is **blocked** when it contains a character outside letters, digits, space and `. _ : / + - |`, when it does not start with a plain word, or when its first word is blocked. A blocked word also blocks any abbreviation of it, because IOS accepts unique prefixes.
3. A command that fully matches a `deny` pattern is blocked, even when an allow pattern also matches it.
4. A command that fully matches a `read_only` pattern is read-only. A full match of a `diagnostic` pattern makes it diagnostic.
5. A command with a pipe that matches no pattern is blocked.
6. Anything else is classed as configuration and is never sent by the read-only command tools. Configuration lines follow the rules in [Configuration lines](#configuration-lines).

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
| `paloalto` | `show config`, `show system state`, `show system resources follow`, `show netstat`, `show user group-selection`, `show user group-mapping naming-context`, anything with `cookie` before the pipe, and `show system setting ssl-decrypt`. |
| `vyos` | `show log tail`, `show log follow`, `show log file` with a path that contains `/` or `..`, `show tech-support`, `show snmp community` and `show snmp community-mapping`, `show pki … private`, `show pki openvpn shared-secret`, `show wireguard keypairs privkey`, `show vpn ike secrets` and `show configuration json`. In JSON, SNMP community names are object keys on lines of their own, where redaction cannot recognize them. |

## PAN-OS

The `paloalto` profile runs operational commands only. It has no `config` or `snapshot` section, so no configuration line is typed and no save, restore or practice fault is offered. It was checked against PAN-OS 11.2.

**Scripting mode.** In its default CLI mode PAN-OS redraws what is typed and completes abbreviated words, so every run first types `set cli scripting-mode on` and ends with `set cli scripting-mode off`. In scripting mode the echo is literal, `?` and Tab do nothing, abbreviations are rejected and the pager is off.

**Read-only commands.** Only the named `show` forms below are allowed, each with at most one `| match <word>` or `| except <word>`. Any other command, including one a later PAN-OS release adds, is refused.

| Subject | Allowed |
| --- | --- |
| System | `show clock`, `show ntp`, `show jobs all\|pending\|processed\|id <n>`, `show system info\|resources\|logdb-quota\|software status\|disk-space [files]\|environmentals [fans\|power\|thermal]` |
| Network | `show interface\|arp\|mac\|vlan\|virtual-wire <name>`; `show neighbor`, `lldp`, `lacp`, `zone-protection`, `dhcp client\|server` and `counter global\|interface` with their arguments |
| Routing, HA and VPN | `show routing …`, `show advanced-routing …`, `show high-availability …`, `show vpn gateway\|tunnel\|ike-sa\|ipsec-sa …` |
| Sessions and policy | `show session info\|meter\|id <n>\|all [filter …]`; `show running` with `security-policy`, `nat-policy` and the other rule bases, `ippool`, `resource-monitor` or `rule-use` |
| User-ID | `show user ip-user-mapping all [option count\|detail] [type <t>]`, `… ip <address>`, `show user group list`, `group name <name>`, `group-mapping statistics` and `group-mapping state <name>` |
| Logs | `show log system\|config\|traffic\|threat [direction equal backward\|forward] receive_time in last-60-seconds\|15-minutes\|hour`, with up to four filters from a fixed list |

`show user` is limited to named forms because other forms take a server address and credentials on the line and connect to it.

**Diagnostics.** `ping` requires `count` 1 to 20 (with `interval` 1 or 2 if given) and ends with `host <name or address>`. `traceroute` accepts `max-ttl` up to 30 and `wait` up to 5, and is interrupted when it reaches the 60 second step timeout.

**Sign-in.** The profile has no default account: save a sign-in for the node. A saved sign-in is typed only at a `<hostname> login:` prompt that names the node, so set the firewall's host name to the node's name; a new VM shows `PA-VM login:`. The forced password change at first sign-in and `(y or n)` or `(y/n)` questions are never answered. A console left in configuration mode is refused.

**Redaction.** Encrypted values (`-AQ==…`), password hashes, and passwords, keys, pre-shared keys and SNMP communities in curly-brace, `set`, XML, JSON and `Name: value` forms are replaced, as are the SCEP fixed challenge, the value of an HTTP server profile header and the password in `ftp export … to user:password@host`. On a node that uses this profile, anything PAN-OS calls `value` is treated as a header value, and in JSON output a string on a line of its own is replaced when no key on screen accounts for it, as after `| match` or when its key line has scrolled out of the console tail. These remain visible:

- a value typed in default mode when the line wraps at the screen edge next to two or more spaces, or when the line is edited or recalled so that PAN-OS redraws only part of it.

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
| `deny_paths` | no | Up to 64 paths of keywords, such as `set system login user * authentication`: a line whose words match one from its start is refused. A line word matches a keyword when it is a non-empty prefix of it, because the device expands abbreviations; `a\|b` lists alternatives and `*` matches any one word, a value such as a name. Paths are anchored at the start of the line, so a value elsewhere never matches. A line is checked twice: with each quoted value as one word without its quotes, as the shell hands it over, and with its quotes removed and split on spaces, so a quoted chunk cannot complete a denied path. |
| `session_check` | no | `{send, pass}`: a command run at the idle prompt before configuration, and a pattern that one line of its answer must fully match. If none does, the console is taken to be inside a session opened from it to another device, and the run stops with `nested_session`. |

A profile with `config` must declare a `config` mode and both `config_enter` and `config_exit`. Paging, configuration and save flows plus `max_lines` must stay within 64 steps.

Each line is normalized like a command, then checked in this order:

1. The classifier accepts printable ASCII with horizontal tabs allowed between words. It refuses empty lines and lines longer than `max_line_chars` after normalization.
2. A line with a quoted value that holds a tab or repeated spaces is refused, because normalizing would change the value. A line is never changed in any other way than collapsing whitespace between words.
3. A line that contains `{{` or `}}` is refused.
4. A line that contains a character of `forbidden_chars` is refused.
5. A line that fully matches a `deny` pattern is refused. Deny patterns are also matched against the line with its quotes removed, because the VyOS shell removes them before VyOS sees the words: `delete system login 'user'` is `delete system login user`.
6. A line that reaches a `deny_paths` path is refused.
7. When `allow` is set, a line that fully matches no `allow` pattern is refused.

A request may hold at most 100 lines, or twice `max_lines` if that is more; a longer request is refused before any line is checked.

The shipped profiles use these rules:

| Profile | Rules |
| --- | --- |
| `ios` | A line is refused when its first word is a denied command's keyword or any abbreviation of it, down to the shortest IOS could accept (`ena s`, `li con0`, `al`, `confi`, `u`, `c`), also after `no` or `default` (from `def`, so `description` text may start with any word). A different command that only shares the first letters stays allowed, such as `encapsulation`, `encryption`, `enrollment`, `conform-action`, `capability`, `carrier-delay`, `cablelength`, `evaluate`, `crypto keyring`, `keepalive`, `key chain`, `private-vlan`, `priority` and `priority-queue`. Two short forms are refused although another command shares them: `ba` and `ban`, which also abbreviate `bandwidth` (write `band` or longer), and `call`, which abbreviates `call-home`, so voice `call …` commands are refused too. Refused: `do` and `do-exec`, `end`, `boot …` and `conf…` such as `config-register` (also `configuration …`); commands that read free text up to a delimiter or `quit`: banners (`ba`, `ban` and every `banner` form, so write `bandwidth` in full), `macro …`, `menu …`, `certificate …` and its abbreviations down to `c` (also `c self-signed …`), and `crypto pki import …` and `crypto key import …`; copies off the device: `archive …`, `tftp-server …` and any line with a `tftp:`, `ftp:`, `sftp:`, `scp:`, `rcp:`, `http:` or `https:` URL; sign-in changes that can lock the console out: `aaa …` (`aaa new-model`, or an authentication list without a local fallback), `username …` in any form and down to `u` (a password hash, `autocommand exit`, `no username`), `enable secret …`, `enable password …` and `enable algorithm-type …` in any form, because a hash or a value the saved console sign-in does not hold locks out sign-in or privileged mode, so the user changes sign-in and enable credentials; `privilege …` levels down to `pri`; start-up Tcl scripts (`scripting tcl …`), hosted applications (`iox`, `app-hosting …` down to `ap`), `call-home …` down to `ca`, CNS agents (`cns …`) and `service config`, which loads configuration from the network; commands that ask a question: `crypto key generate rsa` without `modulus`, `crypto pki authenticate …` and `key config-key …` (also `ke co…`); prompt changes: `prompt …` and `service prompt …`; `line con …` and `line 0` (any number of zeros); `tclsh`, `shell …` (also `sh` followed by words), `alias …` down to `al`, `kron …`, `event …`; and `crypto key zeroize …`. `?` is forbidden, because it prints help and leaves the line pending. No commit; `discard` is `end`. Every `% ` line is an error, such as `% Invalid input`, `% Duplicate …` or `% Command rejected …`, except these known information lines: `% Generating …`, `% The key modulus …`, `% Key pair was generated …`, `% You already have RSA keys …` and `% Interface … IP address … removed due to enabling VRF …`. Any parenthesised prompt, such as `R1(config-if)#` or `R1(dhcp-config)#`, is configuration mode, except the Tcl shell `R1(tcl)#`. The session check runs `show users \| include ^\*`, which prints only the line marked `*`, so a long list of sessions cannot page: that line must be the console (`con 0` or `CTY`), not a `vty`. |
| `vyos` | Only `set` with at least one path word, `delete` with at least two, and `comment` with a path and a quoted text, each verb written in full; `edit`, `run`, `load`, `merge`, `copy`, `rename`, `rollback`, `commit-confirm`, `save` and every abbreviated verb are refused. A quoted value may only end the line. Path words must not start with `-`. VyOS configuration mode expands each path word to the keyword it abbreviates (`set sys login us x auth …` is `set system login user x authentication …`), so each refused path below also refuses every abbreviation of its words, at their place in the path. Values (names, descriptions, levels, addresses) are never matched. Refused paths: `system image` and `system console`; programs run as root: `system task-scheduler`, `service event-handler`, `container`, `high-availability vrrp group\|sync-group X transition-script` and `… health-check script`, `high-availability virtual-server X real-server Y health-check script`, `load-balancing wan hook`, `load-balancing wan interface-health X test Y test-script`, `interfaces openvpn X openvpn-option`, `service pppoe-server\|ipoe-server\|l2tp-server\|sstp-server\|pptp-server extended-scripts`, `service snmp script-extensions`, `system sysctl`, `service ids ddos-protection alert-script` and `service salt-minion`; sign-in changes that can lock the console out or demote its user: anything under `delete system login`, `set system login user X authentication\|disable\|operator-group\|level` for any user (a new user cannot be told from an existing one, so the user changes sign-in settings), and `set system login radius\|tacacs`; leaving the lab: `service console-server`, `service https api`, `service tftp-server`, `service config-sync` and `system config-management commit-archive`. A line is also refused when a quoted chunk, split into words, completes one of these paths (`set system 'login user vyos authentication …'`); a quoted description in a value position is fine. Also refused: any other `-script` or `-scripts` keyword followed by a program path (a name or description ending in `-script` is a value and is allowed), any line containing `://`, and a word starting with `#`, which starts a shell comment. A short word is refused only where it can abbreviate a refused keyword at that place: for example `set system c …` (could be `console`), `set service s …` (`salt-minion`) `set system login user X l …` (`level`) or `… health-check s …` (`script`; ping health checks such as `health-check interval 5` stay allowed); write such words in full. Other user settings, such as `full-name`, stay allowed. The characters `` $ ` \ ; & \| < > ! * ? ~ { } ( ) [ ] `` are forbidden, because the VyOS shell would expand or interpret them. The session check runs `tty`: the answer must be a serial device (`/dev/ttyS<N>` or `/dev/console`), not a pseudo-terminal such as `/dev/pts/0`. `commit` is `commit`; `discard` is `exit discard`. Errors: `Invalid command`, `Incomplete command` and `Ambiguous command`, `Set failed`, `Delete failed`, `Comment failed`, `Commit failed`, `Save failed`, `Configuration path: […] is not valid` and `[[…]] failed`. |

### How a configuration run works

A configuration run follows the same rules as a command run: the same console checks, sign-in, one run per user, and use of your own open console only while it sits at its idle prompt. It then:

1. runs the profile's `session_check`, if it has one, before anything else: when no line of the answer passes, the run stops with `nested_session`, and the check is the only thing typed, because the console belongs to another device. A run that stops before turning paging off never restores paging;
2. turns paging off and runs `config_enter`;
3. types each line, waits for a configuration-mode prompt, and checks the answer for errors;
4. runs `commit`, then `config_exit`;
5. if a save was requested, runs `save` from the idle prompt;
6. restores paging.

A request with no lines and a save only saves: it runs the session check, turns paging off, runs `save` from the idle prompt and restores paging, without entering configuration mode. A request with no lines and no save is refused.

A line error, a commit error, a line that leaves configuration mode, or a line that asks a question stops the run. Leaving configuration mode means any recognized prompt other than a configuration prompt, such as the idle prompt, user EXEC or the IOS Tcl shell. A question is a line in the profile's `confirm` mode, such as `[confirm]` or `[yes/no]`. The line fails with `needs_confirmation`, and while backing out the run answers no (`no` at `[yes/no]`, `n` at `[confirm]`) so the console is not left waiting. Command runs do not use the `confirm` mode, so a `show` output line that ends in `[confirm]` does not end them. The remaining lines are not sent, `discard` runs and paging is restored. A step that outlives `limits.step_timeout`, or a run that outlives `limits.run_timeout`, is stopped with the profile's interrupt key first, except a commit or save: the run never interrupts one, and waits for its prompt instead. A run cancelled by its caller backs out the same way. If the console shows an unknown prompt that ends in `)#`, `discard` still runs.

The result reports each line as `ok`, `error`, `unknown` (typed, but the run ended before the device confirmed it) or `not_sent`. `changes_sent` says whether any line, commit or save reached the device; a failed run without one, such as a `nested_session`, configured nothing and can be run again. `committed` and `saved` are unknown when a commit or save was typed but never confirmed. `rolled_back` says whether the typed lines were undone. A profile with a commit flow rolls back uncommitted lines through `discard`; after a commit that failed, `rolled_back` is unknown, because parts of it may have been committed.

The result's `prompt` is the device prompt the run started at, so it shows which device received the lines. If a later prompt names another host, for example because a session to another device opened on the console, the run stops with `prompt_changed` and types no more lines. It backs out only from a configuration or idle prompt it recognizes, without interrupt or redisplay keys. An IOS `hostname X` line (or an abbreviation such as `hostn X`) or a VyOS `set system host-name X` line may change the host to the name it sets. A caller that knows which device it means can pass the expected host name: if the idle prompt names another host when the run starts, the run is refused with `wrong_device` before it types any command of its own.

A console waiting for an answer to a question (`[confirm]` or `[yes/no]`) when a run starts is refused with `console_needs_answer`: answer the question in the console, then try again. The server never answers it. On IOS each line takes effect as it is typed, so after a failure lines reported as `ok` stay applied and `rolled_back` is false; `discard` only leaves configuration mode.

The run's revision, stored in the run record and the audit log, hashes the lines together with a random value chosen for each run, so it cannot be used to test guesses at a secret. The run record lists each line with everything after its first word redacted, as the line would be redacted when echoed at a configuration prompt. Step labels and failure messages name a line by its number, never by its text. Wherever the device's answer repeats a line or part of it, as in IOS `% Ambiguous command: "…"`, it is replaced with `[redacted]` in the line's output and in the run's message, on top of the profile's patterns. Replaced are the line's text from each word after the first to the end (at least 6 characters) and each quoted value in it (at least 3 characters). When the echo of a long line is garbled because IOS scrolled it sideways, the echo is dropped from the line's output. The result itself holds the lines as the caller sent them; store or show its redacted copy instead. A console recording made during the run records the redacted lines as keystrokes. The device's echo of each line is kept in the recording as the console showed it: the assistant's recording tools redact it when they read it, but the recording download and viewer in the web UI show it unredacted, as they show anything typed on a console.

## Snapshots

The optional `snapshot` section lets the lab assistant's [Autonomous mode](../user-guides/lab-assistant.md#autonomous-mode) keep a node's configuration before its first console change, compare it with later exports, and put it back. The server alone runs these steps: no model or user sends them.

| Key | Required | Meaning |
| --- | --- | --- |
| `export` | yes | Exactly one command that prints the configuration as text. It must be a command the profile classes [read-only](#verbs). Its output is redacted like any command output and kept in the backend's memory only, never in the run's files. Before it is kept or compared, asynchronous log lines such as `*Dec  3 04:04:43.049: Rollback:Acquired Configuration lock.` are dropped wherever they appear, and so are blank lines and prompt lines at its end. |
| `export_errors` | no | Up to 32 patterns for the device rejecting the export command, such as `% Invalid input`. Without it, the profile's `errors` are used. They are looked for only in the first 4 lines of the answer (from the echo), not counting asynchronous log messages such as `*Dec  3 10:00:00.001: %LINK-3-UPDOWN: …`: the configuration itself may hold any text, such as a banner line that starts with `% `, and is never checked for errors. |
| `export_end` | no | A pattern for the last line of a complete export, such as IOS `end`. The export is cut after the last line that matches, so a prompt or log lines the console printed after it are not kept. An export without such a line was cut short and fails the snapshot (`export_incomplete`). A log line never counts as that line. |
| `max_chars` | no | The longest export kept, from 1024 to `limits.max_output_bytes` (default 200000, or `max_output_bytes` when smaller). A longer export fails the snapshot, and nothing after it runs. |
| `ignore` | no | Up to 32 patterns for lines left out when two exports are compared, such as timestamps or byte counts. |
| `checkpoint` | no | Up to 8 steps that copy the running configuration to a file on the device. |
| `checkpoint_errors` | no | Up to 32 patterns for lines that fail a checkpoint step, on top of the `config` errors. |
| `restore` | no | Up to 8 steps that replace the running configuration with the checkpoint file. Needs `checkpoint`. |
| `restore_errors` | no | Up to 32 patterns for lines that fail a restore step, on top of the `config` errors. |
| `restore_success` | no | A pattern one line of the restore's answers must match, or the restore fails with `restore_unconfirmed`. |

Each `checkpoint` and `restore` step is `{send, expect}`. `send` is literal text, or empty for Enter alone. `{{snapshot}}` is its only placeholder: the file name, which the server generates for each snapshot as `nova-` followed by 12 lowercase hexadecimal digits and `.cfg`, and which nothing else can set. Each flow must name the file somewhere and end at the idle prompt. `expect` is `ready` (the idle prompt), `config` (a configuration-mode prompt, which needs a `config` mode) or a pattern for the line the step leaves the console at, such as a question the next step answers. Such a pattern is checked after the profile's own modes, so a question the profile already knows, such as a `confirm` question, is never taken for it.

### How snapshot runs work

Snapshot, export and restore runs follow the rules of a [configuration run](#how-a-configuration-run-works): the same console checks, sign-in, one run per user, the session check, the device check, paging off and back on, and backing out after a failure.

- A **snapshot** runs the `export` command, then, when the profile has one, the `checkpoint` steps with a new file name. It succeeds only when the export completed within `max_chars` and every checkpoint step ended at its expected prompt without an error. A question that no step expects, such as a request to overwrite an existing file, fails it; backing out answers it no. Names are never reused.
- **Backing out at a step's own question.** When a run fails or is cancelled while the console sits at a question a step expects, such as IOS `Destination filename [nova-….cfg]?`, backing out sends Enter and no interrupt key: on IOS anything typed there becomes the file name, and `^C` is ignored, so Enter, which finishes the run's own checkpoint file and nothing else, is the only clean way back. A `[confirm]` question that follows is declined with `n`; the run never sends Enter or an interrupt key to it, because IOS ignores the interrupt there and the next Enter would confirm.
- An **export** runs the `export` command alone, to compare the node with its snapshot later.
- A **restore** runs the `restore` steps with the snapshot's file name, then the `export` command, so the result shows how far the node now differs from the snapshot. It saves nothing, so the node's startup configuration is not touched: anything saved there stays, and a reload brings it back. During a restore the console may show the host name of the snapshot as well as the current one, so a restore that sets the host name back is not taken for another device. A restore that fails in configuration mode backs out through `discard`. Once the restore takes a shared console, the backend keeps the device connection open if the browser viewer disconnects.

The checkpoint file name is masked as `nova-[redacted]` in the run record and wherever the server redacts console text, including the recordings and run messages the assistant reads.

### Shipped snapshot steps

| Profile | Export | Checkpoint | Restore |
| --- | --- | --- | --- |
| `ios` | `show running-config`, which must contain its `end` line, failed only by `% Invalid input`, `% Incomplete command`, `% Ambiguous command`, `% Unknown command` or `% Bad command` at the start of its answer; the `Building configuration…`, `Current configuration…`, `! Last configuration change…`, `! NVRAM config last updated…` and `ntp clock-period` lines are ignored | `copy running-config unix:{{snapshot}}`, which asks `Destination filename [nova-….cfg]?`, then Enter; it prints `… bytes copied`. Any `%` line, such as `%Error opening …`, fails it. | `configure replace unix:{{snapshot}} force`, which asks nothing and must print `Rollback Done`. `Rollback aborted`, `failed to apply`, `Could not open file` (as in `Error: Could not open file unix:… for reading`) and `% Invalid input` fail it. |
| `vyos` | `show configuration commands`, failed only by `Invalid command`, `Incomplete command` or `Ambiguous command` at the start of its answer | `configure`, `save /config/{{snapshot}}`, `exit`, then `sudo -n chmod 0640 /config/{{snapshot}}` from the operational prompt: `save` writes a file only root may read, and `load` as the console user needs it readable through the configuration group. A `sudo:` or `chmod:` line, `Permission denied` or `No such file` fails it. | `configure`, `load /config/{{snapshot}}`, `commit`, `exit`. `No configuration changes to commit` is a success. `Load failed`, `Commit failed`, a `PermissionError`, `Permission denied`, `No such file` (as in `No such file /config/…` for a missing file) and `does not exist` fail it. |

`show running-config | redirect unix:…` is not used on IOS: the file it writes starts with the `Building configuration…` lines, and `configure replace` then reports the rollback as aborted. A filtered redirect writes no file at all.

## Redaction

The assistant can read the tail of the caller's own open console even when the node has no profile. Running commands requires a profile. Terminal framing is removed first: escape sequences, control characters, and the space and carriage return or backspace a console writes where a typed line wraps at the screen edge, so a keyword split by the wrap is whole again. The carriage return form counts as a wrap only after at least 40 characters, so a prompt drawn after a bare carriage return keeps its own line. Console text the assistant reads is then processed in three steps:

1. Every private key block becomes one `[redacted private key]` line, from its `-----BEGIN … PRIVATE KEY-----` line (any key type) or `-----BEGIN OpenVPN Static key V1-----` line through the matching END line. A block without its END line is withheld to the end of the text. An END line whose BEGIN line is missing, for example because it scrolled out of a console tail, withholds every line before it. This pass applies to every profile and needs no pattern.
2. A JSON object under a secret key that spans several lines, as PAN-OS prints an uncommitted change (`"snmp-community-string":`, `{`, `"@dirtyId":"1",`, `"…"}`), keeps its braces, keys and `@` attributes; every other line of it becomes `[redacted]`, up to the closing brace or the next prompt. This pass applies to every profile and needs no pattern. For a profile with `keyless_json`, `value` also counts as a secret key, and a string alone on a line is replaced too unless a key above accounts for it; after a `| match` or `| except` filter, every such string is replaced.
3. The `redact` patterns run on each line on its own. Each pattern replaces every match on the line: group 1 is kept, and the rest of the match becomes `[redacted]`. A line longer than 2048 characters is withheld whole. A profile's `redact_local` patterns run with them on that profile's own nodes.

Where the node's profile is unknown, and on top of the node's own profile everywhere the assistant reads console text, the server applies the `redact` patterns of every shipped profile together (never `redact_local` or `keyless_json`), plus built-in patterns: the name of a [snapshot](#snapshots) checkpoint file, and, for Linux and container consoles, `NAME=value` and `export NAME=value` where a `_`-separated part of the name is a secret word (`DB_PASSWORD`, `AWS_SECRET_ACCESS_KEY`, `psk`, `wpa_passphrase`, but not `KEYBOARD`), `/etc/shadow` password hashes, and JSON keys with underscores such as `"pre_shared_key"`. Those shared patterns and private-key block withholding provide best-effort redaction on a node without a profile. Unrecognized device-specific secret formats can remain visible. For a node that has since been removed from the lab, its platform is unknown, so the lab assistant's recording tools also apply every profile's `redact_local` and `keyless_json` rules. If redaction fails, the screen read returns `redaction_unavailable` without its text.

Write patterns that do not depend on where a line starts, so they also catch echoed commands such as `R1(config)#snmp-server community …` and prefixed lines such as the `+` and `-` lines of a configuration diff. These four forms appear in the shipped profiles.

| Form | Example pattern | Result |
| --- | --- | --- |
| Keyword and value | `(?i)^(.*?\b(secret\|password)[ \t]+)\S.*$` | `enable secret [redacted]` |
| `Name: value` table | `(?i)^(.*?\b(password\|community name)[ \t]*:[ \t]*)\S.*$` | `VTP Password: [redacted]` |
| JSON | `(?i)("(password\|key)"[ \t]*:[ \t]*")([^"\\]\|\\.)*` | `"password": "[redacted]"` |
| Command at a configuration prompt | `^([ \t]*+[A-Za-z0-9_.-]++\(config[^)]*+\)#[ \t]*+\S++[ \t]++)\S.*$` | `R1(config)#enable [redacted]` |

IOS accepts abbreviated commands, so a command echoed at a configuration prompt, such as `pass …` or `snmp-server comm …`, escapes keyword patterns. The shipped profiles keep the prompt and the first word of such a line and redact the rest. The `ios` profile does the same for the command column of `show archive log config`, the `CMD: '…'` lines of `show history all` and `logged command:` log messages.

Redaction runs on the server for every line of output, so keep patterns linear. Anchor a pattern at the line start where you can, use possessive quantifiers (`*+`, `++`) where backtracking cannot help, and put a cheap lookahead in front of a long list of keywords, such as `(?=[cps])` for words that start with `c`, `p` or `s`. A shipped test checks that every pattern handles a hostile 2048-character line in under 2 ms.

When a command prints secrets that no line pattern can recognize, such as a table of pre-shared keys, add the command to `deny` instead.

## Revisions

Each profile has a revision, a hash of its parsed content that changes whenever its rules change.
