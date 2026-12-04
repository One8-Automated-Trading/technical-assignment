"""Walks the data without a strategy: the pool's exact state after every block, for your research.

You do not need to read this file: USAGE.md shows how to use it.

    from backtest import replay

    for snap in replay("data"):
        print(snap.block, snap.ts_ms, snap.pool.price(), snap.next_fee_bp)
        snap.pool.quote_buy(usd=10_000)     # buying with 10,000 USDC after this block, as engine.pool quotes it

It builds the pool from its recorded history the same way the engine does. The 13 days take some
seconds.
"""

from dataclasses import dataclass

from aeropool import Pool, PoolView

from .data import POOL, Dataset, plain_swap


@dataclass
class Snapshot:
    """The state after one block with recorded swaps: what a strategy sees in that block's on_block."""

    block: int
    ts_ms: int  # the block's timestamp
    swaps: list  # this block's recorded swaps, in chain order (swaps.csv.gz columns)
    pool: PoolView  # the pool after this block; quotes use next_fee_bp. A live view: it changes with the next block
    fee_bp: float  # the pool fee of this block: what its swaps paid
    next_fee_bp: float  # the pool fee of the next block: engine.fee_bp at this moment


def replay(data: Dataset | str):
    """Yields a Snapshot for every block with recorded swaps, in time order. Pool only: the Binance
    data is in its own file."""
    data = data if isinstance(data, Dataset) else Dataset(data)
    pool = Pool.from_dict(data.meta["pools"][POOL])
    next_fee_bp = [0.0]  # what the snapshot's quotes default to, as engine.pool does at the same moment
    view = PoolView(pool, lambda: next_fee_bp[0])
    for block, events in data.events():
        swaps = []
        for ev in events:
            if ev.kind == "swap":
                swaps.append(plain_swap(ev, pool))
                pool.apply_swap(ev.sqrt_price, ev.liquidity, ev.tick)
            else:
                pool.apply_liquidity(ev.tick_lower, ev.tick_upper, ev.liquidity_delta)
        if swaps:
            next_fee_bp[0] = data.fee_pips(POOL, block + 1) / 100
            yield Snapshot(block, data.block_ts_ms(block), swaps, view, data.fee_pips(POOL, block) / 100, next_fee_bp[0])
