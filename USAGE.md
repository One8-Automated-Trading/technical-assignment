# Using the tools

Everything you need from the engine (`backtest/`) and the pool code (`aeropool/`). `RULES.md` says
what the engine does, `DATA.md` what is in each file. Amounts are in USD (USDC) and coins (WETH)
throughout.

## A strategy

A strategy is a Python file with a function `make_strategy()` that returns your `Strategy` object.
In your class, write only the callbacks you need. Each callback gets `engine`: your view of the
backtest engine, through which you see the market and your book and send transactions.

```python
from backtest import Strategy, Tx


class MyStrategy(Strategy):
    def on_block(self, engine, block):
        if block.fill:
            ...  # your transaction landed in this block

    def on_binance(self, engine, bid, ask):
        engine.wake_at(engine.now_ms + 50)  # call on_wake 50 ms from now

    def on_wake(self, engine):
        if engine.pending is None and engine.balances["USDC"] >= 1_000:
            engine.send(Tx(True, 1_000, limit_price=engine.mid, tip=1_000_000))  # buy with 1,000 USDC


def make_strategy():
    return MyStrategy()
```

| Callback | When it runs |
|---|---|
| `on_block(engine, block)` | After a block has executed, at its timestamp; only for blocks with recorded swaps or your transaction |
| `on_binance(engine, bid, ask)` | For every Binance update, when it reaches you |
| `on_wake(engine)` | At the time you set with `engine.wake_at` |

The engine refuses a strategy with any other `on_` method, so a misspelt callback cannot go
unnoticed.

The `block` that `on_block` receives:

| | |
|---|---|
| `block.number`, `block.ts_ms` | The block number and its timestamp |
| `block.swaps` | The recorded swaps in it, in chain order; each has the columns of `swaps.csv.gz` (`DATA.md`) as attributes |
| `block.fill` | Your transaction, if it landed in this block (a `Fill`, below); otherwise `None` |

## engine

| | |
|---|---|
| `engine.send(Tx(...))` | Sends a swap now (below). Returns the copy that was sent |
| `engine.pending` | A copy of your transaction that has not landed yet, or `None` |
| `engine.wake_at(t)` | Calls `on_wake` at time `t` (ms, later than now). Replaces an earlier wake-up; `None` cancels it |
| `engine.pool` | The pool now, your own swaps included (see "Quoting a swap") |
| `engine.fee_bp` | The pool fee of the next block, in bp: what your swap pays if it lands there. It is exact for that block. A swap that lands later pays that later block's fee, which for the block after is usually the same |
| `engine.mid` | The latest perpetual mid you have received |
| `engine.binance` | The latest `(bid, ask, exchange_ts_ms)` you have received |
| `engine.balances` | What you hold: `{"USDC": usd, "WETH": coins}` |
| `engine.equity()` | The value of everything in USD, gas paid so far taken off |
| `engine.now_ms` | The current time, ms since 1970 UTC |
| `engine.next_block_ms` | The timestamp of the next block, the one a send now aims at; the lead is `engine.next_block_ms - engine.now_ms` |
| `engine.landing_chance(lead_ms)` | The chance that a transaction with this lead makes its block (`RULES.md`, "Landing") |
| `engine.block` | The number of the latest block in which the pool changed or your transaction landed |

Everything in `engine` is read-only and shows only what you could know at that moment.

## Sending a transaction

`Tx(buy, amount, ...)`:

| Field | |
|---|---|
| `buy` | `True`: USDC in, WETH out. `False`: WETH in, USDC out |
| `amount` | What you give: USD when buying, coins when selling |
| `limit_price` | Stop the swap when the pool price reaches this (USD per coin, before the pool fee); unused input stays with you |
| `tip` | Wei per gas (integer), default 0 |

When it lands is in `RULES.md`, "Landing"; `p` below is the chance given there (`engine.landing_chance`):

```
               block N                 block N+1                block N+2
  time (ms)       0                       200                      400
  ────────────────┼────────────────────────┼────────────────────────┼──────────►

  A  on_block(N) runs at 0 and sends at once:
                  └───── lead 200 ms ─────►│ makes N+1 with chance p(200)
                                           └ missed? ── lead 400 ms ►│ makes N+2 with chance p(400)

  B  a Binance update reaches you at 120 and you send at once:
                                  120 └ 80 ►│ makes N+1 with chance p(80)

  C  you wake at 150 (engine.wake_at) and send:
                                      150 └50►│ makes N+1 with chance p(50)
```

