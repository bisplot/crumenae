"""API providers: the services that read blockchains (Etherscan, Alchemy, Helius...).

Built-in providers come with the app; you can add your own from Settings → API
providers (any service that speaks one of the supported *types*), give them a key,
limits and a Test, and point networks at them. No code is needed unless a provider
speaks a protocol none of the types below understands (see docs/ADDING_AN_ADAPTER.md).

A provider's API key is the secret "<provider id>_api_key" (OS keychain or
data/secrets.json). Its call limits are the rate-limit entry with the same id.
"""
from __future__ import annotations

import re
import urllib.parse
from typing import Any, Dict, List, Optional

from .util import as_flag, as_text

# type -> how networks served by it are read. "family" decides which networks can use it;
# "adapter" is the code that talks to it; "custom" = can be added from the UI.
TYPES: Dict[str, Dict[str, Any]] = {
    "etherscan": {"label": "Etherscan-compatible explorer API", "family": "evm", "adapter": "evm", "custom": True,
                  "default_url": "https://api.etherscan.io/v2/api",
                  "help": "Etherscan V2 (one key, chain chosen by chain id), Blockscout, Routescan, Lineascan, "
                          "Monadscan… Full history: transactions, internal transfers, tokens."},
    "alchemy": {"label": "Alchemy-compatible (JSON-RPC + Transfers API)", "family": "evm", "adapter": "alchemy",
                "custom": True, "default_url": "https://{network}.g.alchemy.com/v2",
                "help": "{network} is replaced by each network's Alchemy name (e.g. bnb-mainnet). History of "
                        "native and token transfers, every token held now."},
    "cosmos": {"label": "Cosmos SDK LCD (REST)", "family": "cosmos", "adapter": "cosmos", "custom": True,
               "default_url": "https://terra-lcd.publicnode.com",
               "help": "Any Cosmos SDK chain (Terra, Terra Classic, Cosmos Hub, Osmosis…): its LCD/REST URL. "
                       "Each network gives its address prefix and native denom."},
    "esplora": {"label": "Esplora (Bitcoin, Litecoin)", "family": "bitcoin", "adapter": "bitcoin", "custom": True,
                "default_url": "https://mempool.space/api",
                "help": "mempool.space, litecoinspace.org, Blockstream or your own node."},
    "blockbook": {"label": "Blockbook (Bitcoin-like coins)", "family": "bitcoin", "adapter": "blockbook",
                  "custom": True, "default_url": "https://doge1.trezor.io",
                  "help": "A Blockbook API v2 server (your own, or a hosted one such as NOWNodes, GetBlock or "
                          "QuickNode): Dogecoin, Bitcoin Cash, Litecoin, Bitcoin… A key, if saved, is sent in the "
                          "api-key header; services that put the key in the URL take it in the server URL."},
    "blockchair": {"label": "Blockchair (Bitcoin-like coins)", "family": "bitcoin", "adapter": "blockchair",
                   "custom": True, "default_url": "https://api.blockchair.com",
                   "help": "Blockchair's API (or a compatible one): Dogecoin, Bitcoin Cash, Litecoin, Bitcoin, Dash. "
                           "Works without a key; a key, if saved, is sent as ?key=."},
    "horizon": {"label": "Stellar Horizon", "family": "stellar", "adapter": "stellar", "custom": True,
                "default_url": "https://horizon.stellar.org", "help": "The public Horizon server or any other."},
    "solana": {"label": "Solana RPC", "family": "solana", "adapter": "solana", "custom": False, "default_url": ""},
    "trongrid": {"label": "TronGrid", "family": "tron", "adapter": "tron", "custom": False, "default_url": ""},
    "ark": {"label": "ARK/Solar API", "family": "solar", "adapter": "solar", "custom": False, "default_url": ""},
}

ADAPTER_FAMILY = {"evm": "evm", "alchemy": "evm", "bitcoin": "bitcoin", "blockbook": "bitcoin", "blockchair": "bitcoin", "stellar": "stellar",
                  "cosmos": "cosmos",
                  "solana": "solana", "tron": "tron", "solar": "solar"}

