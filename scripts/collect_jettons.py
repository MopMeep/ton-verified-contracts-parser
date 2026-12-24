#!/usr/bin/env python3
"""
Collect Jetton (fungible token) balances for addresses holding verified contracts.

Verified contracts from verifier.ton.org are keyed by code_hash. This script:

1. Loads the verified contracts + balance data from tvl.py / merge_balances.py
2. Identifies all matched addresses (those whose code_hash is verified)
3. For each matched address, fetches Jetton token wallets via
   GET /api/v3/jetton/wallets?owner_address=<addr>
4. Resolves token metadata (name, symbol, decimals) from the address_book/metadata
5. Outputs per-address token balances to CSV/JSON

Usage:
    python3 scripts/collect_jettons.py                    # all matched addresses
    python3 scripts/collect_jettons.py --limit 100        # first N matched addresses
    python3 scripts/collect_jettons.py --api-key <key>    # use TON Center API key

Output:
    data/jetton_balances.csv    -> one row per (address, token) pair
    data/jetton_balances.json   -> nested: address -> [tokens]
"""

from __future__ import annotations

import base64
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
TVL_JSON = DATA_DIR / "tvl.json"
CONTRACTS_JSON = DATA_DIR / "verified_contracts.json"
JETTONS_CSV = DATA_DIR / "jetton_balances.csv"
JETTONS_JSON = DATA_DIR / "jetton_balances.json"