When it lands, `block.fill` is a `Fill`:

| Field | |
|---|---|
| `ok`, `reason` | Whether the swap went through; if not, `"balance"` or `"nothing_filled"` |
| `usd`, `coins` | USDC paid (buy) or received (sell), and WETH received or paid |
| `price` | `usd / coins`, USD per coin, pool fee included |
| `fee_usd` | The pool fee, in USD |
| `gas_usd` | Gas this transaction cost |
| `block`, `ts_ms`, `swaps_ahead` | Where it landed, and how many recorded swaps went before it |
| `tx` | The transaction as sent, with `sent_ms` |

## Quoting a swap

`engine.pool` (and `replay`'s `snap.pool`) tells you exactly what a swap would do on the pool as it
is now. A quote never changes the pool.

```python
pool = engine.pool
pool.price()                                     # USD per WETH, before the pool fee

q = pool.quote_buy(usd=10_000)                   # if you bought WETH with 10,000 USDC now
q = pool.quote_sell(coins=2.5)                   # if you sold 2.5 WETH now
q = pool.quote_buy(usd=10_000, limit_price=2300) # stops at 2,300: q.usd is then what it used
q = pool.quote_to_price(2300)                    # the swap that moves the pool exactly to 2,300
```

Every quote is a `Quote`:

| | |
|---|---|
| `q.buy` | `True` for a buy. For `quote_to_price`: a buy when the price is above the pool price, a sell when below |
| `q.usd` | Buy: USDC paid. Sell: USDC received |
| `q.coins` | Buy: WETH received. Sell: WETH paid |
| `q.price` | `usd / coins`, the average price, USD per WETH, pool fee included; 0 when nothing fills |
| `q.fee_usd` | The pool fee inside it, in USD |
| `q.price_after` | The pool price after the swap |

A quote uses the pool fee of the next block (`engine.fee_bp`). To quote at another fee, pass
`fee_bp=`.

## Studying the data

**`data/swaps.csv.gz` and `data/pool.csv.gz`** are plain tables, ready for pandas (`DATA.md`):

```python
import pandas as pd

swaps = pd.read_csv("data/swaps.csv.gz")      # every swap: time, side, coins, USD, price, tip, sender
pool = pd.read_csv("data/pool.csv.gz")        # per block: flow, price, fee
```

**`backtest.replay`** is for what the tables do not have, such as what a swap of a given size
would return. It walks the period and gives you the pool after every block with swaps, as a
strategy sees it in that block's `on_block`:

```python
from backtest import replay

for snap in replay("data"):
    snap.block, snap.ts_ms, snap.swaps
    snap.fee_bp, snap.next_fee_bp               # the fee this block's swaps paid; the next block's fee
    snap.pool.quote_buy(usd=10_000)             # as engine.pool quotes it then: at the next block's fee
```

Run a script that imports `backtest` or `aeropool` from this folder:
`PYTHONPATH=. python3 research/my_script.py`.

## Running

```
python3 -m backtest my_strategy.py [--runs 10] [--seed 1]
```

`--runs 10` makes ten runs with different random landings, in parallel; `--seed 1` makes them
repeatable (the first run uses seed 1, the next 2, and so on). Each run prints its result, its max drawdown, how many
days were up and the worst day, and its counts (`first block`: how many transactions landed in the
block they aimed at); several runs end with the spread over the runs. In Python, `run_backtest`
returns a `Result`:

```python
from backtest import run_backtest
import my_strategy

r = run_backtest("data", my_strategy.make_strategy(), seed=1)
r.pnl_usd, r.equity_curve, r.fills          # result, (ts_ms, equity) once a minute, every Fill
r.sent, r.landed, r.landed_in_target, r.succeeded, r.failed
r.volume_usd, r.pool_fees_usd, r.gas_usd, r.balances
r.max_drawdown_usd, r.max_drawdown_peak_ms, r.max_drawdown_trough_ms
r.daily_pnl                                 # (day_start_ms, pnl_usd) per 24 h from the start
```

The max drawdown is the largest fall of equity from its highest point so far, checked after every
event. The days are 24-hour windows from the start, not calendar days; the last 3 hours of the
period are in `daily_pnl` but not in the count of days.
