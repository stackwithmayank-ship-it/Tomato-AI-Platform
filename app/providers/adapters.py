# Provider adapters that connect the gateway to OpenAI, Anthropic, Gemini, or mock LLMs.
# Converts OpenAI-format chat requests (messages, tools, JSON response_format) into each
# provider's API shape and normalizes streaming SSE responses into uniform event tuples:
# ("text", str) | ("tool", index, id, name, arguments_fragment) | ("done", finish, in_tok, out_tok).
import asyncio
import json
import uuid

import httpx

from app.core.errors import ProviderError


class Provider:
    name = ""

    # Store the provider API key and shared async HTTP client.
    def __init__(self, api_key: str, client: httpx.AsyncClient):
        self.key, self.client = api_key, client

    # Open a streaming POST request, parse SSE JSON payloads, and map HTTP/network failures to ProviderError.
    async def _sse(self, url: str, headers: dict, body: dict):
        try:
            async with self.client.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code >= 400:
                    c = r.status_code
                    kind = {401: "auth", 403: "auth", 429: "rate_limit"}.get(c, "server" if c >= 500 else "bad_request")
                    raise ProviderError(kind, c == 429 or c >= 500)
                async for line in r.aiter_lines():
                    if line.startswith("data:") and line[5:].strip() != "[DONE]":
                        yield json.loads(line[5:])
        except httpx.TimeoutException:
            raise ProviderError("timeout", True) from None
        except httpx.HTTPError:
            raise ProviderError("network", True) from None
        except ValueError:
            raise ProviderError("malformed", True) from None

    # Stream normalized events from _stream and guarantee a "done" event was received.
    async def stream(self, model: str, req: dict):
        done = False
        try:
            async for event in self._stream(model, req):
                done = done or event[0] == "done"
                yield event
        except (KeyError, IndexError, TypeError):
            raise ProviderError("malformed", True) from None
        if not done:  # a cut-off stream must not look complete
            raise ProviderError("malformed", True)


class OpenAIProvider(Provider):
    name = "openai"

    # Send a streaming request to OpenAI Chat Completions and yield text, tool, and done events.
    async def _stream(self, model, req):
        body = {"model": model, "messages": req["messages"], "max_completion_tokens": req["max_tokens"],
                "stream": True, "stream_options": {"include_usage": True}}
        for k in ("temperature", "tools", "tool_choice", "response_format"):
            if req.get(k) is not None:
                body[k] = req[k]
        finish, usage = None, {}
        async for d in self._sse("https://api.openai.com/v1/chat/completions",
                                 {"Authorization": f"Bearer {self.key}"}, body):
            usage = d.get("usage") or usage
            for choice in d.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    yield "text", delta["content"]
                for t in delta.get("tool_calls") or []:
                    f = t.get("function") or {}
                    yield "tool", t["index"], t.get("id"), f.get("name"), f.get("arguments") or ""
                finish = choice.get("finish_reason") or finish
        if finish:
            yield "done", finish, usage.get("prompt_tokens"), usage.get("completion_tokens")


