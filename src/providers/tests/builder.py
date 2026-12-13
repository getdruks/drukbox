from collections.abc import Generator
from types import SimpleNamespace
from typing import Any, Self


class Builder:
    """Stands in for the SSH connection to a template builder."""

    def __init__(self, lines: list[str], returncode: int = 0) -> None:
        self.lines = lines
        self.returncode = returncode
        self.connections: list[dict[str, Any]] = []
        self.commands: list[str] = []
        self.uploads: list[str] = []

    def connect(self, host: str, **options: Any) -> Self:
        self.connections.append({"host": host, **options})
        return self

    def __await__(self) -> Generator[None, None, Self]:
        return self
        yield

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *error: object) -> None:
        return

    async def run(self, command: str, *, input: str = "", check: bool = False) -> SimpleNamespace:
        self.commands.append(command)
        if input:
            self.uploads.append(input)
        return SimpleNamespace(stdout="/tmp/tmp.abc\n" if command == "mktemp" else "")

    async def create_process(self, command: str, **options: Any) -> SimpleNamespace:
        self.commands.append(command)

        async def stdout():
            for line in self.lines:
                yield f"{line}\n"

        async def wait() -> SimpleNamespace:
            return SimpleNamespace(returncode=self.returncode)

        return SimpleNamespace(stdout=stdout(), wait=wait)
