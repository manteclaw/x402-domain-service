"""
Agent domain-buying service on Base — test-only prototype.

A reference implementation of capture-on-success payment ordering
for an x402 service whose fulfilment is an external side effect
(registering a domain with a registrar):

  - FastAPI + uvicorn service shape
  - x402 "exact" scheme payment requirements on Base (eip155:8453),
    USDC, payTo = a single configured receiving address
  - A .well-known catalog shape (payee + priced endpoints)
  - eth-account for on-chain address handling and signature checks
  - A FREE /health endpoint (health checks are never paywalled)

  How the registrar leg works (modelled on Atom's MCP server,
  https://mcp.atom.com/mcp, and its published x402 checkout flow):
    - register_domain is a two-step quote -> confirm flow, idempotent
      on quote_id, with server-side price authority and per-call /
      per-day spend caps. Discovery (read) is a separate permission
      from spend (register).
    - The x402 checkout is authorize-then-capture: the buyer signs a
      gasless USDC EIP-3009 authorization on Base, the registrar
      holds it while it registers the domain, and the payment is
      captured ONLY if registration succeeds. Failed registrations
      are never charged.
    - This prototype enforces that same ordering on its own side:
      authorize -> verify -> register -> capture ONLY on
      registration success. A failed registration produces NO capture
      and the authorization is discarded.

  Modes:
    - TEST (default): the registrar adapter is a deterministic
      mock — no network calls, no real USDC, no live domain bought.
      The full flow (quote -> 402 -> authorize -> register ->
      capture-on-success) runs end to end against the mock.
    - LIVE: disabled. The app refuses to start with
      DOMAIN_SERVICE_LIVE=1. Wiring a real registrar is left as an
      exercise (see README.md); it needs the operator's registrar
      account consent and a funded balance.

  Configuration (environment, no defaults for addresses):
    - DOMAIN_SERVICE_PAYEE — REQUIRED. The wallet address that
      receives USDC payments. The app refuses to start without it.
    - USDC_CONTRACT_ADDRESS — REQUIRED (read by payment.py). The
      USDC token contract address on the target network.
    - PORT — listen port, default 4020.
    - DOMAIN_SERVICE_LEDGER — order ledger path (default:
      orders.jsonl next to this file).

  No seed phrases or private keys are requested, received, or stored
  anywhere in this service. Test payments use an ephemeral throwaway
  key generated in memory by the test script only, never written down.
"""

import json
import os
import time
import uuid
from decimal import Decimal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from atom_adapter import AtomAdapter, MockAtomAdapter, LiveAtomAdapter
from payment import (
    USDC_BASE,
    build_payment_requirements,
    verify_eip3009_authorization,
)

# ---------------------------------------------------------------- config ---

_payee = os.environ.get("DOMAIN_SERVICE_PAYEE", "").strip().lower()
if not _payee:
    raise RuntimeError(
        "DOMAIN_SERVICE_PAYEE is not set. Set it to the wallet address "
        "that should receive USDC payments — there is no default."
    )
PAYEE_ADDRESS = _payee
NETWORK = "eip155:8453"  # Base mainnet
CHAIN_ID = 8453
LIVE = os.environ.get("DOMAIN_SERVICE_LIVE", "0") == "1"
MODE = "live" if LIVE else "test"
PORT = int(os.environ.get("PORT", "4020"))
LEDGER_PATH = os.environ.get(
    "DOMAIN_SERVICE_LEDGER",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "orders.jsonl"),
)

if LIVE:
    raise RuntimeError(
        "Live mode is disabled in this prototype build. "
        "Run with DOMAIN_SERVICE_LIVE unset (test mode) only."
    )

# ----------------------------------------------------------------- state ---

app = FastAPI(title="Agent Domain-Buying Service (test prototype)")

atom: AtomAdapter = MockAtomAdapter() if not LIVE else LiveAtomAdapter()
orders: dict[str, dict] = {}