TONCENTER_BASE = "https://toncenter.com/api/v3"
BATCH_SIZE = 100
REQUEST_TIMEOUT = 60
PAGE_DELAY_SECONDS = 0.2
MAX_RETRIES = 5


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
    headers = {"Accept": "application/json", "User-Agent": "ton-jetton-collector/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    all_accounts: list[dict[str, Any]] = []
    offset = 0

    while len(all_accounts) < limit:
        to_fetch = min(1000, limit - len(all_accounts))
        resp = request_with_retry("GET", f"{base_url}/topAccountsByBalance", headers,
                                  params={"limit": to_fetch, "offset": offset})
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
    headers = {"Accept": "application/json", "User-Agent": "ton-jetton-collector/1.0"}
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


def fetch_jetton_wallets(base_url: str, api_key: str | None, owner_address: str) -> dict[str, Any]:
    """Fetch Jetton token wallets + metadata for a given owner address.

    Returns the full response dict with keys: jetton_wallets, address_book, metadata.
    """
    headers = {"Accept": "application/json", "User-Agent": "ton-jetton-collector/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    resp = request_with_retry("GET", f"{base_url}/jetton/wallets",
                              headers, params={"owner_address": owner_address, "limit": 1000, "offset": 0})
    if resp.status_code == 401:
        print("ERROR: 401 Unauthorized — check your TON Center API key", file=sys.stderr)
        sys.exit(1)
    resp.raise_for_status()
    return resp.json()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Collect Jetton token balances for addresses holding verified contracts."
    )
    parser.add_argument("--limit", type=int, default=None,
                        help="Number of top accounts to scan (default: all from tvl).")
    parser.add_argument("--matched-limit", type=int, default=None,
                        help="Max matched addresses to fetch jettons for (for testing).")
    parser.add_argument("--api-key", type=str, default=None,
                        help="TON Center API v3 API key (optional).")
    parser.add_argument("--base-url", type=str, default=TONCENTER_BASE,
                        help="TON Center API base URL.")
    args = parser.parse_args()

    # Load verified contracts.
    if not CONTRACTS_JSON.exists():
        print(f"ERROR: {CONTRACTS_JSON} not found. Run parser.py first.", file=sys.stderr)
        sys.exit(1)
    with open(CONTRACTS_JSON) as f:
        contracts = json.load(f)
    verified_hashes: set[str] = {c.get("code_hash") for c in contracts if c.get("code_hash")}
    print(f"Loaded {len(contracts)} verified contracts ({len(verified_hashes)} unique code hashes)")

    # Load existing TVL data if available (gives us matched addresses + code hashes).
    matched_addresses: list[str] = []
    addr_to_code_hash: dict[str, str] = {}
    if TVL_JSON.exists():
        with open(TVL_JSON) as f:
            tvl = json.load(f)
        # Re-scan to get the actual matched addresses (tvl.json only has aggregates).
        scan_limit = args.limit or tvl.get("scanned_accounts", 5000)
        print(f"Re-scanning top {scan_limit} accounts to identify matched addresses...")
        accounts = fetch_top_accounts(args.base_url, args.api_key, scan_limit)
        print(f"Fetched {len(accounts)} accounts")

        addresses = [a.get("account") for a in accounts if a.get("account")]
        balance_map = {a.get("account"): int(a.get("balance", "0") or 0) for a in accounts}
        states = fetch_account_states(args.base_url, args.api_key, addresses)
        print(f"Got states for {len(states)} addresses")

        for addr in addresses:
            state = states.get(addr, {})
            if state.get("status") != "active":
                continue
            ch = state.get("code_hash")
            if not ch:
                continue
            ch_hex = b64_to_hex(ch)
            if ch_hex in verified_hashes:
                matched_addresses.append(addr)
                addr_to_code_hash[addr] = ch_hex
    else:
        print("ERROR: tvl.json not found. Run scripts/tvl.py first.", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(matched_addresses)} addresses using verified contracts")

    if args.matched_limit:
        matched_addresses = matched_addresses[: args.matched_limit]
        print(f"Limiting to first {len(matched_addresses)} matched addresses for jetton fetch")

    # Fetch Jetton wallets for each matched address.
    all_rows: list[dict[str, Any]] = []
    by_address: dict[str, list[dict[str, Any]]] = {}
    token_metadata: dict[str, dict[str, Any]] = {}  # jetton_address -> metadata

    for i, addr in enumerate(matched_addresses, 1):
        ch = addr_to_code_hash.get(addr, "")
        print(f"[{i}/{len(matched_addresses)}] Fetching jettons for {addr} ...", file=sys.stderr)
        try:
            full_data = fetch_jetton_wallets(args.base_url, args.api_key, addr)
        except Exception as exc:  # noqa: BLE001
            print(f"  ERROR fetching jettons for {addr}: {exc}", file=sys.stderr)
            time.sleep(PAGE_DELAY_SECONDS)
            continue

        wallets = full_data.get("jetton_wallets", [])
        meta = full_data.get("metadata", {}) or {}
        for jaddr, m in meta.items():
            if jaddr not in token_metadata:
                token_metadata[jaddr] = m

        tokens: list[dict[str, Any]] = []
        for w in wallets:
            jetton_addr = w.get("jetton", "")
            balance_str = w.get("balance", "0")
            try:
                balance_raw = int(balance_str)
            except (ValueError, TypeError):
                balance_raw = 0

            meta = token_metadata.get(jetton_addr, {})
            token_info = (meta.get("token_info") or [{}])[0] if isinstance(meta.get("token_info"), list) else {}
            decimals = int(token_info.get("decimals", 9)) if token_info.get("decimals") else 9

            tokens.append({
                "owner_address": addr,
                "code_hash": ch,
                "jetton_address": jetton_addr,
                "token_name": token_info.get("name", ""),
                "token_symbol": token_info.get("symbol", ""),
                "decimals": decimals,
                "balance_raw": balance_raw,
                "balance_human": balance_raw / (10 ** decimals) if decimals else balance_raw,
                "last_transaction_lt": w.get("last_transaction_lt"),
            })
            all_rows.append({
                "owner_address": addr,
                "code_hash": ch,
                "jetton_address": jetton_addr,
                "token_name": token_info.get("name", ""),
                "token_symbol": token_info.get("symbol", ""),
                "decimals": decimals,
                "balance_raw": balance_raw,
                "balance_human": round(balance_raw / (10 ** decimals), 6) if decimals else balance_raw,
                "last_transaction_lt": w.get("last_transaction_lt"),
            })

        by_address[addr] = tokens
        print(f"  -> {len(tokens)} jetton(s)", file=sys.stderr)
        time.sleep(PAGE_DELAY_SECONDS)

    # Write CSV.
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    csv_fieldnames = [
        "owner_address", "code_hash", "jetton_address", "token_name",
        "token_symbol", "decimals", "balance_raw", "balance_human",
        "last_transaction_lt",
    ]
    with open(JETTONS_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)
    print(f"\nWrote {len(all_rows)} jetton balance rows to {JETTONS_CSV}")

    # Write JSON.
    with open(JETTONS_JSON, "w") as f:
        json.dump({
            "by_address": by_address,
            "token_metadata": token_metadata,
        }, f, indent=2)
    print(f"Wrote {len(by_address)} addresses to {JETTONS_JSON}")

    # Summary.
    addresses_with_tokens = sum(1 for v in by_address.values() if v)
    total_tokens = sum(len(v) for v in by_address.values())
    print(f"Addresses with jetton tokens: {addresses_with_tokens}")
    print(f"Total (address, token) balance rows: {total_tokens}")
    print(f"Unique token contracts: {len(token_metadata)}")


if __name__ == "__main__":
    main()
