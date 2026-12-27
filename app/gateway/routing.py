# Model routing, retries, exponential backoff, fallback, and circuit breakers.
# Resolves aliases (like auto, tomato-cheap, tomato-fast, tomato-quality) into an
# ordered chain of providers and opens a streaming connection with resilience controls.
import asyncio
import json
import random
import time

from app.core.errors import GatewayError, ProviderError

ORDER = ["anthropic", "openai", "gemini"]  # quality ranking: change it to match your evals
DEFAULT_ROUTES = {
    "tomato-cheap": {"strategy": "cheapest", "providers": ORDER},
    "tomato-fast": {"strategy": "fastest", "providers": ORDER},
    "tomato-quality": {"strategy": "quality", "providers": ORDER},
    **{f"tomato-{n}": {"strategy": "quality", "providers": [n]} for n in ORDER},
}


# Load default model route aliases and merge any custom routes JSON file if configured.
def load_routes(path: str) -> dict:
    if not path:
        return DEFAULT_ROUTES
    with open(path) as f:
        return {**DEFAULT_ROUTES, **json.load(f)}


class Breaker:
    """closed -> open after N failures -> half-open (one probe) after the recovery window. Per process."""

    # Initialize failure threshold, recovery cooldown, and monotonic clock source.
    def __init__(self, threshold: int, recovery: float, clock=time.monotonic):
        self.threshold, self.recovery, self.clock = threshold, recovery, clock
        self.failures, self.opened_at, self.probing = 0, None, False

    # Return current circuit state ("closed", "open", or "half_open") based on elapsed recovery time.
    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if self.clock() - self.opened_at >= self.recovery else "open"

    # Decide whether a request can try this provider right now (allowing one half-open probe).
    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "half_open" and not self.probing:
            self.probing = True
            return True
        return False

    # Update failure count and open or reset the circuit breaker after a call attempt.
    def record(self, ok: bool) -> None:
        self.probing = False
        if ok:
            self.failures, self.opened_at = 0, None
            return
        self.failures += 1
        if self.opened_at is not None or self.failures >= self.threshold:
            self.opened_at = self.clock()


class Router:
    # Initialize router with configured providers, models, route table, breakers, and latency tracker.
    def __init__(self, settings, providers: dict, models: dict, routes: dict):
        self.s, self.providers, self.models, self.routes = settings, providers, models, routes
        self.breakers = {n: Breaker(settings.breaker_threshold, settings.breaker_recovery) for n in providers}
        self.latency: dict[str, float] = {}  # moving average of time to first event

    # Build the ordered (provider, model) fallback chain for a requested model alias and strategy.
    def chain(self, alias: str, team_strategy: str, price) -> list[tuple[str, str]]:
        """Unknown model names (such as "auto") use the team's policy."""
        route = self.routes.get(alias) or {"strategy": team_strategy, "providers": ORDER}
        found = [(n, self.models[n]) for n in route["providers"] if n in self.providers]
        if route["strategy"] == "cheapest":
            found.sort(key=lambda c: sum(price(*c)))
        elif route["strategy"] == "fastest":
            found.sort(key=lambda c: self.latency.get(c[0], 0))  # unmeasured first, to measure it
        if not found:
            raise GatewayError(503, "no_provider", "No configured provider for this route")
        return found

    # Try providers in order with retries/backoff until the first stream event arrives.
    async def open(self, chain, req: dict, spans: list, chaos: str | None = None):
        """Returns (provider, model, first_event, rest) once a provider has started answering.
        Fallback is only possible before the first event reaches the client."""
        deadline = time.monotonic() + self.s.request_deadline
        for name, model in chain:
            breaker = self.breakers[name]
            for attempt in range(1, self.s.max_attempts + 1):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise GatewayError(504, "deadline_exceeded", "Request deadline exceeded")
                if name == chaos:  # simulated outage: this request only, breaker untouched
                    spans.append({"name": "provider_call", "provider": name, "outcome": "chaos"})
                    break
                if not breaker.allow():
                    spans.append({"name": "circuit_open", "provider": name})
                    break
                start, error = time.monotonic(), None
                events = self.providers[name].stream(model, req)
                try:
                    first = await asyncio.wait_for(anext(events), min(left, self.s.provider_timeout))
                except asyncio.TimeoutError:
                    error = ProviderError("timeout", True)
                except ProviderError as e:
                    error = e
                except BaseException:
                    breaker.probing = False
                    raise
                took = time.monotonic() - start
                spans.append({"name": "provider_call", "provider": name, "model": model, "attempt": attempt,
                              "outcome": error.kind if error else "ok", "ms": round(took * 1000, 1)})
                if not error:
                    breaker.record(True)
                    self.latency[name] = 0.8 * self.latency.get(name, took) + 0.2 * took
                    return name, model, first, events
                await events.aclose()
                if error.kind == "bad_request":
                    breaker.record(True)
                    raise GatewayError(400, "provider_rejected", "The provider rejected the request")
                breaker.record(False)
                if not error.retryable:
                    break
                if attempt < self.s.max_attempts:
                    delay = 0.2 * 2 ** (attempt - 1) * (1 + random.random())
                    await asyncio.sleep(min(delay, max(0, deadline - time.monotonic())))
        raise GatewayError(502, "all_providers_failed", "All providers failed. Try again later.")
