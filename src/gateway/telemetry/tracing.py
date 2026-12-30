"""OpenTelemetry tracing."""

from importlib.metadata import version

from fastapi import FastAPI
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# Polled every few seconds by machines; tracing them would bury real requests.
_UNTRACED = "healthz,readyz,metrics"


def build_tracer_provider(otlp_endpoint: str | None) -> TracerProvider:
    """Create a provider that exports to `otlp_endpoint`, or nowhere if it is unset."""
    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": "llm-gateway", "service.version": version("llm-gateway")}
        )
    )
    if otlp_endpoint:
        exporter = OTLPSpanExporter(endpoint=f"{otlp_endpoint.rstrip('/')}/v1/traces")
        provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def instrument(app: FastAPI, provider: TracerProvider) -> None:
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls=_UNTRACED,
        exclude_spans=["receive", "send"],  # otherwise every streamed chunk is a span
    )
