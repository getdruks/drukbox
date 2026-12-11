import io
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiodocker import DockerContainerError, DockerError

from providers.docker import exceptions as docker_exceptions
from providers.docker.api import DockerAPI


def _fake_docker(**overrides: object) -> SimpleNamespace:
    """One canonical aiodocker fake used across tests; overrides per case."""
    container = SimpleNamespace(
        port=AsyncMock(return_value=[{"HostIp": "127.0.0.1", "HostPort": "49160"}]),
        delete=AsyncMock(),
    )
    fake = SimpleNamespace(
        containers=SimpleNamespace(
            run=AsyncMock(return_value=SimpleNamespace(id="abc123")),
            container=MagicMock(return_value=container),
        ),
        images=SimpleNamespace(
            pull=AsyncMock(return_value=[{"status": "Digest: sha256:" + "a" * 64}]),
            build=MagicMock(),
            delete=AsyncMock(),
            push=AsyncMock(),
        ),
        version=AsyncMock(return_value={"Version": "29.6.2"}),
        close=AsyncMock(),
    )
    for name, value in overrides.items():
        setattr(fake, name, value)
    return fake


def _api(fake: SimpleNamespace) -> DockerAPI:
    return DockerAPI(docker=fake)  # type: ignore[arg-type]


async def test_run_container_publishes_on_the_ssh_host_and_passes_env() -> None:
    fake = _fake_docker()

    container_id = await _api(fake).run_container(
        name="sb-test",
        image="sandbox:latest",
        env={"KEY": "value", "MULTI": "line one\nline two"},
        labels={"managed-by": "drukbox"},
        ssh_host="100.64.0.10",
        registry_auth={"username": "bot", "password": "secret"},
    )

    assert container_id == "abc123"
    config = fake.containers.run.await_args.args[0]
    assert fake.containers.run.await_args.kwargs == {
        "name": "sb-test",
        "auth": {"username": "bot", "password": "secret"},
    }
    assert config["Image"] == "sandbox:latest"
    assert config["Env"] == ["KEY=value", "MULTI=line one\nline two"]
    assert config["Labels"] == {"managed-by": "drukbox"}
    assert config["HostConfig"]["PortBindings"] == {
        "22/tcp": [{"HostIp": "100.64.0.10", "HostPort": ""}]
    }


async def test_run_container_translates_engine_errors() -> None:
    fake = _fake_docker()
    fake.containers.run.side_effect = DockerError(409, "name already in use")

    with pytest.raises(docker_exceptions.DockerTransportError, match="name already in use"):
        await _api(fake).run_container(
            name="sb-test", image="sandbox:latest", env={}, labels={}, ssh_host="127.0.0.1"
        )


async def test_published_ssh_port_reads_the_binding() -> None:
    fake = _fake_docker()

    assert await _api(fake).published_ssh_port("sb-test") == 49160
    fake.containers.container.assert_called_once_with("sb-test")


async def test_published_ssh_port_raises_when_container_published_nothing() -> None:
    fake = _fake_docker()
    fake.containers.container.return_value.port.return_value = None

    with pytest.raises(docker_exceptions.DockerTransportError, match="published no SSH port"):
        await _api(fake).published_ssh_port("sb-test")


async def test_missing_container_maps_to_not_found() -> None:
    fake = _fake_docker()
    fake.containers.container.return_value.port.side_effect = DockerError(404, "No such container")

    with pytest.raises(docker_exceptions.DockerVMNotFoundError):
        await _api(fake).published_ssh_port("sb-test")


async def test_remove_container_forces_and_drops_volumes() -> None:
    fake = _fake_docker()

    await _api(fake).remove_container("sb-test")

    fake.containers.container.return_value.delete.assert_awaited_once_with(force=True, v=True)


async def test_build_image_sends_the_context_tar_and_yields_its_output() -> None:
    fake = _fake_docker()
    fake.images.build.return_value.__aiter__.return_value = [
        {"stream": "Step 3/3 : RUN sh /drukbox-setup.sh\n"},
        {"aux": {"ID": "sha256:abc"}},
        {"stream": "Reading package lists...\nInstalling nodejs\n"},
    ]
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz"):
        pass
    context_tar = buffer.getvalue()

    output = [
        line async for line in _api(fake).build_image("drukbox-template:123456789abc", context_tar)
    ]

    assert output == ["Step 3/3 : RUN sh /drukbox-setup.sh", "Installing nodejs"]
    kwargs = fake.images.build.call_args.kwargs
    assert kwargs["tag"] == "drukbox-template:123456789abc"
    assert kwargs["encoding"] == "gzip"
    assert kwargs["stream"] is True
    assert kwargs["fileobj"].getvalue() == context_tar


