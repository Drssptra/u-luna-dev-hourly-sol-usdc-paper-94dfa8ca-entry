// Hourly SOL/USDC paper-trading bot for make.fun (bars-replay/v1).
//
// Universe: the 7 hourly symbols of solana-bars-1h, 72 forward bars, long
// only, max 25% of equity per symbol, 10bps fee + 5bps modelled slippage
// per side. The prize needs beating equal-weight buy-and-hold, so the bot
// concentrates instead of mirroring the basket:
//
//   Score     each symbol by blended trailing return: 0.5 * ret(6h) +
//             0.5 * ret(24h) (shorter long leg while history is short).
//   Regime    if the median score is above +150bps the tape is trending
//             up: hold the 4 strongest symbols (momentum). Otherwise the
//             tape is flat-to-down and bounces dominate: hold the 4 most
//             oversold symbols (mean reversion). On the kit's dev window
//             pure momentum bought fading bounces and lost badly, while
//             the oversold basket beat buy-and-hold in most 72h windows.
//   Sizing    full 25% cap per symbol, 4 symbols, always invested.
//   Rotation  re-evaluated every 24 bars; a held symbol is sold only when
//             a challenger beats its score by more than 200bps, so the
//             bot never churns 60-80bps noise (round trip costs ~30bps,
//             the rotation band is ~7x that). Sells fill at the next open
//             and fund the replacement buys one bar later.
//   Stop      any position down 8% from its average entry cost is sold
//             outright and not re-bought until the next rotation.
//   Guardrail the contest needs at least 8 trades; if fewer than 12 orders
//             have been sent by bar 48 of the window, small 2% clips of
//             symbols not held are added, one per bar, until the count
//             is safely clear.
//
// Deterministic: no clock, no environment, no randomness. Orders carry a
// 300bps slippage cap: wide enough for a normal hourly jump, tight enough
// to refuse a broken print.

import { runBars, type BarsState, type OrderInput } from './vendor/makefun-bars.ts';

const TOP_N = 4;
const REBALANCE_BARS = 24;
const MOMENTUM_MEDIAN = 0.015; // +150bps median score => trending tape
const ROTATE_GAP = 0.02; // 200bps score gap before rotating a position
const STOP_LOSS = 0.92; // sell below 92% of average entry cost
const MAX_SLIPPAGE_BPS = 300;
const GUARD_BAR = 48;
const GUARD_ORDERS = 12;

/** Close history per symbol, oldest first, warm-up bars included. */
const closes = new Map<string, number[]>();
/** Symbols stopped out, banned from re-entry until the next rotation. */
const banned = new Set<string>();
let nextRebalance = 0; // in tradable bars elapsed (seq - warmupBars)
let buysPending = false; // sells sent last bar; buy replacements now
let ordersSent = 0;

function score(symbol: string): number | null {
  const h = closes.get(symbol);
  if (!h || h.length < 7) return null;
  const now = h[h.length - 1];
  const ret6 = now / h[h.length - 7] - 1;
  const longLag = Math.min(24, h.length - 1);
  const retLong = now / h[h.length - 1 - longLag] - 1;
  return 0.5 * ret6 + 0.5 * retLong;
}

/** The 4 symbols to hold now, best first under the current regime. */
function target(state: BarsState): { picks: string[]; scores: Map<string, number> } {
  const scores = new Map<string, number>();
  for (const { symbol } of state.hello.symbols) {
    const s = score(symbol);
    if (s !== null) scores.set(symbol, s);
  }
  const ranked = [...scores.keys()].sort((a, b) => scores.get(a)! - scores.get(b)!);
  const median = ranked.length ? scores.get(ranked[Math.floor(ranked.length / 2)])! : 0;
  const picks = median > MOMENTUM_MEDIAN ? ranked.slice(-TOP_N).reverse() : ranked.slice(0, TOP_N);
  return { picks, scores };
}

function heldSymbols(state: BarsState): string[] {
  return [...state.positions.entries()].filter(([, p]) => p.qty > 0n).map(([s]) => s);
}