# Built-in providers. Their key names are the historical secret names.
BUILTIN: List[Dict[str, Any]] = [
    {"id": "etherscan", "name": "Etherscan", "type": "etherscan", "base_url": "https://api.etherscan.io/v2/api",
     "needs_key": True, "chainid_param": True, "link": "https://etherscan.io/myapikey",
     "hint": "Optional. The most complete history (internal transfers on every chain, failed transactions) for "
             "Ethereum, Polygon, Arbitrum and Linea: used there automatically once its key is saved. Free: 3 calls/s, "
             "100,000/day; other chains need a paid plan."},
    {"id": "alchemy", "name": "Alchemy", "type": "alchemy", "base_url": "https://{network}.g.alchemy.com/v2",
     "needs_key": True, "link": "https://dashboard.alchemy.com/signup",
     "hint": "Recommended: one free key reads every EVM chain (Ethereum, Polygon, Arbitrum, Optimism, Base, "
             "Avalanche, Linea, BNB Smart Chain, Monad, Arc, Ronin) and Solana. Sign up with e-mail or Google and "
             "enable each chain on your Alchemy app."},
    {"id": "helius", "name": "Solana (Helius)", "type": "solana", "base_url": "https://mainnet.helius-rpc.com",
     "needs_key": False, "link": "https://dashboard.helius.dev/",
     "hint": "Optional. Free plan: 10 calls/s, monthly credits. Without a Helius key Solana is read through "
             "your Alchemy key, or the slow public Solana endpoint if you have neither."},
    {"id": "trongrid", "name": "Tron (TronGrid)", "type": "trongrid", "base_url": "https://api.trongrid.io",
     "needs_key": False, "link": "https://www.trongrid.io/",
     "hint": "Free key: about 15 calls/s, 100,000/day. Without a key TronGrid may slow down or refuse calls."},
    {"id": "esplora", "name": "mempool.space (Bitcoin)", "type": "esplora", "base_url": "https://mempool.space/api",
     "needs_key": False, "link": "", "hint": "Public, no key."},
    {"id": "litecoinspace", "name": "litecoinspace.org (Litecoin)", "type": "esplora",
     "base_url": "https://litecoinspace.org/api", "needs_key": False, "link": "", "hint": "Public, no key."},
    {"id": "blockchair", "name": "Blockchair (Dogecoin, Bitcoin Cash)", "type": "blockchair",
     "base_url": "https://api.blockchair.com", "needs_key": False, "optional_key": True,
     "link": "https://blockchair.com/api/plans",
     "hint": "Public, no key needed: about 1,440 request units a day per IP address (a history page counts 2, "
             "so a few hundred transactions a day). Enough for a few addresses; a paid key raises the limit."},
    {"id": "blockbook_doge", "name": "Trezor Blockbook (Dogecoin)", "type": "blockbook",
     "base_url": "https://doge1.trezor.io", "needs_key": False, "optional_key": True, "link": "",
     "hint": "Trezor's public server: it often refuses apps other than Trezor Suite (403). Kept as an option; "
             "Dogecoin is read through Blockchair by default."},
    {"id": "blockbook_bch", "name": "Trezor Blockbook (Bitcoin Cash)", "type": "blockbook",
     "base_url": "https://bch1.trezor.io", "needs_key": False, "optional_key": True, "link": "",
     "hint": "Trezor's public server: it often refuses apps other than Trezor Suite (403). Kept as an option; "
             "Bitcoin Cash is read through Blockchair by default."},
    {"id": "horizon", "name": "Stellar Horizon (public)", "type": "horizon", "base_url": "https://horizon.stellar.org",
     "needs_key": False, "link": "", "hint": "Public Stellar API run by the Stellar Development Foundation, no key."},
    {"id": "terra_lcd", "name": "Terra (PublicNode)", "type": "cosmos", "base_url": "https://terra-lcd.publicnode.com",
     "needs_key": False, "link": "", "hint": "Public Terra (LUNA) API, no key."},
    {"id": "terra_classic_lcd", "name": "Terra Classic (PublicNode)", "type": "cosmos",
     "base_url": "https://terra-classic-lcd.publicnode.com", "needs_key": False, "link": "",
     "hint": "Public Terra Classic (LUNC, USTC) API, no key."},
    {"id": "solar", "name": "Solar API (SXP)", "type": "ark", "base_url": "https://sxp.mainnet.sh/api",
     "needs_key": False, "link": "", "hint": "Public, no key."},
]
BUILTIN_IDS = {p["id"] for p in BUILTIN}

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
RESERVED_IDS = BUILTIN_IDS | {"solana_public", "binance_api", "binance_data", "coingecko", "coinmarketcap", "ecb",
                              "other", "solana", "rpc_url", "wallet"}


