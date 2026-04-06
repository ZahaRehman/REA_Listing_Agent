"""Arize Phoenix / OpenTelemetry observability setup."""
from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Sequence

logger = logging.getLogger(__name__)

# opentelemetry is an optional dependency — guard all top-level imports so that
# worker subprocesses don't crash when the package isn't installed.
try:
    from opentelemetry import trace, context as otel_context
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    _OTEL_AVAILABLE = True
except ImportError:
    _OTEL_AVAILABLE = False
    trace = None  # type: ignore[assignment]
    otel_context = None  # type: ignore[assignment]
    TraceContextTextMapPropagator = None  # type: ignore[assignment]


class _FileSpanExporter:
    """
    Writes every finished span to traces/<YYYY-MM-DD>.jsonl as newline-delimited JSON.
    One file per calendar day; each line is one span.
    Thread-safe via a per-instance lock.
    """

    def __init__(self, traces_dir: str = "traces") -> None:
        self._dir = os.path.abspath(traces_dir)
        os.makedirs(self._dir, exist_ok=True)
        self._lock = threading.Lock()

    # The OTel SDK calls export() with a sequence of ReadableSpan objects.
    def export(self, spans: Sequence) -> int:  # returns SpanExportResult
        try:
            from opentelemetry.sdk.trace.export import SpanExportResult
        except ImportError:
            return 0  # SUCCESS = 0

        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        filepath = os.path.join(self._dir, f"{date_str}.jsonl")

        records = []
        for span in spans:
            ctx = span.context
            records.append(
                json.dumps(
                    {
                        "trace_id": format(ctx.trace_id, "032x"),
                        "span_id": format(ctx.span_id, "016x"),
                        "parent_span_id": (
                            format(span.parent.span_id, "016x") if span.parent else None
                        ),
                        "name": span.name,
                        "kind": span.kind.name,
                        "start_time": span.start_time,
                        "end_time": span.end_time,
                        "status": span.status.status_code.name,
                        "attributes": dict(span.attributes or {}),
                        "resource": dict(span.resource.attributes or {}),
                    }
                )
            )

        if records:
            with self._lock:
                with open(filepath, "a", encoding="utf-8") as fh:
                    fh.write("\n".join(records) + "\n")

        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True

# Resolved lazily after setup_telemetry() installs the real TracerProvider
_tracer: trace.Tracer | None = None
_initialized: bool = False


def get_tracer():
    """Return the tracer, creating it after the provider is set up."""
    global _tracer
    if not _OTEL_AVAILABLE:
        return _NoOpTracer()
    if _tracer is None:
        _tracer = trace.get_tracer("gpn-pipeline")
    return _tracer


class _NoOpSpan:
    """Minimal no-op span used when opentelemetry is not installed."""
    def set_attribute(self, *a, **kw): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass


class _NoOpTracer:
    """Minimal no-op tracer used when opentelemetry is not installed."""
    def start_as_current_span(self, *a, **kw):
        from contextlib import contextmanager
        @contextmanager
        def _noop():
            yield _NoOpSpan()
        return _noop()
    def __getattr__(self, name):
        return lambda *a, **kw: None


# Keep a module-level `tracer` name for backwards compat with main.py imports
class _LazyTracer:
    def __getattr__(self, name):
        return getattr(get_tracer(), name)

    def start_as_current_span(self, *args, **kwargs):
        return get_tracer().start_as_current_span(*args, **kwargs)


tracer = _LazyTracer()


@contextmanager
def node_span(name: str, state: dict):
    """
    Start a child span attached to the root listing.conversion span.
    Reads trace_carrier from state to restore the parent context.
    Falls back to a no-op context manager when opentelemetry is not installed.
    """
    if not _OTEL_AVAILABLE:
        yield _NoOpSpan()
        return

    carrier = state.get("trace_carrier") or {}
    parent_ctx = TraceContextTextMapPropagator().extract(carrier) if carrier else otel_context.get_current()
    token = otel_context.attach(parent_ctx)
    try:
        with get_tracer().start_as_current_span(name, kind=trace.SpanKind.INTERNAL) as span:
            span.set_attribute("listing_id", state.get("listing_id", ""))
            span.set_attribute("iteration", state.get("iteration", 0))
            yield span
    finally:
        otel_context.detach(token)


def setup_telemetry() -> None:
    """
    Register OpenTelemetry instrumentation.

    Spans are always written to ./traces/<YYYY-MM-DD>.jsonl.
    Spans are also forwarded to a Phoenix server via OTLP HTTP
    (default: http://localhost:6006/v1/traces, override with PHOENIX_ENDPOINT).
    Set PHOENIX_ENABLED=false to disable all tracing.
    LangChain LLM calls are auto-traced via openinference-instrumentation-langchain.
    Safe to call multiple times — only runs once per process.
    """
    global _initialized
    if _initialized:
        return
    _initialized = True

    if os.environ.get("PHOENIX_ENABLED", "true").lower() == "false":
        logger.info("Telemetry disabled via PHOENIX_ENABLED=false")
        return

    traces_dir = os.path.abspath("traces")

    try:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry import trace as otel_trace
        from openinference.instrumentation.langchain import LangChainInstrumentor

        resource = Resource.create({"service.name": "gpn-xml-pipeline"})
        provider = TracerProvider(resource=resource)

        # 1. Always persist spans locally to traces/<date>.jsonl
        provider.add_span_processor(SimpleSpanProcessor(_FileSpanExporter(traces_dir)))
        logger.info("File trace exporter writing to %s/", traces_dir)

        # 2. Forward spans to the Phoenix Docker container (localhost:6006)
        phoenix_endpoint = os.environ.get("PHOENIX_ENDPOINT", "http://localhost:6006/v1/traces")
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=phoenix_endpoint, timeout=3),
                max_export_batch_size=32,
                export_timeout_millis=3000,
            )
        )
        logger.info("Phoenix OTLP exporter forwarding to %s", phoenix_endpoint)

        otel_trace.set_tracer_provider(provider)

        global _tracer
        _tracer = provider.get_tracer("gpn-pipeline")

        LangChainInstrumentor().instrument(skip_dep_check=True)
    except ImportError:
        logger.warning("opentelemetry-sdk not installed — telemetry disabled")
    except Exception as exc:
        logger.warning("Failed to register telemetry: %s", exc)
