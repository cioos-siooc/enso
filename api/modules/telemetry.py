"""OpenTelemetry traces and metrics for cioos-pacific-obs.

Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set (docker-compose.otel.yml sets it to
the host's obs agent, http://otel-agent:4318). Then each uvicorn worker sends:

- **traces**: one server span per request (FastAPI), with a client span for each
  ClickHouse call (clickhouse-connect speaks HTTP through urllib3). Sampled by the
  standard OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG variables.
- **metrics**: `http.server.request.duration` and `http.server.active_requests`
  per route and status (OTEL_SEMCONV_STABILITY_OPT_IN=http gives the stable names),
  every 60 s.

Logs are not sent over OTLP. They stay on stdout, where the agent already reads
them, and where the access line feeds the obs usage analytics: sending them twice
would count every request twice. The app's own log lines (not the access line,
which has its own handler) get `trace_id=` so Grafana can go from a log to its
trace.

`/health` is not traced: the container healthcheck calls it every 15 s.

Each worker is its own process, so each gets its own `service.instance.id`; with
one shared id their counters would overwrite each other in Prometheus.
"""

from __future__ import annotations

import logging
import os
import socket

log = logging.getLogger("enso.api")

EXCLUDED_URLS = "health"


def enabled() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip())


def _resource():
    from opentelemetry.sdk.resources import Resource

    # Resource.create reads OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES; these are
    # only the defaults under them.
    instance = f"{socket.gethostname()}-{os.getpid()}"
    attrs = {"service.instance.id": instance}
    if not os.environ.get("OTEL_SERVICE_NAME"):
        attrs["service.name"] = "api"
    return Resource.create(attrs)


class _TraceIdFilter(logging.Filter):
    """Adds record.trace_id: the current span's trace ID, or "-"."""

    def filter(self, record: logging.LogRecord) -> bool:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        record.trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else "-"
        return True


def add_trace_ids(log_format: str) -> None:
    """Puts trace_id=<id> in the root handlers' lines, after the logger name."""
    fmt = log_format.replace("%(name)s:", "%(name)s trace_id=%(trace_id)s:")
    for handler in logging.getLogger().handlers:
        handler.addFilter(_TraceIdFilter())
        handler.setFormatter(logging.Formatter(fmt))


def setup(app, log_format: str) -> bool:
    """Instruments `app` and starts the exporters. Returns False when off."""
    if not enabled():
        return False

    from opentelemetry import metrics, trace
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.urllib3 import URLLib3Instrumentor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
    resource = _resource()

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tracer_provider)

    reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=60_000)
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))

    FastAPIInstrumentor.instrument_app(app, excluded_urls=EXCLUDED_URLS)
    URLLib3Instrumentor().instrument()
    add_trace_ids(log_format)

    log.info(
        "OpenTelemetry on: traces and metrics to %s as %s",
        os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"],
        resource.attributes.get("service.instance.id"),
    )
    return True
