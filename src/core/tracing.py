from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagate import set_global_textmap
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from core.settings import get_settings

_provider: TracerProvider | None = None


def setup_tracing(app: FastAPI) -> None:
    """Trace each request that ``app`` serves, and its calls to providers, when the
    deployment names a collector."""
    global _provider
    settings = get_settings()
    if settings.traces_endpoint:
        exporter = OTLPSpanExporter(endpoint=settings.traces_endpoint)
        # shutdown_tracing ends the provider: uvicorn ends the process with a signal, which
        # skips the exit hook.
        _provider = TracerProvider(
            resource=Resource.create({"service.name": "drukbox"}), shutdown_on_exit=False
        )
        _provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(_provider)
        # The baggage of a caller can hold user data, so it goes to no provider.
        set_global_textmap(TraceContextTextMapPropagator())
        HTTPXClientInstrumentor().instrument()
        FastAPIInstrumentor.instrument_app(
            app, excluded_urls="/healthz$", exclude_spans=["receive", "send"]
        )


def shutdown_tracing() -> None:
    """Send the last batch of spans."""
    if _provider:
        _provider.shutdown()
