"""Reads the dataset folder. Everything is streamed in time order, so memory stays small.

You do not need to read this file. The engine and `replay` read the data through it.

Files:
    engine/meta.json          block clock, rules, starting book, the pool's starting state
    engine/events.csv.gz      every swap, mint and burn of the pool, raw units, in chain order
    engine/fees.csv.gz        the pool fee per block (a row whenever it changes)
    binance_ETHUSDT_PERP.csv.gz   best bid and ask, exchange timestamps (DATA.md)
"""

import csv
import gzip
import json
import os
from array import array
from bisect import bisect_right
from dataclasses import dataclass

from aeropool import Pool

POOL = "WETH"  # the one pool
PERP = "ETHUSDT_PERP"  # the one Binance feed
ENGINE_DIR = "engine"  # the engine's input files, inside the dataset folder


@dataclass(slots=True)
class Event:
    """One recorded pool event. Swap fields are None on a mint or burn and the other way round."""

    block: int
    tx_index: int  # position of the transaction in its block
    log_index: int
    pool: str  # "WETH"
    kind: str  # "swap", "mint" or "burn"
    tx_hash: str
    tx_from: str  # the account that sent the transaction
    tx_to: str  # the contract it called
    tip: int | None  # priority fee, wei per gas (swaps only; mints and burns carry none)
    fee_pips: int | None  # pool fee this swap paid, 1 pip = 1e-6
    amount0: int | None  # token0 the pool received (negative: paid out), raw units
    amount1: int | None
    sqrt_price: int | None  # pool state after the swap
    liquidity: int | None
    tick: int | None
    tick_lower: int | None  # mint/burn: the range and the liquidity added (negative: removed)
    tick_upper: int | None
    liquidity_delta: int | None


@dataclass(slots=True, frozen=True)
class Swap:
    """One recorded swap in plain units: the columns of swaps.csv.gz without the block's time and number."""

    tx_index: int  # position of the transaction in its block, 0 first
    side: str  # "buy": the swapper bought WETH with USDC; "sell": sold WETH for USDC
    coins: float  # WETH bought or sold
    usd: float  # USDC paid or received
    price_usd: float | None  # usd / coins, pool fee included; None for a swap of 0 coins
    pool_price_after_usd: float  # the pool price after the swap
    fee_bp: float  # the pool fee the swap paid
    tip_wei: int | None  # the tip the transaction paid, wei per gas
    tx_from: str  # the sender
    tx_to: str  # the contract called


def plain_swap(ev: "Event", pool: Pool) -> Swap:
    """A recorded swap Event in plain units; `pool` only gives the token order and decimals."""
    asset, usdc = (ev.amount0, ev.amount1) if pool.asset_is_token0 else (ev.amount1, ev.amount0)
    coins, usd = pool.asset_tokens(abs(asset)), pool.quote_tokens(abs(usdc))
    return Swap(ev.tx_index, "buy" if usdc > 0 else "sell", coins, usd, usd / coins if coins else None,
                pool.price_at(ev.sqrt_price), ev.fee_pips / 100, ev.tip, ev.tx_from, ev.tx_to)


def _int(s):
    return int(s) if s != "" else None


class Dataset:
    def __init__(self, folder: str):
        self.folder = folder
        self.engine_dir = os.path.join(folder, ENGINE_DIR)
        with open(os.path.join(self.engine_dir, "meta.json")) as f:
            self.meta = json.load(f)
        c = self.meta["block_clock"]
        self._ref_block, self._ref_ts_ms, self._block_ms = c["ref_block"], c["ref_ts_ms"], c["block_ms"]
        self.start_block, self.end_block = self.meta["start_block"], self.meta["end_block"]
        self._fees = None

    # ---- block clock ------------------------------------------------------------------------

    def block_ts_ms(self, block: int) -> int:
        """A block's timestamp in ms. Blocks come exactly every 200 ms in this period."""
        return self._ref_ts_ms + (block - self._ref_block) * self._block_ms

    def first_block_after(self, ts_ms: float) -> int:
        """The first block whose timestamp is strictly later than `ts_ms`."""
        return self._ref_block + int((ts_ms - self._ref_ts_ms) // self._block_ms) + 1

    # ---- streams ----------------------------------------------------------------------------

    def events(self):
        """Yields (block, [Event, ...]) for every block that has pool events, in chain order."""
        cur, group = None, []
        with gzip.open(os.path.join(self.engine_dir, "events.csv.gz"), "rt", newline="") as f:
            r = csv.reader(f)
            next(r)
            for row in r:
                ev = Event(
                    int(row[0]), int(row[1]), int(row[2]), row[3], row[4], row[5], row[6], row[7],
                    _int(row[8]), _int(row[9]), _int(row[10]), _int(row[11]), _int(row[12]), _int(row[13]),
                    _int(row[14]), _int(row[15]), _int(row[16]), _int(row[17]),
                )
                if ev.block != cur:
                    if group:
                        yield cur, group
                    cur, group = ev.block, []
                group.append(ev)
        if group:
            yield cur, group

    def binance(self):
        """Yields (exchange_ts_ms, bid, ask) of the perpetual, in time order."""
        path = os.path.join(self.folder, f"binance_{PERP}.csv.gz")
        with gzip.open(path, "rt", newline="") as f:
            r = csv.reader(f)
            next(r)
            for row in r:
                yield int(row[0]), float(row[1]), float(row[2])

    # ---- pool fee ---------------------------------------------------------------------------

    def _load_fees(self):
        self._fees = {p: (array("q"), array("i")) for p in self.meta["pools"]}
        with gzip.open(os.path.join(self.engine_dir, "fees.csv.gz"), "rt", newline="") as f:
            r = csv.reader(f)
            next(r)
            for pool, block, fee in r:
                blocks, fees = self._fees[pool]
                blocks.append(int(block))
                fees.append(int(fee))

    def fee_pips(self, pool: str, block: int) -> int:
        """The fee every swap in `block` pays in `pool` (the pool fixes one fee per block)."""
        if self._fees is None:
            self._load_fees()
        blocks, fees = self._fees[pool]
        i = bisect_right(blocks, block) - 1
        return fees[max(i, 0)]