async def test_build_failure_keeps_the_engine_detail() -> None:
    fake = _fake_docker()
    fake.images.build.side_effect = DockerError(0, "RUN sh /drukbox-setup.sh: exit code 127")

    with pytest.raises(docker_exceptions.DockerTransportError, match="exit code 127"):
        async for _ in _api(fake).build_image("drukbox-template:123456789abc", b""):
            pass


@pytest.mark.parametrize(
    "image",
    [
        "sandbox:latest",
        "sandbox:stable",
        "registry:5000/sandbox:latest",
        "sandbox@sha256:" + "a" * 64,
    ],
)
async def test_pull_keeps_the_requested_name_and_pins_the_registry_digest(image) -> None:
    fake = _fake_docker()

    assert await _api(fake).pull_image(image) == image.partition("@")[0] + "@sha256:" + "a" * 64
    fake.images.pull.assert_awaited_once_with(image, auth=None)


async def test_pull_failure_does_not_reuse_the_cached_image() -> None:
    fake = _fake_docker()
    fake.images.pull.side_effect = DockerError(503, "registry unavailable")

    with pytest.raises(
        docker_exceptions.DockerTransportError,
        match=r"could not pull 'sandbox:latest' from its registry: .*registry unavailable",
    ):
        await _api(fake).pull_image("sandbox:latest")


async def test_pull_pins_a_local_build_by_its_image_id() -> None:
    fake = _fake_docker()
    fake.images.pull.side_effect = DockerError(404, "pull access denied")
    fake.images.inspect = AsyncMock(return_value={"Id": "sha256:" + "b" * 64})

    assert await _api(fake).pull_image("druks-sandbox:local") == "sha256:" + "b" * 64


async def test_pull_reports_an_image_that_no_registry_and_no_local_build_has() -> None:
    fake = _fake_docker()
    fake.images.pull.side_effect = DockerError(404, "pull access denied")
    fake.images.inspect = AsyncMock(side_effect=DockerError(404, "No such image"))

    with pytest.raises(docker_exceptions.DockerTransportError, match="pull access denied"):
        await _api(fake).pull_image("druks-sandbox:local")


async def test_pull_requires_a_registry_digest() -> None:
    fake = _fake_docker()
    fake.images.pull.return_value = [{"status": "pull finished"}]

    with pytest.raises(docker_exceptions.DockerTransportError, match="no registry digest"):
        await _api(fake).pull_image("sandbox:latest")


async def test_missing_image_maps_to_not_found() -> None:
    fake = _fake_docker()
    fake.images.delete.side_effect = DockerError(404, "No such image")

    with pytest.raises(docker_exceptions.DockerImageNotFoundError):
        await _api(fake).remove_image("drukbox-template:missing")


async def test_save_image_streams_the_archive_to_the_file(tmp_path) -> None:
    fake = _fake_docker()
    fake.images.export_image = MagicMock()
    export = fake.images.export_image.return_value.__aenter__.return_value
    export.read = AsyncMock(side_effect=[b"layer-", b"data", b""])

    await _api(fake).save_image("drukbox-template:123456789abc", tmp_path / "image.tar")

    fake.images.export_image.assert_called_once_with("drukbox-template:123456789abc")
    assert (tmp_path / "image.tar").read_bytes() == b"layer-data"


async def test_push_image_sends_per_call_credentials() -> None:
    fake = _fake_docker()

    await _api(fake).push_image(
        "ghcr.io/acme/template:tag", username="builder", password="registry-secret"
    )

    fake.images.push.assert_awaited_once_with(
        "ghcr.io/acme/template:tag",
        auth={"username": "builder", "password": "registry-secret"},
    )


async def test_push_image_without_credentials_sends_no_auth() -> None:
    fake = _fake_docker()

    await _api(fake).push_image("ghcr.io/acme/template:tag")

    assert fake.images.push.await_args.kwargs == {"auth": None}


async def test_server_version_reads_the_engine_version() -> None:
    fake = _fake_docker()

    assert await _api(fake).server_version() == "29.6.2"


async def test_unreachable_daemon_maps_to_transport_error() -> None:
    fake = _fake_docker()
    fake.version.side_effect = aiohttp.ClientError("connection refused")

    with pytest.raises(docker_exceptions.DockerTransportError, match="connection refused"):
        await _api(fake).server_version()


async def test_aclose_closes_the_client_once_created() -> None:
    fake = _fake_docker()
    api = _api(fake)

    await api.server_version()
    await api.aclose()
    await api.aclose()

    fake.close.assert_awaited_once_with()


