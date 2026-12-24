#!/usr/bin/env python3
"""
SQLite-backed TON Verified Contracts collector.

Stores everything in a local SQLite database so progress is never lost
and data can be exported to CSV/JSON in any format on demand.

Tables:
  contracts        - all verified contracts from verifier.ton.org API
  statistics       - aggregate stats by language/version
  history          - verification history timeline
  scanned_accounts - top accounts scanned by balance
  account_states   - code_hash + status for scanned accounts
  matched_addresses- addresses whose code_hash is verified
  jetton_balances  - per-address Jetton token balances with metadata
  collection_progress - resume state (what's been collected)

Usage:
    python3 scripts/db_collect.py --full          # collect everything
    python3 scripts/db_collect.py --contracts     # just verified contracts
    python3 scripts/db_collect.py --balances      # TVL balance scan
    python3 scripts/db_collect.py --jettons       # collect Jetton tokens
    python3 scripts/db_collect.py --export        # export to CSV/JSON
    python3 scripts/db_collect.py --resume        # resume interrupted collection

All collection is resumable — collection_progress tracks completion per stage.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
import json as _json
from pathlib import Path
from typing import Any

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "ton_verified.db"
CONTRACTS_JSON = DATA_DIR / "verified_contracts.json"
STATISTICS_JSON = DATA_DIR / "statistics.json"

TONCENTER_BASE = "https://toncenter.com/api/v3"
VERIFIER_BASE = "https://verifier.ton.org"
PAGE_LIMIT = 100
BATCH_SIZE = 100
REQUEST_TIMEOUT = 60
PAGE_DELAY_SECONDS = 0.2
MAX_RETRIES = 5


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_conn() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS collection_progress (
            stage TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending',
            total INTEGER DEFAULT 0,
            done INTEGER DEFAULT 0,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS statistics (
            total INTEGER,
            language TEXT,
            language_total INTEGER,
            version TEXT,
            version_total INTEGER,
            collected_at TEXT
        );

        CREATE TABLE IF NOT EXISTS history (
            timestamp INTEGER,
            compiler TEXT,
            version TEXT,
            collected_at TEXT
        );

        CREATE TABLE IF NOT EXISTS contracts (
            code_hash TEXT PRIMARY KEY,
            source_bundle_hash TEXT,
            verified_at INTEGER,
            storage_revision TEXT,
            entrypoint TEXT,
            compiler_language TEXT,
            compiler_version TEXT,
            compiler_params TEXT,
            file_count INTEGER,
            has_tolk_abi INTEGER,
            abi_name TEXT,
            balance_ton REAL DEFAULT 0,
            balance_nanotons TEXT DEFAULT '0',
            matched_addresses INTEGER DEFAULT 0,
            has_balance INTEGER DEFAULT 0,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS scanned_accounts (
            address TEXT PRIMARY KEY,
            balance_nanotons TEXT,
            scanned_at TEXT
        );

        CREATE TABLE IF NOT EXISTS account_states (
            address TEXT PRIMARY KEY,
            code_hash TEXT,
            status TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS matched_addresses (
            address TEXT PRIMARY KEY,
            code_hash TEXT,
            balance_nanotons TEXT,
            collected_at TEXT
        );

        CREATE TABLE IF NOT EXISTS jetton_metadata (
            jetton_address TEXT PRIMARY KEY,
            name TEXT,
            symbol TEXT,
            decimals INTEGER,
            raw_metadata TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS jetton_balances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_address TEXT,
            code_hash TEXT,
            jetton_address TEXT,
            token_name TEXT,
            token_symbol TEXT,
            decimals INTEGER,
            balance_raw TEXT,
            balance_human REAL,
            last_transaction_lt TEXT,
            collected_at TEXT,
            FOREIGN KEY (owner_address) REFERENCES matched_addresses(address),
            FOREIGN KEY (jetton_address) REFERENCES jetton_metadata(jetton_address)
        );

        CREATE INDEX IF NOT EXISTS idx_jetton_balances_owner ON jetton_balances(owner_address);
        CREATE INDEX IF NOT EXISTS idx_jetton_balances_jetton ON jetton_balances(jetton_address);
        CREATE INDEX IF NOT EXISTS idx_contracts_balance ON contracts(balance_ton DESC);
        """
    )
    conn.commit()


