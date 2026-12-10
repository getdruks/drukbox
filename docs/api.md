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
`{"name": "ci", "token": "drkb_..."}` once. Drukbox stores only the name
and the SHA-256 fingerprint of the token. Names are 1–64 lowercase
letters, digits, or hyphens. A duplicate name returns `409`.
`DELETE /service-accounts/ci` revokes the token on the next request, or
returns `404` for an unknown name. The `admin` account exists from the
migration, has no token, and cannot be removed. Admin keys act as it.

## Endpoints

- `POST /service-accounts` · `DELETE /service-accounts/{name}` —
  admin keys only

- `POST /hosts` · `GET /hosts` · `GET /hosts/{id}` · `DELETE /hosts/{id}`
- `POST /templates` · `GET /templates` · `GET /templates/{id}` ·
  `DELETE /templates/{id}`
- `POST /http-proxies` · `DELETE /http-proxies/{name}` ·
  `POST|DELETE /http-proxies/{name}/hosts/{host_id}`
- `POST /hosts/{host_id}/secrets/{service}/refresh` — refresh one secret
- `GET /doctor` — read-only dependency diagnostics
- `GET /healthz` — unauthenticated liveness probe

Host responses carry `service_account`: the service account that created
or claimed the host, `admin` for an admin key, or `null` for an unclaimed
warm host. Callers cannot set it. An `Idempotency-Key` belongs to the
service account that first used it. Another one reusing it gets `409`.

`POST /hosts` takes `cpu` (vCPUs) and `memory_gb` to size the VM. exe and
docker-sbx honor both, and Vercel honors `cpu`. A request for a provider that cannot size a VM this way
gets `400` before any host or VM exists. A size the provider's account does
not allow fails the host: it goes to `error` with the provider's reason. A
request with no size gets the provider's default size. A sized request never
claims a warm host.

`POST /hosts` takes `egress`: `all`, the default, or `public`. A `public`
host reaches public addresses only, once the operator's firewall rules are in
place. The docker provider alone offers it, and only with
`DOCKER_PUBLIC_EGRESS_NETWORK` set. Otherwise the answer is `400` before any
host or VM exists. A `public` request with `secrets` is refused with `400` as
well: the secrets proxy listens on a private address. A `public` request never
claims a warm host. The response carries `egress`, so a caller can confirm
what it got. See
[Hosts with public egress](deploy.md#hosts-with-public-egress).

`POST /hosts` returns `503` with `CAPACITY` and `Retry-After` when the
provider has `HOST_LIMITS` live hosts, or when the caller's service account
has `HOST_LIMIT_PER_SERVICE_ACCOUNT` live hosts. A live host is not in
`error` and has not expired. `HOST_LIMITS` also leaves out an active host
whose VM the provider stopped while idle. The admin key has no service
account limit.

`POST /hosts` returns `422` with `ISSUER_REFUSED` when the issuer refuses a
secret until a person acts. The detail is the issuer's reason, for example
that the GitHub App is not on the repository. A retry gets the same answer
until then.

## Refresh a host secret

`POST /hosts/{host_id}/secrets/{service}/refresh` makes the exchange drop
its value for that secret and fetch a new one. A provider that stores the
value receives it at once. The response is `204` with no body. The API
sends no `Authorization` header to the exchange.

- `404` with `NOT_FOUND`: The host or the secret does not exist.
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
