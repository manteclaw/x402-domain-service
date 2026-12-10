"""
Atom adapter: discovery + registration, in the shape of Atom's real MCP
server (https://www.atom.com/atom-mcp-server/docs, read Nov 18 2026).

Real Atom MCP (https://mcp.atom.com/mcp, Streamable HTTP, MCP 2025-03-26):
  - OAuth 2.1 + PKCE, Dynamic Client Registration, no API keys.
  - Scopes: domains:read (search, availability, appraisal, trademark
    screen, checkout links) and domains:register (spend — separate,
    explicit consent; connecting for discovery never implies it).
  - Eight tools; only register_domain moves money. It is a two-step
    quote -> confirm flow, idempotent on quote_id (a retried confirm
    never double-charges). Prices are set server-side, with per-call
    and per-day spend caps.
  - register_domain debits the user's Atom account balance.
  - The x402 path (Atom blog, Oct 27 2026) runs through Coinbase
    Business checkouts: the buyer signs a gasless USDC EIP-3009
    authorization on Base, Atom holds it while registering, and
    captures only if registration succeeds.

This file ships two adapters with the same interface:
  - MockAtomAdapter (test mode): deterministic, no network, no spend.
    Prices mirror Atom's public demo (a .xyz at 1.80 USDC).
  - LiveAtomAdapter (live mode): the real MCP call shape, gated —
    it refuses to run unless explicitly enabled, because it needs
    the operator's registrar account OAuth consent (domains:register) and a funded
    balance. It is NOT wired to any credential here and is never
    called in test mode.
"""

import hashlib
import uuid

# Domains the mock treats as already taken (registration must fail).
MOCK_TAKEN = {"taken-example.xyz", "google.com", "atom.com"}
# Domains that look available at quote time but fail DURING registration
# (the real-world race: someone else registers first). This is how the
# no-capture-on-failure path is proven end to end.
MOCK_RACE_FAIL = {"race-example.xyz"}


def _price_for(domain: str) -> str:
    """Deterministic mock price by TLD (mirrors Atom's demo pricing)."""
    if domain.endswith(".xyz"):
        return "1.80"
    if domain.endswith(".com"):
        return "12.00"
    if domain.endswith(".ai"):
        return "25.00"
    return "9.00"


class AtomAdapter:
    def search_brandable(self, concept: str) -> list:
        raise NotImplementedError

    def check_availability(self, domain: str) -> dict:
        raise NotImplementedError

    def quote(self, domain: str) -> dict:
        raise NotImplementedError

    def register_domain(self, domain: str, quote_id: str) -> dict:
        raise NotImplementedError


class MockAtomAdapter(AtomAdapter):
    """Test-only Atom stand-in. No network, no money, deterministic."""

    def __init__(self):
        self._quotes: dict[str, dict] = {}
        self._confirmed: dict[str, dict] = {}

    def search_brandable(self, concept: str) -> list:
        seed = hashlib.sha256(concept.encode()).hexdigest()[:6]
        return [
            {"domain": f"{concept.strip().lower().replace(' ', '')}-{seed}.xyz",
             "price_usdc": "1.80", "type": "brandable"},
            {"domain": f"get{concept.strip().lower().replace(' ', '')}.xyz",
             "price_usdc": "1.80", "type": "brandable"},
            {"domain": f"{concept.strip().lower().replace(' ', '')}labs.com",
             "price_usdc": "12.00", "type": "brandable"},
        ]

    def check_availability(self, domain: str) -> dict:
        domain = domain.lower()
        if domain in MOCK_TAKEN or "taken" in domain:
            return {"domain": domain, "status": "taken",
                    "alternatives": [f"{domain.split('.')[0]}-hq.xyz",
                                     f"get{domain.split('.')[0]}.xyz"]}
        return {"domain": domain, "status": "available",
                "price_usdc": _price_for(domain)}

    def quote(self, domain: str) -> dict:
        quote_id = "q_" + uuid.uuid4().hex[:12]
        q = {"quote_id": quote_id, "domain": domain.lower(),
             "amount_usdc": _price_for(domain), "currency": "USDC",
             "fees_usdc": "0.00", "expires_in_seconds": 900}
        self._quotes[quote_id] = q
        return q

    def register_domain(self, domain: str, quote_id: str) -> dict:
        # Idempotent confirm: same quote confirmed twice = same result.
        if quote_id in self._confirmed:
            return self._confirmed[quote_id]
        domain = domain.lower()
        if domain in MOCK_TAKEN or "taken" in domain:
            result = {"success": False, "domain": domain,
                      "error": "REGISTRATION_FAILED: domain became "
                               "unavailable during registration"}
        elif domain in MOCK_RACE_FAIL:
            result = {"success": False, "domain": domain,
                      "error": "REGISTRATION_FAILED: domain was registered "
                               "by someone else while the payment was held"}
        else:
            result = {"success": True, "domain": domain,
                      "registration_ref": "mock_reg_" + uuid.uuid4().hex[:12],
                      "registrar": "Atom (mock)", "years": 1}
        self._confirmed[quote_id] = result
        return result


class LiveAtomAdapter(AtomAdapter):
    """Real Atom MCP shape — gated, never used in test mode.

    Live wiring (for the launch checklist in README.md):
      1. The operator connects the Atom MCP server (https://mcp.atom.com/mcp)
         in an MCP client and approves the domains:register scope.
      2. The service calls tools/call register_domain with
         {"domain": ..., "step": "quote"} then {"step": "confirm",
         "quote_id": ...} over Streamable HTTP with the OAuth token.
      3. For the x402 checkout path, the merchant side creates a
         Coinbase Business checkout (POST
         https://business.coinbase.com/api/v1/checkouts) and hands the
         agent the x402_url; capture happens only after Atom confirms
         registration, per Atom's Oct 27 2026 announcement.
    """

    def __init__(self, *args, **kwargs):
        raise RuntimeError(
            "LiveAtomAdapter is disabled in this test-only prototype. "
            "Live mode needs the operator's Atom OAuth consent (domains:register) "
            "and a funded balance, plus explicit live approval."
        )
