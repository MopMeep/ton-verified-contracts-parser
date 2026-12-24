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

## Estimate TVL (Total Value Locked)

Verified contracts are keyed by `code_hash` (not address), so TVL is estimated by
scanning top on-chain accounts via the [TON Center API v3](https://toncenter.com)
and matching their code hashes against our verified set:

```bash
# Scan top 5000 accounts by balance
python3 scripts/tvl.py

# Scan more accounts (needs a TON Center API key for higher rate limits)
python3 scripts/tvl.py --limit 20000 --api-key <your-key>

# Merge balance data into all contracts and produce a full CSV
python3 scripts/merge_balances.py
```

## Output (in `data/`)

- `verified_contracts.json` — full contract records
- `verified_contracts.csv` — flattened records (one row per contract)
- `statistics.json` — aggregate counts by language/version
- `history.json` — verification history timeline (with `--history-only`)
- `progress.json` — resume state (last offset + count fetched)
- `tvl.json` — per-code-hash TVL breakdown (from `scripts/tvl.py`)
- `tvl.csv` — same TVL breakdown in CSV form
- `tvl_summary.md` — human-readable TVL summary
- `verified_contracts_with_balances.csv` — **all 1,715 contracts with balances** (from `scripts/merge_balances.py`)
- `verified_contracts_with_balances.json` — same, in JSON

## Data freshness

The API's `/statistics` endpoint reports the live total (e.g. 1,715 verified
contracts at time of writing). Re-run the parser periodically to refresh the
dataset; `--resume` avoids re-fetching already-pulled pages.

## License

MIT
