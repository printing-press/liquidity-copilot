"""Solana Launchpad Survival Dashboard — data fetcher.

Pulls Solana DEX pools from the CoinGecko onchain megafilter, grouped into
age cohorts, and stores every snapshot in SQLite. Survival is measured from
snapshots: a pool launched >= N days ago that still holds real liquidity
today "survived" day N.

Usage:
    CG_API_KEY=... python fetcher.py [--hours 720] [--pages 40] [--db data.db]

The key is read from the CG_API_KEY environment variable only — never hardcode.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

import requests

BASE = "https://pro-api.coingecko.com/api/v3"
PAGE_SIZE = 20  # megafilter page size (API-defined)
REQUEST_TIMEOUT = 30
RETRY_BACKOFF = (2, 8, 30)


def get_session(api_key: str) -> requests.Session:
    s = requests.Session()
    s.headers.update({"x-cg-pro-api-key": api_key, "accept": "application/json"})
    return s


def fetch_page(sess: requests.Session, params: dict) -> list[dict]:
    """One megafilter page with retries; returns list of normalized pool rows."""
    last_err = None
    for attempt, backoff in enumerate(RETRY_BACKOFF + (None,)):
        try:
            r = sess.get(f"{BASE}/onchain/pools/megafilter", params=params, timeout=REQUEST_TIMEOUT)
            if r.status_code == 429:
                wait = backoff if backoff else 60
                print(f"  rate-limited, sleeping {wait}s", flush=True)
                time.sleep(wait)
                continue
            r.raise_for_status()
            payload = r.json()
            rows = []
            included = {f"{i['type']}:{i['id']}": i for i in payload.get("included", [])}
            for p in payload.get("data", []):
                a = p.get("attributes", {}) or {}
                rel = p.get("relationships", {}) or {}
                dex_id = (rel.get("dex", {}).get("data") or {}).get("id", "")
                net_id = (rel.get("network", {}).get("data") or {}).get("id", "")
                base = rel.get("base_token", {}).get("data", {}).get("id", "")
                rows.append({
                    "pool_id": p.get("id", ""),
                    "network": net_id,
                    "dex": dex_id,
                    "name": a.get("name", ""),
                    "base_token": base,
                    "created_at": a.get("pool_created_at", ""),
                    "reserve_usd": _f(a.get("reserve_in_usd")),
                    "fdv_usd": _f(a.get("fdv_usd")),
                    "volume_h24_usd": _f((a.get("volume_usd") or {}).get("h24")),
                    "txns_h24": _tx(a.get("transactions")),
                    "price_usd": _f(a.get("base_token_price_usd")),
                })
            return rows
        except Exception as e:  # noqa: BLE001 — network layer, report and retry
            last_err = e
            if backoff is None:
                break
            print(f"  error: {e}; retry in {backoff}s", flush=True)
            time.sleep(backoff)
    print(f"  page failed permanently: {last_err}", file=sys.stderr, flush=True)
    return []


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _tx(t):
    if not isinstance(t, dict):
        return None
    try:
        return int(t.get("h24", {}).get("buys", 0)) + int(t.get("h24", {}).get("sells", 0))
    except (TypeError, ValueError, AttributeError):
        return None


def init_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS pools (
            pool_id TEXT NOT NULL,
            snapshot_at TEXT NOT NULL,
            network TEXT, dex TEXT, name TEXT, base_token TEXT,
            created_at TEXT, reserve_usd REAL, fdv_usd REAL,
            volume_h24_usd REAL, txns_h24 INTEGER, price_usd REAL,
            PRIMARY KEY (pool_id, snapshot_at)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_pools_dex ON pools(dex, created_at)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_pools_created ON pools(created_at)")
    con.commit()
    return con


def crawl(sess, hours_max: int, pages: int, con: sqlite3.Connection, min_reserve: float) -> int:
    """Crawl pools younger than `hours_max`, oldest-page-first per age band."""
    snapshot = datetime.now(timezone.utc).isoformat(timespec="seconds")
    total = 0
    # Age bands keep result sets inside what page-sorting can reach.
    bands = [(0, 24), (24, 24 * 7), (24 * 7, 24 * 30), (24 * 30, hours_max)]
    for hmin, hmax in bands:
        if hmin > hours_max:
            break
        hmax = min(hmax, hours_max)
        band_rows = 0
        for page in range(1, pages + 1):
            params = {
                "networks": "solana",
                "pool_created_hour_min": hmin,
                "pool_created_hour_max": hmax,
                "sort": "pool_created_at_desc",
                "page": page,
                "include": "dex",
            }
            rows = fetch_page(sess, params)
            if not rows:
                break
            con.executemany(
                """INSERT OR REPLACE INTO pools VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                [[r["pool_id"], snapshot, r["network"], r["dex"], r["name"],
                  r["base_token"], r["created_at"], r["reserve_usd"], r["fdv_usd"],
                  r["volume_h24_usd"], r["txns_h24"], r["price_usd"]] for r in rows],
            )
            band_rows += len(rows)
            total += len(rows)
            print(f"  band {hmin}-{hmax}h page {page}: +{len(rows)} (band {band_rows})", flush=True)
            if len(rows) < PAGE_SIZE:
                break
            time.sleep(0.4)  # stay far below the 500 RPM Analyst limit
        con.commit()
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24 * 45, help="max pool age in hours")
    ap.add_argument("--pages", type=int, default=40, help="pages per age band")
    ap.add_argument("--db", default="data.db")
    args = ap.parse_args()

    key = os.environ.get("CG_API_KEY")
    if not key:
        print("CG_API_KEY env var is required", file=sys.stderr)
        return 2
    sess = get_session(key)
    con = init_db(args.db)
    n = crawl(sess, args.hours, args.pages, con, min_reserve=0)
    print(f"done: {n} pool rows in snapshot")
    return 0


if __name__ == "__main__":
    sys.exit(main())
