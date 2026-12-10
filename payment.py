"""
x402 payment handling for the domain-buying prototype.

Inbound (caller -> this service): the x402 "exact" scheme shape —
a 402 response carrying payment requirements (payTo, amount, asset,
network eip155:8453). The caller pays by signing a gasless USDC
EIP-3009 transferWithAuthorization on Base, exactly the
authorization shape authorize-then-capture checkouts use.

This module verifies such an authorization locally:
  - the typed-data signature recovers to the claimed `from` address
  - `to` is the configured payee
  - `value` equals the quoted amount, in USDC base units (6 decimals)
  - the authorization has not expired (validBefore in the future)
  - nonce is a 32-byte value

Verification is local and offline (no RPC needed in test mode). In
live mode the same verified authorization would be submitted on-chain
(transferWithAuthorization) or handed to a checkout capture — but
ONLY after registration succeeds, which is enforced in app.py,
not here.

Configuration (environment, no default):
  - USDC_CONTRACT_ADDRESS — REQUIRED. The USDC token contract
    address on the target network. It is used both as the payment
    asset in the 402 requirements and as the EIP-712 verifying
    contract, so it must be the real USDC contract for the network
    you run against (for Base mainnet, look it up in the USDC
    issuer's official contract documentation).
"""

import os
from decimal import Decimal

from eth_account import Account
from eth_account.messages import encode_typed_data

USDC_BASE = os.environ.get("USDC_CONTRACT_ADDRESS", "").strip()
if not USDC_BASE:
    raise RuntimeError(
        "USDC_CONTRACT_ADDRESS is not set. Set it to the USDC token "
        "contract address on your network — there is no default."
    )
USDC_DECIMALS = 6
EIP3009_DOMAIN_NAME = "USD Coin"
EIP3009_DOMAIN_VERSION = "2"


def usdc_to_base_units(amount_usdc: str | Decimal) -> int:
    return int(Decimal(str(amount_usdc)) * (10 ** USDC_DECIMALS))


def build_payment_requirements(pay_to: str, amount_usdc: str,
                               network: str, resource: str,
                               description: str) -> dict:
    """x402 payment-required payload (the "exact" scheme 402 shape)."""
    return {
        "scheme": "exact",
        "network": network,
        "asset": USDC_BASE,
        "amount": str(usdc_to_base_units(amount_usdc)),
        "payTo": pay_to,
        "maxAmountRequired": str(usdc_to_base_units(amount_usdc)),
        "resource": resource,
        "description": description,
        "mimeType": "application/json",
        "maxTimeoutSeconds": 900,
        "extra": {
            "authorization_scheme": "EIP-3009 transferWithAuthorization",
            "note": "Sign a gasless USDC authorization on Base; it is "
                    "captured only after registration succeeds.",
        },
    }


def _eip3009_typed_data(auth: dict, chain_id: int) -> dict:
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "TransferWithAuthorization": [
                {"name": "from", "type": "address"},
                {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"},
                {"name": "nonce", "type": "bytes32"},
            ],
        },
        "primaryType": "TransferWithAuthorization",
        "domain": {
            "name": EIP3009_DOMAIN_NAME,
            "version": EIP3009_DOMAIN_VERSION,
            "chainId": chain_id,
            "verifyingContract": USDC_BASE,
        },
        "message": {
            "from": auth["from"],
            "to": auth["to"],
            "value": int(auth["value"]),
            "validAfter": int(auth["validAfter"]),
            "validBefore": int(auth["validBefore"]),
            "nonce": bytes.fromhex(auth["nonce"].removeprefix("0x")),
        },
    }


def verify_eip3009_authorization(auth: dict, expected_to: str,
                                 expected_value_usdc: Decimal,
                                 chain_id: int) -> dict:
    """Verify a signed EIP-3009 authorization. Raises ValueError."""
    for field in ("from", "to", "value", "validAfter", "validBefore",
                  "nonce", "signature"):
        if field not in auth:
            raise ValueError(f"missing authorization field: {field}")
    if auth["to"].lower() != expected_to.lower():
        raise ValueError(
            f"authorization pays {auth['to']}, not the configured payee")
    if int(auth["value"]) != usdc_to_base_units(expected_value_usdc):
        raise ValueError(
            f"authorization value {auth['value']} does not match the "
            f"quoted {expected_value_usdc} USDC")
    import time as _time
    if int(auth["validBefore"]) <= int(_time.time()):
        raise ValueError("authorization has expired")
    if int(auth["validAfter"]) > int(_time.time()):
        raise ValueError("authorization is not yet valid")

    typed = _eip3009_typed_data(auth, chain_id)
    msg = encode_typed_data(full_message=typed)
    recovered = Account.recover_message(
        msg, signature=bytes.fromhex(auth["signature"].removeprefix("0x")))
    if recovered.lower() != auth["from"].lower():
        raise ValueError("signature does not recover to the claimed payer")
    return {"from": recovered, "to": auth["to"],
            "value": int(auth["value"]),
            "validBefore": int(auth["validBefore"])}
