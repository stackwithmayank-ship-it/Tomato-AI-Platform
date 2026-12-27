# Prometheus metrics and OpenTelemetry tracer definitions for gateway observability.
# Tracks request counts, latency histograms, provider failures, fallbacks,
# budget rejections, token usage, estimated micro-USD spend, and circuit breaker state.

from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram

tracer = trace.get_tracer("tomato")  # no-op until an OpenTelemetry SDK/exporter is configured
REQUESTS = Counter("tomato_requests_total", "Requests", ["status", "cache"])
LATENCY = Histogram("tomato_request_seconds", "Gateway request latency")
FAILURES = Counter("tomato_provider_failures_total", "Provider failures", ["provider", "kind"])
FALLBACKS = Counter("tomato_fallbacks_total", "Fallbacks")
BUDGET_REJECTS = Counter("tomato_budget_rejections_total", "Budget rejections")
TOKENS = Counter("tomato_tokens_total", "Tokens", ["direction"])
COST = Counter("tomato_cost_micro_usd_total", "Estimated cost")
BREAKER_OPEN = Gauge("tomato_circuit_open", "1 if circuit is not closed", ["provider"])
