# Boat sandboxes

`POST /hosts` with `{"provider": "boat"}` creates a Boat sandbox and returns
direct SSH coordinates. The response contains a per-host private key once.
The provider uses the public Boat HTTP API. It needs no Boat CLI or SDK.

Boat supplies an Ubuntu VM with passwordless sudo. Callers reach it over
Boat's external SSH path. With `BOAT_TAILNET=true` the host also joins the
tailnet; see [Tailnet](#tailnet). Off the tailnet, the secrets proxy must
accept connections from the sandbox.

## Configuration

Set `BOAT_API_TOKEN` to an API key with sandbox read, create, update, command,
SSH-key, and delete permissions. Templates also need saved snapshot read and
write permissions. The provider also reads deployment secrets from files
through the standard settings loader.

| Variable | Default | Purpose |
| --- | --- | --- |
| `BOAT_API_TOKEN` | Required | Boat bearer token |
| `BOAT_API_URL` | `https://boat.dev/api/v1` | API base URL |
| `BOAT_DEFAULT_IMAGE` | `default` | Native Boat image, or a named Boat snapshot |
| `BOAT_INSTANCE_TYPE` | `default` | `small`, `default`, or `large` |
| `BOAT_API_TIMEOUT` | `30` | HTTP timeout in seconds |
| `BOAT_PROVISION_TIMEOUT` | `300` | Readiness timeout in seconds |
| `BOAT_SNAPSHOT_TIMEOUT` | `1800` | Saved snapshot timeout of a template build in seconds |
| `BOAT_BOOTSTRAP_SSH_TIMEOUT_SECONDS` | `120` | SSH keyscan timeout in seconds. A template build waits this long for its builder's SSH. |
| `BOAT_TAILNET` | `false` | Join each host to the tailnet. The host keeps its Boat SSH address. |

`instance_type` in a host request overrides `BOAT_INSTANCE_TYPE`.
`image` selects a named Boat snapshot. The reserved value `default` selects
the native image. OCI images and custom disk sizes are unsupported. A named
snapshot must retain Bash, sudo, SSH, and the standard Ubuntu certificate
tools.

## Tailnet

With `BOAT_TAILNET=true`, provisioning needs the `TAILSCALE_` settings
from [Networking](networking.md). The tailnet SSH policy must let callers
log in as `user`.

Drukbox writes the environment and runs the tailnet bootstrap in one
command through the command API. The script goes in on the command's
standard input. Boat keeps the text of a command in the sandbox's history
for 24 hours, and it does not keep the input. On the native image the bootstrap first
installs Tailscale (see [Networking](networking.md)), so Boat stops the
command after 600 seconds, its longest limit, instead of 120. The
bootstrap starts `tailscaled` with systemd and joins the tailnet with
Tailscale SSH. Drukbox waits for the device and scans the host keys on
the tailnet and on the Boat SSH address.

A template built with `BOAT_TAILNET=true` installs Tailscale before the
setup script and clears its state, so its hosts skip the install and do
not share a Tailscale machine key.

The systemd `tailscaled` needs a TUN device, which gives programs in the
sandbox routes to the secrets proxy on the tailnet. Boat does not document
`/dev/net/tun`. Without it, `tailscaled` does not start and provisioning
fails.

## Templates

A template is a Boat saved snapshot. `POST /templates` with
`{"provider": "boat"}` builds one:

1. Drukbox creates a builder sandbox from `base_image` with snapshots on,
   because Boat cannot save a sandbox created without them. `base_image` is
   `default` or a named snapshot, as for a host. Drukbox takes the name
   as fixed. After a save under the same name, delete the template to
   build it again.
2. It connects over SSH, pinned to the host key that Boat returns. The
   build fails if Boat returns none. Unlike
   the command call that provisions a host, SSH puts no time limit on the
   script. It removes the builder's key from `~/.ssh/authorized_keys`, so
   hosts booted from the snapshot do not accept it. It writes the setup
   script to a file and runs it with `sudo sh` and no stdin, then flushes
   the disk with `sync`. The script's output becomes the build step.
3. It saves the builder under a name made from `SERVICE_LABEL`, the
   template label, and a hash of the base image and the setup script. It
   polls the snapshot until Boat reports it `ready`.
4. It deletes the builder, also when the build fails. A builder whose
   create response was lost is found by its name,
   `SERVICE_LABEL:template-builder:<id>`. A deletion that fails, or a build
   whose process dies, leaves the builder behind. The janitor deletes every
   builder once no Boat build is in flight.

A failed script fails the template. Its exit status and the end of its
output are in `last_error`. A snapshot status other than `saving` or `ready`
fails the template too. `TEMPLATE_BUILD_TIMEOUT` bounds steps 1 and 2.
`BOAT_SNAPSHOT_TIMEOUT` bounds the save on its own, because Boat refuses to
delete a snapshot while it saves. A save that fails deletes the snapshot it
started. A save still running at the timeout stays at Boat, and `last_error`
names it. A host created from the template boots
with `from` set to the snapshot name. Deleting the template, or the janitor
reaping it, deletes the saved snapshot. A snapshot that is already gone
counts as deleted.

Saving needs Boat's $100 plan. On a lower plan, `last_error` names
`HTTP 403 plan_required`. Every Boat API error names Boat's error code this
way, never the error message. The plan includes 50 saved snapshots. Boat
charges each extra one by the day.

The provider sets `noEnv: true`. Boat account credentials, repositories, and
secret files do not enter the sandbox. Drukbox writes its environment through
the command API and installs the proxy CA before it returns the host.

## Lifecycle

The provider sets `ttlSeconds: null` and disables snapshots for a host.
Drukbox leases and the janitor own host expiry. Provisioning fails if Boat
imposes an archival deadline, for example on a restricted account.

The create request sets the Boat display name to `SERVICE_LABEL:host-name`.
Drukbox uses this exact name for teardown and follows every page of the
sandbox list. Keep `SERVICE_LABEL` stable while hosts exist.

Create requests use a stable idempotency key. The adapter retries transport
failures with the same body and key. If all attempts fail before Boat returns
an ID, reconcile the request in Boat before another allocation. Boat retains
idempotency keys for 24 hours. A failed provision attempts immediate deletion.
The error retains the resource ID when Boat returned one.

Deletion submits the permanent-delete operation with the exact sandbox ID
in the confirmation header. Boat owns the accepted background purge. Archive
is not used, and no snapshot is retained for a new sandbox. A source named
snapshot remains independent.

`GET /doctor` uses one read-only sandbox list request.

## API evidence

- [Boat API and idempotency](https://docs.boat.dev/api/v1)
- [Create sandbox](https://docs.boat.dev/api/reference/sandboxes/create-sandbox)
- [SSH key and coordinates](https://docs.boat.dev/api/reference/agent/configure-sandbox-ssh-key)
- [Permanent deletion](https://docs.boat.dev/api/reference/sandboxes/permanently-delete-sandbox-data)
- [Machine capabilities](https://docs.boat.dev/machines)
- [Saved snapshots](https://docs.boat.dev/snapshots/templates.md)
- [Save a saved snapshot](https://docs.boat.dev/api/reference/snapshots/save-saved-snapshot.md)
- [SSH access](https://docs.boat.dev/ssh-access.md)

Provider and HTTP tests use mocked responses. They do not prove live account
permissions, SSH connectivity, the tailnet join, proxy access, or provider
capacity.
