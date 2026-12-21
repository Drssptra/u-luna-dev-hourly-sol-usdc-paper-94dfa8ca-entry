#!/usr/bin/env python3
"""Local backtest on the kit's dev dataset (136 hourly bars, 7 symbols).

Simulates the harness economics closely enough for parameter sanity:
decisions on bar k close fill at bar k+1 open; each side pays fee 10bps +
modelled slippage 5bps (pool impact is negligible at $2.5k clips against
multi-million-USDC depths and is ignored); positions flatten at the last
close less one side's cost. Rolling 72h windows (the final phase length)
start every 6h; bars before a window act as warm-up history. A no-warmup
mode is also reported, where the bot must observe inside the window.

Usage: python3 backtest.py <kit-dataset-dir>
"""
import gzip
import json
import math
import os
import statistics
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
COST = 0.0015  # 10bps fee + 5bps slippage, per side
CAPITAL = 10_000.0
MAX_W = 0.25


def load(dataset):
    manifest = json.load(open(os.path.join(dataset, "manifest.json")))
    scales = {s["symbol"]: s["price_scale"] for s in manifest["symbols"]}
    bars = {}
    for sym in SYMBOLS:
        rows = []
        with gzip.open(os.path.join(dataset, "bars", sym + ".ndjson.gz"), "rt") as f:
            for line in f:
                r = json.loads(line)
                d = 10 ** scales[sym]
                rows.append((r["t"], int(r["o"]) / d, int(r["c"]) / d))
        bars[sym] = rows
    return bars


class Sim:
    def __init__(self, bars, start, length):
        self.bars = bars
        self.start = start
        self.end = start + length  # exclusive index of last tradable bar + 1
        self.cash = CAPITAL
        self.pos = {}  # sym -> [qty, avg_entry_price]
        self.pending = []  # (side, sym, notional_or_None_for_all)
        self.trades = 0
        self.fees = 0.0
        self.peak = CAPITAL
        self.max_dd = 0.0

    def close(self, sym, i):
        return self.bars[sym][i][2]

    def equity(self, i):
        return self.cash + sum(q * self.close(s, i) for s, (q, _) in self.pos.items())

    def fill_pending(self, i):
        """Fill orders decided on bar i-1 at bar i open."""
        for side, sym, notional in self.pending:
            px = self.bars[sym][i][1]
            if side == "buy":
                spend = min(notional, self.cash)
                if spend < 1.0:
                    continue
                fee = spend * COST
                qty = (spend - fee) / px
                old_q, old_px = self.pos.get(sym, (0.0, 0.0))
                new_q = old_q + qty
                self.pos[sym] = [new_q, (old_q * old_px + qty * px) / new_q]
                self.cash -= spend
                self.fees += fee
                self.trades += 1
            else:
                if sym not in self.pos:
                    continue
                qty = self.pos.pop(sym)[0]
                gross = qty * px
                fee = gross * COST
                self.cash += gross - fee
                self.fees += fee
                self.trades += 1
        self.pending = []

    def finish(self):
        i = self.end - 1
        for sym in list(self.pos):
            qty = self.pos.pop(sym)[0]
            gross = qty * self.close(sym, i)
            self.cash += gross * (1 - COST)
            self.fees += gross * COST
        return self.cash - CAPITAL


def score(bars, sym, i, w6, w24):
    """Blended trailing return; needs i-24 >= 0 for the long leg."""
    c = bars[sym][i][2]
    s = 0.0
    w = 0.0
    if i >= 6:
        s += w6 * (c / bars[sym][i - 6][2] - 1)
        w += w6
    if i >= 24:
        s += w24 * (c / bars[sym][i - 24][2] - 1)
        w += w24
    return s / w if w else None


