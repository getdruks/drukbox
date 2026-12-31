import json
import logging

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import format_trace_id

from core.logs import _JsonFormatter


def test_a_json_line_names_the_trace_only_inside_a_span():
    record = logging.LogRecord("hosts", logging.ERROR, "", 0, "host %s failed", ("sb-1",), None)
    formatter = _JsonFormatter()

    outside = json.loads(formatter.format(record))
    with TracerProvider().get_tracer("test").start_as_current_span("create_vm") as span:
        inside = json.loads(formatter.format(record))

    assert outside["message"] == "host sb-1 failed"
    assert "trace_id" not in outside
    assert inside["trace_id"] == format_trace_id(span.get_span_context().trace_id)