def _ledger(event: dict) -> None:
    """Append one timestamped event to the order ledger (test record)."""
    event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **event}
    with open(LEDGER_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


def _order(order_id: str) -> dict | None:
    return orders.get(order_id)


# ---------------------------------------------------------------- routes ---

@app.get("/health")
def health():
    """Free health check (never paywalled)."""
    return {"status": "ok", "mode": MODE, "network": "base", "payee": PAYEE_ADDRESS}


@app.get("/")
def index():
    return {
        "service": "agent-domain-buying",
        "mode": MODE,
        "network": "base",
        "payee": PAYEE_ADDRESS,
        "product": "Buy a domain for an AI agent; USDC captured only "
                   "after registration succeeds.",
        "endpoints": [
            "GET /health",
            "GET /domains/search?concept=",
            "GET /domains/availability?domain=",
            "POST /domains/buy {domain}",
            "POST /domains/buy/{order_id}/pay {authorization}",
            "GET /orders/{order_id}",
        ],
        "docs": "See README.md. Test mode only — no real USDC moves.",
    }


@app.get("/.well-known/domain-catalog.json")
def catalog():
    return {
        "name": "Agent Domain-Buying Service",
        "description": "Buy a domain for an AI agent on Base. USDC is "
                       "captured only after registration succeeds.",
        "version": "0.1.0-test",
        "wallet": PAYEE_ADDRESS,
        "network": "base",
        "mode": MODE,
        "endpoints": [
            {"path": "/domains/search", "price": "0",
             "description": "Search brandable domains (free in test mode)"},
            {"path": "/domains/availability", "price": "0",
             "description": "Check domain availability (free in test mode)"},
            {"path": "/domains/buy", "price": "quoted-per-domain",
             "currency": "usdc",
             "description": "Register a domain; pay USDC only on success"},
        ],
    }


@app.get("/domains/search")
def search(concept: str = ""):
    if not concept:
        return JSONResponse({"error": "concept query param is required"},
                            status_code=400)
    return {"concept": concept, "results": atom.search_brandable(concept)}


@app.get("/domains/availability")
def availability(domain: str = ""):
    if not domain:
        return JSONResponse({"error": "domain query param is required"},
                            status_code=400)
    return atom.check_availability(domain)


@app.post("/domains/buy")
async def buy(request: Request):
    """Step 1 — quote. Returns HTTP 402 with x402 payment requirements.

    No payment is taken here. The caller must then POST the signed
    EIP-3009 authorization to /domains/buy/{order_id}/pay.
    """
    body = await request.json()
    domain = (body.get("domain") or "").strip().lower()
    if not domain or "." not in domain:
        return JSONResponse({"error": "a valid domain is required"},
                            status_code=400)

    avail = atom.check_availability(domain)
    if avail["status"] != "available":
        return JSONResponse(
            {"error": "domain not available", "domain": domain,
             "status": avail["status"],
             "alternatives": avail.get("alternatives", [])},
            status_code=409,
        )

    quote = atom.quote(domain)
    order_id = "ord_" + uuid.uuid4().hex[:12]
    order = {
        "order_id": order_id,
        "domain": domain,
        "quote_id": quote["quote_id"],
        "amount_usdc": quote["amount_usdc"],
        "currency": "USDC",
        "network": NETWORK,
        "payee": PAYEE_ADDRESS,
        "status": "QUOTE",
        "events": ["QUOTE"],
    }
    orders[order_id] = order
    _ledger({"event": "QUOTE", "order_id": order_id, "domain": domain,
             "amount_usdc": quote["amount_usdc"],
             "quote_id": quote["quote_id"]})

    requirements = build_payment_requirements(
        pay_to=PAYEE_ADDRESS,
        amount_usdc=quote["amount_usdc"],
        network=NETWORK,
        resource=f"/domains/buy/{order_id}",
        description=f"Domain registration: {domain}",
    )
    return JSONResponse(
        {
            "order_id": order_id,
            "domain": domain,
            "quote": quote,
            "status": "QUOTE",
            "payment_required": requirements,
            "next": f"POST /domains/buy/{order_id}/pay with a signed "
                    f"USDC EIP-3009 authorization for {quote['amount_usdc']} "
                    f"USDC to {PAYEE_ADDRESS}",
        },
        status_code=402,
    )


@app.post("/domains/buy/{order_id}/pay")
async def pay(order_id: str, request: Request):
    """Step 2 — authorize, register, capture ONLY on success.

    Order of operations (the whole point of the prototype):
      1. Verify the EIP-3009 authorization (signer, payee, amount,
         expiry). Reject anything that does not match the quote.
      2. Register the domain via the registrar adapter (mock in
         test mode).
      3. Capture the payment ONLY if step 2 succeeded.
    A failed registration returns FAILED with NO capture, and the
    authorization is discarded, never used.
    """
    order = _order(order_id)
    if order is None:
        return JSONResponse({"error": "unknown order_id"}, status_code=404)
    if order["status"] in ("COMPLETED", "CAPTURED"):
        # Idempotent re-confirm: same quote never double-captures.
        return {"order_id": order_id, "domain": order["domain"],
                "status": order["status"], "capture": order.get("capture"),
                "note": "already completed; re-confirm is a no-op"}
    if order["status"] == "FAILED":
        return JSONResponse(
            {"error": "order already failed; no capture was made",
             "order_id": order_id, "status": "FAILED"}, status_code=409)

    body = await request.json()
    auth = body.get("authorization") or {}
    try:
        verified = verify_eip3009_authorization(
            auth,
            expected_to=PAYEE_ADDRESS,
            expected_value_usdc=Decimal(order["amount_usdc"]),
            chain_id=CHAIN_ID,
        )
    except ValueError as e:
        return JSONResponse({"error": f"authorization rejected: {e}",
                             "order_id": order_id}, status_code=402)

    order["status"] = "AUTHORIZED"
    order["events"].append("AUTHORIZATION_VERIFIED")
    order["payer"] = verified["from"]
    _ledger({"event": "AUTHORIZATION_VERIFIED", "order_id": order_id,
             "domain": order["domain"], "payer": verified["from"],
             "amount_usdc": order["amount_usdc"]})

    # Registration happens BEFORE any capture.
    registration = atom.register_domain(
        order["domain"], quote_id=order["quote_id"])
    if not registration.get("success"):
        order["status"] = "FAILED"
        order["events"].append("REGISTRATION_FAILED")
        order["capture"] = None
        order["registration_error"] = registration.get("error")
        _ledger({"event": "REGISTRATION_FAILED", "order_id": order_id,
                 "domain": order["domain"],
                 "error": registration.get("error"),
                 "capture": "NONE — payment NOT captured"})
        return JSONResponse(
            {"order_id": order_id, "domain": order["domain"],
             "status": "FAILED",
             "registration_error": registration.get("error"),
             "capture": None,
             "note": "Registration failed, so no payment was captured. "
                     "The authorization was discarded unused."},
            status_code=502,
        )

    order["events"].append("REGISTRATION_SUCCEEDED")
    _ledger({"event": "REGISTRATION_SUCCEEDED", "order_id": order_id,
             "domain": order["domain"],
             "registration_ref": registration.get("registration_ref")})

    # Capture ONLY now, after registration succeeded.
    capture_ref = "test_capture_" + uuid.uuid4().hex[:16]
    order["capture"] = {
        "mode": MODE,
        "status": "CAPTURED",
        "amount_usdc": order["amount_usdc"],
        "payee": PAYEE_ADDRESS,
        "payer": verified["from"],
        "capture_ref": capture_ref,
        "registration_ref": registration.get("registration_ref"),
        "note": "TEST MODE: simulated capture — no real USDC moved. "
                "In live mode this is the on-chain EIP-3009 capture / "
                "registrar checkout capture.",
    }
    order["status"] = "COMPLETED"
    order["events"].append("CAPTURED")
    _ledger({"event": "CAPTURED", "order_id": order_id,
             "domain": order["domain"], "amount_usdc": order["amount_usdc"],
             "capture_ref": capture_ref,
             "registration_ref": registration.get("registration_ref"),
             "ordering": "capture recorded AFTER registration success"})
    return {"order_id": order_id, "domain": order["domain"],
            "status": "COMPLETED",
            "registration": registration,
            "capture": order["capture"]}


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    order = _order(order_id)
    if order is None:
        return JSONResponse({"error": "unknown order_id"}, status_code=404)
    return order


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=PORT)
