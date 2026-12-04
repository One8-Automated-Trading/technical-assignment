# Data

The `data/` folder holds 13 days and 3 hours (2026-11-06 21:00 to 11-20 00:00 UTC) of the
WETH/USDC pool and of the Binance ETHUSDT perpetual.

| File | |
|---|---|
| `swaps.csv.gz`, `pool.csv.gz` | The pool as plain tables. Start here |
| `binance_ETHUSDT_PERP.csv.gz` | Binance best bid and ask of the perpetual |
| `engine/` | The engine's input: the exact pool history in raw units. You do not need it; the tables and `backtest.replay` hold the same |

- Times: UTC, milliseconds since 1970.
- Amounts: coins (WETH) and USD (USDC).
- Prices: USD per WETH.
- Pool fees: bp. One fee per block, paid by every swap in it: a base fee plus a part that rises
  when the pool price is far from its recent average, up to a cap.
- Tips: wei per gas.

## swaps.csv.gz

Every swap of the pool, in chain order.

| Column | |
|---|---|
| `ts_ms`, `utc` | The block's timestamp |
| `block` | Block number |
| `tx_index` | Position of the transaction in its block, 0 first. Swaps of one transaction share it |
| `side` | `buy`: the swapper bought WETH with USDC. `sell`: sold WETH for USDC |
| `coins` | WETH bought or sold |
| `usd` | USDC paid or received |
| `price_usd` | `usd` / `coins`: the price the swap got, pool fee included |
| `pool_price_after_usd` | The pool price after the swap |
| `fee_bp` | The pool fee the swap paid |
| `tip_wei` | The tip the transaction paid, wei per gas |
| `tx_from` | The sender |
| `tx_to` | The contract called |

`tip_wei` is the gas price minus the block's base fee; for about a fifth of the swaps the base fee
comes from a nearby block.

## pool.csv.gz

One row at the end of every block in which the pool had swaps.

| Column | |
|---|---|
| `ts_ms`, `utc` | The block's timestamp |
| `block` | Block number |
| `bought_usd`, `sold_usd` | USDC paid in by buyers and paid out to sellers of WETH in the block |
| `price_usd` | The pool price after the block |
| `fee_bp` | The pool fee of the block |

## binance_ETHUSDT_PERP.csv.gz

The Binance ether perpetual, priced in USDT. Each row is a change of the best bid or ask; there
are no trades and no depth. The file starts a minute before the period.

| Column | |
|---|---|
| `ts_ms` | Binance's timestamp of the update |
| `bid`, `ask` | Best bid and best ask |
