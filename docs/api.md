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
has, and can renew them.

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
- `GET /hosts/{id}/service` — the service of a host and where its port is published
- `POST /templates` · `GET /templates` · `GET /templates/{id}` ·
  `DELETE /templates/{id}`
- `POST /http-proxies` · `DELETE /http-proxies/{name}` ·
  `POST|DELETE /http-proxies/{name}/hosts/{host_id}`
- `POST /hosts/{host_id}/secrets` — add secrets to a running host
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

## A host that runs a service

`POST /hosts` takes `service`. Such a host is one command with one HTTP port.
It runs no sshd, so no caller reaches it over SSH.

```json
{
  "image": "ghcr.io/example/app:1.2.0",
  "env": {"APP_MODE": "box"},
  "expires_at": null,
  "service": {
    "command": ["app", "serve", "--host", "0.0.0.0", "--port", "8000"],
    "port": 8000,
    "health_path": "/health"
  }
}
```

- `command` runs in the container, in place of the command of the image. The
  entrypoint of the image stays. The command must listen on all addresses of
  the container: a command that listens on `127.0.0.1` is not reachable
  through the published port.
- `port` is the TCP port that the command listens on in the container.
- `health_path` starts with `/` and is a path only, with no query and no
  fragment. Drukbox sends a `GET` to it until it answers
  `200`, and the host is `active` only then. A service that does not answer
  within `DOCKER_SERVICE_READY_TIMEOUT_SECONDS` fails the host, and
  `last_error` gives the last answer. A command that stopped gives its exit
  code and the end of its log.

The request names an `image`: `422` with none, and so with a `template`. The
docker provider alone offers `service`. For another provider the answer is
`400` before any host or VM exists. `service` with `egress: public` is
refused with `400` as well. The `env` of such a host is the
environment of its container, so a value can hold a `#` or a quote.

Such a host can hold `secrets`. Its container starts with the placeholder
of each secret in the variable of its entry, and with the variables of a
sandbox with secrets: `HTTPS_PROXY`, `https_proxy`, `NO_PROXY`,
`SECRETS_PROXY_CA`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`
and `NODE_EXTRA_CA_CERTS`. These win over the `env` of the request, so an
`HTTPS_PROXY` or a `NO_PROXY` of the caller is lost. A host with no secret
and without `accepts_secrets` gets none of them. With a secret, the HTTPS of
the container goes through the
[secrets proxy](deploy.md#the-secrets-exchange-and-the-secrets-proxy), but
for the names in `NO_PROXY`. Drukbox runs no code in the container, so the
entrypoint of the image installs the certificate of the proxy before the
command starts:

1. When `SECRETS_PROXY_CA` is set, decode it from base64 and write it to
   `/usr/local/share/ca-certificates/drukbox.crt`.
2. Run `update-ca-certificates`, so that the bundle at
   `/etc/ssl/certs/ca-certificates.crt` holds it.
3. Stop when one of the two fails.

The entrypoint needs root for these steps, `base64`, and the package
`ca-certificates`. An image that skips them fails each HTTPS call to a host
name with a registered secret or a route, on the certificate. The trust
variables point to the bundle at that path, so a client that reads one of
them and finds no file there, as httpx does, fails each HTTPS call. A client
that does not read `HTTPS_PROXY` sends the placeholder to the upstream. Drukbox
does not set up git for a `github` secret in such a host: the image does
that too.

The response of the host has the fields of each host and none for the
service. `external_ssh_host`, `ssh_username` and `known_hosts` are empty, and
`private_key` is null. `GET /hosts/{id}/service` answers the service and where
its port is published:

```json
{
  "command": ["app", "serve", "--host", "0.0.0.0", "--port", "8000"],
  "port": 8000,
  "health_path": "/health",
  "http_host": "127.0.0.1",
  "http_port": 49213
}
```

`http_host` is `DOCKER_SSH_HOST`. The route answers `404` for a host with no
service. `command` is in this answer, so put no secret in it. Drukbox does
not start a service again that stopped: delete the host and make a new one.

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

## Add secrets to a running host

A host gets its secrets at its start. A host that was made with
`accepts_secrets: true` can get more while it runs. It starts with the
variables of the secrets proxy, with or without `secrets`, so its HTTPS goes
through the proxy from its start. `accepts_secrets` is refused with `400` for
a host with `egress: public` and on a provider that holds the value of a
secret, and with `409` `SECRETS_PROXY_NOT_CONFIGURED` when no proxy is set.
The entrypoint of the image of a
[host that runs a service](#a-host-that-runs-a-service) must install the
certificate of the proxy also when the host starts with no secret.

`POST /hosts/{host_id}/secrets` takes `secrets`, with the mapping and the
rules of `secrets` in `POST /hosts`:

```json
{
  "secrets": {
    "mail-7f3a": {
      "host": "mail.example.com",
      "auth_variable": "MAIL_7F3A_TOKEN",
      "issuer": {
        "url": "https://issuer.example/tokens/7f3a",
        "headers": {"Authorization": "Bearer …"},
        "refresh": "45m"
      }
    }
  }
}
```

The answer is `201` with the placeholder of each name:

```json
{"mail-7f3a": "drk.<host id>.mail-7f3a.<random>"}
```

Drukbox stores the entries and changes nothing in the host: it writes no
variable, and nothing starts again. The caller carries each placeholder to
the code in the host, which sends it as the credential of a request to the
host name of the secret. The placeholder is in this answer only. Drukbox
keeps its fingerprint, so an answer that the caller did not get cannot be
asked for again: add the secret under a new name. The request stores all its
entries or none. The caller sends the token of the host's service account or
an admin key.

- `404` with `NOT_FOUND`: The host does not exist, or it belongs to another
  service account.
- `409` with `SECRETS_NOT_ACCEPTED`: The host was made without
  `accepts_secrets`.
- `409` with `SECRET_EXISTS`: The host already holds a secret of one of the
  names. No entry is replaced.
- `409` with `HOST_STATE`: The host is not `active`.
- `422`: A name or an entry is not valid, or `secrets` is empty.

The proxy reads the host names of all secrets at most every 5 seconds, and it
decides for each new connection whether it ends the TLS. So a secret whose
host name no host held before works on a connection that the client opens
after that. On a connection that was open before, the upstream gets the
placeholder.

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
