"""
End-to-end test for the domain-buying prototype — test mode only.

Starts the real server as a subprocess, then drives the full flow
with HTTP calls. No real USDC moves, no live domain is bought, no
network calls leave the machine (Atom is the in-process mock).

The test payer is an EPHEMERAL throwaway key generated in memory
for this run only. It is never written to disk and is not a real
wallet. It exists solely so the EIP-3009 authorization signature
can be verified end to end.

Cases:
  1. GET /health is free (no payment required).
  2. Search + availability work read-only.
  3. SUCCESS path: quote (402) -> pay -> registration succeeds ->
     capture recorded AFTER registration; order COMPLETED.
  4. FAILURE path: a taken domain is quoted, paid, registration
     fails -> NO capture, order FAILED, authorization discarded.
  5. Wrong-amount authorization is rejected (no registration, no
     capture).
  6. Re-confirming a completed order is a no-op (no double capture).
  7. Ledger event order proves capture-after-registration.

Run:  .venv/bin/python test_end_to_end.py
Exit 0 = all pass.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

import requests
from eth_account import Account
from eth_account.messages import encode_typed_data

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Placeholder fixture addresses only — never real wallets. The payee
# and the USDC contract are required environment variables in the
# service (no defaults), so the test sets them explicitly, both for
# its own imports and for the server subprocess it launches.
PAYEE = "0x0000000000000000000000000000000000000001"
USDC_PLACEHOLDER = "0x0000000000000000000000000000000000000002"
os.environ["DOMAIN_SERVICE_PAYEE"] = PAYEE
os.environ["USDC_CONTRACT_ADDRESS"] = USDC_PLACEHOLDER

from payment import _eip3009_typed_data, usdc_to_base_units  # noqa: E402

PORT = 4021
BASE = f"http://127.0.0.1:{PORT}"

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    return ok


def sign_authorization(payer_key, to, value_usdc, valid_before, nonce_hex):
    auth = {
        "from": payer_key.address,
        "to": to,
        "value": usdc_to_base_units(value_usdc),
        "validAfter": 0,
        "validBefore": valid_before,
        "nonce": nonce_hex,
    }
    typed = _eip3009_typed_data(auth, chain_id=8453)
    msg = encode_typed_data(full_message=typed)
    sig = payer_key.sign_message(msg).signature.hex()
    return {**auth, "signature": "0x" + sig}


def wait_health(timeout=30):
    for _ in range(int(timeout * 2)):
        try:
            r = requests.get(f"{BASE}/health", timeout=2)
            if r.status_code == 200:
                return r.json()
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError("server did not become healthy")


def main():
    print("== Domain-buying prototype: end-to-end test (TEST MODE) ==")
    # Ephemeral throwaway payer key — in memory only, never stored.
    payer = Account.create()
    print(f"Test payer (throwaway, in-memory only): {payer.address}")

    tmp = tempfile.mkdtemp(prefix="domain-svc-test-")
    ledger = os.path.join(tmp, "orders.jsonl")
    env = dict(os.environ)
    env["PORT"] = str(PORT)
    env["DOMAIN_SERVICE_LEDGER"] = ledger
    env["DOMAIN_SERVICE_PAYEE"] = PAYEE
    env["USDC_CONTRACT_ADDRESS"] = USDC_PLACEHOLDER
    env.pop("DOMAIN_SERVICE_LIVE", None)

    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "app.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        health = wait_health()
        check("health endpoint is free and reports test mode",
              health.get("status") == "ok" and health.get("mode") == "test"
              and health.get("payee") == PAYEE.lower(),
              json.dumps(health))

        # 2. Read-only discovery
        r = requests.get(f"{BASE}/domains/search", params={"concept": "ai legal startup"}, timeout=5)
        check("domain search returns brandable names",
              r.status_code == 200 and len(r.json().get("results", [])) >= 1,
              f"{len(r.json().get('results', []))} results")
        r = requests.get(f"{BASE}/domains/availability", params={"domain": "austastic.xyz"}, timeout=5)
        check("availability check works",
              r.status_code == 200 and r.json().get("status") == "available",
              json.dumps(r.json()))

        # 3. SUCCESS path
        domain = "example-test.xyz"
        r = requests.post(f"{BASE}/domains/buy", json={"domain": domain}, timeout=5)
        check("buy quote returns 402 with payment requirements",
              r.status_code == 402
              and r.json()["payment_required"]["payTo"] == PAYEE.lower()
              and r.json()["payment_required"]["network"] == "eip155:8453",
              f"amount {r.json()['quote']['amount_usdc']} USDC")
        order = r.json()
        order_id, quote = order["order_id"], order["quote"]
        auth = sign_authorization(payer, PAYEE, quote["amount_usdc"],
                                  int(time.time()) + 900,
                                  "0x" + uuid.uuid4().hex + uuid.uuid4().hex[:8])
        r = requests.post(f"{BASE}/domains/buy/{order_id}/pay",
                          json={"authorization": auth}, timeout=10)
        body = r.json()
        check("success path: order COMPLETED with capture",
              r.status_code == 200 and body.get("status") == "COMPLETED"
              and body.get("capture", {}).get("status") == "CAPTURED",
              f"capture {body.get('capture', {}).get('capture_ref')}")
        check("capture went to the configured payee",
              body.get("capture", {}).get("payee") == PAYEE.lower())
        r = requests.get(f"{BASE}/orders/{order_id}", timeout=5)
        events = r.json().get("events", [])
        check("order events show authorize -> register -> capture",
              events == ["QUOTE", "AUTHORIZATION_VERIFIED",
                         "REGISTRATION_SUCCEEDED", "CAPTURED"],
              " -> ".join(events))

        # 6. Idempotent re-confirm
        r = requests.post(f"{BASE}/domains/buy/{order_id}/pay",
                          json={"authorization": auth}, timeout=5)
        check("re-confirm of completed order is a no-op (no double capture)",
              r.status_code == 200 and r.json().get("status") == "COMPLETED"
              and "already completed" in r.json().get("note", ""),
              r.json().get("note", ""))

        # 4. FAILURE path — domain available at quote time, but the
        # registration itself fails AFTER the payment is authorized.
        # This is the key safety property: no capture must happen.
        r = requests.post(f"{BASE}/domains/buy",
                          json={"domain": "race-example.xyz"}, timeout=5)
        check("race-fail domain quotes OK (available at quote time)",
              r.status_code == 402, f"HTTP {r.status_code}")
        fail_order = r.json()
        fail_order_id = fail_order["order_id"]
        auth2 = sign_authorization(
            payer, PAYEE, fail_order["quote"]["amount_usdc"],
            int(time.time()) + 900,
            "0x" + uuid.uuid4().hex + uuid.uuid4().hex[:8])
        r = requests.post(f"{BASE}/domains/buy/{fail_order_id}/pay",
                          json={"authorization": auth2}, timeout=10)
        body = r.json()
        check("failure path: registration fails AFTER authorization -> NO capture",
              r.status_code == 502 and body.get("status") == "FAILED"
              and body.get("capture") is None,
              body.get("registration_error", ""))
        r = requests.get(f"{BASE}/orders/{fail_order_id}", timeout=5)
        check("failed order events end at REGISTRATION_FAILED, never CAPTURED",
              r.json().get("events") == ["QUOTE", "AUTHORIZATION_VERIFIED",
                                         "REGISTRATION_FAILED"],
              " -> ".join(r.json().get("events", [])))

        # 4b. Taken domain refused at quote time (no charge possible).
        r = requests.post(f"{BASE}/domains/buy",
                          json={"domain": "taken-example.xyz"}, timeout=5)
        check("taken domain refused at quote time (409, no payment taken)",
              r.status_code == 409, f"HTTP {r.status_code}")

        # 5. Wrong-amount authorization rejected
        r = requests.post(f"{BASE}/domains/buy",
                          json={"domain": "wrongamount.xyz"}, timeout=5)
        order2 = r.json()
        bad_auth = sign_authorization(
            payer, PAYEE, "999.00", int(time.time()) + 900,
            "0x" + uuid.uuid4().hex + uuid.uuid4().hex[:8])
        r = requests.post(f"{BASE}/domains/buy/{order2['order_id']}/pay",
                          json={"authorization": bad_auth}, timeout=5)
        check("wrong-amount authorization rejected, order untouched",
              r.status_code == 402 and "does not match" in r.json().get("error", ""),
              r.json().get("error", ""))
        r = requests.get(f"{BASE}/orders/{order2['order_id']}", timeout=5)
        check("rejected order still in QUOTE (no registration attempted)",
              r.json().get("status") == "QUOTE")

        # Ledger ordering proof:
        with open(ledger) as f:
            ledger_events = [json.loads(line)["event"] for line in f]
        check("ledger proves capture recorded AFTER registration success",
              ledger_events.index("REGISTRATION_SUCCEEDED")
              < ledger_events.index("CAPTURED"),
              " -> ".join(ledger_events))
        check("ledger shows exactly one capture, and a failed registration with none",
              ledger_events.count("CAPTURED") == 1
              and "REGISTRATION_FAILED" in ledger_events,
              f"{ledger_events.count('CAPTURED')} capture(s) total")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    failed = [n for n, ok, _ in RESULTS if not ok]
    print()
    print(f"RESULT: {len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
        return 1
    print("No real USDC moved. No live domain bought. Test mode only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