def upsert_progress(conn: sqlite3.Connection, stage: str, status: str, total: int = 0, done: int = 0) -> None:
    conn.execute(
        """
        INSERT INTO collection_progress (stage, status, total, done, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(stage) DO UPDATE SET
            status=excluded.status, total=excluded.total, done=excluded.done, updated_at=excluded.updated_at
        """,
        (stage, status, total, done, iso_now()),
    )
    conn.commit()


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def request_with_retry(method: str, url: str, headers: dict[str, str], params: Any = None, timeout: int = REQUEST_TIMEOUT) -> requests.Response:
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


def fetch_json(path: str, base: str = VERIFIER_BASE, params: dict[str, Any] | None = None) -> Any:
    url = f"{base}{path}"
    headers = {"User-Agent": "ton-verified-collector/1.0", "Accept": "application/json"}
    delay = 1.0
    for attempt in range(MAX_RETRIES):
        resp = request_with_retry("GET", url, headers, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        text = resp.text.strip()
        if not text:
            print(f"  Empty response from {url} — retrying in {delay:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})", file=sys.stderr)
            time.sleep(delay)
            delay *= 2
            continue
        try:
            return _json.loads(text)
        except _json.JSONDecodeError as exc:
            print(f"  Invalid JSON from {url} ({exc}) — retrying in {delay:.1f}s (attempt {attempt + 1}/{MAX_RETRIES})", file=sys.stderr)
            print(f"  Body start: {text[:200]!r}", file=sys.stderr)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(f"Invalid/empty response from {url} after {MAX_RETRIES} retries")


# ---------------------------------------------------------------------------
# Stage 1: Verified contracts
# ---------------------------------------------------------------------------

def collect_contracts(conn: sqlite3.Connection, limit: int | None = None, resume: bool = True) -> list[dict[str, Any]]:
    c = conn.cursor()
    # Check if already complete
    row = c.execute("SELECT status, done FROM collection_progress WHERE stage='contracts'").fetchone()
    if resume and row and row[0] == 'complete':
        print(f"Contracts already collected ({row[1]}). Use --force to re-collect.")
        return list(c.execute("SELECT * FROM contracts").fetchall())  # placeholder
    all_contracts: list[dict[str, Any]] = []
    offset = 0
    fetched = 0

    if resume:
        row = c.execute("SELECT done FROM collection_progress WHERE stage='contracts'").fetchone()
        if row and row[0]:
            offset = row[0]
            fetched = row[0]
            # Load existing
            existing = c.execute("SELECT code_hash FROM contracts").fetchall()
            existing_hashes = {r[0] for r in existing}
            print(f"Resuming contracts from offset {offset} (already have {len(existing_hashes)})")

    while True:
        if limit is not None and fetched >= limit:
            break
        page_size = PAGE_LIMIT
        if limit is not None:
            page_size = min(PAGE_LIMIT, limit - fetched)
        print(f"Fetching contracts offset={offset} (fetched: {fetched})...")
        page = fetch_json("/api/v1/last_verified", params={"limit": page_size, "offset": offset})
        items = page.get("items", [])
        total = page.get("total", 0)
        if not items:
            break
        all_contracts.extend(items)
        fetched += len(items)
        offset += len(items)
        upsert_progress(conn, "contracts", "in_progress", total, fetched)
        if len(items) < PAGE_LIMIT:
            break
        if limit is not None and fetched >= limit:
            break
        time.sleep(PAGE_DELAY_SECONDS)

    if limit is not None:
        all_contracts = all_contracts[:limit]

    # Store in DB
    now = iso_now()
    rows = []
    for item in all_contracts:
        compiler = item.get("compiler", {}) or {}
        params = compiler.get("params", {}) or {}
        rows.append((
            item.get("code_hash"),
            item.get("source_bundle_hash"),
            item.get("verified_at"),
            item.get("storage_revision"),
            item.get("entrypoint"),
            compiler.get("language"),
            compiler.get("version"),
            json.dumps(params, sort_keys=True) if params else "",
            item.get("file_count"),
            1 if item.get("has_tolk_abi") else 0,
            item.get("abi_name"),
            0, 0, 0, 0, now,
        ))
    c.executemany(
        """
        INSERT OR REPLACE INTO contracts
        (code_hash, source_bundle_hash, verified_at, storage_revision, entrypoint,
         compiler_language, compiler_version, compiler_params, file_count,
         has_tolk_abi, abi_name, balance_ton, balance_nanotons, matched_addresses, has_balance, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    upsert_progress(conn, "contracts", "complete", len(all_contracts), len(all_contracts))
    conn.commit()
    print(f"Stored {len(all_contracts)} contracts in DB")
    return all_contracts


# ---------------------------------------------------------------------------
# Stage 2: Statistics
# ---------------------------------------------------------------------------

def collect_statistics(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    row = c.execute("SELECT status FROM collection_progress WHERE stage='statistics'").fetchone()
    if row and row[0] == 'complete':
        print("Statistics already collected.")
        return
    stats = fetch_json("/api/v1/statistics")
    now = iso_now()
    c.execute("DELETE FROM statistics")
    c.execute("INSERT INTO statistics (total, language, language_total, version, version_total, collected_at) VALUES (?, ?, ?, ?, ?, ?)",
              (stats.get("total"), "TOTAL", stats.get("total"), "", "", now))
    for lang in stats.get("languages", []):
        c.execute("INSERT INTO statistics (total, language, language_total, version, version_total, collected_at) VALUES (?, ?, ?, ?, ?, ?)",
                  (stats.get("total"), lang.get("language"), lang.get("total"), "", "", now))
        for ver in lang.get("versions", []):
            c.execute("INSERT INTO statistics (total, language, language_total, version, version_total, collected_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (stats.get("total"), lang.get("language"), lang.get("total"), ver.get("version"), ver.get("total"), now))
    upsert_progress(conn, "statistics", "complete", stats.get("total", 0), stats.get("total", 0))
    conn.commit()
    print(f"Stored statistics: total={stats.get('total')}, languages={len(stats.get('languages', []))}")


# ---------------------------------------------------------------------------
# Stage 3: History
# ---------------------------------------------------------------------------

def collect_history(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    row = c.execute("SELECT status, done FROM collection_progress WHERE stage='history'").fetchone()
    if row and row[0] == 'complete':
        print(f"History already collected ({row[1]} items).")
        return
    history = fetch_json("/api/v1/statistics/history")
    items = history.get("items", []) if isinstance(history, dict) else history
    now = iso_now()
    c.execute("DELETE FROM history")
    rows = [(it.get("timestamp"), it.get("compiler"), it.get("version"), now) for it in items]
    c.executemany("INSERT INTO history (timestamp, compiler, version, collected_at) VALUES (?, ?, ?, ?)", rows)
    upsert_progress(conn, "history", "complete", len(items), len(items))
    conn.commit()
    print(f"Stored {len(items)} history records")


# ---------------------------------------------------------------------------
# Stage 4: TVL balance scan
# ---------------------------------------------------------------------------

def b64_to_hex(b64: str) -> str:
    try:
        return base64.b64decode(b64).hex()
    except Exception:
        return b64


def collect_balances(conn: sqlite3.Connection, limit: int = 5000, api_key: str | None = None) -> None:
    c = conn.cursor()
    row = c.execute("SELECT status, done FROM collection_progress WHERE stage='balances'").fetchone()
    if row and row[0] == 'complete':
        print(f"Balances already collected ({row[1]} matched).")
        return

    headers = {"Accept": "application/json", "User-Agent": "ton-verified-collector/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    # Load verified code hashes
    verified_hashes = {r[0] for r in c.execute("SELECT code_hash FROM contracts").fetchall()}
    print(f"Loaded {len(verified_hashes)} verified code hashes")

    # Fetch top accounts
    all_accounts = []
    offset = 0
    while len(all_accounts) < limit:
        to_fetch = min(1000, limit - len(all_accounts))
        resp = request_with_retry("GET", f"{TONCENTER_BASE}/topAccountsByBalance", headers,
                                  params={"limit": to_fetch, "offset": offset})
        if resp.status_code == 401:
            print("ERROR: 401 Unauthorized", file=sys.stderr)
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
    print(f"Fetched {len(all_accounts)} top accounts")

    # Store scanned accounts
    now = iso_now()
    c.execute("DELETE FROM scanned_accounts")
    c.execute("DELETE FROM account_states")
    c.execute("DELETE FROM matched_addresses")
    c.executemany("INSERT OR REPLACE INTO scanned_accounts (address, balance_nanotons, scanned_at) VALUES (?, ?, ?)",
                  [(a.get("account"), int(a.get("balance", "0") or 0), now) for a in all_accounts])

    balance_map = {a.get("account"): int(a.get("balance", "0") or 0) for a in all_accounts}
    addresses = [a.get("account") for a in all_accounts if a.get("account")]

    # Fetch states in batches
    states = {}
    for i in range(0, len(addresses), BATCH_SIZE):
        batch = addresses[i:i + BATCH_SIZE]
        params = [("address", a) for a in batch] + [("include_boc", "false")]
        resp = request_with_retry("GET", f"{TONCENTER_BASE}/accountStates", headers, params=params)
        if resp.status_code == 401:
            print("ERROR: 401 Unauthorized", file=sys.stderr)
            sys.exit(1)
        resp.raise_for_status()
        for acct in resp.json().get("accounts", []):
            addr = acct.get("address")
            states[addr] = {"code_hash": acct.get("code_hash"), "status": acct.get("status")}
        c.executemany("INSERT OR REPLACE INTO account_states (address, code_hash, status, updated_at) VALUES (?, ?, ?, ?)",
                      [(addr, s.get("code_hash"), s.get("status"), now) for addr, s in states.items()])
        time.sleep(PAGE_DELAY_SECONDS)

    # Match verified code hashes
    matched = 0
    matched_balance = 0
    by_hash: dict[str, dict[str, Any]] = {}
    for addr in addresses:
        state = states.get(addr, {})
        if state.get("status") != "active":
            continue
        ch = state.get("code_hash")
        if not ch:
            continue
        ch_hex = b64_to_hex(ch)
        if ch_hex not in verified_hashes:
            continue
        matched += 1
        bal = balance_map.get(addr, 0)
        matched_balance += bal
        e = by_hash.setdefault(ch_hex, {"code_hash": ch_hex, "address_count": 0, "balance_nanotons": 0})
        e["address_count"] += 1
        e["balance_nanotons"] += bal

    # Update contracts with balance
    upd_rows = []
    for ch, e in by_hash.items():
        upd_rows.append((e["balance_nanotons"] / 1e9, str(e["balance_nanotons"]), e["address_count"], 1, now, ch))
    c.executemany("UPDATE contracts SET balance_ton=?, balance_nanotons=?, matched_addresses=?, has_balance=?, updated_at=? WHERE code_hash=?", upd_rows)

    # Store matched addresses
    c.execute("DELETE FROM matched_addresses")
    matched_rows = []
    for addr in addresses:
        state = states.get(addr, {})
        if state.get("status") != "active":
            continue
        ch = state.get("code_hash")
        if not ch:
            continue
        ch_hex = b64_to_hex(ch)
        if ch_hex not in verified_hashes:
            continue
        matched_rows.append((addr, ch_hex, balance_map.get(addr, 0), now))
    c.executemany("INSERT OR REPLACE INTO matched_addresses (address, code_hash, balance_nanotons, collected_at) VALUES (?, ?, ?, ?)", matched_rows)

    upsert_progress(conn, "balances", "complete", len(all_accounts), matched)
    conn.commit()
    print(f"Matched {matched} addresses using verified contracts")
    print(f"Total matched balance: {matched_balance / 1e9:,.2f} TON across {len(by_hash)} code hashes")


# ---------------------------------------------------------------------------
# Stage 5: Jetton token collection
# ---------------------------------------------------------------------------

def collect_jettons(conn: sqlite3.Connection, matched_limit: int | None = None, api_key: str | None = None) -> None:
    c = conn.cursor()
    now = iso_now()
    # Get matched addresses not yet fully processed
    matched = c.execute("SELECT address, code_hash, balance_nanotons FROM matched_addresses").fetchall()
    print(f"Found {len(matched)} matched addresses in DB")

    if matched_limit:
        matched = matched[:matched_limit]
        print(f"Limiting to first {len(matched)}")

    headers = {"Accept": "application/json", "User-Agent": "ton-jetton-collector/1.0"}
    if api_key:
        headers["X-API-Key"] = api_key

    c.execute("SELECT status, done FROM collection_progress WHERE stage='jettons'")
    prow = c.fetchone()
    already_done = prow[1] if prow else 0
    total = len(matched)

    for idx, (addr, ch, bal) in enumerate(matched, 1):
        # Skip if already collected (check jetton_balances for this address)
        existing = c.execute("SELECT COUNT(*) FROM jetton_balances WHERE owner_address=?", (addr,)).fetchone()[0]
        if existing > 0:
            print(f"[{idx}/{total}] {addr} — already collected ({existing} tokens), skipping")
            continue

        print(f"[{idx}/{total}] Fetching jettons for {addr} ...", file=sys.stderr)
        try:
            resp = request_with_retry("GET", f"{TONCENTER_BASE}/jetton/wallets",
                                      headers, params={"owner_address": addr, "limit": 1000, "offset": 0})
            if resp.status_code == 401:
                print("ERROR: 401 Unauthorized", file=sys.stderr)
                sys.exit(1)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            print(f"  ERROR: {exc}", file=sys.stderr)
            time.sleep(PAGE_DELAY_SECONDS)
            continue

        wallets = data.get("jetton_wallets", [])
        meta = data.get("metadata", {}) or {}

        # Store token metadata
        meta_rows = []
        for jaddr, m in meta.items():
            ti = (m.get("token_info") or [{}])[0] if isinstance(m.get("token_info"), list) else {}
            meta_rows.append((jaddr, ti.get("name", ""), ti.get("symbol", ""),
                              int(ti.get("decimals", 9)) if ti.get("decimals") else 9,
                              json.dumps(m), now))
        if meta_rows:
            c.executemany("INSERT OR REPLACE INTO jetton_metadata (jetton_address, name, symbol, decimals, raw_metadata, updated_at) VALUES (?, ?, ?, ?, ?, ?)", meta_rows)

        # Store jetton balances
        bal_rows = []
        for w in wallets:
            jaddr = w.get("jetton", "")
            bal_raw = int(w.get("balance", "0") or 0)
            tm = token_meta_from_db(c, jaddr)
            if not tm:
                # Add placeholder metadata for jetton addresses without metadata
                c.execute("INSERT OR IGNORE INTO jetton_metadata (jetton_address, name, symbol, decimals, raw_metadata, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                          (jaddr, "", "", 9, "{}", now))
                tm = ("", "", 9)
            decimals = tm[2] if tm else 9
            name = tm[0] if tm else ""
            symbol = tm[1] if tm else ""
            bal_human = bal_raw / (10 ** decimals) if decimals else bal_raw
            bal_rows.append((addr, ch, jaddr, name, symbol, decimals, str(bal_raw), round(bal_human, 6),
                             w.get("last_transaction_lt"), now))
        if bal_rows:
            c.executemany("INSERT INTO jetton_balances (owner_address, code_hash, jetton_address, token_name, token_symbol, decimals, balance_raw, balance_human, last_transaction_lt, collected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", bal_rows)

        upsert_progress(conn, "jettons", "in_progress", total, idx)
        conn.commit()
        print(f"  -> {len(wallets)} jetton(s)", file=sys.stderr)
        time.sleep(PAGE_DELAY_SECONDS)

    upsert_progress(conn, "jettons", "complete", total, total)
    conn.commit()
    print(f"\nJetton collection complete. {total} addresses processed.")


def token_meta_from_db(c: sqlite3.Cursor, jaddr: str) -> tuple | None:
    row = c.execute("SELECT name, symbol, decimals FROM jetton_metadata WHERE jetton_address=?", (jaddr,)).fetchone()
    return row


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def export_csv(conn: sqlite3.Connection) -> None:
    c = conn.cursor()
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    # Full contracts with balances
    rows = c.execute("""
        SELECT code_hash, source_bundle_hash, verified_at, storage_revision, entrypoint,
               compiler_language, compiler_version, file_count, has_tolk_abi, abi_name,
               balance_ton, balance_nanotons, matched_addresses, has_balance
        FROM contracts ORDER BY balance_ton DESC
    """).fetchall()
    with open(DATA_DIR / "verified_contracts_with_balances.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code_hash", "source_bundle_hash", "verified_at", "storage_revision", "entrypoint",
                    "compiler_language", "compiler_version", "file_count", "has_tolk_abi", "abi_name",
                    "balance_ton", "balance_nanotons", "matched_addresses", "has_balance"])
        w.writerows(rows)
    print(f"Exported {len(rows)} contracts to verified_contracts_with_balances.csv")

    # Jetton balances
    jrows = c.execute("""
        SELECT owner_address, code_hash, jetton_address, token_name, token_symbol,
               decimals, balance_raw, balance_human, last_transaction_lt
        FROM jetton_balances ORDER BY owner_address, balance_human DESC
    """).fetchall()
    with open(DATA_DIR / "jetton_balances.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["owner_address", "code_hash", "jetton_address", "token_name", "token_symbol",
                    "decimals", "balance_raw", "balance_human", "last_transaction_lt"])
        w.writerows(jrows)
    print(f"Exported {len(jrows)} jetton rows to jetton_balances.csv")

    # TVL summary
    tvl_rows = c.execute("""
        SELECT code_hash, entrypoint, compiler_language, compiler_version,
               matched_addresses, balance_nanotons, balance_ton
        FROM contracts WHERE has_balance=1 ORDER BY balance_ton DESC
    """).fetchall()
    with open(DATA_DIR / "tvl_summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["code_hash", "entrypoint", "compiler_language", "compiler_version",
                    "matched_addresses", "balance_nanotons", "balance_ton"])
        w.writerows(tvl_rows)
    print(f"Exported {len(tvl_rows)} TVL rows to tvl_summary.csv")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite-backed TON verified contracts collector")
    parser.add_argument("--full", action="store_true", help="Run all stages")
    parser.add_argument("--contracts", action="store_true", help="Collect verified contracts")
    parser.add_argument("--statistics", action="store_true", help="Collect statistics")
    parser.add_argument("--history", action="store_true", help="Collect history")
    parser.add_argument("--balances", action="store_true", help="Collect TVL balances")
    parser.add_argument("--jettons", action="store_true", help="Collect Jetton tokens")
    parser.add_argument("--export", action="store_true", help="Export to CSV/JSON")
    parser.add_argument("--resume", action="store_true", help="Resume interrupted stages")
    parser.add_argument("--limit", type=int, default=None, help="Limit contracts/accounts")
    parser.add_argument("--matched-limit", type=int, default=None, help="Limit matched addresses for jettons")
    parser.add_argument("--api-key", type=str, default=None, help="TON Center API key")
    parser.add_argument("--force", action="store_true", help="Force re-collect even if complete")
    args = parser.parse_args()

    conn = get_conn()
    init_db(conn)

    if args.force:
        for stage in ("contracts", "statistics", "history", "balances", "jettons"):
            conn.execute("UPDATE collection_progress SET status='pending', done=0 WHERE stage=?", (stage,))
        conn.commit()

    if args.full or args.contracts:
        collect_contracts(conn, limit=args.limit, resume=args.resume)
    if args.full or args.statistics:
        collect_statistics(conn)
    if args.full or args.history:
        collect_history(conn)
    if args.full or args.balances:
        collect_balances(conn, limit=args.limit or 5000, api_key=args.api_key)
    if args.full or args.jettons:
        collect_jettons(conn, matched_limit=args.matched_limit, api_key=args.api_key)
    if args.export:
        export_csv(conn)

    if not (args.full or args.contracts or args.statistics or args.history or args.balances or args.jettons or args.export):
        parser.print_help()

    conn.close()


if __name__ == "__main__":
    main()
