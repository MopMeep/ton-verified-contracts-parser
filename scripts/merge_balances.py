#!/usr/bin/env python3
"""
Merge verified contracts with balance (TVL) data and output a full CSV.

This takes every verified contract from verifier.ton.org (all 1,715) and
attaches balance data where we found it via the TON Center API scan.
Contracts whose code hash wasn't matched in the top-account scan get
balance = 0 (no large holder found among scanned accounts).

Output:
    data/verified_contracts_with_balances.csv -> full list, all contracts
    data/verified_contracts_with_balances.json -> full list, all contracts
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONTRACTS_JSON = DATA_DIR / "verified_contracts.json"
TVL_JSON = DATA_DIR / "tvl.json"
OUT_CSV = DATA_DIR / "verified_contracts_with_balances.csv"
OUT_JSON = DATA_DIR / "verified_contracts_with_balances.json"


def load_json(path: Path) -> Any:
    with open(path) as f:
        return json.load(f)


def main() -> None:
    contracts = load_json(CONTRACTS_JSON)
    tvl = load_json(TVL_JSON)

    # Build code_hash -> total balance (TON) from TVL data.
    balance_by_hash: dict[str, float] = {}
    address_count_by_hash: dict[str, int] = {}
    for item in tvl.get("by_code_hash", []):
        ch = item["code_hash"]
        balance_by_hash[ch] = item.get("balance_ton", 0.0)
        address_count_by_hash[ch] = item.get("address_count", 0)

    print(f"Loaded {len(contracts)} verified contracts")
    print(f"TVL balance data available for {len(balance_by_hash)} code hashes")

    # Attach balance to every contract.
    enriched = []
    matched = 0
    total_balance_ton = 0.0

    for c in contracts:
        ch = c.get("code_hash", "")
        balance_ton = balance_by_hash.get(ch, 0.0)
        addr_count = address_count_by_hash.get(ch, 0)
        if balance_ton > 0:
            matched += 1
            total_balance_ton += balance_ton

        compiler = c.get("compiler", {}) or {}
        params = compiler.get("params", {}) or {}
        enriched.append({
            "code_hash": ch,
            "source_bundle_hash": c.get("source_bundle_hash"),
            "verified_at": c.get("verified_at"),
            "verified_at_utc": (
                __import__("datetime").datetime.fromtimestamp(
                    c["verified_at"], tz=__import__("datetime").timezone.utc
                ).isoformat() if c.get("verified_at") is not None else None
            ),
            "storage_revision": c.get("storage_revision"),
            "entrypoint": c.get("entrypoint"),
            "compiler_language": compiler.get("language"),
            "compiler_version": compiler.get("version"),
            "compiler_params": json.dumps(params, sort_keys=True) if params else "",
            "file_count": c.get("file_count"),
            "has_tolk_abi": c.get("has_tolk_abi"),
            "abi_name": c.get("abi_name"),
            "balance_ton": balance_ton,
            "balance_nanotons": int(balance_ton * 1e9) if balance_ton else 0,
            "matched_addresses": addr_count,
            "has_balance": balance_ton > 0,
        })

    # Sort by balance descending so largest TVL first.
    enriched.sort(key=lambda x: x["balance_ton"], reverse=True)

    # Add rank.
    for i, row in enumerate(enriched, 1):
        row["rank_by_balance"] = i

    # Reorder columns: balance first, then everything else.
    fieldnames = [
        "rank_by_balance",
        "code_hash",
        "source_bundle_hash",
        "balance_ton",
        "balance_nanotons",
        "matched_addresses",
        "has_balance",
        "verified_at",
        "verified_at_utc",
        "storage_revision",
        "entrypoint",
        "compiler_language",
        "compiler_version",
        "compiler_params",
        "file_count",
        "has_tolk_abi",
        "abi_name",
    ]

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Write JSON.
    with open(OUT_JSON, "w") as f:
        json.dump(enriched, f, indent=2)
    print(f"Wrote {len(enriched)} contracts to {OUT_JSON}")

    # Write CSV.
    with open(OUT_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(enriched)
    print(f"Wrote {len(enriched)} contract rows to {OUT_CSV}")

    print(f"\nMatched with balance: {matched} contracts")
    print(f"Total matched balance: {total_balance_ton:,.2f} TON")
    print(f"Contracts without balance data: {len(enriched) - matched} (balance = 0)")


if __name__ == "__main__":
    main()
