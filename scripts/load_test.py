# Concurrent streaming load-test script for measuring Tomato gateway overhead.
# Sends rounds of parallel streaming requests with cache bypassed and reports
# gateway overhead percentiles (p50/p95/p99), client time-to-first-byte, and throughput.
import asyncio
import os
import statistics
import sys
import time

import httpx


# Run concurrent streaming rounds against the gateway and print latency and throughput stats.
async def main(streams: int, rounds: int) -> None:
    overhead, ttfb, errors = [], [], 0
    headers = {"Authorization": f"Bearer {os.environ['TOMATO_API_KEY']}", "X-Tomato-Cache-Bypass": "true"}
    body = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hello"}]}
    limits = httpx.Limits(max_connections=streams)
    async with httpx.AsyncClient(base_url=os.getenv("TOMATO_URL", "http://localhost:8000"), timeout=60, limits=limits) as c:
        # Execute one streaming chat request and record TTFB and gateway overhead.
        async def one():
            nonlocal errors
            start = time.perf_counter()
            try:
                async with c.stream("POST", "/v1/chat/completions", json=body, headers=headers) as r:
                    first = True
                    async for line in r.aiter_lines():
                        if first:
                            ttfb.append((time.perf_counter() - start) * 1000)
                            first = False
                    if r.status_code != 200:
                        errors += 1
                    else:
                        overhead.append(float(r.headers["x-tomato-overhead-ms"]))
            except httpx.HTTPError:
                errors += 1

        begin = time.perf_counter()
        for _ in range(rounds):
            await asyncio.gather(*(one() for _ in range(streams)))  # `streams` open at once
        wall = time.perf_counter() - begin
    q = lambda v, n: statistics.quantiles(v, n=100)[n - 1]
    print(f"streams={streams} total={streams * rounds} errors={errors} rps={streams * rounds / wall:.0f}")
    print(f"gateway overhead  p50={q(overhead, 50):.1f}ms p95={q(overhead, 95):.1f}ms p99={q(overhead, 99):.1f}ms")
    print(f"client time to first byte  p50={q(ttfb, 50):.0f}ms p95={q(ttfb, 95):.0f}ms (includes provider latency)")


asyncio.run(main(*(int(a) for a in (sys.argv[1:] or [50, 10]))))