def secret_name(provider_id: str) -> str:
    return f"{provider_id}_api_key"


def custom(settings) -> List[Dict[str, Any]]:
    return [dict(p, builtin=False) for p in (settings.get("providers") or []) if isinstance(p, dict)]


def all_providers(settings) -> List[Dict[str, Any]]:
    return [dict(p, builtin=True) for p in BUILTIN] + custom(settings)


def get(settings, provider_id: str) -> Optional[Dict[str, Any]]:
    for p in all_providers(settings):
        if p["id"] == provider_id:
            return p
    return None


def hosts(provider: Dict[str, Any]) -> List[str]:
    """Hosts a provider's calls go to (for its call limits). "{network}" in the host is a wildcard."""
    url = str(provider.get("base_url") or "").replace("{network}", "network-placeholder")
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if "network-placeholder" in host:
        return ["*." + host.split(".", 1)[1]] if "." in host else []
    return [host] if host else []


def slug(name: str, taken: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:24] or "provider"
    if not base[0].isalpha():
        base = "p_" + base
    pid, n = base, 2
    while pid in taken or pid in RESERVED_IDS:
        pid = f"{base}_{n}"
        n += 1
    return pid


def clean(data: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validate a custom provider from the UI."""
    old = existing or {}
    # Text must be text and yes/no fields true/false: str() stored an object as "{'a': 1}" and
    # bool("false") is True.
    ptype = as_text(data.get("type"), "type") or str(old.get("type") or "")
    if ptype not in TYPES or not TYPES[ptype]["custom"]:
        raise ValueError("choose a provider type: " + ", ".join(k for k, t in TYPES.items() if t["custom"]))
    name = as_text(data.get("name"), "name", 60) or str(old.get("name") or "").strip()[:60]
    if not name:
        raise ValueError("give the provider a name")
    url = as_text(data.get("base_url"), "base_url") or str(old.get("base_url") or TYPES[ptype]["default_url"]).strip()
    if not url.lower().startswith(("https://", "http://")):
        raise ValueError("the base URL must start with https://")
    if ptype == "alchemy" and "{network}" not in url:
        raise ValueError("an Alchemy-compatible URL contains {network}, e.g. https://{network}.g.alchemy.com/v2")
    out = {"name": name, "type": ptype, "base_url": url.rstrip("/"),
           "needs_key": as_flag(data.get("needs_key", old.get("needs_key", ptype != "esplora")), "needs_key"),
           "hint": as_text(data["hint"], "hint", 200) if "hint" in data else str(old.get("hint") or "")[:200],
           "link": as_text(data["link"], "link", 200) if "link" in data else str(old.get("link") or "")[:200]}
    if out["link"] and not out["link"].lower().startswith(("https://", "http://")):
        raise ValueError("the link must start with https://")
    if ptype == "etherscan":
        out["chainid_param"] = as_flag(data.get("chainid_param", old.get("chainid_param", "/v2/" in url)),
                                       "chainid_param")
    return out
