# Reference refund-resolution agent backed by a mock SQLite orders database.
# Talks to LLMs only through the Tomato gateway using OpenAI tool-calling,
# while enforcing refund eligibility rules (delivery status, 7-day window, ₹2000 limit)
# inside Python tool functions so the model cannot bypass business rules.
import json
import os
import sqlite3
from datetime import date, timedelta

from openai import OpenAI

WINDOW_DAYS, AUTO_LIMIT_INR = 7, 2000
SYSTEM = ("You are Tomato's refund assistant. Look up the customer's order with get_order. If it is refund "
          "eligible, call issue_refund. If it needs a person, call escalate_to_human. Never promise a refund "
          "before the tools confirm it. Be brief and kind.")


# Create the in-memory orders/actions schema and populate sample test orders.
def seed(db: sqlite3.Connection) -> sqlite3.Connection:
    today = date.today()
    db.executescript("""
        create table orders(id text primary key, customer text, item text, amount_inr real, status text,
                            delivered_on text, refunded integer default 0);
        create table actions(id integer primary key, order_id text, action text, reason text);""")
    rows = [("ORD-1001", "C1", "Paneer wrap", 499, "delivered", today - timedelta(days=2)),
            ("ORD-1002", "C1", "Thali", 650, "delivered", today - timedelta(days=20)),
            ("ORD-1003", "C1", "Biryani", 720, "out_for_delivery", None),
            ("ORD-1004", "C1", "Pizza", 800, "delivered", today - timedelta(days=1)),
            ("ORD-1005", "C1", "Party platter", 3500, "delivered", today - timedelta(days=1)),
            ("ORD-2001", "C2", "Salad", 300, "delivered", today - timedelta(days=1))]
    db.executemany("insert into orders values(?,?,?,?,?,?,0)", [(*r[:5], r[5] and r[5].isoformat()) for r in rows])
    db.execute("update orders set refunded=1 where id='ORD-1004'")
    return db


# Create and return a fresh seeded in-memory SQLite database connection.
def new_db() -> sqlite3.Connection:
    return seed(sqlite3.connect(":memory:", check_same_thread=False))


TOOLS = [{"type": "function", "function": {"name": n, "description": d, "parameters": {
    "type": "object", "properties": {p: {"type": "string"} for p in props}, "required": props}}}
    for n, d, props in [("get_order", "Look up one of the customer's orders", ["order_id"]),
                        ("issue_refund", "Refund an eligible order", ["order_id", "reason"]),
                        ("escalate_to_human", "Send an order to a human agent", ["order_id", "reason"])]]


class Orders:
    # Bind the order helper to a SQLite database connection and a single customer ID.
    def __init__(self, db: sqlite3.Connection, customer: str):
        self.db, self.customer = db, customer

    # Look up an order belonging to the current customer, returning None for other customers' orders.
    def find(self, order_id: str):
        return self.db.execute("select id, item, amount_inr, status, delivered_on, refunded from orders "
                               "where id=? and customer=?", (str(order_id), self.customer)).fetchone()

    # Check business rules (not refunded, delivered, within 7 days, <= ₹2000) and return (eligible, reason).
    def check(self, row) -> tuple[bool, str]:
        _, item, amount, status, delivered, refunded = row
        if refunded:
            return False, "This order was already refunded."
        if status != "delivered":
            return False, f"This order is {status.replace('_', ' ')}, so it cannot be refunded yet."
        if (date.today() - date.fromisoformat(delivered)).days > WINDOW_DAYS:
            return False, f"Refunds are only possible within {WINDOW_DAYS} days of delivery."
        if amount > AUTO_LIMIT_INR:
            return False, "Refunds above ₹2000 need a human agent."
        return True, "Eligible for a refund."

    # Execute one tool call (get_order, issue_refund, or escalate_to_human) against the mock DB.
    def call(self, name: str, args: dict) -> dict:
        row = self.find(args.get("order_id", ""))
        if not row:  # also hides other customers' orders
            return {"error": "order_not_found", "message": "I can't find that order on your account."}
        ok, why = self.check(row)
        if name == "get_order":
            return {"order_id": row[0], "item": row[1], "amount_inr": row[2], "status": row[3],
                    "refund_eligible": ok, "message": why}
        if name == "issue_refund":
            if not ok:
                return {"error": "not_eligible", "message": why}
            self.db.execute("update orders set refunded=1 where id=?", (row[0],))
            self.db.execute("insert into actions(order_id, action, reason) values(?,?,?)",
                            (row[0], "refund", str(args.get("reason", ""))[:200]))
            return {"order_id": row[0], "status": "refunded",
                    "message": f"Your refund of ₹{row[2]:g} for {row[1]} has been issued."}
        if name == "escalate_to_human":
            self.db.execute("insert into actions(order_id, action, reason) values(?,?,?)",
                            (row[0], "escalate", str(args.get("reason", ""))[:200]))
            return {"status": "escalated", "message": "I've passed this to a human agent who will contact you."}
        return {"error": "unknown_tool", "message": "That action is not available."}


class RefundAgent:
    # Initialize the agent with an OpenAI client pointed at the gateway, a DB, and loop limits.
    def __init__(self, client: OpenAI, db: sqlite3.Connection, model: str = "auto", max_steps: int = 6):
        self.client, self.db, self.model, self.max_steps = client, db, model, max_steps

    # Run a multi-step tool-calling conversation to resolve or escalate a customer's refund request.
    def handle(self, customer: str, message: str) -> dict:
        orders = Orders(self.db, customer)
        messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": message}]
        request_ids = []
        for _ in range(self.max_steps):
            raw = self.client.chat.completions.with_raw_response.create(
                model=self.model, messages=messages, tools=TOOLS, temperature=0)
            request_ids.append(raw.headers.get("x-request-id"))
            reply = raw.parse().choices[0].message
            if not reply.tool_calls:
                return {"answer": reply.content, "request_ids": request_ids}
            messages.append({"role": "assistant", "content": reply.content, "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.function.name,
                                                              "arguments": c.function.arguments}}
                for c in reply.tool_calls]})
            for c in reply.tool_calls:
                try:
                    args = json.loads(c.function.arguments or "{}")
                except ValueError:
                    args = {}
                messages.append({"role": "tool", "tool_call_id": c.id,
                                 "content": json.dumps(orders.call(c.function.name, args))})
        return {"answer": "I couldn't finish that. A human agent will follow up.", "request_ids": request_ids}


# Build the FastAPI HTTP wrapper exposing POST /chat for the refund agent.
def app():
    """HTTP service: POST /chat {customer_id, message}. Run: uvicorn app.agents.refund_agent:app --factory"""
    from fastapi import FastAPI
    from pydantic import BaseModel

    class Chat(BaseModel):
        customer_id: str
        message: str

    api = FastAPI(title="Tomato refund agent")
    agent = RefundAgent(OpenAI(base_url=os.environ["TOMATO_URL"], api_key=os.environ["TOMATO_API_KEY"],
                               max_retries=0), new_db())

    # Handle an incoming customer message and return the agent's reply and request IDs.
    @api.post("/chat")
    def chat(body: Chat):
        return agent.handle(body.customer_id, body.message)

    return api


if __name__ == "__main__":
    import sys
    client = OpenAI(base_url=os.getenv("TOMATO_URL", "http://localhost:8000/v1"),
                    api_key=os.environ["TOMATO_API_KEY"], max_retries=0)
    print(RefundAgent(client, new_db()).handle("C1", " ".join(sys.argv[1:]) or "Refund ORD-1001 please"))
