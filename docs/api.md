# API

The OpenAPI schema is the canonical reference: a running service serves
interactive docs at `/docs` and the raw schema at `/openapi.json`. This
page is the orientation.

## Authentication

Every route except `GET /healthz` and the OpenAPI pages takes
`Authorization: Bearer <token>`. The token is an admin key from
`SERVICE_TOKENS` or a service account token. Only admin keys manage
service accounts. A missing token returns `401`, a rejected one `403`.

## Service accounts

`POST /service-accounts` with `{"name": "ci"}` returns
`{"name": "ci", "token": "drkb_...", "host_limits": {}}` once. Drukbox
stores only the name, the host limits, and the SHA-256 fingerprint of the
token. Names are 1–64 lowercase letters, digits, or hyphens. A duplicate
name returns `409`.
`POST /service-accounts/ci/rotate-token` returns `200` and a new token as
`{"name": "ci", "token": "drkb_..."}`. The old token stops working with that
call, and the account keeps its hosts. `DELETE /service-accounts/ci`
revokes the token on the next request and hands the account's hosts to
`admin`. A new account named `ci` starts with no hosts.

An account can have its own host limits, in the shape of `HOST_LIMITS`:
`{"name": "ci", "host_limits": {"exe": 3, "docker": 3}}` on create. Each
value is the most live hosts the account may hold on that provider, and `0`
allows none. A provider the limits do not name has no limit for the
account. Drukbox does not check the provider names. A negative value
returns `422`. `PATCH /service-accounts/ci` with
`{"host_limits": {"docker": 5}}` replaces the whole value and returns
`{"name": "ci", "host_limits": {"docker": 5}}` with `200`.
`{"host_limits": {}}` removes the limits. The next create applies the
change. A lower limit stops only new hosts: the account keeps the hosts it
has, and can renew them. A limit of `0` also refuses each renewal on that
provider with `503` and `CAPACITY`, so a leased host there ends with its
current lease. A permanent host stays.

`rotate-token`, `PATCH`, and `DELETE` return `404` for an unknown name. The
`admin` account exists from the migration, has no token and no host limits,
and cannot be removed: those routes return `409` for it. Admin keys act as
it.

## Endpoints

- `POST /service-accounts` · `PATCH /service-accounts/{name}` ·
  `POST /service-accounts/{name}/rotate-token` ·
  `DELETE /service-accounts/{name}` — admin keys only

- `POST /hosts` · `GET /hosts` · `GET /hosts/{id}` ·
  `POST /hosts/{id}/renew` · `DELETE /hosts/{id}`
- `GET /hosts/deleted?since=<ISO time>&until=<ISO time>` — the hosts deleted in a window
- `POST /templates` · `GET /templates` · `GET /templates/{id}` ·
  `DELETE /templates/{id}`
- `POST /http-proxies` · `DELETE /http-proxies/{name}` ·
  `POST|DELETE /http-proxies/{name}/hosts/{host_id}`
- `POST /hosts/{host_id}/secrets/{service}/refresh` — refresh one secret
- `GET /doctor` — read-only dependency diagnostics
- `GET /healthz` — unauthenticated liveness probe

Host responses carry `service_account`: the service account that created
or claimed the host, `admin` for an admin key, or `null` for an unclaimed
warm host. Callers cannot set it. A service account token reaches only
the hosts whose `service_account` is its own. `GET /hosts` lists only those
hosts. For the host of another service account, every route that takes a
host id answers `404`. A missing id gets the same answer. An admin key
reaches every host. Each service account has its own `Idempotency-Key`
values. The same key from two accounts creates two hosts.

`POST /hosts` takes `labels`, up to 16 pairs of strings that say what the
host is for. Drukbox stores them and reads none.

A delete marks the record of a host and keeps it for
`HOST_DELETED_RETENTION_DAYS`. A deleted host holds no secrets and no env,
and every route that takes a host id answers `404` for it. `GET
/hosts/deleted` lists the hosts deleted at or after `since` and before
`until`, oldest first. Each time needs an offset. Each host has its `id`,
`service_account`, `provider`, `labels`, `instance_type`, `cpu`,
`memory_gb`, `created_at`, `activated_at`, `claimed_at`, and `deleted_at`.
Use it to read how long each host ran. A service account token lists only
its own hosts. Percent-encode each time: a bare `+` in an offset reads as a
space.

`POST /hosts` takes `cpu` (vCPUs) and `memory_gb` to size the VM. exe and
docker-sbx honor both, and Vercel honors `cpu`. A request for a provider that cannot size a VM this way
gets `400` before any host or VM exists. A size the provider's account does
not allow fails the host: it goes to `error` with the provider's reason. A
request with no size gets the provider's default size. A sized request never
claims a warm host.

`POST /hosts` takes `egress`: `all`, the default, or `public`. A `public`
host reaches public addresses only. The docker provider alone offers it. For
another provider the answer is `400` before any host or VM exists. A `public`
request with `secrets` is refused with `400` as well: the secrets proxy
listens on a private address. A `public` request never claims a warm host. The
response carries `egress`, so a caller can confirm what it got. See
[Hosts with public egress](deploy.md#hosts-with-public-egress).

`POST /hosts` returns `503` with `CAPACITY` and `Retry-After` when the
provider has `HOST_LIMITS` live hosts, or when the caller's service account
has as many live hosts on the provider as its host limits allow. The limits
of the account hold for the claim of a warm host too. A live host is not in
`error` and has not expired. `HOST_LIMITS` also leaves out an active host
whose VM the provider stopped while idle. The limits of the account count
that host, because the next connection starts its VM again without the
check of `HOST_LIMITS`. So they also bound how many stopped VMs one caller
can start at once. A host limit of `0` gets the same `503`, so a caller
that waits on `Retry-After` waits until an admin changes the limit. The
admin key has no service account limit.

On docker-sbx, drukbox fetches an issuer's value at create. When the issuer
refuses it until a person acts, `POST /hosts` returns `422` with
`ISSUER_REFUSED`. The detail is the issuer's reason, for example that the
GitHub App is not on the repository. A retry gets the same answer until then.
On the other providers the create returns `201`, and the proxy answers `403`
with the reason when the sandbox uses the secret.

## Refresh a host secret

`POST /hosts/{host_id}/secrets/{service}/refresh` makes the exchange drop
its value for that secret and fetch a new one. A provider that stores the
value receives it at once. The response is `204` with no body. The caller
is the secret's issuer. It sends the token of the host's service account or
an admin key. The API sends no `Authorization` header to the exchange.

- `404` with `NOT_FOUND`: The host or the secret does not exist, or the
  host belongs to another service account.
- `409` with `SECRET_STATIC`: The secret has a static value.
- `503` with `SECRET_REFRESH` and `Retry-After`: The exchange did not
  answer, or the issuer or provider did not supply a value.

## The secrets exchange

The exchange is a second process, `python -m secrets_exchange`, on loopback
with no bearer token. The API and proxy share its network namespace.
Remote callers use the API refresh route. See [Architecture](architecture.md)
for the flow.

- `GET /upstreams` — the hosts the proxy terminates TLS for
- `GET /authorize` — the proxy's question: the header and the real credential
  for a placeholder. `422` with the issuer's reason when it refuses the secret.
- `POST /refresh/{host_id}/{service}` — an issuer's order: forget the held
  value and fetch a new one now. `200` after the fetch, and after the push
  where the provider holds the value. `503` with `Retry-After` when the issuer
  gave nothing usable. `404` for an unknown host or service, `409` for a
  static entry. The order carries no body.
- `GET /healthz` — liveness probe
