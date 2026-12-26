import httpx
import pytest
import respx
from pydantic import ValidationError

from host_secrets.schemas import SecretEntry
from secrets_exchange.secrets import Secret


def _issuer(**overrides: object) -> dict[str, object]:
    return {
        "url": "https://mint.example.test/token",
        "headers": {"Authorization": "Bearer secret"},
        "refresh": "50m",
        **overrides,
    }


def test_static_built_in_entry_has_only_the_value() -> None:
    registration = SecretEntry.model_validate({"value": "static-secret"})

    assert registration.to_storage() == {"value": "static-secret"}
    assert "static-secret" not in repr(registration)


def test_refreshable_entry_preserves_the_readable_recipe() -> None:
    registration = SecretEntry.model_validate(
        {
            "issuer": {
                "url": "https://mint.example.test/boxes/box-1/token?audience=github",
                "headers": {"Authorization": "Bearer fetch-secret"},
                "refresh": "50m",
            }
        }
    )

    assert registration.to_storage() == {
        "issuer": {
            "url": "https://mint.example.test/boxes/box-1/token?audience=github",
            "headers": {"Authorization": "Bearer fetch-secret"},
            "refresh": "50m",
        }
    }
    assert "fetch-secret" not in repr(registration)


def test_custom_entry_stores_the_whole_service_with_bearer_defaults() -> None:
    registration = SecretEntry.model_validate(
        {"host": "api.acme.test", "auth_variable": "ACME_TOKEN", "value": "static-secret"}
    )

    assert registration.to_storage() == {
        "host": "api.acme.test",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "auth_variable": "ACME_TOKEN",
        "value": "static-secret",
    }


def test_an_entry_for_a_built_in_host_keeps_only_the_host() -> None:
    registration = SecretEntry.model_validate(
        {"host": "GitHub.com", "auth_variable": "GITHUB_REVIEWER", "value": "static-secret"}
    )
    bare = SecretEntry.model_validate({"host": "github.com", "value": "static-secret"})

    assert registration.to_storage() == {"host": "github.com", "value": "static-secret"}
    assert bare.to_storage() == registration.to_storage()


def test_custom_entry_can_override_the_auth_shape() -> None:
    registration = SecretEntry.model_validate(
        {
            "host": "api.acme.test",
            "auth_header": "x-api-key",
            "auth_prefix": "",
            "auth_variable": "ACME_TOKEN",
            "value": "static-secret",
        }
    )

    assert registration.to_storage() == {
        "host": "api.acme.test",
        "auth_header": "x-api-key",
        "auth_prefix": "",
        "auth_variable": "ACME_TOKEN",
        "value": "static-secret",
    }


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"value": "one", "issuer": _issuer()},
        {"host": "api.acme.test", "value": "one"},
        {"auth_variable": "ACME_TOKEN", "value": "one"},
        {"auth_prefix": "", "value": "one"},
        {"placeholder": "managed", "value": "one"},
        {"host": "api.acme.test", "auth_variable": "not a variable", "value": "one"},
    ],
)
def test_registration_rejects_ambiguous_or_incomplete_shapes(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        SecretEntry.model_validate(payload)


@pytest.mark.parametrize("unprintable", ["sk-real\n", "sk\treal", "sk-real\u2019"])
def test_a_value_that_no_header_can_carry_is_refused_unshown(unprintable: str) -> None:
    with pytest.raises(ValidationError, match="printable ASCII") as refusal:
        SecretEntry.model_validate({"value": unprintable})
    assert "real" not in str(refusal.value.errors()[0]["msg"])
    with pytest.raises(ValidationError, match="auth_prefix"):
        SecretEntry.model_validate(
            {
                "host": "api.acme.test",
                "auth_variable": "ACME_TOKEN",
                "auth_prefix": unprintable,
                "value": "static-secret",
            }
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://mint.example.test/token",
        "http://127.0.0.1:8001/api/mint/grant/github",
        "http://web:8000/api/mint/grant/github",
    ],
)
def test_issuer_accepts_http_inside_the_deployment_and_https_anywhere(url: str) -> None:
    entry = SecretEntry.model_validate({"issuer": _issuer(url=url)})

    assert entry.issuer and str(entry.issuer.url) == url


@pytest.mark.parametrize("refresh", ["9999999s", "9999999m", "9999999h", "999999d"])
@respx.mock
async def test_the_longest_refresh_intervals_give_a_valid_expiry(refresh: str) -> None:
    entry = SecretEntry.model_validate({"issuer": _issuer(refresh=refresh)})
    respx.get("https://mint.example.test/token").respond(json={"value": "x"})

    async with httpx.AsyncClient() as client:
        secret = await Secret.fetch(entry.to_storage()["issuer"], client)

    assert secret.expires_at


@pytest.mark.parametrize(
    "issuer",
    [
        _issuer(url="ftp://mint.example.test/token"),
        _issuer(url="https://user:password@mint.example.test/token"),
        _issuer(url="https://mint.example.test/token#credential"),
        _issuer(headers={"Authorization": "Bearer secret\n"}),
        _issuer(refresh="0m"),
        _issuer(refresh="50minutes"),
        _issuer(refresh="10000000h"),
        _issuer(refresh="1000000d"),
        _issuer(headers={}),
    ],
)
def test_issuer_rejects_unsafe_or_invalid_recipes(issuer: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SecretEntry.model_validate({"issuer": issuer})
