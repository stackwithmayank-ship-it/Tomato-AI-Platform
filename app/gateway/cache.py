# Semantic response cache using vector embeddings stored in Redis.
# Generates embeddings via OpenAI, Gemini, or an offline word-hash fallback,
# and scopes cached replies per team, request context, and exact numbers in the prompt.
import hashlib
import json
import math
import re

import httpx

PREFIX = "sem:"
MAX_ENTRIES = 100


class Embedder:
    # Store platform settings and the async HTTP client for remote embedding calls.
    def __init__(self, settings, client: httpx.AsyncClient):
        self.s, self.client = settings, client

    # Compute a unit-normalized embedding vector for text using OpenAI, Gemini, or local word hashing.
    async def embed(self, text: str) -> list[float]:
        provider = self.s.embedding_provider
        if provider == "openai":
            r = await self.client.post("https://api.openai.com/v1/embeddings", json={
                "model": self.s.embedding_model, "input": text},
                headers={"Authorization": f"Bearer {self.s.openai_api_key.get_secret_value()}"})
            vector = r.raise_for_status().json()["data"][0]["embedding"]
        elif provider == "gemini":
            r = await self.client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{self.s.embedding_model}:embedContent",
                headers={"x-goog-api-key": self.s.gemini_api_key.get_secret_value()},
                json={"content": {"parts": [{"text": text}]}})
            vector = r.raise_for_status().json()["embedding"]["values"]
        else:  # word hashing: matches rewordings by punctuation/case/order only. For offline use.
            vector = [0.0] * 256
            for word in re.findall(r"\w+", text.lower()):
                vector[int(hashlib.sha1(word.encode()).hexdigest(), 16) % 256] += 1
        norm = math.sqrt(math.sumprod(vector, vector)) or 1
        return [v / norm for v in vector]


# Build a Redis cache key isolated by team ID, conversation context, and exact numbers in the query.
def scope(team_id: int, context: list, text: str) -> str:
    material = json.dumps([context, re.findall(r"\d+", text)], sort_keys=True)
    return f"{PREFIX}{team_id}:{hashlib.sha256(material.encode()).hexdigest()}"


# Search recent cached embeddings under a scope key and return the best match above threshold.
async def lookup(redis, key: str, vector: list[float], threshold: float):
    best, score = None, threshold - 1e-9
    for raw in await redis.lrange(key, 0, MAX_ENTRIES - 1):
        entry = json.loads(raw)
        similarity = math.sumprod(vector, entry["v"])
        if similarity >= score:
            best, score = entry, similarity
    return best


# Save a response embedding and payload to Redis, capping list length and applying TTL.
async def store(redis, key: str, vector: list[float], value: dict, ttl: int) -> None:
    await redis.lpush(key, json.dumps({"v": vector, **value}))
    await redis.ltrim(key, 0, MAX_ENTRIES - 1)
    await redis.expire(key, ttl)