def run_strategy(bars, start, length=72, warmup=True, top_n=4, w6=0.5, w24=0.5,
                 trend_filter=True, rebalance=24, hysteresis=0.02, tranche=False,
                 stop=-0.08, trail=None):
    sim = Sim(bars, start, length)
    first_decision = start if warmup else start + 12
    next_rebalance = first_decision
    tranche_at = None
    peak_px = {}
    for i in range(start, sim.end):
        if i > start:
            sim.fill_pending(i)
        eq = sim.equity(i)
        sim.peak = max(sim.peak, eq)
        sim.max_dd = max(sim.max_dd, 1 - eq / sim.peak)
        if i >= sim.end - 1:
            break  # orders on the last bar are rejected
        # hard stop / trailing stop, checked every bar
        for sym in list(sim.pos):
            c = sim.close(sym, i)
            peak_px[sym] = max(peak_px.get(sym, c), c)
            entry = sim.pos[sym][1]
            if (stop is not None and c / entry - 1 <= stop) or \
               (trail is not None and c / peak_px[sym] - 1 <= trail):
                sim.pending.append(("sell", sym, None))
        selling = {s for side, s, _ in sim.pending if side == "sell"}
        held = [s for s in sim.pos if s not in selling]
        do_rebalance = i >= next_rebalance
        do_tranche = tranche_at is not None and i >= tranche_at
        if not (do_rebalance or do_tranche):
            continue
        scores = {s: score(bars, s, i, w6, w24) for s in SYMBOLS}
        ranked = sorted((s for s in SYMBOLS if scores[s] is not None),
                        key=lambda s: -scores[s])
        target = [s for s in ranked[:top_n]
                  if not trend_filter or scores[s] > 0]
        if do_tranche and not do_rebalance:
            tranche_at = None
            add = [s for s in target if s in held]
            budget = sim.cash
            for s in add:
                room = MAX_W * eq - sim.pos[s][0] * sim.close(s, i)
                amt = min(room, budget / max(1, len(add)))
                if amt >= 1.0:
                    sim.pending.append(("buy", s, amt))
                    budget -= amt
            continue
        next_rebalance = i + rebalance
        # rotate out held symbols that fell out of the target by a wide margin
        worst_target = min((scores[s] for s in target), default=None)
        for s in held:
            if s not in target and (worst_target is None or
                                    worst_target - scores[s] > hysteresis):
                sim.pending.append(("sell", s, None))
                selling.add(s)
        held = [s for s in sim.pos if s not in selling]
        entering = [s for s in target if s not in held]
        if selling:
            # sells fund buys only next bar; approximate by rebalancing 1 bar later
            next_rebalance = i + 1
            continue
        if entering:
            frac = 0.5 if tranche else 1.0
            per = min(MAX_W * eq * frac, sim.cash / len(entering))
            for s in entering:
                if per >= 1.0:
                    sim.pending.append(("buy", s, per))
            if tranche:
                tranche_at = i + 12
        elif not held and not target:
            next_rebalance = i + 6  # all scores negative: stay in cash, recheck
    pnl = sim.finish()
    return pnl, sim.trades, sim.fees, sim.max_dd


