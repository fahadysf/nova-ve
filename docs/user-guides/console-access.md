# Console access

nova-ve uses Apache Guacamole for HTML5 consoles. Telnet, VNC, SSH, and supported RDP backends all open through Guacamole so you only need a browser. An HTTP or HTTPS console opens the node's own web page.

## Opening a console

1. Start the node (right-click → Start, or use **Start all nodes**).
2. Once the status dot turns **running** (emerald), right-click the node and pick **Console** — or **2nd Console** if the node has a secondary console configured.
3. The Guacamole pane opens in the lab's console workspace.

## Console credentials

An HTML5 console can sign in for you. Save the credentials while the node is stopped, in the node editor:

- **Telnet console**: the **Console sign-in** section. Its username and password are typed at the console's login prompt, and the lab assistant uses the same sign-in.
- **SSH console**: the same **Console sign-in** section; its username and password sign in the SSH session.
- **VNC console**: the VNC password.
- **RDP console**: the username, password and domain, with the security mode and whether the server certificate is ignored. A nova-ve desktop image signs in with its own account when no password is saved.

Values are stored encrypted in the account-bound vault and never shown again; the node reports whether a password is saved. Type a new password to replace it, or select **Clear saved password**. A personal access token cannot save or clear console credentials. Deleting a node or a lab removes its saved credentials, and a lab file copied elsewhere carries no passwords.

## Native clients (optional)

With the external-console toggle enabled, console launches emit `telnet://`, `vnc://`, `rdp://` or `ssh://` links for your OS protocol handler instead of opening the embedded workspace, provided your desktop has a handler registered for the scheme. Links advertise *External console host* (System → Settings); with that setting empty, these launches stay in the browser. An HTTP or HTTPS console opens its web address in a new tab: the configured host, or for a node on the controller host the host name from your browser's address bar. A node placed on another compute host needs the setting.

Every running node's console also listens directly on the nova-ve host in a fixed per-protocol port range — telnet/serial 15000–20000, VNC 25000–30000, RDP 35000–40000, SSH 20001–24999, HTTP and HTTPS 30001–34999 — so you can dial a console by hand from any client. The advertised links use the configured console host.

## Terminal fonts

nova-ve ships three Nerd Font families for in-browser console sessions (plus Roboto Mono): **JetBrainsMono Nerd Font Mono**, **FiraCode Nerd Font Mono**, and **MesloLGS Nerd Font Mono**. Terminal text is rendered server-side by guacd, so these fonts work in any browser.

- **Default**: pick one in System → Settings → *Terminal font* — applies to new console sessions after the backend restarts.
- **Per session**: open the Guacamole client menu (Ctrl+Shift+Alt) → Terminal behavior → **Font name** — the field offers the shipped fonts as dropdown suggestions, and accepts any font family installed in guacd.

The text and background colors of a console come from the active appearance theme; see [Appearance themes](appearance.md).

## Layout modes

The top bar has a **Console layout** selector with two modes:

| Mode | Behaviour |
|---|---|
| **Tabbed** | Console sessions open as tabs in one draggable, resizable window over the topology canvas. The tab count appears as a pill in the top bar (`{n} consoles`). |
| **Floating** | Each console opens as its own draggable, resizable window. Useful when you want side-by-side consoles. |

You can flip modes any time — existing consoles re-flow into the new layout.

## Switching and reloading consoles

Click a console tab or focus it and press Enter to restore input focus to the selected same-origin Guacamole console. Select **Reload** to open a fresh session for the selected console with the same primary or secondary target.

Background topology resnapshots preserve open console sessions for nodes that remain running. Leaving the lab or refreshing the browser page clears the console tabs. Reopen the consoles when you return.

These console actions leave the node running.

## Running a snippet from the console

Built-in telnet consoles have a **Run snippet** action next to the record button. It runs a reviewed set of commands on *that* console — the one you are looking at — and saves chosen outputs as text files, for example the running configuration. The run takes the console's input until it finishes; keystrokes typed meanwhile are ignored. It starts only from an idle prompt, never presses Enter for you, and refuses with a reason when the console is not ready. The picker lists snippets whose image filters match the node first, followed by other snippets for that console. See [Console snippets](console-snippets.md).

## Console types per runtime

| Runtime | Default console | Notes |
|---|---|---|
| Docker | Telnet, VNC, RDP, SSH, HTTP or HTTPS | Container must run a matching service on the configured container-side port. VNC images can override the port with `vnc_port`; RDP defaults to container port `3389`. An SSH, HTTP or HTTPS console reaches the service through a port forward to the container. |
| QEMU/KVM | VNC, telnet, SSH, HTTP or HTTPS | VNC is the expected graphical console for desktop/server guests such as Windows. QEMU RDP is not advertised because RDP runs inside the guest OS and needs guest IP and credential handling. An SSH, HTTP or HTTPS console reaches the guest through a port forward. |
| IOL / Dynamips | Telnet | Vendor IOL and Dynamips images speak telnet on a per-node port. |

The exact console type is template-defined and constrained by node type. A node can also declare a **secondary console** (any other console the node type supports, set in the node editor); it takes effect at the node's next start and gets its own **2nd Console** entry in the context menu.

## SSH and web consoles

An SSH, HTTP or HTTPS console is a port forward to the node. The node needs a path to the host for it: a management NIC, an uplink interface, or an interface on a lab network that has a bridge subnet. A node without a path refuses to start, and the error names the interface. See [Port forwards](port-forwards.md).

The host port of the console comes from the range of its mode: 20001–24999 for SSH, 30001–34999 for HTTP and HTTPS. The node's info panel lists it. To reach the service on another port than 22, 80 or 443, add a port forward for that port in the node editor and bind it to the primary or the secondary console.

An SSH console opens as a terminal in the console workspace.

## Closing / minimizing

- **Tabbed mode** — click the × on a tab to close it, or the minimize button to send the workspace to a docked bar. When closing a tab removes keyboard focus, the visible console receives it. Other tabs keep their sessions.
- **Floating mode** — each window has its own header with close / minimize / maximize controls.

Closing a console drops the Guacamole session; it does **not** stop the node. Re-opening reconnects.

## Why is my console blank?

A few common causes:

- **The node is not running yet.** Wait for the emerald running status dot.
- **Telnet console: the container has not bound its telnet server yet.** Give it 1–2 seconds after start; the bundled alpine-telnet image takes a moment.
- **VNC console: the guest has not produced display output yet.** Give the appliance or OS installer time to boot; if it stays blank, verify the template is using a VNC console.
- **Docker RDP console: the container is not serving RDP on port `3389`.** Use a VNC/telnet console instead, or use an image that actually starts an RDP service.
- **Guacamole-side issue.** Check the Guacamole container log on the host: `sudo docker compose -f /var/lib/nova-ve/nova-ve-git/deploy/compose/guacamole-compose.yml logs --tail 100 guacamole`. See [Troubleshooting](../operations/troubleshooting.md).
