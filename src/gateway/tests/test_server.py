import asyncio
import hashlib
import os
from types import SimpleNamespace
from typing import ClassVar

import asyncssh
import pytest
from asyncssh.constants import OPEN_ADMINISTRATIVELY_PROHIBITED, OPEN_CONNECT_FAILED

from gateway import server as gateway_server
from gateway.tests.conftest import insert_active_host
from hosts.models import HostStatus
from providers.base import SandboxProcess, TerminalSize
from providers.exceptions import ProviderTransportError


class FakeProcess(SandboxProcess):
    opened: ClassVar[list["FakeProcess"]] = []

    @classmethod
    async def open(cls, name, *, command, terminal):
        fake = cls(command=command, terminal=terminal)
        cls.opened.append(fake)
        return fake

    def __init__(self, *, command: str | None, terminal: TerminalSize | None) -> None:
        self.command = command
        self.terminal = terminal
        self.sent = bytearray()
        self.closed = asyncio.Event()
        self._caller_done = asyncio.Event()
        self._announced = False

    async def receive(self, max_bytes: int) -> bytes:
        if self.command == "yes":
            await asyncio.sleep(0.01)
            return b"yes"
        if self._announced:
            await self._caller_done.wait()
            return b""
        self._announced = True
        return f"ran:{self.command or 'shell'}".encode()

    async def receive_stderr(self, max_bytes: int) -> bytes:
        return b""

    def send(self, data: bytes) -> None:
        self.sent.extend(data)
        # A newline ends the fake, the way "exit" ends a shell. PTY callers
        # end sessions this way; they send no stdin EOF.
        if b"\n" in data:
            self._caller_done.set()

    def send_eof(self) -> None:
        # A PTY has no end-of-input signal.
        if not self.terminal:
            self._caller_done.set()

    def resize(self, size: TerminalSize) -> None:
        self.terminal = size

    async def wait(self) -> int:
        return 7

    async def aclose(self) -> None:
        self._caller_done.set()
        self.closed.set()


@pytest.fixture
def fake_provider(monkeypatch):
    FakeProcess.opened.clear()
    provider = SimpleNamespace(gateway_process_class=FakeProcess)
    monkeypatch.setattr(gateway_server, "get_vm_provider", lambda name: provider)
    return FakeProcess


class FakeSandboxd(asyncssh.SSHServer):
    """Accepts any user and forwards each TCP channel on this machine."""

    def begin_auth(self, username: str) -> bool:
        return False

    def connection_requested(self, dest_host, dest_port, orig_host, orig_port) -> bool:
        return True


@pytest.fixture
async def sandbox_provider(monkeypatch):
    sandboxd = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        server_factory=FakeSandboxd,
    )
    provider = SimpleNamespace(gateway_process_class=FakeProcess, tunnels=[])

    async def open_gateway_tunnel(name):
        tunnel = await asyncssh.connect(
            "127.0.0.1",
            sandboxd.get_port(),
            username=name,
            known_hosts=None,
            config=None,
            client_keys=None,
            agent_path=None,
        )
        provider.tunnels.append(tunnel)
        return tunnel

    provider.open_gateway_tunnel = open_gateway_tunnel
    monkeypatch.setattr(gateway_server, "get_vm_provider", lambda name: provider)
    yield provider
    sandboxd.close()


@pytest.fixture
async def forwarding_caller(gateway_settings, sandbox_provider):
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-forward", caller_key.export_public_key().decode())
    server = await gateway_server.start(gateway_settings)
    connection = await asyncssh.connect(
        "127.0.0.1",
        server.get_port(),
        username="sb-forward",
        client_keys=[caller_key],
        known_hosts=None,
    )
    yield connection
    connection.close()
    server.close()


@pytest.fixture
async def loopback_service():
    # The digest comes after the caller's EOF, so an answer proves half-close.
    async def answer(reader, writer):
        writer.write(hashlib.sha256(await reader.read()).digest())
        await writer.drain()
        writer.close()

    service = await asyncio.start_server(answer, "127.0.0.1", 0)
    yield service.sockets[0].getsockname()[1]
    service.close()


async def test_gateway_runs_a_command_and_returns_the_exit_status(gateway_settings, fake_provider):
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-gwtest", caller_key.export_public_key().decode())

    server = await gateway_server.start(gateway_settings)
    try:
        async with asyncssh.connect(
            "127.0.0.1",
            server.get_port(),
            username="sb-gwtest",
            client_keys=[caller_key],
            known_hosts=None,
        ) as connection:
            result = await connection.run("uname -a", input="fed-to-session")
    finally:
        server.close()

    assert result.exit_status == 7
    assert result.stdout == "ran:uname -a"
    assert bytes(fake_provider.opened[0].sent) == b"fed-to-session"