async def test_run_container_puts_the_container_on_its_network() -> None:
    fake = _fake_docker()

    await _api(fake).run_container(
        name="sb-test",
        image="sandbox:latest",
        env={},
        labels={},
        ssh_host="127.0.0.1",
        network="sandbox-public",
    )

    config = fake.containers.run.await_args.args[0]
    assert config["HostConfig"]["NetworkMode"] == "sandbox-public"


_GOOD_OPTIONS = {
    "com.docker.network.bridge.name": "sandbox-public",
    "com.docker.network.bridge.enable_icc": "false",
}


def _fake_networks(**inspection: object) -> SimpleNamespace:
    network = SimpleNamespace(
        show=AsyncMock(
            return_value={"Name": "sandbox-public", "EnableIPv6": False, "Options": _GOOD_OPTIONS}
            | inspection
        )
    )
    return SimpleNamespace(create=AsyncMock(), get=AsyncMock(return_value=network))


async def test_ensure_network_creates_an_isolated_bridge_named_like_the_network() -> None:
    networks = _fake_networks()
    fake = _fake_docker(networks=networks)

    await _api(fake).ensure_network("sandbox-public")

    networks.create.assert_awaited_once_with(
        {
            "Name": "sandbox-public",
            "CheckDuplicate": True,
            "Driver": "bridge",
            "EnableIPv6": False,
            "Options": _GOOD_OPTIONS,
        }
    )
    networks.get.assert_awaited_once_with("sandbox-public")


async def test_ensure_network_uses_an_existing_network_with_the_right_options() -> None:
    networks = _fake_networks()
    networks.create.side_effect = DockerError(409, "network with name already exists")
    fake = _fake_docker(networks=networks)

    await _api(fake).ensure_network("sandbox-public")

    networks.get.assert_awaited_once_with("sandbox-public")


@pytest.mark.parametrize(
    ("inspection", "wrong"),
    [
        (
            {"Options": _GOOD_OPTIONS | {"com.docker.network.bridge.name": "br-0123456789ab"}},
            "com.docker.network.bridge.name is 'br-0123456789ab', not 'sandbox-public'",
        ),
        (
            {"Options": {"com.docker.network.bridge.name": "sandbox-public"}},
            "com.docker.network.bridge.enable_icc is None, not 'false'",
        ),
        ({"EnableIPv6": True}, "IPv6 is on"),
    ],
)
async def test_ensure_network_refuses_an_existing_network_with_a_wrong_option(
    inspection: dict[str, object], wrong: str
) -> None:
    networks = _fake_networks(**inspection)
    networks.create.side_effect = DockerError(409, "network with name already exists")
    fake = _fake_docker(networks=networks)

    with pytest.raises(docker_exceptions.DockerTransportError) as caught:
        await _api(fake).ensure_network("sandbox-public")

    message = str(caught.value)
    assert wrong in message
    assert "Docker network 'sandbox-public' cannot hold hosts with public egress" in message


@pytest.mark.parametrize(
    "failure",
    [
        DockerError(500, "all predefined address pools have been fully subnetted"),
        aiohttp.ClientConnectionError("daemon down"),
    ],
)
async def test_ensure_network_translates_engine_errors_on_create(failure: Exception) -> None:
    networks = _fake_networks()
    networks.create.side_effect = failure
    fake = _fake_docker(networks=networks)

    with pytest.raises(docker_exceptions.DockerTransportError):
        await _api(fake).ensure_network("sandbox-public")


async def test_ensure_network_translates_engine_errors_on_inspect() -> None:
    networks = _fake_networks()
    networks.get.side_effect = DockerError(404, "network sandbox-public not found")
    fake = _fake_docker(networks=networks)

    with pytest.raises(docker_exceptions.DockerTransportError, match="not found"):
        await _api(fake).ensure_network("sandbox-public")


async def test_run_container_removes_the_container_a_missing_network_left_behind() -> None:
    fake = _fake_docker()
    fake.containers.run.side_effect = DockerContainerError(
        404, "failed to set up container networking: network sandbox-public not found", "cid"
    )

    with pytest.raises(docker_exceptions.DockerNetworkNotFoundError):
        await _api(fake).run_container(
            name="sb-test",
            image="sandbox:latest",
            env={},
            labels={},
            ssh_host="127.0.0.1",
            network="sandbox-public",
        )

    fake.containers.container.assert_called_once_with("sb-test")
    fake.containers.container.return_value.delete.assert_awaited_once_with(force=True, v=True)
