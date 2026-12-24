# TON Verified Contracts Parser

Pulls all currently verified smart contracts from the public
[TON Contract Verifier](https://verifier.ton.org) API and saves them to JSON/CSV.

## Research: Is there an API?

Yes. `verifier.ton.org` exposes an unauthenticated public REST API (implemented in
the [ton-blockchain/acton](https://github.com/ton-blockchain/acton/tree/master/apps/verifier)
verifier service — the `ton-blockchain/verifier` repo is archived/deprecated).

Key endpoints used by this parser:

| Endpoint | Returns |
|----------|---------|
| `GET /api/v1/statistics` | Aggregate counts of verified contracts grouped by language & compiler version (`total`, `languages[].total`, `versions[].total`) |
| `GET /api/v1/statistics/history` | Full verification history (`timestamp`, `compiler`, `version`) — one record per verified code hash |
| `GET /api/v1/last_verified?limit=100&offset=N` | **Contract-level records**, paginated (max 100/page, newest first). Each record: `code_hash`, `source_bundle_hash`, `verified_at`, `storage_revision`, `entrypoint`, `compiler {language, version, params}`, `file_count`, `has_tolk_abi`, `abi_name` |

No API key or authentication is required.

## What this parses

Each verified contract record includes:

- `code_hash` — on-chain code cell hash (the registry lookup key)
- `source_bundle_hash` — hash of the published source bundle
- `verified_at` — Unix timestamp of verification
- `storage_revision` — Git commit storing the source bundle
- `entrypoint` — main source file path
- `compiler` — `{ language ("func"|"tolk"|...), version, params }`
- `file_count` — number of source files in the bundle
- `has_tolk_abi`, `abi_name` — ABI metadata (Tolk contracts)

## Usage

```bash
# Install dependencies
pip install -r requirements.txt

# Pull all verified contracts (default)
python3 parser.py

# Pull statistics only
python3 parser.py --stats-only

# Pull verification history only
python3 parser.py --history-only

# Limit how many contracts to fetch (testing)
python3 parser.py --limit 200

# Resume from the last saved offset
python3 parser.py --resume
```

## SQLite Pipeline (recommended)

Everything is collected into a SQLite database (`data/ton_verified.db`) so
progress is never lost and you can export to any format on demand:

```bash
# Install dependencies
pip install -r requirements.txt

# Run the full pipeline (contracts + statistics + history + balances + jettons)
python3 scripts/db_collect.py --full --limit 5000 --api-key <your-toncenter-key>

# Or run individual stages
python3 scripts/db_collect.py --contracts
python3 scripts/db_collect.py --balances --api-key <key>
python3 scripts/db_collect.py --jettons --api-key <key>

# Resume an interrupted collection (safe to re-run)
python3 scripts/db_collect.py --resume --export

# Export everything to CSV
python3 scripts/db_collect.py --export
```

**Stages:**

| Stage | What it does | API used |
|-------|-------------|----------|
| `contracts` | Pulls all 1,715 verified contracts (paginated) | verifier.ton.org `/api/v1/last_verified` |
| `statistics` | Aggregate counts by language/compiler version | verifier.ton.org `/api/v1/statistics` |
| `history` | Full verification history timeline | verifier.ton.org `/api/v1/statistics/history` |
| `balances` | Scans top N accounts, matches verified code hashes, computes TVL | TON Center API v3 |
| `jettons` | Collects Jetton token balances for all matched addresses | TON Center API v3 `/jetton/wallets` |
| `export` | Writes CSV/JSON from the database | — |

All collection is resumable — `collection_progress` tracks completion per stage.
Re-running skips already-collected addresses.

## Legacy flat-file scripts

Older single-purpose scripts still work but are superseded by `db_collect.py`:

- `parser.py` — pulls verified contracts to `data/verified_contracts.json` + `.csv`
- `scripts/tvl.py` — TVL balance scan
- `scripts/merge_balances.py` — merges balance data into a full CSV

## Output (in `data/`)

- `ton_verified.db` — **SQLite database with all collected data** (source of truth)
- `verified_contracts.json` — full contract records (from parser.py)
- `verified_contracts.csv` — flattened contract records (from parser.py)
- `verified_contracts_with_balances.csv` — all 1,715 contracts with balances
- `jetton_balances.csv` — Jetton token balances (one row per address/token)
- `tvl_summary.csv` — TVL summary by code hash
- `statistics.json` — aggregate counts by language/version

MIT
