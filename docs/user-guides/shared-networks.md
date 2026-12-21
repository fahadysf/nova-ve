# Shared networks

A shared network lets nodes in different labs connect through one network. The
network stays in the lab that created it. Other labs join it and attach their
own nodes, and every attached node is on the same layer 2 segment.

## Share a network

1. Right-click the network and choose **Make shared**. A check mark in the menu
   and a small icon on the network box show that it is shared.
2. Open the other lab, choose **Add → Network → Shared network**, pick the
   network, and give it a name in this lab.
3. Attach node interfaces as usual.

Any signed-in user can join a shared network, so share only what other labs may
reach. **Network Info** lists the labs on the segment and every connected
interface.

Isolated bridges and NAT-Clouds can be shared. A shared NAT-Cloud keeps one
subnet, one DHCP scope, and one pool of static addresses for all labs.
Bridge-Cloud networks already span labs through their host bridge, so the option
is disabled for them.

## Stop sharing

Delete the joined network in each of the other labs, then right-click the
network and clear **Make shared**. Deleting a joined network never affects the
lab that owns it.

While another lab uses a shared network, you cannot stop sharing it, delete it,
or delete its lab or folder. The message names the labs that use it.

## Duplicate MAC addresses

Two nodes with the same MAC address cannot share a segment reliably. New QEMU
nodes get addresses that differ between labs. QEMU nodes created by an earlier
release were numbered per lab, so node 1 in two labs can have the same address.
**Network Info** shows a **Duplicate MAC addresses** warning that lists each
address and its endpoints as `lab / node interface`. To fix a duplicate:

1. Stop one of the nodes and identify the interface attached to the shared
   network. Interface indexes are zero-based, so the first interface is `0`.
2. Set a unique, nonzero unicast address on that interface with
   `PATCH /api/labs/{lab}/nodes/{node_id}/interfaces/{interface_index}`. For
   example, with `NOVA_URL` set to your nova-ve base URL and `NOVA_TOKEN` set
   to the `access_token` returned by `POST /api/auth/login`:

   ```sh
   curl --fail-with-body -sS -X PATCH \
     "$NOVA_URL/api/labs/routing.json/nodes/2/interfaces/0" \
     -H "Authorization: Bearer $NOVA_TOKEN" \
     -H 'Content-Type: application/json' \
     --data '{"planned_mac":"02:00:00:00:00:01"}'
   ```

   If the address is already planned on the network, the request returns `409`
   and a `suggested_mac` you can use instead. The MCP `update_interface` tool
   accepts the same `planned_mac` change.
3. Start the node. **Network Info** refreshes automatically, and the warning
   disappears when no address is shared by multiple endpoints.
