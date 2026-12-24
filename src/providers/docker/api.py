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
        dropped_capabilities: tuple[str, ...] = (),
        registry_auth: dict[str, str] | None = None,
        command: list[str] | None = None,
        port: int = 22,
    ) -> str:
        """``port`` is published on a random port of ``ssh_host``. ``command`` runs
        in place of the command of the image, and the entrypoint of the image stays."""
        config = {
            "Image": image,
            **({"Cmd": command} if command else {}),
            "Env": [f"{key}={value}" for key, value in env.items()],
            "Labels": labels,
            "ExposedPorts": {f"{port}/tcp": {}},
            "HostConfig": {
                "PortBindings": {f"{port}/tcp": [{"HostIp": ssh_host, "HostPort": ""}]},
                "CapDrop": list(dropped_capabilities),
            },
        }
        try:
            # The engine pulls an image that it does not have.
            container = await self._get_client().containers.run(
                config, name=name, auth=registry_auth
            )
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        return container.id

    async def load_nftables_ruleset(self, name: str, ruleset: str) -> None:
        """Load the ruleset into the container's own network. The exec is
        privileged, so it can write the rules when the container's processes
        cannot."""
        try:
            nft = await (
                self._get_client()
                .containers.container(name)
                .exec(
                    ["sh", "-c", 'printf "%s" "$DRUKBOX_NFTABLES_RULESET" | nft -f -'],
                    privileged=True,
                    user="root",
                    environment={"DRUKBOX_NFTABLES_RULESET": ruleset},
                )
            )
            output = b""
            async with nft.start() as stream:
                while message := await stream.read_out():
                    output += message.data
            exit_code = (await nft.inspect())["ExitCode"]
        except (aiodocker.DockerError, aiohttp.ClientError) as exc:
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        if exit_code != 0:
            raise exceptions.DockerTransportError(
                f"nft could not load the ruleset into container {name!r}: "
                f"{output.decode(errors='replace').strip()}"
            )

    async def published_port(self, name: str, port: int = 22) -> int:
        try:
            bindings = await self._get_client().containers.container(name).port(port)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerVMNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc
        # An absent binding means the port never bound — the container
        # exited before publishing.
        if not bindings or not bindings[0].get("HostPort"):
            published = "SSH port" if port == 22 else f"port {port}"
            raise exceptions.DockerTransportError(f"container {name!r} published no {published}")
        return int(bindings[0]["HostPort"])

    async def get_exit(self, name: str) -> str | None:
        """The exit code and the end of the log of a container that stopped, else None."""
        try:
            container = self._get_client().containers.container(name)
            state = (await container.show())["State"]
            if state["Running"]:
                return None
            log = await container.log(stdout=True, stderr=True, tail=20)
        except aiodocker.DockerError as exc:
            if exc.status == 404:
                raise exceptions.DockerVMNotFoundError(str(exc)) from exc
            raise exceptions.DockerTransportError(_detail(exc)) from exc
        except aiohttp.ClientError as exc:
            raise exceptions.DockerTransportError(str(exc)) from exc
        return f"exit code {state['ExitCode']}: {''.join(log).strip()[-_MAX_ERROR_DETAIL_CHARS:]}"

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