async def test_gateway_rejects_a_key_that_is_not_the_hosts_key(gateway_settings, fake_provider):
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-gwtest", host_key.export_public_key().decode())
    attacker_key = asyncssh.generate_private_key("ssh-ed25519")

    server = await gateway_server.start(gateway_settings)
    try:
        with pytest.raises(asyncssh.PermissionDenied):
            await asyncssh.connect(
                "127.0.0.1",
                server.get_port(),
                username="sb-gwtest",
                client_keys=[attacker_key],
                known_hosts=None,
            )
    finally:
        server.close()
    assert fake_provider.opened == []


async def test_gateway_rejects_the_right_key_under_another_hosts_name(
    gateway_settings, fake_provider
):
    # One leaked key must not open sessions on other hosts: the username and
    # the key must name the same host.
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    other_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-mine", caller_key.export_public_key().decode())
    await insert_active_host("sb-other", other_key.export_public_key().decode())

    server = await gateway_server.start(gateway_settings)
    try:
        with pytest.raises(asyncssh.PermissionDenied):
            await asyncssh.connect(
                "127.0.0.1",
                server.get_port(),
                username="sb-other",
                client_keys=[caller_key],
                known_hosts=None,
            )
    finally:
        server.close()


async def test_gateway_rejects_hosts_that_are_not_active(gateway_settings, fake_provider):
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host(
        "sb-gone",
        caller_key.export_public_key().decode(),
        status=HostStatus.ERROR.value,
    )

    server = await gateway_server.start(gateway_settings)
    try:
        with pytest.raises(asyncssh.PermissionDenied):
            await asyncssh.connect(
                "127.0.0.1",
                server.get_port(),
                username="sb-gone",
                client_keys=[caller_key],
                known_hosts=None,
            )
    finally:
        server.close()


async def test_gateway_passes_the_callers_terminal_to_the_session(gateway_settings, fake_provider):
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-pty", caller_key.export_public_key().decode())

    server = await gateway_server.start(gateway_settings)
    try:
        async with asyncssh.connect(
            "127.0.0.1",
            server.get_port(),
            username="sb-pty",
            client_keys=[caller_key],
            known_hosts=None,
        ) as connection:
            result = await connection.run(
                term_type="xterm", term_size=(121, 43), command=None, input="exit\n"
            )
    finally:
        server.close()

    assert result.exit_status == 7
    session = fake_provider.opened[0]
    # ast-grep-ignore: truthiness
    assert session.command is None
    assert session.terminal == TerminalSize(columns=121, rows=43)


async def test_gateway_routes_the_sessions_error_stream_to_ssh_stderr(
    gateway_settings, monkeypatch
):
    class NoisyProcess(FakeProcess):
        opened: ClassVar[list[FakeProcess]] = []

        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self._warned = False

        async def receive_stderr(self, max_bytes: int) -> bytes:
            if self._warned:
                return b""
            self._warned = True
            return b"sandbox woke up\n"

    provider = SimpleNamespace(gateway_process_class=NoisyProcess)
    monkeypatch.setattr(gateway_server, "get_vm_provider", lambda name: provider)
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-noisy", caller_key.export_public_key().decode())

    server = await gateway_server.start(gateway_settings)
    try:
        async with asyncssh.connect(
            "127.0.0.1",
            server.get_port(),
            username="sb-noisy",
            client_keys=[caller_key],
            known_hosts=None,
        ) as connection:
            result = await connection.run("true", input="done\n")
    finally:
        server.close()

    # Wake banners and warnings must not pollute the command's output.
    assert result.stdout == "ran:true"
    assert "sandbox woke up" in str(result.stderr)


async def test_gateway_reports_a_failed_dial_and_exits(gateway_settings, monkeypatch):
    # A stopped daemon or a vanished sandbox must end the connection with a
    # clear message and status 255, not a closed channel.
    class FailingProcess(FakeProcess):
        @classmethod
        async def open(cls, name, *, command, terminal):
            raise ProviderTransportError("daemon unavailable")

    provider = SimpleNamespace(gateway_process_class=FailingProcess)
    monkeypatch.setattr(gateway_server, "get_vm_provider", lambda name: provider)
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-nodial", caller_key.export_public_key().decode())

    server = await gateway_server.start(gateway_settings)
    try:
        async with asyncssh.connect(
            "127.0.0.1",
            server.get_port(),
            username="sb-nodial",
            client_keys=[caller_key],
            known_hosts=None,
        ) as connection:
            result = await connection.run("uname -a")
    finally:
        server.close()

    assert result.exit_status == 255
    assert "cannot open a session" in str(result.stderr)


async def test_gateway_streams_binary_stdin_to_an_exec_and_delivers_the_status(
    gateway_settings, local_provider, tmp_path
):
    # The workspace-upload path streams a tar into an exec session's stdin and
    # closes it. Binary must survive intact and the exit status come back.
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-exec", caller_key.export_public_key().decode())
    payload = bytes(range(256)) * 400
    target = tmp_path / "received.bin"

    server = await gateway_server.start(gateway_settings)
    try:
        async with asyncssh.connect(
            "127.0.0.1",
            server.get_port(),
            username="sb-exec",
            client_keys=[caller_key],
            known_hosts=None,
        ) as connection:
            result = await connection.run(f"cat > {target}; exit 4", input=payload, encoding=None)
    finally:
        server.close()

    assert result.exit_status == 4
    assert target.read_bytes() == payload