def run_variant(bars, start, length=72, mode="meanrev", top_n=4, rebalance=24,
                tranche=True, market_filter=False, dip=-0.03):
    """Alternative families: meanrev (buy worst trailing), lowbeta (calmest
    symbols), dip (cash until a broad -dip% 24h drop, then buy the basket),
    momentum with a market-wide trend filter."""
    sim = Sim(bars, start, length)
    next_rebalance = start
    tranche_at = None
    entered = False
    for i in range(start, sim.end):
        if i > start:
            sim.fill_pending(i)
        eq = sim.equity(i)
        sim.peak = max(sim.peak, eq)
        sim.max_dd = max(sim.max_dd, 1 - eq / sim.peak)
        if i >= sim.end - 1:
            break
        for sym in list(sim.pos):
            if sim.close(sym, i) / sim.pos[sym][1] - 1 <= -0.08:
                sim.pending.append(("sell", sym, None))
        selling = {s for side, s, _ in sim.pending if side == "sell"}
        held = [s for s in sim.pos if s not in selling]
        scores = {s: score(bars, s, i, 0.5, 0.5) for s in SYMBOLS}
        if mode == "dip":
            med = statistics.median(scores.values())
            if not entered and i >= next_rebalance:
                if med <= dip or i >= start + 36:
                    entered = True
                    per = min(MAX_W * eq, sim.cash / 4)
                    worst = sorted(SYMBOLS, key=lambda s: scores[s])[:4]
                    for s in worst:
                        sim.pending.append(("buy", s, per * (0.5 if tranche else 1)))
                    if tranche:
                        tranche_at = i + 12
                else:
                    next_rebalance = i + 6
            elif tranche_at is not None and i >= tranche_at:
                tranche_at = None
                for s in held:
                    room = MAX_W * eq - sim.pos[s][0] * sim.close(s, i)
                    amt = min(room, sim.cash / max(1, len(held)))
                    if amt >= 1:
                        sim.pending.append(("buy", s, amt))
            continue
        if tranche_at is not None and i >= tranche_at and i < next_rebalance:
            tranche_at = None
            for s in held:
                room = MAX_W * eq - sim.pos[s][0] * sim.close(s, i)
                amt = min(room, sim.cash / max(1, len(held)))
                if amt >= 1:
                    sim.pending.append(("buy", s, amt))
            continue
        if i < next_rebalance:
            continue
        next_rebalance = i + rebalance
        if mode in ("meanrev", "hybrid"):
            med = statistics.median(scores.values())
            if mode == "hybrid" and med > 0.015:
                target = sorted(SYMBOLS, key=lambda s: -scores[s])[:top_n]
            else:
                target = sorted(SYMBOLS, key=lambda s: scores[s])[:top_n]
        elif mode == "lowbeta":
            def vol(s):
                rs = [math.log(bars[s][j][2] / bars[s][j - 1][2])
                      for j in range(i - 23, i + 1)]
                return statistics.pstdev(rs)
            target = sorted(SYMBOLS, key=vol)[:top_n]
        else:  # momentum + market filter
            med = statistics.median(scores.values())
            if market_filter and med <= 0:
                target = []
            else:
                target = [s for s in sorted(SYMBOLS, key=lambda s: -scores[s])[:top_n]
                          if scores[s] > 0]
        # rotate only on a wide (>200bps) score gap: never churn noise
        challengers = [s for s in target if s not in held]
        for s in held:
            if s not in target and challengers:
                gap = max(abs(scores[s] - scores[c]) for c in challengers)
                if gap > 0.02:
                    sim.pending.append(("sell", s, None))
                    selling.add(s)
        held = [s for s in sim.pos if s not in selling]
        entering = [s for s in target if s not in held]
        if selling:
            next_rebalance = i + 1
            continue
        if entering:
            per = min(MAX_W * eq * (0.5 if tranche else 1), sim.cash / len(entering))
            for s in entering:
                if per >= 1:
                    sim.pending.append(("buy", s, per))
            if tranche:
                tranche_at = i + 12
        elif not held and not target:
            next_rebalance = i + 6
    pnl = sim.finish()
    return pnl, sim.trades, sim.fees, sim.max_dd


def run_bnh(bars, start, length=72):
    sim = Sim(bars, start, length)
    per = min(sim.cash / len(SYMBOLS), MAX_W * CAPITAL)
    sim.pending = [("buy", s, per) for s in SYMBOLS]
    for i in range(start + 1, sim.end):
        sim.fill_pending(i)
    return sim.finish(), sim.trades, sim.fees


