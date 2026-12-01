"""OpenTelemetry TracerProvider initialization — Langfuse OTLP exporter."""

from __future__ import annotations

import base64
import logging

logger = logging.getLogger(__name__)


class OtelContextFilter(logging.Filter):
    """Injects current OTel trace_id and span_id into every LogRecord.

    Returns "-" for both fields when no span is active (tracing disabled or outside a span).
    Add to handlers so all propagated records are covered.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            record.trace_id = format(ctx.trace_id, "032x")
            record.span_id = format(ctx.span_id, "016x")
        else:
            record.trace_id = "-"
            record.span_id = "-"
        return True


def _build_sampler():
    """ParentBased(ALWAYS_ON) that additionally drops parentless CLIENT spans.

    httpx auto-instrumentation creates a CLIENT span per outbound call. Inside a request
    (REST / MCP tool) it has a parent, so it nests under it. Outside one (ingestion workers,
    startup warm-up) it would become its own root trace in Langfuse -- pure noise -- so those
    are dropped. Every other span kind keeps the default behaviour.
    """
    from opentelemetry import trace
    from opentelemetry.sdk.trace.sampling import (
        ALWAYS_ON,
        Decision,
        ParentBased,
        Sampler,
        SamplingResult,
    )

    class _DropOrphanClientSpans(Sampler):
        def __init__(self) -> None:
            self._delegate = ParentBased(ALWAYS_ON)

        def should_sample(  # type: ignore[no-untyped-def]
            self,
            parent_context,
            trace_id,
            name,
            kind=None,
            attributes=None,
            links=None,
            trace_state=None,
        ):
            if kind == trace.SpanKind.CLIENT:
                parent = trace.get_current_span(parent_context).get_span_context()
                if not parent.is_valid:
                    return SamplingResult(Decision.DROP)
            return self._delegate.should_sample(
                parent_context, trace_id, name, kind, attributes, links, trace_state
            )

        def get_description(self) -> str:
            return "ParentBased(ALWAYS_ON) + drop parentless CLIENT spans"

    return _DropOrphanClientSpans()


def _name_http_span(span, request) -> None:
    """httpx request hook: rename the client span "GET" -> "GET /collections/kb/exists".

    The instrumentation names spans by HTTP method only, so a search trace shows a wall of
    identical "GET"/"POST" rows (Qdrant, LiteLLM embedding/rerank, ...). Method + path makes
    them distinguishable. Never lets a naming problem affect the actual request.
    """
    try:
        method = (
            request.method.decode() if isinstance(request.method, bytes) else str(request.method)
        )
        span.update_name(f"{method} {request.url.path}")
    except Exception:  # noqa: BLE001 — tracing must never break the call
        pass


def init_tracing() -> None:
    from rag_api.config.settings import get_settings

    cfg = get_settings().tracing
    if not cfg.enabled:
        return

    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    credentials = base64.b64encode(
        f"{cfg.langfuse_public_key}:{cfg.langfuse_secret_key}".encode()
    ).decode()
    exporter = OTLPSpanExporter(
        endpoint=f"{cfg.langfuse_baseurl}/api/public/otel/v1/traces",
        headers={"Authorization": f"Basic {credentials}"},
    )
    resource = Resource.create({"service.name": cfg.service_name})
    provider = TracerProvider(resource=resource, sampler=_build_sampler())
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    set_global_textmap(TraceContextTextMapPropagator())
    # Outbound httpx calls (embedding / rerank / LLM via LiteLLM) become child spans of the
    # active span and carry a `traceparent` header, so downstream services can join the trace.
    HTTPXClientInstrumentor().instrument(
        tracer_provider=provider,
        request_hook=_name_http_span,
        async_request_hook=_name_http_span,
    )
    logger.info(
        "Tracing initialized OK: service=%s endpoint=%s/api/public/otel/v1/traces",
        cfg.service_name,
        cfg.langfuse_baseurl,
    )


def shutdown_tracing() -> None:
    from rag_api.config.settings import get_settings

    if not get_settings().tracing.enabled:
        return

    from opentelemetry import trace

    provider = trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):
        provider.force_flush()
    if hasattr(provider, "shutdown"):
        provider.shutdown()
    logger.info("Tracing shut down")
