# x402 Domain Service — capture-on-success payments (test-only prototype)

> **Status: TEST-ONLY PROTOTYPE. This is not a live service.**
> It is a reference implementation of one pattern: **capture-on-success
> payment ordering** for an x402 service whose fulfilment is an external
> side effect (registering a domain with a registrar). No real USDC
> moves, no live domain is bought, and live mode is deliberately
> disabled in code — the app refuses to start with
> `DOMAIN_SERVICE_LIVE=1`. The registrar side is a deterministic mock;
> the payment side verifies a real signed USDC EIP-3009 authorization
> locally and records a *simulated* capture.

## The pattern

Most pay-per-call services capture the payment when the request
arrives. That is wrong when fulfilment can fail *after* the money is
taken — a domain can be available when quoted and gone by the time
registration runs. This prototype implements the ordering used by
authorize-then-capture checkouts:

1. **Quote** — `POST /domains/buy {"domain": "example.xyz"}` returns
   HTTP **402** with the quote and x402 payment requirements
   (`payTo`, amount, USDC on Base `eip155:8453`). No payment is taken.
2. **Authorize** — the buyer signs a gasless USDC EIP-3009
   `transferWithAuthorization` for the quoted amount and posts it to
   `POST /domains/buy/{order_id}/pay`.
3. **Verify** — the service verifies the authorization locally:
   signature recovers to the claimed payer, `to` is the configured
   payee, `value` equals the quote, and it has not expired. Anything
   else is rejected before anything else happens.
4. **Register** — only then does the service ask the registrar to
   register the domain (quote → confirm, idempotent on `quote_id`).
5. **Capture ONLY on success** — if registration succeeds, the payment
   is captured and the order is `COMPLETED`. If registration fails,
   the order is `FAILED`, the capture is `null`, and the authorization
   is discarded unused — **a failed registration is never charged**.
   Re-confirming a completed order is a no-op, so a quote can never
   double-capture.

The order ledger records the event sequence
(`QUOTE → AUTHORIZATION_VERIFIED → REGISTRATION_SUCCEEDED → CAPTURED`),
which is what the end-to-end test asserts against.

## Endpoints

| Route | Notes |
|---|---|
| `GET /health` | Free, never paywalled. Reports mode, network, payee. |
| `GET /` | Service summary and endpoint list. |
| `GET /.well-known/domain-catalog.json` | Catalog: payee + priced endpoints. |
| `GET /domains/search?concept=` | Free, read-only (mock data in test mode). |
| `GET /domains/availability?domain=` | Free, read-only. |
| `POST /domains/buy` | Step 1: quote → 402 + payment requirements. |
| `POST /domains/buy/{order_id}/pay` | Step 2: authorize → register → capture-on-success. |
| `GET /orders/{order_id}` | Order state and event history. |

## Configuration

Addresses come from the environment. **There are no defaults** — the
service fails loudly at startup if a required variable is unset, so a
misconfigured deployment can never silently receive payments at the
wrong address.

| Variable | Required | Meaning |
|---|---|---|
| `DOMAIN_SERVICE_PAYEE` | **Yes** | Wallet address that receives USDC payments (used as `payTo`). Set it to *your own* wallet. |
| `USDC_CONTRACT_ADDRESS` | **Yes** | USDC token contract address on the target network; used as the payment asset and the EIP-712 verifying contract. For Base mainnet, use the USDC contract address from the issuer's official documentation. |
| `PORT` | No | Listen port (default `4020`). |
| `DOMAIN_SERVICE_LEDGER` | No | Order ledger JSONL path (default `orders.jsonl` next to `app.py`). |
| `DOMAIN_SERVICE_LIVE` | No | Must stay unset. Setting it to `1` makes the app refuse to start — live mode is not implemented. |

## Run it (test mode)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export DOMAIN_SERVICE_PAYEE=0xYourWalletAddress
export USDC_CONTRACT_ADDRESS=0xUsdcContractAddressOnYourNetwork
.venv/bin/python app.py            # listens on 127.0.0.1:4020
```

## Run the end-to-end test

The test starts the real server as a subprocess and drives the full
flow over HTTP — no network calls leave the machine (the registrar is
the in-process mock), and no real USDC moves:

```bash
.venv/bin/python test_end_to_end.py
```

Exit 0 = all checks pass. It covers: free health check; read-only
search/availability; the success path (quote → authorize → register →
capture, in that order); the failure path (a domain that is available
at quote time but fails *during* registration → **no capture**);
quote-time refusal of taken domains; rejection of a wrong-amount
authorization; idempotent re-confirm (no double capture); and the
ledger event order proving capture is recorded after registration.

The test payer is an ephemeral throwaway key generated in memory for
the run only — never written to disk. The test's payee and USDC
addresses are obvious placeholders (`0x000…0001` / `0x000…0002`).
No seed phrases or private keys are requested, received, or stored
anywhere in this project.

## What test mode simulates (honest limits)

- **The registrar is a mock** (`atom_adapter.py: MockAtomAdapter`),
  modelled on Atom's MCP server shape: two-step quote → confirm,
  idempotent on `quote_id`, server-side prices, read and register as
  separate permissions. Prices are deterministic stand-ins. Domains
  containing "taken" fail, and `race-example.xyz` is available at
  quote time but fails during registration — that race is how the
  no-capture-on-failure path is proven end to end.
- **Capture is simulated.** The ledger records a `test_capture_…`
  reference after `REGISTRATION_SUCCEEDED`. No on-chain transaction
  is submitted.
- **Authorization verification is real.** The EIP-3009 typed-data
  signature is verified with eth-account against the USDC EIP-712
  domain (name "USD Coin", version "2", chain 8453, verifying
  contract = `USDC_CONTRACT_ADDRESS`). A wrong payee, wrong amount,
  expired authorization, or bad signature is rejected.

## What a live version would still need

1. A registrar account with the register permission explicitly
   consented (separate from read/discovery consent) and a funded
   balance — `LiveAtomAdapter` in `atom_adapter.py` documents the
   real call shape and refuses to run.
2. A real capture step: submit the verified EIP-3009 authorization
   on-chain (`transferWithAuthorization`) or hand it to a checkout
   capture — at exactly the point where the simulated capture sits
   in `app.py`, after registration success and nowhere else.
3. A public HTTPS endpoint (the prototype binds localhost only).
4. A testnet rehearsal (e.g. Base Sepolia test USDC) before any
   mainnet registration.

## Files

| File | Role |
|---|---|
| `app.py` | FastAPI service: quote (402), pay, orders, catalog, health. Enforces the ordering. |
| `payment.py` | x402 payment requirements + local EIP-3009 authorization verification. |
| `atom_adapter.py` | Registrar interface: deterministic mock + the gated live-adapter shape. |
| `test_end_to_end.py` | End-to-end test, including the no-capture-on-failure proof. |

## Sources

- Atom: "AI agents can now buy domains on Atom", Oct 27, 2026 —
  https://www.atom.com/blog/ai-agents-can-now-buy-domains-on-atom/
- Atom MCP docs — https://www.atom.com/atom-mcp-server/docs
- x402 protocol — https://x402.org

## License

MIT — see `LICENSE`.
