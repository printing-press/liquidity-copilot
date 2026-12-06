#!/usr/bin/env python
"""Liquidity Copilot — a grounded agent for the Solana launchpad ecosystem.

Built for the CoinGecko x Superteam Long Tail hackathon, AI Agents track.
The agent does real work on live market and onchain data (research,
monitoring, decisions, actions) and every number it reports is traceable
to a CoinGecko onchain snapshot — nothing is invented.

Commands:
  brief   Publish-ready daily briefing (markdown). Every claim cites pool id,
          snapshot time and a Solscan link.
  ask     Grounded Q&A over the snapshot database.
  watch   Poll the CoinGecko megafilter for fresh Solana pools and emit alert
          events (stdout JSON; hook up any notifier — X, Telegram, webhook).
  scan    One monitoring pass: threshold crossings, movers, new arrivals.

Data: CoinGecko Pro API /onchain/pools/megafilter (networks=solana),
crawled in age bands by fetcher.py into SQLite (pool_id, snapshot_at, ...).
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import urllib.parse
import urllib.request

API = "https://pro-api.coingecko.com/api/v3/onchain/pools/megafilter"
SURVIVE_USD = 10_000


def solscan(pool_id: str) -> str:
    addr = pool_id.replace("solana_", "", 1)
    return f"https://solscan.io/account/{addr}"


def usd(x) -> str:
    return f"${x:,.0f}"


def db_connect(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        sys.exit(f"no database at {path}; run fetcher.py first")
    return sqlite3.connect(path)


def latest_snapshot(con) -> str:
    return con.execute("SELECT MAX(snapshot_at) FROM pools").fetchone()[0]


# ---------------------------------------------------------------- monitoring

def threshold_crossings(con, last_at: str, prev_at: str):
    """Pools whose alive status (liquidity >= threshold) changed between the
    two most recent snapshots. Every row cites both snapshots."""
    return con.execute(
        """
        WITH cur AS (SELECT pool_id, dex, name, reserve_usd, volume_h24_usd
                     FROM pools WHERE snapshot_at = ?),
        prev AS (SELECT pool_id, reserve_usd FROM pools WHERE snapshot_at = ?)
        SELECT cur.pool_id, cur.dex, cur.name, cur.reserve_usd, prev.reserve_usd,
               cur.volume_h24_usd
        FROM cur JOIN prev USING (pool_id)
        WHERE (cur.reserve_usd >= ?) <> (prev.reserve_usd >= ?)
        ORDER BY ABS(cur.reserve_usd - prev.reserve_usd) DESC
        """,
        (last_at, prev_at, SURVIVE_USD, SURVIVE_USD),
    ).fetchall()


def new_arrivals(con, last_at: str, limit=10):
    """Pools first seen in the latest snapshot, biggest launch liquidity first."""
    return con.execute(
        """
        SELECT p.pool_id, p.dex, p.name, p.reserve_usd, p.volume_h24_usd, p.created_at
        FROM pools p
        WHERE p.snapshot_at = ?
          AND p.pool_id NOT IN (SELECT pool_id FROM pools WHERE snapshot_at < ?)
        ORDER BY p.reserve_usd DESC LIMIT ?
        """,
        (last_at, last_at, limit),
    ).fetchall()


def movers(con, last_at: str, prev_at: str, min_abs=5_000, limit=10):
    """Biggest absolute liquidity swings between the last two snapshots."""
    return con.execute(
        """
        WITH cur AS (SELECT pool_id, dex, name, reserve_usd AS r FROM pools WHERE snapshot_at = ?),
        prev AS (SELECT pool_id, reserve_usd AS r0 FROM pools WHERE snapshot_at = ?)
        SELECT cur.pool_id, cur.dex, cur.name, cur.r, prev.r0, cur.r - prev.r0 AS d
        FROM cur JOIN prev USING (pool_id)
        WHERE ABS(cur.r - prev.r0) >= ?
        ORDER BY ABS(d) DESC LIMIT ?
        """,
        (last_at, prev_at, min_abs, limit),
    ).fetchall()


# ------------------------------------------------------------------ research

def survival_stats(con):
    rows = con.execute(
        """
        WITH last_obs AS (SELECT pool_id, MAX(snapshot_at) AS la FROM pools GROUP BY pool_id),
        first_obs AS (SELECT pool_id, MIN(snapshot_at) AS fa, MIN(created_at) AS ca FROM pools GROUP BY pool_id),
        last AS (SELECT p.pool_id, p.dex, p.reserve_usd FROM pools p
                 JOIN last_obs lo ON lo.pool_id = p.pool_id AND p.snapshot_at = lo.la)
        SELECT f.pool_id, last.dex, (julianday(f.ca) - julianday(last_obs.la)) AS age_days, last.reserve_usd
        FROM first_obs f
        JOIN last_obs USING (pool_id)
        JOIN last USING (pool_id)
        """
    ).fetchall()
    by_dex = {}
    for _, dex, age, res in rows:
        d = by_dex.setdefault(dex, {"n": 0, "alive": 0})
        d["n"] += 1
        if (res or 0) >= SURVIVE_USD:
            d["alive"] += 1
    return by_dex


def notable_survivors(con, last_at: str, limit=8):
    return con.execute(
        """
        SELECT p.pool_id, p.dex, p.name, p.reserve_usd, p.volume_h24_usd, p.created_at
        FROM pools p
        WHERE p.snapshot_at = ? AND p.reserve_usd >= ?
          AND (julianday(?) - julianday(p.created_at)) BETWEEN 7 AND 30
        ORDER BY p.reserve_usd DESC LIMIT ?
        """,
        (last_at, SURVIVE_USD, last_at, limit),
    ).fetchall()


# ------------------------------------------------------------------ briefing

def brief(con, out_path=None):
    snaps = [r[0] for r in con.execute("SELECT DISTINCT snapshot_at FROM pools ORDER BY snapshot_at")]
    last_at, prev_at = snaps[-1], snaps[-2] if len(snaps) > 1 else snaps[-1]
    L = []
    L.append(f"# Solana Launchpad Briefing — snapshot {last_at[:16]}Z")
    L.append("")
    L.append(f"Grounded on CoinGecko onchain snapshots `{prev_at[:16]}Z → {last_at[:16]}Z`. "
             f"Survival threshold: liquidity ≥ {usd(SURVIVE_USD)}.")
    L.append("")
    cross = threshold_crossings(con, last_at, prev_at)
    gained = [r for r in cross if r[3] >= SURVIVE_USD]
    lost = [r for r in cross if r[3] < SURVIVE_USD]
    L.append(f"## Threshold crossings — {len(gained)} gained / {len(lost)} lost ≥ {usd(SURVIVE_USD)}")
    for pid, dex, name, r_now, r_prev, vol in gained[:5]:
        L.append(f"- ⬆ **{name or pid}** ({dex}): {usd(r_prev)} → {usd(r_now)} · 24h vol {usd(vol)} · [{pid}]({solscan(pid)})")
    for pid, dex, name, r_now, r_prev, vol in lost[:5]:
        L.append(f"- ⬇ **{name or pid}** ({dex}): {usd(r_prev)} → {usd(r_now)} · [{pid}]({solscan(pid)})")
    L.append("")
    arrivals = new_arrivals(con, last_at)
    L.append(f"## New arrivals in this snapshot — {len(arrivals)} tracked (top by launch liquidity)")
    for pid, dex, name, res, vol, created in arrivals[:5]:
        L.append(f"- 🆕 **{name or pid}** ({dex}): launch liquidity {usd(res)} · 24h vol {usd(vol)} · [{pid}]({solscan(pid)})")
    L.append("")
    mv = movers(con, last_at, prev_at)
    L.append(f"## Biggest movers (|Δliquidity| ≥ {usd(5_000)})")
    for pid, dex, name, r_now, r_prev, d in mv[:5]:
        arrow = "📈" if d > 0 else "📉"
        L.append(f"- {arrow} **{name or pid}** ({dex}): {usd(r_prev)} → {usd(r_now)} ({d:+,.0f}) · [{pid}]({solscan(pid)})")
    L.append("")
    surv = notable_survivors(con, last_at)
    L.append(f"## Notable survivors (7–30 days old, still ≥ {usd(SURVIVE_USD)})")
    for pid, dex, name, res, vol, created in surv[:5]:
        L.append(f"- 🏆 **{name or pid}** ({dex}, launched {created[:10]}): liquidity {usd(res)} · 24h vol {usd(vol)} · [{pid}]({solscan(pid)})")
    L.append("")
    L.append("---")
    L.append("*Source: CoinGecko Pro API `/onchain/pools/megafilter` (networks=solana), stored as immutable snapshots. "
             "Every figure above comes from a snapshot row; pool ids link to Solscan for onchain verification.*")
    text = "\n".join(L)
    if out_path:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"wrote {out_path} ({len(text)} chars)")
    else:
        print(text)


# ---------------------------------------------------------------------- ask

INTENTS = {
    "survival": ("survival", "survive", "alive"),
    "best": ("best", "top launchpad", "highest"),
    "worst": ("worst", "lowest"),
    "survivors": ("survivors", "survivor", "still alive"),
    "new": ("new", "fresh", "arrivals"),
}


def ask(con, question: str):
    q = question.lower()
    stats = survival_stats(con)
    ranked = sorted(((v["alive"] / v["n"], k, v) for k, v in stats.items() if v["n"] >= 10), reverse=True)
    if any(k in q for k in INTENTS["best"]):
        rate, dex, v = ranked[0]
        return (f"Best launchpad by survival (≥{usd(SURVIVE_USD)} liquidity): **{dex}** — "
                f"{v['alive']} of {v['n']} pools ({rate:.1%}). Source: CoinGecko snapshots in this db.")
    if any(k in q for k in INTENTS["worst"]):
        rate, dex, v = ranked[-1]
        return (f"Worst: **{dex}** — {v['alive']} of {v['n']} pools ({rate:.1%}). "
                "Note: pump.fun understates outcomes — successful curves graduate to pumpswap.")
    if any(k in q for k in INTENTS["survivors"]):
        last_at = latest_snapshot(con)
        rows = notable_survivors(con, last_at)
        head = ", ".join(f"{r[2] or r[0]} ({usd(r[3])})" for r in rows[:3])
        return f"Notable survivors (7–30d, ≥{usd(SURVIVE_USD)}): {head} … ({len(rows)} total)"
    if any(k in q for k in INTENTS["new"]):
        last_at = latest_snapshot(con)
        rows = new_arrivals(con, last_at, 5)
        head = ", ".join(f"{r[2] or r[0]} ({usd(r[3])})" for r in rows)
        return f"New arrivals in snapshot {last_at[:16]}Z: {head}"
    # default: overall survival
    tot_n = sum(v["n"] for v in stats.values())
    tot_a = sum(v["alive"] for v in stats.values())
    return (f"Overall: {tot_a} of {tot_n} tracked pools hold ≥{usd(SURVIVE_USD)} "
            f"({tot_a / tot_n:.1%}). Ask about: best/worst launchpad, survivors, new arrivals.")


# -------------------------------------------------------------------- watch

def watch(api_key: str, min_reserve=25_000, once=True, interval_min=15):
    """Poll the megafilter for pools created in the last 2 hours; emit an alert
    event for each pool whose launch liquidity clears min_reserve. Feed these
    events to any notifier (X post, Telegram, webhook) — see notify/."""
    seen = set()
    while True:
        params = urllib.parse.urlencode({
            "networks": "solana", "pool_created_hour_min": 0, "pool_created_hour_max": 2,
            "sort": "pool_created_at_desc", "include": "dex", "page": 1,
        })
        req = urllib.request.Request(f"{API}?{params}", headers={"x-cg-pro-api-key": api_key})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        events = []
        for row in data.get("data", []):
            a = row["attributes"]
            pid = row["id"]
            if pid in seen:
                continue
            seen.add(pid)
            res = float(a.get("reserve_in_usd") or 0)
            if res >= min_reserve:
                dex = row.get("relationships", {}).get("dex", {}).get("data", {}).get("id", "?")
                events.append({
                    "event": "new_pool",
                    "pool_id": pid, "dex": dex, "name": a.get("name"),
                    "reserve_usd": res, "fdv_usd": a.get("fdv_usd"),
                    "created_at": a.get("pool_created_at"),
                    "link": solscan(pid),
                })
        for e in events:
            print(json.dumps(e, ensure_ascii=False))
        if once:
            break
        dt.time.sleep(interval_min * 60)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default="data.db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("brief"); b.add_argument("--out", default=None)
    a = sub.add_parser("ask"); a.add_argument("question")
    sub.add_parser("scan")
    w = sub.add_parser("watch")
    w.add_argument("--key", default=os.environ.get("CG_API_KEY", ""))
    w.add_argument("--min-reserve", type=float, default=25_000)
    w.add_argument("--loop", action="store_true")
    args = ap.parse_args()

    if args.cmd == "watch":
        watch(args.key, args.min_reserve, once=not args.loop)
        return
    con = db_connect(args.db)
    if args.cmd == "brief":
        brief(con, args.out)
    elif args.cmd == "ask":
        print(ask(con, args.question))
    elif args.cmd == "scan":
        snaps = [r[0] for r in con.execute("SELECT DISTINCT snapshot_at FROM pools ORDER BY snapshot_at")]
        last_at, prev_at = snaps[-1], snaps[-2]
        print(f"snapshot {prev_at[:16]} -> {last_at[:16]}")
        for pid, dex, name, r_now, r_prev, vol in threshold_crossings(con, last_at, prev_at)[:10]:
            mark = "UP" if r_now >= SURVIVE_USD else "DOWN"
            print(f"  {mark:4} {name or pid} ({dex}): {usd(r_prev)} -> {usd(r_now)}  {solscan(pid)}")


if __name__ == "__main__":
    main()
