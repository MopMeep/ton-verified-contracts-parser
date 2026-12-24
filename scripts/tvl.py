#!/usr/bin/env python3
"""
TVL (Total Value Locked) enrichment for verified TON contracts.

Verified contracts from verifier.ton.org are keyed by *code hash* — not by
on-chain address — so a single code hash can be deployed at many addresses.
This script estimates how much TON is locked in verified contracts by:

1. Loading the verified contracts we pulled from verifier.ton.org.
2. Fetching the top N accounts by balance from the TON Center API v3.
3. Reading each active account's code_hash via accountStates.
4. Matching accounts whose code_hash is in our verified set.
5. Summing balances per code hash / entrypoint.

Output:
    data/tvl.json        -> per-code-hash TVL breakdown
    data/tvl.csv         -> same breakdown in CSV form
    data/tvl_summary.md  -> human-readable summary

Usage:
    python3 scripts/tvl.py                    # top 5000 accounts
    python3 scripts/tvl.py --limit 10000      # scan more accounts
    python3 scripts/tvl.py --api-key <key>    # use a TON Center API key

Notes:
    - Without an API key the TON Center public endpoint is rate-limited.
    - This only captures accounts among the top-N by balance. It is an
      estimate of TVL among large holders, not an exhaustive on-chain scan
      (which would require an archive node).
"""

from __future__ import annotations

import base64
import argparse
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONTRACTS_JSON = DATA_DIR / "verified_contracts.json"
TVL_JSON = DATA_DIR / "tvl.json"
TVL_CSV = DATA_DIR / "tvl.csv"
TVL_MD = DATA_DIR / "tvl_summary.md"

TONCENTER_BASE = "https://toncenter.com/api/v3"
BATCH_SIZE = 100  # accountStates max addresses per request
PAGE_SIZE = 1000  # topAccountsByBalance max per request
REQUEST_TIMEOUT = 60
PAGE_DELAY_SECONDS = 0.2
MAX_RETRIES = 5


def load_verified_contracts() -> list[dict[str, Any]]:
    if not CONTRACTS_JSON.exists():
        print(f"ERROR: {CONTRACTS_JSON} not found. Run parser.py first.", file=sys.stderr)
        sys.exit(1)
    with open(CONTRACTS_JSON) as f:
        return json.load(f)


def request_with_retry(method: str, url: str, headers: dict[str, str], params: Any = None, timeout: int = REQUEST_TIMEOUT) -> requests.Response:
    """HTTP request with exponential backoff on 429/5xx errors."""
    delay = 1.0
    for attempt in range(MAX_RETRIES):
        resp = requests.request(method, url, headers=headers, params=params, timeout=timeout)
        if resp.status_code in (429, 500, 502, 503, 504):
            wait = delay * (2 ** attempt)
            print(f"  {resp.status_code} on {url.split('/')[-1]} — retrying in {wait:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})", file=sys.stderr)
            time.sleep(wait)
            continue
        return resp
    return resp


def b64_to_hex(b64: str) -> str:
    """Convert a base64-encoded code hash (TON Center) to hex (verifier.ton.org)."""
    try:
        return base64.b64decode(b64).hex()
    except Exception:
        return b64


