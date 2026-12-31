import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from core.database import async_session_factory
from hosts.service import HostService
from hosts.tests.conftest import StubVMProvider, create_host_record
from providers.exceptions import ProviderCommandError


@pytest.mark.parametrize("step", ["put_secrets", "create_vm"])
async def test_the_span_of_a_failed_step_carries_the_text_of_its_error(
    stub_provider: StubVMProvider, monkeypatch: pytest.MonkeyPatch, step: str
):
    async def refuse(*_args: object, **_kwargs: object) -> None:
        raise ProviderCommandError("internal error, trace ID: abc123")

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("hosts.service.tracer", provider.get_tracer("test"))
    owner = {"put_secrets": HostService, "create_vm": stub_provider}[step]
    monkeypatch.setattr(owner, step, refuse)
    host = await create_host_record(name="sb-traced", status="provisioning", provider="stub")

    async with async_session_factory() as session:
        session.add(host)
        await HostService(session).provision(host)

    span = exporter.get_finished_spans()[-1]
    assert span.name == step
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description == "ProviderCommandError: internal error, trace ID: abc123"
