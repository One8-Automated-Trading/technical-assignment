# Rules

These are all the rules of the backtest engine. If something is not listed here, the engine does
not model it.

## Time

- A block comes every 200 ms; `engine.next_block_ms` is the timestamp of the next one.
- `on_block` runs once per block, at its timestamp, after the whole block has executed:
  `block.swaps`, `block.fill` and `engine.pool` show the block as it ended. It runs only for blocks
  with recorded swaps or your transaction. You never see a block before it executes.
- Liquidity is added to and removed from the pool as recorded, without a callback, so `engine.pool`
  can change between two `on_block` calls.
- You receive each Binance update (`on_binance`) 60 ms after Binance's timestamp.
- `engine.wake_at(t)` calls `on_wake` at time `t`. There is one wake-up at a time: a new one
  replaces the old, `None` cancels it. A block or Binance update at the same moment runs first.
- Your code takes no time. A transaction is sent at the time of the callback that sends it.

## Landing

- A transaction aims at the first block whose timestamp is later than its send time. The time
  from sending to that timestamp is its lead.
- Whether it makes that block is drawn at random. The chance depends only on the lead, not on the
  tip:

  ```
  chance = 0.97 / (1 + exp(-(lead_ms - 235) / 15))
  ```

  | Lead (ms) | 150 | 200 | 220 | 235 | 250 | 300 | 400 or more |
  |---|---|---|---|---|---|---|---|
  | Chance | 0.3% | 8.6% | 26.1% | 48.5% | 70.9% | 95.7% | 97.0% |

  `engine.landing_chance(lead_ms)` returns it.

- If it misses, a new draw is made for the next block, with a lead 200 ms longer. If the draws for
  the first block and the 3 after it all miss, it lands in the 4th block after without a draw.
- You have at most one transaction pending. Sending another before it lands raises an error. It
  has landed by the `on_block` of the block it lands in, so you can send again from there.
- Without a seed every run draws differently; with `--seed` (or `seed=`) a run repeats exactly.

## Your place in a block

- Your swap goes just before the first recorded swap that paid a lower tip than yours. With equal
  tips, the recorded swap goes first. If no recorded swap paid less, yours goes at the end of the
  block.
- The recorded swaps and their tips stay as recorded whatever you do: nobody reacts to you.

## Your swap

- It swaps all of `amount` at the pool's state at your place in the block, at the pool fee of the
  block it lands in. The pool fee is taken out of your input.
- `limit_price` stops it at that price; the input it did not use stays with you.
- It fails when you hold less than `amount`, or when nothing fills (the pool is already past
  `limit_price`).
- Your swap moves the pool price. The pool stays at your price until the next recorded swap, which
  puts it back to its recorded state.

## Costs

- Every transaction that lands pays gas: 300,000 gas when its swap goes through, 50,000 when it
  fails, each x (base fee 5,000,000 wei + your tip, in wei per gas), in USD at the perpetual's mid.
- Gas is counted separately and subtracted from your result, never taken from your balances.
- There are no other costs.

## Your book and your result

- You start with 100,000 USDC, WETH worth 100,000 USD and a short of the same WETH on the Binance
  ETHUSDT perpetual, all at the perpetual's mid at the start. The short never changes.
- Equity = USDC + WETH x mid + short x (entry mid - mid) - gas paid, where mid is the latest
  perpetual mid that has reached you.
- The short pays and receives no funding, and 1 USDT counts as 1 USDC.
- Your result is equity at the end minus equity at the start. You do not have to end at your
  start position: what you hold at the end is valued by the same formula. A transaction still
  pending at the end is dropped at no cost.

## What your strategy may use

- Only what the engine hands it: the callbacks' arguments, `engine` among them.
- It must not read the data files or anything else that tells it what comes later, and must not
  use engine internals (names starting with `_`).
- It must run on the engine as shipped. Your research code may read anything, and may change or
  extend the engine.
