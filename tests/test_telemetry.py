"""api/modules/telemetry.py: off by default; when on, spans and trace ids.

The first tests need nothing beyond the process environment. The rest need the
API's own packages (FastAPI and OpenTelemetry) and are skipped without them; run
them in the API image:

  docker run --rm -v "$PWD:/src:ro" -w /src <api image> \
    sh -c "pip install -q pytest httpx && python -m pytest -p no:cacheprovider tests/test_telemetry.py"
"""

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

from modules import telemetry  # noqa: E402


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "  "}, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-agent:4318"}, True),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://otel-agent:4318", "OTEL_SDK_DISABLED": "true"}, False),
    ],
)
def test_on_only_with_an_endpoint(monkeypatch, env, expected):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert telemetry.enabled() is expected


def test_off_leaves_the_app_alone(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    class App:  # anything touching it would fail
        def __getattr__(self, name):
            raise AssertionError(f"app.{name} used while telemetry is off")

    assert telemetry.setup(App(), "%(message)s") is False


@pytest.fixture
def spans():
    pytest.importorskip("fastapi")
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_requests_get_a_span_and_health_does_not(spans):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    provider, exporter = spans
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/region/{key}")
    def region(key: str):
        return {"key": key}

    FastAPIInstrumentor.instrument_app(app, excluded_urls=telemetry.EXCLUDED_URLS, tracer_provider=provider)
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.get("/region/nep").status_code == 200

    server = [s for s in exporter.get_finished_spans() if s.kind.name == "SERVER"]
    assert [s.name for s in server] == ["GET /region/{key}"]  # the route, not the key
    assert server[0].attributes.get("http.route") == "/region/{key}"


def test_app_log_lines_carry_the_trace_id(spans):
    provider, _ = spans
    root = logging.getLogger()
    handler = logging.StreamHandler()
    saved = root.handlers[:]
    root.handlers = [handler]
    try:
        telemetry.add_trace_ids("%(levelname)s %(name)s: %(message)s")
        record = logging.LogRecord("enso.api", logging.INFO, __file__, 1, "hello", None, None)
        handler.filter(record)
        assert handler.format(record) == "INFO enso.api trace_id=-: hello"

        with provider.get_tracer("t").start_as_current_span("s") as span:
            record = logging.LogRecord("enso.api", logging.INFO, __file__, 1, "hello", None, None)
            handler.filter(record)
            trace_id = format(span.get_span_context().trace_id, "032x")
        assert handler.format(record) == f"INFO enso.api trace_id={trace_id}: hello"
    finally:
        root.handlers = saved


def test_access_line_is_not_reformatted(spans):
    # The access line has its own handler; the obs regex needs it unchanged.
    from modules.access_log import log as access_log

    before = [h.formatter._fmt for h in access_log.handlers]
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers = [logging.StreamHandler()]
    try:
        telemetry.add_trace_ids("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    finally:
        root.handlers = saved
    assert [h.formatter._fmt for h in access_log.handlers] == before
    # its own handler (pytest may add capture handlers after it)
    assert access_log.handlers[0].formatter._fmt == "%(message)s"
    assert access_log.propagate is False
