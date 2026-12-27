# Custom exception classes used across the gateway and provider adapters.
# GatewayError maps directly to HTTP responses sent back to API clients.
# ProviderError signals upstream LLM errors and whether they can be retried.

class GatewayError(Exception):
    # Initialize an HTTP-facing gateway error with status code, code, message, and optional headers.
    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.headers = status, code, message, headers


class ProviderError(Exception):
    # Initialize an upstream provider failure with a category name and retryable flag.
    def __init__(self, kind: str, retryable: bool):
        super().__init__(kind)
        self.kind, self.retryable = kind, retryable
