import io
from collections.abc import AsyncIterator
from pathlib import Path

import aiodocker
import aiohttp

from . import exceptions

_MAX_ERROR_DETAIL_CHARS = 8_000


def _detail(exc: Exception) -> str:
    # The engine's message, capped so a long build log stays readable.
    return str(exc)[-_MAX_ERROR_DETAIL_CHARS:]


class DockerAPI:
    """Async client for the Docker Engine API, through aiodocker.

    The daemon address resolves the way the docker CLI's own does —
    explicit ``DOCKER_HOST``, the active docker context, or the default
    socket — aiodocker implements that chain. The session is created
    lazily on first use: providers are constructed by the registry in
    sync code, and an aiohttp session must be born on the running loop.

    aiodocker and aiohttp exception types stop at this class; callers see
    only the ``Docker*Error`` hierarchy.
    """

    def __init__(self, docker: aiodocker.Docker | None = None) -> None:
        self._docker = docker

    def _get_client(self) -> aiodocker.Docker:
        if not self._docker:
            try:
                self._docker = aiodocker.Docker()
            except ValueError as exc:
                # No resolvable daemon address: no DOCKER_HOST, no docker
                # context, no socket at the default paths.
                raise exceptions.DockerTransportError(str(exc)) from exc
        return self._docker

    async def run_container(
        self,
        *,
        name: str,
        image: str,
        env: dict[str, str],
        labels: dict[str, str],
        ssh_host: str,
        network: str = "default",
        registry_auth: dict[str, str] | None = None,
    ) -> str:
        config = {
            "Image": image,
            "Env": [f"{key}={value}" for key, value in env.items()],
            "Labels": labels,
            "ExposedPorts": {"22/tcp": {}},
            "HostConfig": {
                "PortBindings": {"22/tcp": [{"HostIp": ssh_host, "HostPort": ""}]},
                "NetworkMode": network,
            },
        }
        try:
            # The engine pulls an image that it does not have.
            container = await self._get_client().containers.run(
                config, name=name, auth=registry_auth
            )
        except aiodocker.DockerError as exc:
            # The engine looks the network up when it starts the container, so a
            # prune leaves the created container behind and answers
            # "network <name> not found".
            if exc.status == 404 and f"network {network} not found" in exc.message:
                if isinstance(exc, aiodocker.DockerContainerError):
                    await self.remove_container(name)
                raise exceptions.DockerNetworkNotFoundError(_detail(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        return container.id

    async def ensure_network(self, name: str) -> None:
        """A bridge with no IPv6 whose containers cannot reach each other. Its
        interface carries the network's name, so host firewall rules can name it.
        A network of that name with other options is refused: the rules would miss it."""
        options = {
            "com.docker.network.bridge.name": name,
            "com.docker.network.bridge.enable_icc": "false",
        }
        client = self._get_client()
        try:
            # CheckDuplicate makes an engine older than 25 answer 409 for an
            # existing name too; newer engines always do and ignore it.
            await client.networks.create(
                {
                    "Name": name,
                    "CheckDuplicate": True,
                    "Driver": "bridge",
                    "EnableIPv6": False,
                    "Options": options,
                }
            )
        except aiodocker.DockerError as exc:
            # 409: a network of that name exists.
            if exc.status != 409:
                raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc
        try:
            network = await (await client.networks.get(name)).show()
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        found = network.get("Options") or {}
        wrong = [
            f"{key} is {found.get(key)!r}, not {value!r}"
            for key, value in options.items()
            if found.get(key) != value
        ]
        if network.get("EnableIPv6"):
            wrong.append("IPv6 is on")
        if wrong:
            raise exceptions.DockerTransportError(
                f"Docker network {name!r} cannot hold hosts with public egress: "
                f"{'; '.join(wrong)}. Remove it, and drukbox creates it again."
            )

    async def published_ssh_port(self, name: str) -> int:
        try:
            bindings = await self._get_client().containers.container(name).port(22)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerVMNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc
        # An absent binding means sshd's port never bound — the container
        # exited before publishing.
        if not bindings or not bindings[0].get("HostPort"):
            raise exceptions.DockerTransportError(f"container {name!r} published no SSH port")
        return int(bindings[0]["HostPort"])

    async def remove_container(self, name: str) -> None:
        try:
            await self._get_client().containers.container(name).delete(force=True, v=True)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerVMNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc

    async def build_image(self, image: str, context_tar: bytes) -> AsyncIterator[str]:
        """Build the image and yield the last line of each output chunk."""
        try:
            async for event in self._get_client().images.build(
                fileobj=io.BytesIO(context_tar),
                encoding="gzip",
                tag=image,
                stream=True,
            ):
                if output := event.get("stream", "").strip():
                    yield output.splitlines()[-1]
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc

    async def pull_image(self, image: str, *, registry_auth: dict[str, str] | None = None) -> str:
        try:
            progress = await self._get_client().images.pull(image, auth=registry_auth)
        except aiodocker.DockerError as exc:
            failure = exceptions.DockerTransportError(
                f"could not pull {image!r} from its registry: {_detail(exc)}"
            )
            if exc.status != 404:
                raise failure from exc
            # No registry holds the image. A local build is pinned by its image ID.
            try:
                metadata = await self._get_client().images.inspect(image)
            except (aiodocker.DockerError, aiohttp.ClientError):
                raise failure from exc
            return metadata["Id"]
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc
        for event in reversed(progress):
            status = event.get("status", "")
            if status.startswith("Digest: "):
                return f"{image.partition('@')[0]}@{status.removeprefix('Digest: ')}"
        raise exceptions.DockerTransportError(
            f"image {image!r} has no registry digest after pulling"
        )

    async def remove_image(self, image: str) -> None:
        try:
            await self._get_client().images.delete(image)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerImageNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc

    async def save_image(self, image: str, archive: Path) -> None:
        # An image can hold gigabytes, so it streams to disk and not to memory.
        try:
            async with self._get_client().images.export_image(image) as export:
                with archive.open("wb") as file:
                    while chunk := await export.read(1 << 20):
                        file.write(chunk)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerImageNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc

    async def push_image(
        self,
        image: str,
        *,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        # Credentials travel per call as an X-Registry-Auth header; the
        # global docker credential store is never touched.
        auth = {"username": username, "password": password} if username and password else None
        try:
            await self._get_client().images.push(image, auth=auth)
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc

    async def server_version(self) -> str:
        try:
            version = await self._get_client().version()
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        return str(version["Version"])

    async def aclose(self) -> None:
        if self._docker:
            await self._docker.close()
            self._docker = None