def main():
    bars = load(sys.argv[1])
    n = len(bars["SOL"])
    print(f"dev bars: {n}")
    for sym in SYMBOLS:
        c0, c1 = bars[sym][0][2], bars[sym][-1][2]
        print(f"  {sym:9s} {c0:.6g} -> {c1:.6g}  {100*(c1/c0-1):+.2f}%")
    starts = list(range(24, n - 72 + 1, 6))
    print(f"rolling 72h windows (warmup history available): {len(starts)}")
    bnh = [run_bnh(bars, s)[0] for s in starts]
    print(f"buy-and-hold: mean {statistics.mean(bnh):+.1f} median {statistics.median(bnh):+.1f} "
          f"min {min(bnh):+.1f} max {max(bnh):+.1f} USDC on 10000")
    variants = [
        ("top4 blend .5/.5 trend, reb24 hyst2%", {}),
        ("top3 blend trend reb24", dict(top_n=3)),
        ("top4 ret24 only", dict(w6=0.0, w24=1.0)),
        ("top4 ret6 only", dict(w6=1.0, w24=0.0)),
        ("top4 blend no trend filter", dict(trend_filter=False)),
        ("top4 blend reb12", dict(rebalance=12)),
        ("top4 blend reb48 (hold)", dict(rebalance=48)),
        ("top4 blend tranche", dict(tranche=True)),
        ("top4 blend no stop", dict(stop=None)),
        ("top4 blend stop-5% trail-6%", dict(stop=-0.05, trail=-0.06)),
        ("top4 blend hyst0 (churn)", dict(hysteresis=0.0)),
        ("top5 blend trend reb24", dict(top_n=5)),
        ("top4 blend NO warmup", dict(warmup=False)),
    ]
    for name, kw in variants:
        res = [run_strategy(bars, s, **kw) for s in starts]
        pnl = [r[0] for r in res]
        beat = sum(1 for a, b in zip(pnl, bnh) if a > b)
        print(f"{name:38s} mean {statistics.mean(pnl):+8.1f} med {statistics.median(pnl):+8.1f} "
              f"min {min(pnl):+8.1f} max {max(pnl):+8.1f} beatBnH {beat}/{len(starts)} "
              f"trades {statistics.mean(r[1] for r in res):.1f} fees {statistics.mean(r[2] for r in res):.1f} "
              f"maxDD {100*max(r[3] for r in res):.1f}%")
    families = [
        ("meanrev top4 tranche reb24", dict(mode="meanrev")),
        ("meanrev top4 tranche reb48", dict(mode="meanrev", rebalance=48)),
        ("meanrev top3 tranche reb24", dict(mode="meanrev", top_n=3)),
        ("lowbeta top4 tranche reb24", dict(mode="lowbeta")),
        ("momentum market-filter tranche", dict(mode="mom", market_filter=True)),
        ("dip -3% buy worst4 tranche", dict(mode="dip", dip=-0.03)),
        ("dip -2% buy worst4 tranche", dict(mode="dip", dip=-0.02)),
        ("dip -4% buy worst4 tranche", dict(mode="dip", dip=-0.04)),
        ("hybrid med>1.5% mom else meanrev", dict(mode="hybrid")),
        ("hybrid reb48", dict(mode="hybrid", rebalance=48)),
        ("meanrev top4 no tranche reb24", dict(mode="meanrev", tranche=False)),
    ]
    for name, kw in families:
        res = [run_variant(bars, s, **kw) for s in starts]
        pnl = [r[0] for r in res]
        beat = sum(1 for a, b in zip(pnl, bnh) if a > b)
        print(f"{name:38s} mean {statistics.mean(pnl):+8.1f} med {statistics.median(pnl):+8.1f} "
              f"min {min(pnl):+8.1f} max {max(pnl):+8.1f} beatBnH {beat}/{len(starts)} "
              f"trades {statistics.mean(r[1] for r in res):.1f} fees {statistics.mean(r[2] for r in res):.1f} "
              f"maxDD {100*max(r[3] for r in res):.1f}%")
    for name, kw in [("meanrev full-size reb24", dict(mode="meanrev", tranche=False)),
                     ("hybrid full-size reb24", dict(mode="hybrid", tranche=False)),
                     ("hybrid full-size reb36", dict(mode="hybrid", tranche=False, rebalance=36))]:
        res = [run_variant(bars, s, **kw) for s in starts]
        pnl = [r[0] for r in res]
        beat = sum(1 for a, b in zip(pnl, bnh) if a > b)
        print(f"{name:38s} mean {statistics.mean(pnl):+8.1f} med {statistics.median(pnl):+8.1f} "
              f"min {min(pnl):+8.1f} max {max(pnl):+8.1f} beatBnH {beat}/{len(starts)} "
              f"trades {statistics.mean(r[1] for r in res):.1f} (min {min(r[1] for r in res)}) "
              f"fees {statistics.mean(r[2] for r in res):.1f} maxDD {100*max(r[3] for r in res):.1f}%")
    # final design headline
    res = [run_variant(bars, s, mode="hybrid", tranche=False) for s in starts]
    pnl = [r[0] for r in res]
    beat = sum(1 for a, b in zip(pnl, bnh) if a > b)
    print(f"FINAL hybrid: mean {statistics.mean(pnl):+.1f} med {statistics.median(pnl):+.1f} "
          f"beatBnH {beat}/{len(starts)} trades {statistics.mean(r[1] for r in res):.1f} "
          f"fees {statistics.mean(r[2] for r in res):.1f} maxDD {100*max(r[3] for r in res):.1f}% "
          f"vs BnH mean {statistics.mean(bnh):+.1f}")
    pnl, tr, fees, dd = run_variant(bars, 24, length=n - 24, mode="hybrid", tranche=False)
    bpnl, btr, bfees = run_bnh(bars, 24, length=n - 24)
    print(f"full dev tail ({n-24} bars): FINAL {pnl:+.1f} ({tr} trades, fees {fees:.1f}, "
          f"maxDD {100*dd:.1f}%) vs buy-and-hold {bpnl:+.1f} ({btr} trades, fees {bfees:.1f})")


if __name__ == "__main__":
    main()
