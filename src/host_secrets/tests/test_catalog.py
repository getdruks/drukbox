import base64

from host_secrets import catalog


def test_catalog_starts_with_the_three_built_in_services() -> None:
    assert set(catalog.CATALOG) == {"anthropic", "github", "openai"}


def test_openai_is_one_host_with_the_variable_its_clients_read() -> None:
    assert catalog.CATALOG["openai"] == catalog.Service(
        "OPENAI_API_KEY", (catalog.Upstream("api.openai.com"),)
    )


def test_github_is_one_service_with_the_api_uploads_and_git_hosts() -> None:
    api, uploads, git = catalog.CATALOG["github"].upstreams

    assert (api.host, api.credential("ghs_x")) == ("api.github.com", "Bearer ghs_x")
    assert (uploads.host, uploads.credential("ghs_x")) == ("uploads.github.com", "Bearer ghs_x")
    assert git.host == "github.com"
    assert git.credential("ghs_x") == "Basic " + base64.b64encode(b"x-access-token:ghs_x").decode()
    assert api.auth_header == uploads.auth_header == git.auth_header == "Authorization"


def test_a_custom_entry_names_one_host_with_its_own_header_shape() -> None:
    entry = {
        "host": "api.acme.test",
        "auth_header": "x-api-key",
        "auth_prefix": "",
        "auth_variable": "ACME_TOKEN",
        "value": "ak_live",
    }

    assert catalog.service("acme", entry) == catalog.Service(
        "ACME_TOKEN", (catalog.Upstream("api.acme.test", "x-api-key", ""),)
    )
    assert catalog.service("acme", entry).upstreams[0].credential("ak_live") == "ak_live"


def test_an_entry_for_github_com_is_the_github_service_under_any_name() -> None:
    entry = {
        "host": "github.com",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "auth_variable": "GITHUB_REVIEWER",
        "value": "ghs_x",
    }

    assert catalog.service("github_reviewer", entry) is catalog.CATALOG["github"]
