from collections.abc import Iterator

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Tracer
from pytest import MonkeyPatch

from haiway.opentelemetry import OpenTelemetry

__all__ = (
    "in_memory_spans",
    "isolated_configuration",
)


def isolated_configuration() -> Iterator[None]:
    """Keep `OpenTelemetry` process wide configuration from leaking between tests."""
    names = ("_logger", "_logger_provider", "_meter_provider", "_tracer_provider")
    snapshot = {name: getattr(OpenTelemetry, name) for name in names}
    yield
    for name, value in snapshot.items():
        setattr(OpenTelemetry, name, value)


def in_memory_spans(monkeypatch: MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """Install an in-memory tracer provider for the duration of one test."""

    # OTEL_* in the ambient environment must not decide whether spans are
    # recorded - an always-on sampler keeps the test independent of the shell
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.delenv("OTEL_TRACES_SAMPLER", raising=False)
    monkeypatch.delenv("OTEL_TRACES_SAMPLER_ARG", raising=False)

    exporter = InMemorySpanExporter()
    # shutdown_on_exit=False - the provider is per test, an atexit hook per test
    # would pile up for the whole session
    provider = TracerProvider(sampler=ALWAYS_ON, shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    def get_tracer_provider() -> TracerProvider:
        return provider

    def get_tracer(*args: object, **kwargs: object) -> Tracer:
        return provider.get_tracer("test")

    # the global tracer provider is set-once, so patch the lookup instead
    monkeypatch.setattr(trace, "get_tracer_provider", get_tracer_provider)
    monkeypatch.setattr(trace, "get_tracer", get_tracer)

    OpenTelemetry.autoconfigure()

    yield exporter

    exporter.clear()
