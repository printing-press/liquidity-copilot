#!/usr/bin/env python
"""Extract a daily X post from the latest Liquidity Copilot briefing.

Part of the 'Launchpad Daily' content machine: copilot.py brief writes
briefings/<date>.md, this script distills it into one ≤270-char post.
"""
import datetime as dt
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
DASH = "printing-press.github.io/solana-launchpad-survival"


def latest_brief():
    d = os.path.join(BASE, "briefings")
    files = sorted(f for f in os.listdir(d) if f.endswith(".md"))
    if not files:
        sys.exit("no briefings; run copilot.py brief first")
    return os.path.join(d, files[-1])


def num(s):
    m = re.search(r"\$([\d,]+)", s)
    return m.group(1) if m else "?"


def build(path):
    t = open(path, encoding="utf-8").read()
    gained = lost = "?"
    m = re.search(r"(\d+) gained / (\d+) lost", t)
    if m:
        gained, lost = m.group(1), m.group(2)
    arrivals = re.findall(r"- 🆕 \*\*(.+?)\*\* \((.+?)\): launch liquidity \$([\d,]+)", t)
    surv = len(re.findall(r"- 🏆", t))
    movers = re.findall(r"- [📈📉] \*\*(.+?)\*\* \((.+?)\)", t)
    date = os.path.basename(path)[:10]
    L = []
    L.append(f"Solana launchpads {date}: {gained} pool(s) gained / {lost} lost ≥$10k liquidity vs yesterday.")
    if arrivals:
        name, dex, res = arrivals[0]
        L.append(f"Biggest new launch: {name} on {dex} (${res}).")
    if movers:
        L.append(f"{surv} pools aged 7-30d still ≥$10k.")
    L.append(f"Data: CoinGecko onchain\n{DASH}")
    post = "\n".join(L)
    if len(post) > 275 and len(L) == 4:  # drop survivor line if tight
        post = "\n".join(L[:2] + L[3:])
    return post


if __name__ == "__main__":
    p = sys.argv[1] if len(sys.argv) > 1 else latest_brief()
    post = build(p)
    print(post)
    print(f"--- {len(post)} chars", file=sys.stderr)
