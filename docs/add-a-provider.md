# Add a VM provider

Mirror an existing package as you go: `src/providers/exe/` for an
HTTP-API provider, `src/providers/aws/` for an SDK-backed provider
with optional dependencies. Why the contract is shaped this way is
covered in [Architecture](architecture.md).

## 1. Create the package

```text
src/providers/<name>/
  __init__.py      # registers the factory
  settings.py      # provider-owned pydantic-settings
  api.py           # thin client for the provider's API/SDK
  provider.py      # VMProvider implementation
  exceptions.py    # provider-local exception types
  tests/
```

## 2. Settings

Define a `BaseSettings` subclass with `env_prefix="<NAME>_"`. When the
provider holds a secret, subclass `core.settings.ProviderSettings`, which
reads `/run/secrets` and keeps input values out of errors. Required fields
stay bare so a misconfigured deployment fails loudly at construction.
Standard knobs every provider carries:

- `default_image` — used when the caller omits `image`
- `bootstrap_ssh_timeout_seconds` — ssh-keyscan retry budget tuned to
  the provider's boot time
- `ssh_username` — the in-VM user callers SSH as. Only for a provider whose
  image lets the operator choose it; otherwise take it from the API or return
  `root`

## 3. API client

Keep `api.py` a thin wrapper: endpoints, auth, transport errors, and
status-to-exception mapping. Raise the package's own exception types
(subclassed from a common base) — see `providers/aws/exceptions.py`.
No sync HTTP clients or blocking calls; everything in the request path
is async.

## 4. Provider

Subclass `providers.base.VMProvider[<Name>Settings]`, set `self.settings`, and
implement:

- `name: ClassVar[str]` — the registry key and `DEFAULT_HOST_PROVIDER`
  value
- `diagnose_hint: ClassVar[str]` — remediation slug shown on a failed
  `/doctor` probe
- `create_vm(...) -> VMCreateResult` — return the SSH coordinates;
  populate `private_key` only if the provider mints per-VM key
  material (it is returned once and never persisted)
- `delete_vm(name)` — raise `ProviderNotFoundError` for unknown VMs
- `from_settings()` — classmethod that builds the provider from its settings;
  the registry calls it as the factory
- `ServiceCapability`, only for a provider that runs a host with a service:
  `create_service(...)` returns the HTTP address in `http_host` and
  `http_port` of `VMCreateResult`, `get_service_exit(name)` says how a
  service stopped, and `service_ready_timeout_seconds` bounds the wait
- `diagnose() -> str` — one cheap, read-only call that proves auth and
  reachability (whoami / caller-identity class). Return a short detail
  string; raise on failure and let the orchestrator classify it
- `aclose()`

Make each exception of the package a subclass of a type in
`providers.exceptions`, such as `ProviderTransportError`, as
`providers/hetzner/exceptions.py` does. Then an error needs no translation.
Subclass `ProviderNotFoundError` only for an error that proves the VM or the
image is gone, because a teardown reads it as success. Translate errors of
other libraries, such as `OSError`. Nothing outside the package may import the
provider's exception types.

Tag created resources with `SERVICE_LABEL` (default `drukbox`) so
operators can answer "what does this deployment own?".

## 5. Register

In the package `__init__.py`:

```python
from providers.<name>.provider import <Name>Provider
from providers.registry import register_vm_provider

register_vm_provider(<Name>Provider)
```

Add an import line in `src/providers/__init__.py`. If the provider
needs optional dependencies, import the SDK in `try`/`except ImportError`,
register in the `else` branch, and add an optional extra in
`pyproject.toml` — mirror `providers/aws/__init__.py`. The Dockerfile
installs `--all-extras`, so the shipped image carries every provider.

## 6. Optional capabilities

Every provider gets the proxy in `secrets` by default. The sandbox gets a
placeholder, the proxy address, and the proxy's CA in `env`, like every other
variable. The provider has two jobs: put `env` where every session can read it,
and install the CA. On Linux the first is `/etc/environment`, which PAM reads
at login, and `providers.environment.get_persist` writes it.
`providers.environment.get_install_ca` writes the second, with `sudo` when the script
runs as a user. The cloud providers get both from `environment.get_cloud_init`. A
provider with a secret store of its own, such as docker-sbx, implements
`SecretInjectionCapability` itself.

Do not add provider-specific fields to the host schema. Add a capability
instead.

Set `max_lifetime` when the provider stops every VM after a fixed time. No
lease then ends later than that time.

Override `get_sleeping_vms` when the provider stops an idle VM and starts it again
on the next connection. `HOST_LIMITS` does not count an active host whose VM
it names.

Set `tailnet = True` when the provider's hosts have no public SSH address.
A provider that offers both paths reads a `<NAME>_TAILNET` setting into
`self.tailnet`, like `providers/hetzner/`.

## 7. Tests

- Unit-test the provider with a mocked api object
  (`MagicMock`/`AsyncMock`), mirroring `providers/aws/tests/`.
- Wire-test the API client with `respx` if it speaks HTTP, mirroring
  `providers/exe/tests/test_api.py`.
- Add a `tests/test_diagnose.py` covering the happy path and that
  failures raise.
- Run the repo checks: `uv run ruff check`, `uv run ruff format
  --check`, `uv run pyright`, `uv run pytest`.

## 8. Conformance against a live deployment

Point the black-box suite at a deployment running with
`DEFAULT_HOST_PROVIDER=<name>`:

```bash
SERVICE_URL=http://localhost:8780 SERVICE_TOKEN=... DEFAULT_HOST_PROVIDER=<name> npm --prefix api-tests test
```

It provisions a real host, waits for `active`, and tears it down. Use
disposable infrastructure.

## 9. Document

Add the provider's env vars to the configuration reference in
[Deploy](deploy.md).
