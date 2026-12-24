#!/usr/bin/env python3
"""
TON Verified Contracts Parser
=============================

Pulls all currently verified smart contracts from the TON Contract Verifier
(public API at https://verifier.ton.org) and saves them to JSON/CSV.

Public API (no authentication required):
  GET /api/v1/statistics          -> aggregate counts by language / compiler version
  GET /api/v1/statistics/history  -> full verification history (timestamp, compiler, version)
  GET /api/v1/last_verified?limit=100&offset=N
                                  -> contract-level records, paginated (max 100/page)

Each contract record includes:
  code_hash, source_bundle_hash, verified_at, storage_revision, entrypoint,
  compiler {language, version, params}, file_count, has_tolk_abi, abi_name

Usage:
    python3 parser.py                    # pull everything (default)
    python3 parser.py --stats-only       # pull aggregate statistics only
    python3 parser.py --history-only     # pull verification history only
    python3 parser.py --resume           # resume from last saved offset
    python3 parser.py --limit 500        # pull at most N contracts (for testing)

Output:
    data/verified_contracts.json   -> full contract records
    data/verified_contracts.csv    -> flattened contract records
    data/statistics.json           -> aggregate statistics
    data/history.json              -> verification history
    data/progress.json             -> resume state (last offset + total fetched)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

BASE_URL = "https://verifier.ton.org"
API_BASE = f"{BASE_URL}/api/v1"

# The API caps page size at 100 (see MAX_PAGE_LIMIT in the verifier source).
PAGE_LIMIT = 100
REQUEST_TIMEOUT = 60
# Small pause between pages to be polite to the public API.
PAGE_DELAY_SECONDS = 0.25

DATA_DIR = Path(__file__).resolve().parent / "data"
CONTRACTS_JSON = DATA_DIR / "verified_contracts.json"
CONTRACTS_CSV = DATA_DIR / "verified_contracts.csv"
STATISTICS_JSON = DATA_DIR / "statistics.json"
HISTORY_JSON = DATA_DIR / "history.json"
PROGRESS_FILE = DATA_DIR / "progress.json"


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_progress() -> dict[str, Any]:
    if PROGRESS_FILE.exists():
        try:
            with open(PROGRESS_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {"offset": 0, "fetched": 0, "last_run": None}


def save_progress(progress: dict[str, Any]) -> None:
    progress["last_run"] = iso_now()
    with open(PROGRESS_FILE, "w") as f:
        json.dump(progress, f, indent=2)


def fetch_json(path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{API_BASE}{path}"
    resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT,
                        headers={"User-Agent": "ton-verified-contracts-parser/1.0"})
    resp.raise_for_status()
    return resp.json()


def flatten_contract(record: dict[str, Any]) -> dict[str, Any]:
    """Flatten a contract record into a single-level dict for CSV export."""
    compiler = record.get("compiler", {}) or {}
    params = compiler.get("params", {}) or {}
    return {
        "code_hash": record.get("code_hash"),
        "source_bundle_hash": record.get("source_bundle_hash"),
        "verified_at": record.get("verified_at"),
        "verified_at_utc": (
            datetime.fromtimestamp(record["verified_at"], tz=timezone.utc).isoformat()
            if record.get("verified_at") is not None else None
        ),
        "storage_revision": record.get("storage_revision"),
        "entrypoint": record.get("entrypoint"),
        "compiler_language": compiler.get("language"),
        "compiler_version": compiler.get("version"),
        "compiler_params": json.dumps(params, sort_keys=True) if params else "",
        "file_count": record.get("file_count"),
        "has_tolk_abi": record.get("has_tolk_abi"),
        "abi_name": record.get("abi_name"),
    }


def fetch_all_contracts(limit: int | None = None, resume: bool = False) -> list[dict[str, Any]]:
    """Fetch every verified contract via paginated /api/v1/last_verified."""
    ensure_data_dir()

    all_contracts: list[dict[str, Any]] = []
    offset = 0
    fetched = 0

    if resume:
        progress = load_progress()
        offset = progress.get("offset", 0)
        fetched = progress.get("fetched", 0)
        # Load previously saved contracts so we can append.
        if CONTRACTS_JSON.exists():
            try:
                with open(CONTRACTS_JSON) as f:
                    all_contracts = json.load(f)
            except (json.JSONDecodeError, OSError):
                all_contracts = []
        print(f"Resuming from offset {offset} (already have {len(all_contracts)} contracts)")

    while True:
        if limit is not None and fetched >= limit:
            break

        # Request only as many as we still need (capped at the API max of 100).
        page_size = PAGE_LIMIT
        if limit is not None:
            remaining = limit - fetched
            page_size = min(PAGE_LIMIT, remaining)

        params: dict[str, Any] = {"limit": page_size, "offset": offset}
        print(f"Fetching contracts offset={offset} (fetched so far: {fetched})...")
        page = fetch_json("/last_verified", params=params)

        items = page.get("items", [])
        total = page.get("total", 0)

        if not items:
            print("No more items returned; done.")
            break

        all_contracts.extend(items)
        fetched += len(items)
        offset += len(items)

        # Persist progress after each page so we can resume.
        save_progress({"offset": offset, "fetched": fetched, "last_run": iso_now()})

        print(f"  -> got {len(items)} contracts (running total: {fetched}, API total: {total})")

        if len(items) < PAGE_LIMIT:
            # Last page.
            break

        if limit is not None and fetched >= limit:
            break

        time.sleep(PAGE_DELAY_SECONDS)

    # Apply hard cap if requested.
    if limit is not None:
        all_contracts = all_contracts[:limit]

    return all_contracts


def save_contracts(contracts: list[dict[str, Any]]) -> None:
    """Save contracts to JSON and CSV."""
    ensure_data_dir()

    with open(CONTRACTS_JSON, "w") as f:
        json.dump(contracts, f, indent=2)
    print(f"Saved {len(contracts)} contracts to {CONTRACTS_JSON}")

    # Flatten for CSV.
    rows = [flatten_contract(c) for c in contracts]
    fieldnames = [
        "code_hash", "source_bundle_hash", "verified_at", "verified_at_utc",
        "storage_revision", "entrypoint", "compiler_language", "compiler_version",
        "compiler_params", "file_count", "has_tolk_abi", "abi_name",
    ]
    with open(CONTRACTS_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Saved {len(rows)} contract rows to {CONTRACTS_CSV}")


def fetch_and_save_statistics() -> dict[str, Any]:
    ensure_data_dir()
    stats = fetch_json("/statistics")
    with open(STATISTICS_JSON, "w") as f:
        json.dump(stats, f, indent=2)
    total = stats.get("total", 0)
    lang_count = len(stats.get("languages", []))
    print(f"Statistics: total={total}, languages={lang_count} -> {STATISTICS_JSON}")
    return stats


def fetch_and_save_history() -> list[dict[str, Any]]:
    ensure_data_dir()
    history = fetch_json("/statistics/history")
    items = history.get("items", []) if isinstance(history, dict) else history
    with open(HISTORY_JSON, "w") as f:
        json.dump(items, f, indent=2)
    print(f"History: {len(items)} records -> {HISTORY_JSON}")
    return items


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Parse verified TON contracts from verifier.ton.org public API."
    )
    parser.add_argument("--stats-only", action="store_true",
                        help="Fetch aggregate statistics only.")
    parser.add_argument("--history-only", action="store_true",
                        help="Fetch verification history only.")
    parser.add_argument("--contracts-only", action="store_true",
                        help="Fetch contract-level records only (default).")
    parser.add_argument("--limit", type=int, default=None,
                        help="Maximum number of contracts to fetch (for testing).")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from the last saved offset.")
    parser.add_argument("--no-progress", action="store_true",
                        help="Do not save/use resume progress (full re-fetch).")
    args = parser.parse_args()

    ensure_data_dir()

    if args.stats_only:
        fetch_and_save_statistics()
        return

    if args.history_only:
        fetch_and_save_history()
        return

    # Default: fetch contracts (+ statistics for context).
    contracts = fetch_all_contracts(limit=args.limit, resume=args.resume and not args.no_progress)
    save_contracts(contracts)

    # Always grab statistics as a cross-check of the total.
    try:
        stats = fetch_and_save_statistics()
        api_total = stats.get("total", 0)
        print(f"\nCross-check: fetched {len(contracts)} contracts; API reports total={api_total}")
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not fetch statistics for cross-check: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