function buyOrders(state: BarsState, entering: string[]): OrderInput[] {
  const { caps, fees } = state.hello;
  const cap = (BigInt(caps.max_weight_bps) * state.equity) / 10_000n;
  const orders: OrderInput[] = [];
  let cash = state.cash;
  for (const symbol of entering) {
    if (orders.length >= caps.max_orders_per_bar) break;
    const fair = cash / BigInt(entering.length - orders.length);
    let amount = cap < fair ? cap : fair;
    const room = state.weightRoom(symbol);
    if (room < amount) amount = room;
    if (amount < BigInt(fees.min_notional_quote_units)) continue;
    orders.push({ side: 'buy', symbol, notional_quote_units: amount, max_slippage_bps: MAX_SLIPPAGE_BPS });
    cash -= amount;
  }
  return orders;
}

await runBars({
  onBatch(state, batch) {
    for (const bar of batch.bars) {
      const h = closes.get(bar.symbol) ?? [];
      h.push(Number(BigInt(bar.c)));
      closes.set(bar.symbol, h);
    }
    if (state.warmingUp) return [];

    const elapsed = state.seq - state.warmupBars;
    const orders: OrderInput[] = [];

    // Hard stop, checked every bar.
    for (const symbol of heldSymbols(state)) {
      const pos = state.positions.get(symbol)!;
      const value = state.value(symbol, pos.qty);
      if (pos.cost > 0n && value * 100n < pos.cost * BigInt(Math.round(STOP_LOSS * 100))) {
        orders.push({ side: 'sell', symbol, qty: pos.qty, max_slippage_bps: MAX_SLIPPAGE_BPS });
        banned.add(symbol);
      }
    }
    const selling = new Set(orders.map((o) => o.symbol));
    const held = heldSymbols(state).filter((s) => !selling.has(s));

    const haveHistory = [...closes.values()].some((h) => h.length >= 13);
    if (haveHistory && (buysPending || elapsed >= nextRebalance)) {
      const { picks, scores } = target(state);
      if (buysPending) {
        buysPending = false;
        nextRebalance = elapsed + REBALANCE_BARS;
        // Only refill the slots the rotation actually freed.
        const slots = Math.max(0, TOP_N - held.length);
        const entering = picks.filter((s) => !held.includes(s) && !banned.has(s)).slice(0, slots);
        orders.push(...buyOrders(state, entering));
      } else {
        banned.clear();
        const challengers = picks.filter((s) => !held.includes(s));
        let sold = false;
        for (const symbol of held) {
          if (picks.includes(symbol) || challengers.length === 0) continue;
          const gap = Math.max(...challengers.map((c) => Math.abs(scores.get(symbol)! - scores.get(c)!)));
          if (gap > ROTATE_GAP) {
            orders.push({
              side: 'sell',
              symbol,
              qty: state.positions.get(symbol)!.qty,
              max_slippage_bps: MAX_SLIPPAGE_BPS,
            });
            sold = true;
          }
        }
        if (sold) {
          buysPending = true;
          nextRebalance = elapsed + 1;
        } else {
          nextRebalance = elapsed + REBALANCE_BARS;
          const slots = Math.max(0, TOP_N - held.length);
          const entering = picks.filter((s) => !held.includes(s) && !banned.has(s)).slice(0, slots);
          orders.push(...buyOrders(state, entering));
        }
      }
    }

    // Minimum-trades guardrail: top up the order count with small clips.
    if (elapsed >= GUARD_BAR && ordersSent + orders.length < GUARD_ORDERS) {
      const symbols = state.hello.symbols.map((s) => s.symbol);
      const inOrders = new Set(orders.map((o) => o.symbol));
      const fresh = symbols.filter((s) => !held.includes(s) && !selling.has(s) && !inOrders.has(s) && !banned.has(s));
      const pick = fresh[elapsed % Math.max(1, fresh.length)] ?? symbols[elapsed % symbols.length];
      const clip = state.equity / 50n; // 2% of equity
      const room = state.weightRoom(pick);
      const amount = clip < room ? clip : room;
      if (pick && amount >= BigInt(state.hello.fees.min_notional_quote_units) && amount <= state.cash) {
        orders.push({ side: 'buy', symbol: pick, notional_quote_units: amount, max_slippage_bps: MAX_SLIPPAGE_BPS });
      }
    }

    ordersSent += orders.length;
    return orders.slice(0, state.hello.caps.max_orders_per_bar);
  },
});
