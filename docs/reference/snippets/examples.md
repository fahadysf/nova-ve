# Examples

Create a custom snippet under **Snippets → New snippet** in the lab, or under **Library → Snippets**. Each example is one complete definition with its own ID. Check the node's image name, console role, and device command syntax before running it. [YAML definition](definition.md) · [Operator guide](../../user-guides/console-snippets.md)

These definitions were checked with nova-ve's parser, command renderer, and simulated Telnet consoles. Device output varies with the software version and configuration. For a deployed snippet, verify the prompt, error lines, and output boundary on the target image.

## IOS-XE capture one interface's configuration

The shipped **Interface configuration** definition, `ios-interface-config`, uses the same sequence. This custom copy narrows the variable to a GigabitEthernet interface token and defaults to `GigabitEthernet1`. The capture needs the final `end` line, then the idle prompt. Choose only an interface name that exists on the device.

```yaml
version: 1
id: example-iosxe-interface
name: IOS-XE interface configuration
description: Save the running configuration of one interface.
console: primary
images: ['csr1000v*']
variables:
  interface:
    type: string
    description: Enter the interface name as shown on the device.
    default: GigabitEthernet1
    pattern: 'GigabitEthernet[0-9/]+'
prompt: '^[A-Za-z0-9_.-]+#[ \t]*$'
modes:
  exec: '^[A-Za-z0-9_.-]+>[ \t]*$'
  config: '^[A-Za-z0-9_.-]+\(config(-[A-Za-z0-9_-]+)?\)#[ \t]*$'
errors:
  - '^[ \t]*% .*$'
pager: '(?i)^[ \t]*--more.*$'
steps:
  - command: end
    when_mode: config
  - command: terminal length 0
  - command: show running-config interface {{interface}}
    capture: interface-config
    ends_with: '^end$'
restore:
  - command: terminal length 24
    label: terminal length
```

The default renders `show running-config interface GigabitEthernet1` and saves `interface-config.txt`. The restore sets paging to 24 lines after the main steps succeed. Adjust that value to the session setting you want to restore. [Cisco IOS XE command reference](https://www.cisco.com/c/en/us/td/docs/switches/lan/catalyst9300/software/release/17-18/command_reference/b_1718_9300_cr.pdf#page=2331)

The read-only **Running configuration** definition, `ios-running-config`, captures the entire running configuration. Its `show running-config` sequence and final `end` line were verified on Cisco CSR 1000V. Its download can include credentials and other sensitive configuration. [Run visibility](execution.md)

## PAN-OS routing table with optional echo

Open the operational prompt, which looks like `user@firewall>`. Use an image and routing mode that support `show routing route`. If the table is long, turn off CLI paging before running the snippet. The pager pattern below stops the run if paging still interrupts it. [PAN-OS CLI modes](https://docs.paloaltonetworks.com/ngfw/pan-os-cli-quick-start/get-started-with-the-cli/change-cli-modes) · [PAN-OS networking CLI](https://docs.paloaltonetworks.com/ngfw/pan-os-cli-quick-start/cli-cheat-sheet-networking)

```yaml
version: 1
id: example-panos-routes
name: PAN-OS routing table
console: primary
images: ['paloalto-*']
prompt: '^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+>[ \t]*$'
modes:
  config: '^[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+#[ \t]*$'
errors:
  - '^[ \t]*Invalid syntax\.?[ \t]*$'
pager: '(?i)^[ \t]*--more--.*$'
steps:
  - command: show routing route
    capture: routing-table
```

This example uses the default `require_echo: false`. A recognizable leading echo is stripped when present. The runner saves substantive output to `routing-table.txt` after the same operational prompt returns and stays quiet. Adjust the patterns to match the actual console transcript for your image. The no-echo capture path is covered by simulated console tests.

## IOS-XE strict echo with a delay

This example reads the device clock twice with a two-second gap and saves two artifacts. Use it on an idle privileged EXEC prompt that echoes the input. [Cisco IOS XE System Management Configuration Guide](https://www.cisco.com/c/en/us/td/docs/routers/ios/config/17-x/syst-mgmt/b-system-management.pdf#page=84)

```yaml
version: 1
id: example-iosxe-clock
name: IOS-XE clock before and after a delay
console: primary
images: ['regex:/csr[0-9]+.*/']
prompt: '^[A-Za-z0-9_.-]+#[ \t]*$'
errors:
  - '^[ \t]*% .*$'
require_echo: true
steps:
  - command: show clock
    capture: clock-before
  - wait: 2
  - command: show clock
    capture: clock-after
```

The outputs are `clock-before.txt` and `clock-after.txt`. Strict echo helps when the command echo is needed to delimit the beginning of the response. If the console suppresses or redraws the echo in a format the runner cannot recognize, omit `require_echo` to use prompt-based capture.