# Safely parse tool-call JSON arguments into a dict, returning {} on invalid JSON.
def json_args(text: str) -> dict:
    try:
        value = json.loads(text or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


# Build a system-prompt instruction asking for JSON output when response_format is enabled.
def schema_note(req: dict) -> str:
    """Providers without OpenAI's response_format get an instruction; the gateway validates the result."""
    fmt = req.get("response_format")
    if not fmt or fmt["type"] == "text":
        return ""
    schema = (fmt.get("json_schema") or {}).get("schema")
    return "\nReply with only valid JSON" + (f" matching this schema: {json.dumps(schema)}" if schema else ".")


class AnthropicProvider(Provider):
    name = "anthropic"

    # Convert an OpenAI-style chat request into Anthropic Messages API payload format.
    def body(self, model, req):
        system, messages = [], []
        for m in req["messages"]:
            if m["role"] == "system":
                system.append(m["content"])
                continue
            role, blocks = "user", []
            if m["role"] == "tool":
                blocks = [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}]
            else:
                role = m["role"]
                if m.get("content"):
                    blocks = [{"type": "text", "text": m["content"]}]
                blocks += [{"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                            "input": json_args(c["function"]["arguments"])} for c in m.get("tool_calls") or []]
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"] += blocks
            else:
                messages.append({"role": role, "content": blocks})
        body = {"model": model, "max_tokens": req["max_tokens"], "messages": messages, "stream": True}
        note = "\n".join(system) + schema_note(req)
        if note:
            body["system"] = note
        if req.get("temperature") is not None:
            body["temperature"] = min(req["temperature"], 1.0)
        if req.get("tools"):
            body["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                              "input_schema": t["function"].get("parameters") or {"type": "object"}}
                             for t in req["tools"]]
            choice = req.get("tool_choice")
            if isinstance(choice, dict):
                body["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}
            elif choice:
                body["tool_choice"] = {"type": {"required": "any"}.get(choice, choice)}
        return body

    # Stream events from Anthropic Messages API and translate them into gateway event tuples.
    async def _stream(self, model, req):
        tokens_in = tokens_out = None
        finish, index = "stop", -1
        async for d in self._sse("https://api.anthropic.com/v1/messages",
                                 {"x-api-key": self.key, "anthropic-version": "2023-06-01"}, self.body(model, req)):
            kind = d["type"]
            if kind == "message_start":
                u = d["message"]["usage"]
                tokens_in = sum(u.get(k) or 0 for k in
                                ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            elif kind == "content_block_start" and d["content_block"]["type"] == "tool_use":
                index += 1
                yield "tool", index, d["content_block"]["id"], d["content_block"]["name"], ""
            elif kind == "content_block_delta":
                delta = d["delta"]
                if delta["type"] == "text_delta":
                    yield "text", delta["text"]
                elif delta["type"] == "input_json_delta":
                    yield "tool", index, None, None, delta["partial_json"]
            elif kind == "message_delta":
                tokens_out = (d.get("usage") or {}).get("output_tokens")
                finish = {"max_tokens": "length", "tool_use": "tool_calls"}.get(d["delta"].get("stop_reason"), "stop")
            elif kind == "message_stop":
                yield "done", finish, tokens_in, tokens_out
            elif kind == "error":
                raise ProviderError("server", True)


class GeminiProvider(Provider):
    name = "gemini"
    signatures: dict[str, str] = {}  # Gemini 3 needs each tool call's thought signature sent back

    # Convert an OpenAI-style chat request into Gemini generateContent payload format.
    def body(self, req):
        system, contents, names = [], [], {}
        for m in req["messages"]:
            if m["role"] == "system":
                system.append(m["content"])
                continue
            if m["role"] == "tool":
                role = "user"
                parts = [{"functionResponse": {"name": names.get(m["tool_call_id"], "tool"),
                                               "response": {"result": m["content"]}}}]
            else:
                role = "model" if m["role"] == "assistant" else "user"
                parts = [{"text": m["content"]}] if m.get("content") else []
                for i, c in enumerate(m.get("tool_calls") or []):
                    names[c["id"]] = c["function"]["name"]
                    part = {"functionCall": {"name": c["function"]["name"],
                                             "args": json_args(c["function"]["arguments"])}}
                    sig = self.signatures.get(c["id"]) or ("skip_thought_signature_validator" if i == 0 else None)
                    if sig:
                        part["thoughtSignature"] = sig
                    parts.append(part)
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"] += parts
            else:
                contents.append({"role": role, "parts": parts})
        body = {"contents": contents, "generationConfig": {"maxOutputTokens": req["max_tokens"]}}
        note = "\n".join(system) + schema_note(req)
        if note:
            body["systemInstruction"] = {"parts": [{"text": note}]}
        if req.get("temperature") is not None:
            body["generationConfig"]["temperature"] = req["temperature"]
        if req.get("tools"):
            body["tools"] = [{"functionDeclarations": [
                {"name": t["function"]["name"], "description": t["function"].get("description", ""),
                 "parametersJsonSchema": t["function"].get("parameters") or {"type": "object"}}
                for t in req["tools"]]}]
            choice = req.get("tool_choice")
            if choice:
                config = ({"mode": "ANY", "allowedFunctionNames": [choice["function"]["name"]]}
                          if isinstance(choice, dict) else
                          {"mode": {"required": "ANY", "none": "NONE"}.get(choice, "AUTO")})
                body["toolConfig"] = {"functionCallingConfig": config}
        return body

    # Stream SSE chunks from Gemini and normalize text, function calls, and token usage.
    async def _stream(self, model, req):
        finish, usage, index = None, {}, -1
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
        async for d in self._sse(url, {"x-goog-api-key": self.key}, self.body(req)):
            usage = d.get("usageMetadata") or usage
            for c in d.get("candidates") or []:
                for p in (c.get("content") or {}).get("parts") or []:
                    if "functionCall" in p:
                        index += 1
                        call_id = "call_" + uuid.uuid4().hex[:24]
                        if p.get("thoughtSignature"):
                            if len(self.signatures) > 5000:
                                self.signatures.clear()
                            self.signatures[call_id] = p["thoughtSignature"]
                        yield ("tool", index, call_id, p["functionCall"]["name"],
                               json.dumps(p["functionCall"].get("args", {})))
                    elif p.get("text") and not p.get("thought"):
                        yield "text", p["text"]
                finish = c.get("finishReason") or finish
        if finish:
            reason = "tool_calls" if index >= 0 else "length" if finish == "MAX_TOKENS" else "stop"
            out = usage.get("candidatesTokenCount")
            yield ("done", reason, usage.get("promptTokenCount"),
                   None if out is None else out + usage.get("thoughtsTokenCount", 0))


class MockProvider(Provider):
    """Offline demos, load tests and unit tests (MOCK_PROVIDERS=true). Follows a simple refund script."""

    # Initialize a simulated provider with optional artificial latency and tracking counters.
    def __init__(self, name: str, latency_ms: int = 0):
        self.name, self.latency = name, latency_ms / 1000
        self.down, self.calls, self.last, self.replies = False, 0, [], []

    # Generate deterministic text or refund tool-call replies for offline testing.
    def script(self, req) -> tuple[str, list]:
        messages = req["messages"]
        last = messages[-1]
        if self.replies:
            return self.replies.pop(0), []
        tools = {t["function"]["name"] for t in req.get("tools") or []}
        words = " ".join(m["content"] or "" for m in messages if m["role"] == "user")
        order = next((w.strip(".,?!") for w in words.split() if w.startswith("ORD-")), None)
        if last["role"] == "user" and order and "get_order" in tools:
            return "", [("get_order", {"order_id": order})]
        if last["role"] == "tool":
            result = json_args(last["content"])
            if result.get("refund_eligible") and "issue_refund" in tools:
                return "", [("issue_refund", {"order_id": result["order_id"], "reason": "customer request"})]
            return result.get("message", "Done."), []
        return f"Mock reply to: {(last['content'] or '')[:80]}", []

    # Simulate streaming text chunks, tool calls, and token usage with configured latency/outages.
    async def stream(self, model, req):
        self.calls, self.last = self.calls + 1, req["messages"]
        if self.latency:
            await asyncio.sleep(self.latency)
        if self.down:
            raise ProviderError("server", True)
        text, calls = self.script(req)
        for i in range(0, len(text), 12):
            yield "text", text[i:i + 12]
        for i, (name, args) in enumerate(calls):
            yield "tool", i, "call_" + uuid.uuid4().hex[:24], name, json.dumps(args)
        yield ("done", "tool_calls" if calls else "stop",
               sum(len(m["content"] or "") for m in req["messages"]) // 4 + 1, len(text) // 4 + 1)


CLASSES = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "gemini": GeminiProvider}


# Instantiate active provider adapters and their configured model IDs from Settings.
def build_providers(settings, client: httpx.AsyncClient) -> tuple[dict, dict]:
    providers, models = {}, {}
    for name, cls in CLASSES.items():
        key = getattr(settings, f"{name}_api_key").get_secret_value()
        model = getattr(settings, f"{name}_model")
        if settings.mock_providers:
            providers[name], models[name] = MockProvider(name, settings.mock_latency_ms), f"mock-{name}"
            providers[name].down = name in settings.mock_down.split(",")
        elif key and model:
            providers[name], models[name] = cls(key, client), model
        elif key or model:
            raise ValueError(f"{name}: set both API key and model, or neither")
    return providers, models