async def test_gateway_keeps_the_input_open_after_a_signal(forwarding_caller):
    session = await forwarding_caller.create_process("read-input")
    session.send_signal("INT")
    session.stdin.write("after\n")

    assert (await asyncio.wait_for(session.wait(), 5)).exit_status == 7
    assert bytes(FakeProcess.opened[-1].sent) == b"after\n"


async def test_gateway_closes_the_process_of_a_caller_that_drops_the_connection(forwarding_caller):
    session = await forwarding_caller.create_process("wait")
    await session.stdout.readexactly(len("ran:wait"))

    forwarding_caller.abort()

    await asyncio.wait_for(FakeProcess.opened[-1].closed.wait(), 5)


async def test_gateway_closes_an_idle_terminal_when_the_caller_leaves(forwarding_caller):
    session = await forwarding_caller.create_process(term_type="xterm")
    await session.stdout.readexactly(len("ran:shell"))

    session.close()

    await asyncio.wait_for(FakeProcess.opened[-1].closed.wait(), 5)


async def test_gateway_closes_a_terminal_whose_caller_stops_answering(
    gateway_settings, fake_provider, monkeypatch
):
    monkeypatch.setattr(gateway_server, "_KEEPALIVE_INTERVAL", 0.05)
    caller_key = asyncssh.generate_private_key("ssh-ed25519")
    await insert_active_host("sb-silent", caller_key.export_public_key().decode())
    server = await gateway_server.start(gateway_settings)
    connection = await asyncssh.connect(
        "127.0.0.1",
        server.get_port(),
        username="sb-silent",
        client_keys=[caller_key],
        known_hosts=None,
    )
    try:
        session = await connection.create_process(term_type="xterm")
        await session.stdout.readexactly(len("ran:shell"))
        assert connection._transport
        connection._transport.pause_reading()

        await asyncio.wait_for(fake_provider.opened[0].closed.wait(), 5)
    finally:
        connection.abort()
        server.close()


async def test_gateway_keeps_the_connection_when_a_caller_leaves_one_session(forwarding_caller):
    endless = await forwarding_caller.create_process("yes")
    await endless.stdout.readexactly(len("yes"))
    endless.close()

    await asyncio.wait_for(FakeProcess.opened[-1].closed.wait(), 5)

    assert (await forwarding_caller.run("true", input="\n")).exit_status == 7


async def test_gateway_forwards_a_channel_to_sandbox_loopback(forwarding_caller, loopback_service):
    payload = os.urandom(1 << 20)
    reader, writer = await forwarding_caller.open_connection("127.0.0.1", loopback_service)
    writer.write(payload)
    writer.write_eof()

    assert await reader.read() == hashlib.sha256(payload).digest()


@pytest.mark.parametrize("destination", ["10.0.0.1", "::1", "example.com"])
async def test_gateway_refuses_a_destination_outside_sandbox_loopback(
    forwarding_caller, sandbox_provider, destination
):
    with pytest.raises(asyncssh.ChannelOpenError) as refusal:
        await forwarding_caller.open_connection(destination, 80)

    assert refusal.value.code == OPEN_ADMINISTRATIVELY_PROHIBITED
    assert not sandbox_provider.tunnels


async def test_gateway_shares_one_tunnel_and_closes_it_with_the_caller(
    forwarding_caller, sandbox_provider, loopback_service
):
    for _ in range(2):
        reader, writer = await forwarding_caller.open_connection("localhost", loopback_service)
        writer.write_eof()
        await reader.read()
    forwarding_caller.close()

    [tunnel] = sandbox_provider.tunnels
    await asyncio.wait_for(tunnel.wait_closed(), 5)


async def test_gateway_opens_a_new_tunnel_after_one_closes(
    forwarding_caller, sandbox_provider, loopback_service
):
    _, writer = await forwarding_caller.open_connection("localhost", loopback_service)
    writer.close()
    sandbox_provider.tunnels[0].close()
    await sandbox_provider.tunnels[0].wait_closed()

    reader, writer = await forwarding_caller.open_connection("localhost", loopback_service)
    writer.write_eof()

    assert await reader.read() == hashlib.sha256(b"").digest()
    assert len(sandbox_provider.tunnels) == 2


async def test_gateway_fails_only_the_channel_when_the_tunnel_fails_to_open(
    forwarding_caller, sandbox_provider, loopback_service, monkeypatch
):
    async def refuse(name):
        raise ProviderTransportError("sandboxd is not running")

    with monkeypatch.context() as patch:
        patch.setattr(sandbox_provider, "open_gateway_tunnel", refuse)
        with pytest.raises(asyncssh.ChannelOpenError) as refusal:
            await forwarding_caller.open_connection("127.0.0.1", 80)

    assert refusal.value.code == OPEN_CONNECT_FAILED
    assert (await forwarding_caller.run("true", input="\n")).exit_status == 7
    await forwarding_caller.open_connection("127.0.0.1", loopback_service)