def fetch_top_accounts(base_url: str, api_key: str | None, limit: int) -> list[dict[str, Any]]:
    """Fetch top accounts by balance from TON Center API v3."""
    headers = {"Accept": "application/json", "User-Agent": "ton-verified-contracts-parser/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    all_accounts: list[dict[str, Any]] = []
    offset = 0

    while len(all_accounts) < limit:
        to_fetch = min(PAGE_SIZE, limit - len(all_accounts))
        url = f"{base_url}/topAccountsByBalance"
        params = {"limit": to_fetch, "offset": offset}
        resp = request_with_retry("GET", url, headers, params=params)
        if resp.status_code == 401:
            print("ERROR: 401 Unauthorized — check your TON Center API key", file=sys.stderr)
            sys.exit(1)
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        all_accounts.extend(batch)
        offset += len(batch)
        if len(batch) < to_fetch:
            break
        time.sleep(PAGE_DELAY_SECONDS)

    return all_accounts[:limit]


def fetch_account_states(base_url: str, api_key: str | None, addresses: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch code_hash and status for a list of addresses (batched)."""
    headers = {"Accept": "application/json", "User-Agent": "ton-verified-contracts-parser/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    results: dict[str, dict[str, Any]] = {}
    for i in range(0, len(addresses), BATCH_SIZE):
        batch = addresses[i : i + BATCH_SIZE]
        params = [("address", a) for a in batch] + [("include_boc", "false")]
        resp = request_with_retry("GET", f"{base_url}/accountStates", headers, params=params)
        if resp.status_code == 401:
            print("ERROR: 401 Unauthorized — check your TON Center API key", file=sys.stderr)
            sys.exit(1)
        resp.raise_for_status()
        data = resp.json()
        for acct in data.get("accounts", []):
            addr = acct.get("address")
            results[addr] = {
                "code_hash": acct.get("code_hash"),
                "status": acct.get("status"),
            }
        time.sleep(PAGE_DELAY_SECONDS)

    return results


def compute_tvl(
    contracts: list[dict[str, Any]],
    base_url: str,
    api_key: str | None,
    limit: int,
    verbose: bool = False,
) -> dict[str, Any]:
    """Match top accounts against verified code hashes and sum balances."""
    # Index verified contracts by code_hash.
    by_code_hash: dict[str, list[dict[str, Any]]] = {}
    verified_hashes: set[str] = set()
    for c in contracts:
        ch = c.get("code_hash")
        if ch:
            verified_hashes.add(ch)
            by_code_hash.setdefault(ch, []).append(c)

    print(f"Loaded {len(contracts)} verified contracts ({len(verified_hashes)} unique code hashes)")

    # Fetch top accounts by balance.
    print(f"Fetching top {limit} accounts by balance from {base_url}...")
    accounts = fetch_top_accounts(base_url, api_key, limit)
    print(f"Fetched {len(accounts)} accounts")

    addresses = [a.get("account") for a in accounts if a.get("account")]
    balance_map = {a.get("account"): int(a.get("balance", "0") or 0) for a in accounts}

    # Get account states.
    print(f"Fetching account states for {len(addresses)} addresses...")
    states = fetch_account_states(base_url, api_key, addresses)
    print(f"Got states for {len(states)} addresses")

    # Match verified code hashes and sum balances.
    tvl_by_hash: dict[str, dict[str, Any]] = {}
    matched_addresses = 0
    matched_balance_nano = 0

    for addr in addresses:
        state = states.get(addr, {})
        if state.get("status") != "active":
            continue
        code_hash = state.get("code_hash")
        if not code_hash:
            continue
        # TON Center returns code_hash as base64; verifier.ton.org uses hex.
        code_hash_hex = b64_to_hex(code_hash)
        if code_hash_hex not in verified_hashes:
            continue

        matched_addresses += 1
        balance_nano = balance_map.get(addr, 0)
        matched_balance_nano += balance_nano

        if verbose:
            matched_by_hash = sum(1 for a in addresses if states.get(a, {}).get("code_hash") and b64_to_hex(states[a]["code_hash"]) == code_hash_hex)
            print(f"  MATCH {addr} | {balance_nano/1e9:,.2f} TON | code_hash={code_hash_hex[:16]}... | matches_hash_count={matched_by_hash}", file=sys.stderr)

        entry = tvl_by_hash.setdefault(
            code_hash_hex,
            {
                "code_hash": code_hash_hex,
                "address_count": 0,
                "balance_nanotons": 0,
                "balance_ton": 0.0,
                "entrypoints": {},
                "languages": {},
            },
        )
        entry["address_count"] += 1
        entry["balance_nanotons"] += balance_nano
        entry["balance_ton"] = entry["balance_nanotons"] / 1e9

        # Roll up by entrypoint / language using the verified contract metadata.
        for c in by_code_hash.get(code_hash_hex, []):
            ep = c.get("entrypoint", "unknown")
            lang = (c.get("compiler") or {}).get("language", "unknown")
            entry["entrypoints"][ep] = entry["entrypoints"].get(ep, 0) + balance_nano
            entry["languages"][lang] = entry["languages"].get(lang, 0) + balance_nano

    # Sort by balance descending.
    sorted_hashes = sorted(tvl_by_hash.values(), key=lambda x: x["balance_nanotons"], reverse=True)

    return {
        "scanned_accounts": len(accounts),
        "matched_addresses": matched_addresses,
        "total_verified_contracts": len(contracts),
        "total_verified_code_hashes": len(verified_hashes),
        "matched_balance_nanotons": matched_balance_nano,
        "matched_balance_ton": matched_balance_nano / 1e9,
        "by_code_hash": sorted_hashes,
    }


def save_tvl(result: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    with open(TVL_JSON, "w") as f:
        json.dump(result, f, indent=2)
    print(f"Saved TVL data to {TVL_JSON}")

    # CSV breakdown by code hash.
    csv_rows = []
    for item in result["by_code_hash"]:
        eps = "; ".join(item["entrypoints"].keys())
        langs = "; ".join(item["languages"].keys())
        csv_rows.append({
            "code_hash": item["code_hash"],
            "address_count": item["address_count"],
            "balance_nanotons": item["balance_nanotons"],
            "balance_ton": item["balance_ton"],
            "entrypoints": eps,
            "languages": langs,
        })
    csv_fieldnames = [
        "code_hash", "address_count", "balance_nanotons", "balance_ton",
        "entrypoints", "languages",
    ]
    with open(TVL_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)
    print(f"Saved TVL breakdown to {TVL_CSV}")

    # Human-readable summary.
    lines = []
    lines.append("# TVL in Verified TON Contracts")
    lines.append("")
    lines.append(f"- Scanned top {result['scanned_accounts']} accounts by balance")
    lines.append(f"- Verified contracts: {result['total_verified_contracts']} ({result['total_verified_code_hashes']} unique code hashes)")
    lines.append(f"- Matched addresses using verified code: {result['matched_addresses']}")
    lines.append(f"- Estimated TVL (matched): {result['matched_balance_ton']:,.2f} TON")
    lines.append("")
    lines.append("## Top Verified Code Hashes by TVL")
    lines.append("")
    lines.append("| Code Hash | Addresses | TVL (TON) | Entrypoints | Languages |")
    lines.append("|-----------|-----------|-----------|-------------|-----------|")
    for item in result["by_code_hash"][:20]:
        ch = item["code_hash"]
        addr_count = item["address_count"]
        ton = item["balance_ton"]
        eps = ", ".join(list(item["entrypoints"].keys())[:2])
        langs = ", ".join(item["languages"].keys())
        lines.append(f"| `{ch}` | {addr_count} | {ton:,.2f} | {eps} | {langs} |")
    lines.append("")
    lines.append("> Note: TVL is estimated from top on-chain accounts by balance whose code hash")
    lines.append("> matches a verified contract. It is not an exhaustive on-chain scan.")

    with open(TVL_MD, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Saved summary to {TVL_MD}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Estimate TVL in verified TON contracts via TON Center API."
    )
    parser.add_argument("--limit", type=int, default=5000,
                        help="Number of top accounts by balance to scan (default 5000).")
    parser.add_argument("--api-key", type=str, default=None,
                        help="TON Center API v3 API key (optional).")
    parser.add_argument("--base-url", type=str, default=TONCENTER_BASE,
                        help="TON Center API base URL.")
    parser.add_argument("--verbose", action="store_true",
                        help="Enable verbose logging of matched addresses.")
    args = parser.parse_args()

    contracts = load_verified_contracts()
    result = compute_tvl(contracts, args.base_url, args.api_key, args.limit, verbose=args.verbose)
    save_tvl(result)

    print(f"\nEstimated TVL: {result['matched_balance_ton']:,.2f} TON across {result['matched_addresses']} addresses")


if __name__ == "__main__":
    main()
