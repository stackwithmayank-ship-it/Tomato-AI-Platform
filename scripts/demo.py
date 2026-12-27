# End-to-end demo script that exercises the live Tomato gateway and control services.
# Creates a demo team and key, runs auto-routing, streaming, chaos fallback, semantic caching,
# PII redaction, prompt versioning, evals, the refund agent, and budget enforcement.
import json
import os
import sys
import time
import uuid

import httpx
from openai import OpenAI

sys.path.insert(0, ".")
from app.agents.refund_agent import RefundAgent, new_db  # noqa: E402

GATEWAY = os.getenv("TOMATO_URL", "http://localhost:8000")
CONTROL = os.getenv("CONTROL_URL", "http://localhost:8001")
admin = httpx.Client(base_url=CONTROL, headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"}, timeout=60)


# Send an authenticated request to the control API and return the parsed JSON response.
def call(method, path, **kw):
    r = admin.request(method, path, **kw)
    r.raise_for_status()
    return r.json()


tid = call("POST", "/admin/teams", json={"name": f"demo-{uuid.uuid4().hex[:6]}"})["id"]
key = call("POST", f"/admin/teams/{tid}/keys", json={"role": "admin"})["api_key"]
client = OpenAI(base_url=f"{GATEWAY}/v1", api_key=key, max_retries=0)
trace = lambda r: call("GET", f"/admin/requests/{r.headers['x-request-id']}/trace")
time.sleep(0.5)

raw = client.chat.completions.with_raw_response.create(model="auto", messages=[{"role": "user", "content": "hello"}])
time.sleep(1)
print("1 auto-routed via", trace(raw)["provider"])
stream = client.chat.completions.create(model="auto", stream=True, messages=[{"role": "user", "content": "stream please"}])
print("2 streamed:", "".join(c.choices[0].delta.content or "" for c in stream if c.choices))
hdr = {"X-Tomato-Chaos": "fail-provider=anthropic"}
raw = client.chat.completions.with_raw_response.create(model="auto", messages=[{"role": "user", "content": "chaos"}], extra_headers=hdr)
print("3 anthropic forced to fail, answered by", raw.headers["x-tomato-provider"])
for i in (1, 2):
    raw = client.chat.completions.with_raw_response.create(model="auto", messages=[{"role": "user", "content": "same question"}])
    print(f"4.{i} cache:", raw.headers["x-tomato-cache"])
raw = client.chat.completions.with_raw_response.create(model="auto", messages=[{"role": "user",
        "content": "Call +91 98765 43210, PAN ABCDE1234F, Aadhaar 2345 6789 0123"}])
time.sleep(1)
print("5 PII redactions:", next(s["redactions"] for s in trace(raw)["spans"] if s["name"] == "input_guardrails"))

pid = call("POST", "/admin/prompts", json={"team_id": tid, "key": "tone"})["id"]
for n, text in enumerate(("Be brief. {{name}}", "Be thorough. {{name}}"), 1):
    call("POST", f"/admin/prompts/{pid}/versions", json={"content": text})
    call("POST", f"/admin/prompts/{pid}/publish", json={"version": n})
ds = call("POST", "/admin/evaluations/datasets", json={"team_id": tid, "name": "demo", "examples": [
    {"id": "1", "input": "hello", "variables": {"name": "Asha"}, "contains": ["reply"]}]})
run = call("POST", "/admin/evaluations/runs", json={"dataset_id": ds["id"], "prompt_key": "tone",
                                                       "versions": [1, 2], "models": ["tomato-openai", "tomato-anthropic"]})
for _ in range(60):
    done = call("GET", f"/admin/evaluations/runs/{run['run_id']}")
    if done["status"] in ("done", "failed"):
        break
    time.sleep(1)
print("6 eval", done["status"], [(c["version"], c["model"], c["accuracy"], c["cost_inr"]) for c in done["summary"]])

bot = RefundAgent(client, new_db())
for order in ("ORD-1001", "ORD-1002", "ORD-2001"):
    print("7", order, "->", bot.handle("C1", f"Please refund {order}")["answer"])

call("PUT", f"/admin/teams/{tid}/policy", json={"monthly_inr": 0.01})
time.sleep(6)  # the gateway caches policies for up to 5 seconds
r = httpx.post(f"{GATEWAY}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
               json={"model": "auto", "messages": [{"role": "user", "content": "over budget"}]})
print("8 over budget ->", r.status_code, r.json()["error"]["code"])
print("9 dashboard:", CONTROL)
