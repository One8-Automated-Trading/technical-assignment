"""The backtest engine: replays the recorded data in time order and trades your strategy in it.

You do not need to read this file: USAGE.md shows how to use it.
The rules it applies are in RULES.md.

Everything a strategy sees is in coins and USD; the engine itself works in the pool's raw integer
units (USDC 6 decimals, WETH 18) so that every swap is exact.
"""

import dataclasses
import heapq
import math
import operator
import random
from dataclasses import dataclass, field

from aeropool import Pool, PoolView
from aeropool.view import plain, raw_in

from .data import PERP, POOL, Dataset, plain_swap

DAY_MS = 86_400_000


@dataclass
class Tx:
    """One swap you send."""

    buy: bool  # True: USDC in, WETH out. False: WETH in, USDC out.
    amount: float  # what you give: USD when buying, coins when selling
    limit_price: float | None = None  # USD per coin; the swap stops there and uses less input
    tip: int = 0  # priority fee, wei per gas
    sent_ms: float = 0.0  # set by the engine on the copy it sends


@dataclass
class Fill:
    """What became of your transaction, delivered with the block it landed in."""

    tx: Tx
    block: int
    ts_ms: int
    ok: bool
    reason: str  # "" on success, else "balance" or "nothing_filled"
    usd: float = 0.0  # USDC paid (buy) or received (sell)
    coins: float = 0.0  # WETH received (buy) or paid (sell)
    price: float = 0.0  # usd / coins, USD per coin, pool fee included
    fee_usd: float = 0.0  # the pool fee, inside usd and coins
    gas_usd: float = 0.0
    swaps_ahead: int = 0  # recorded swaps that executed before you in the block


@dataclass
class BlockView:
    number: int
    ts_ms: int
    swaps: list  # the recorded swaps in this block, in chain order (swaps.csv.gz columns)
    fill: Fill | None  # your transaction, if it landed in this block


CALLBACKS = ("on_block", "on_binance", "on_wake")


class Strategy:
    """Subclass this and override what you need."""

    def on_block(self, engine: "Engine", block: BlockView) -> None:
        pass

    def on_binance(self, engine: "Engine", bid: float, ask: float) -> None:
        pass

    def on_wake(self, engine: "Engine") -> None:
        pass


@dataclass
class Result:
    pnl_usd: float
    equity_start: float
    equity_end: float
    sent: int = 0
    landed: int = 0
    landed_in_target: int = 0  # made the first block after sending
    succeeded: int = 0
    failed: int = 0
    never_landed: int = 0  # still pending when the data ended
    volume_usd: float = 0.0
    pool_fees_usd: float = 0.0
    gas_usd: float = 0.0  # taken off equity, not off your balances
    balances: dict = field(default_factory=dict)  # "USDC" in USD, "WETH" in coins
    equity_curve: list = field(default_factory=list)  # (ts_ms, equity_usd), one point a minute
    fills: list = field(default_factory=list)
    # the largest fall of equity from its highest point so far, checked at every event; with when
    # that peak and the lowest point after it were
    max_drawdown_usd: float = 0.0
    max_drawdown_peak_ms: int = 0
    max_drawdown_trough_ms: int = 0
    # (day_start_ms, pnl_usd) per 24 h from the start; the last entry covers what is left of the
    # period when it is not a whole number of days
    daily_pnl: list = field(default_factory=list)
    end_ms: int = 0  # the end of the period

    def summary(self) -> str:
        days = [p for start, p in self.daily_pnl if start + DAY_MS <= self.end_ms]  # whole days only
        up = sum(1 for p in days if p > 0)
        return (
            f"pnl {self.pnl_usd:+,.2f} USD | max drawdown {self.max_drawdown_usd:,.2f} | days up {up}/{len(days)}, "
            f"worst day {min(days, default=0.0):+,.2f} | sent {self.sent} landed {self.landed} "
            f"(first block {self.landed_in_target}) ok {self.succeeded} failed {self.failed} | "
            f"volume {self.volume_usd:,.0f} pool fees {self.pool_fees_usd:,.2f} gas {self.gas_usd:,.2f}"
        )


class Engine:
    """The engine as your strategy sees it, passed to every callback as `engine`: what you can see now
    (the past and the present, nothing later), your book, and what you can do. Read-only."""

    __slots__ = ("_e", "pool")

    def __init__(self, backtest: "Backtest"):
        object.__setattr__(self, "_e", backtest)
        # the pool now, your own swaps included; quotes default to the fee of the block a send now aims at
        object.__setattr__(self, "pool", PoolView(backtest.pool, lambda: self.fee_bp))

    def __setattr__(self, name, value):
        raise AttributeError("engine is read-only")

    @property
    def now_ms(self) -> float:
        """The current time, ms since 1970 UTC."""
        return self._e.now_ms

    @property
    def block(self) -> int:
        """The latest block in which the pool changed or your transaction landed."""
        return self._e.block

    @property
    def balances(self) -> dict:
        """What you hold: "USDC" in USD, "WETH" in coins (a copy)."""
        return self._e._plain_balances()

    @property
    def binance(self) -> tuple | None:
        """The latest perpetual quote that has reached you: (bid, ask, exchange_ts_ms)."""
        return self._e.quote

    @property
    def mid(self) -> float | None:
        """The latest perpetual mid that has reached you."""
        q = self._e.quote
        return (q[0] + q[1]) / 2 if q else None

    @property
    def next_block_ms(self) -> int:
        """The timestamp of the next block: the one a send now aims at. The lead is this minus now_ms."""
        data = self._e.data
        return data.block_ts_ms(data.first_block_after(self._e.now_ms))

    @property
    def fee_bp(self) -> float:
        """The pool fee of the next block, in bp."""
        data = self._e.data
        return data.fee_pips(POOL, data.first_block_after(self._e.now_ms)) / 100

    @property
    def pending(self) -> Tx | None:
        """A copy of your transaction that has not landed yet, or None."""
        p = self._e._pending
        return dataclasses.replace(p[1]) if p else None

    def send(self, tx: Tx) -> Tx:
        """Sends a copy of `tx` now and returns it (with `sent_ms` set). Changing `tx`
        later changes nothing. Raises ValueError while another transaction is pending."""
        return self._e._send(tx)

    def wake_at(self, ts_ms: float | None) -> None:
        """Calls on_wake at `ts_ms` (later than now). Replaces an earlier wake-up; None cancels it."""
        self._e._set_wake(ts_ms)

    def equity(self) -> float:
        """The value of everything in USD at the latest mid, gas paid so far taken off."""
        return self._e._equity()

    def landing_chance(self, lead_ms: float) -> float:
        """The chance that a transaction makes a block whose timestamp is `lead_ms` after it was sent
        (RULES.md, "Landing")."""
        if not _finite(lead_ms):
            raise ValueError(f"lead_ms must be a number: {lead_ms}")
        return self._e._landing_chance(lead_ms)


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class Backtest:
    def __init__(self, data: Dataset | str, strategy: Strategy, seed: int | None = None, keep_fills: bool = True):
        self.data = data if isinstance(data, Dataset) else Dataset(data)
        unknown = sorted(n for n in dir(strategy) if n.startswith("on_") and n not in CALLBACKS)
        if unknown:  # a misspelt or retired callback would otherwise never run, silently
            raise TypeError(f"the engine never calls {', '.join(unknown)}; its callbacks are {', '.join(CALLBACKS)}")
        self.strategy = strategy
        self.rng = random.Random(seed)
        self.keep_fills = keep_fills
        meta = self.data.meta
        self.rules = meta["rules"]
        self.start_book = meta["start_book"]
        self.pool = Pool.from_dict(meta["pools"][POOL])
        self.balances = {"USDC": 0, "WETH": 0}  # raw units; the book is set in _start, at the first mid
        self.hedge_coins = 0.0
        self.hedge_entry = 0.0
        self.quote: tuple | None = None  # (bid, ask, exchange_ts_ms), as seen by the strategy
        self.now_ms: float = 0.0
        self.block: int = self.data.start_block
        self._pending = None  # (landing block, Tx, raw amount in); the landing block stays here, unseen
        self._wake_ms: float | None = None
        self.view = Engine(self)  # what the strategy's callbacks get
        self.res = Result(0.0, 0.0, 0.0)
        self._next_sample_ms = 0
        self._last_equity = 0.0  # after the latest event: it holds until the next one
        self._peak = (0.0, 0)  # (equity, ts_ms) of the highest equity so far
        self._day_end_ms = 0  # the end of the current 24 h window
        self._day_open = 0.0  # equity at the start of that window

    # ---- calling the strategy ---------------------------------------------------------------

    def _pool_mark(self):
        p = self.pool
        return p.sqrt_price, p.liquidity, p.tick, len(p.ticks)

    def _call(self, fn, *args) -> None:
        """Calls a strategy callback and checks that it left the pool alone."""
        before = self._pool_mark()
        fn(self.view, *args)
        if self._pool_mark() != before:
            raise RuntimeError(f"{fn.__name__} changed the pool; engine.pool is read-only")

    # ---- valuation --------------------------------------------------------------------------

    def _mid(self) -> float:
        """The latest Binance mid; the pool's own price only until the first quote has arrived."""
        q = self.quote
        return (q[0] + q[1]) / 2 if q else self.pool.price()

    def _plain_balances(self) -> dict:
        return {"USDC": self.pool.quote_tokens(self.balances["USDC"]),
                "WETH": self.pool.asset_tokens(self.balances["WETH"])}

    def _equity(self) -> float:
        mid = self._mid()
        b = self._plain_balances()
        return b["USDC"] + b["WETH"] * mid + self.hedge_coins * (self.hedge_entry - mid) - self.res.gas_usd

    # ---- sending and landing ----------------------------------------------------------------

    def _landing_chance(self, lead_ms: float) -> float:
        """The chance that a transaction makes a block whose timestamp is `lead_ms` after it was sent
        (RULES.md, "Landing"): landing_max / (1 + exp(-(lead - landing_half_ms) / landing_width_ms))."""
        r = self.rules
        x = (lead_ms - r["landing_half_ms"]) / r["landing_width_ms"]
        e = math.exp(-abs(x))  # the same curve, written so that no lead can overflow
        return r["landing_max"] * (1 / (1 + e) if x >= 0 else e / (1 + e))

    def _checked_copy(self, tx: Tx) -> Tx:
        """A copy of `tx` with every field checked, so that a bad value fails here and not at landing."""
        if not isinstance(tx, Tx):
            raise TypeError(f"engine.send takes a Tx, not {type(tx).__name__}")
        t = dataclasses.replace(tx)
        try:
            t.tip = operator.index(t.tip)
        except TypeError:
            raise ValueError(f"tip is an integer, wei per gas: {tx}") from None
        problems = []
        if not isinstance(t.buy, bool):
            problems.append("buy must be True or False")
        if not _finite(t.amount) or t.amount <= 0:
            problems.append("amount must be a number above 0")
        if t.tip < 0:
            problems.append("tip must be 0 or more")
        if t.limit_price is not None and (not _finite(t.limit_price) or t.limit_price <= 0):
            problems.append("limit_price must be None or a price above 0")
        if problems:
            raise ValueError(f"bad transaction ({'; '.join(problems)}): {tx}")
        return t

    def _send(self, tx: Tx) -> Tx:
        tx = self._checked_copy(tx)
        if self._pending is not None:
            raise ValueError(f"the transaction sent at {self._pending[1].sent_ms} is still pending: one at a time "
                             "(RULES.md, Landing); send the next one once it has landed")
        raw = raw_in(self.pool, tx.buy, tx.amount)
        if raw <= 0:
            raise ValueError(f"amount {tx.amount} is below the token's smallest unit: {tx}")
        tx.sent_ms = self.now_ms
        first = self.data.first_block_after(tx.sent_ms)
        block = first + self.rules["max_wait_blocks"]
        for k in range(self.rules["max_wait_blocks"]):
            if self.rng.random() < self._landing_chance(self.data.block_ts_ms(first + k) - tx.sent_ms):
                block = first + k
                break
        self._pending = (block, tx, raw)
        self.res.sent += 1
        return dataclasses.replace(tx)

    def _set_wake(self, ts_ms: float | None) -> None:
        if ts_ms is not None and (not _finite(ts_ms) or ts_ms <= self.now_ms):
            raise ValueError(f"wake_at takes a time later than now ({self.now_ms}) or None: {ts_ms}")
        self._wake_ms = ts_ms

    def _gas_usd(self, tip: int, ok: bool) -> float:
        gas = self.rules["gas_per_tx"] if ok else self.rules["gas_per_failed_tx"]
        wei = gas * (self.rules["base_fee_wei"] + tip)
        return wei / 1e18 * self._mid()

    def _execute(self, tx: Tx, raw: int, block: int, ts_ms: int, swaps_ahead: int) -> Fill:
        pool = self.pool
        self.res.landed += 1
        if block == self.data.first_block_after(tx.sent_ms):
            self.res.landed_in_target += 1
        fill = Fill(dataclasses.replace(tx), block, ts_ms, False, "", swaps_ahead=swaps_ahead)
        token_in, token_out = ("USDC", "WETH") if tx.buy else ("WETH", "USDC")
        held = self.balances[token_in]
        if abs(raw - held) <= max(1, held // 10**12):
            # "Everything you hold", read back from the balances in coins or USD: a float cannot carry
            # 18 decimals, so the amount comes back a hair above or below. Both mean all of it.
            raw = held
        if raw > held:
            fill.reason = "balance"
        else:
            fee = self.data.fee_pips(POOL, block)
            q = pool.quote_buy(raw, fee, tx.limit_price) if tx.buy else pool.quote_sell(raw, fee, tx.limit_price)
            if q.amount_in == 0 or q.amount_out == 0:
                fill.reason = "nothing_filled"
            else:
                pool.apply_swap(q.sqrt_price_after, q.liquidity_after, q.tick_after)
                self.balances[token_in] -= q.amount_in
                self.balances[token_out] += q.amount_out
                p = plain(pool, tx.buy, q)
                fill.ok, fill.usd, fill.coins, fill.price, fill.fee_usd = True, p.usd, p.coins, p.price, p.fee_usd
                self.res.volume_usd += p.usd
                self.res.pool_fees_usd += p.fee_usd
        fill.gas_usd = self._gas_usd(tx.tip, fill.ok)
        self.res.gas_usd += fill.gas_usd
        if fill.ok:
            self.res.succeeded += 1
        else:
            self.res.failed += 1
        return fill

    def _process_block(self, block: int, events: list) -> None:
        ts_ms = self.data.block_ts_ms(block)
        self.now_ms = ts_ms
        self.block = block
        mine = None
        if self._pending is not None and self._pending[0] == block:
            _, tx, raw = self._pending
            mine, self._pending = (tx, raw), None
        pool, fill, ahead, swaps = self.pool, None, 0, []
        for ev in events:
            if ev.kind == "swap":
                if mine and fill is None and mine[0].tip > (ev.tip or 0):
                    fill = self._execute(*mine, block, ts_ms, ahead)
                swaps.append(plain_swap(ev, pool))
                pool.apply_swap(ev.sqrt_price, ev.liquidity, ev.tick)
                ahead += 1
            else:
                pool.apply_liquidity(ev.tick_lower, ev.tick_upper, ev.liquidity_delta)
        if mine and fill is None:
            fill = self._execute(*mine, block, ts_ms, ahead)
        if fill and self.keep_fills:
            self.res.fills.append(fill)
        if swaps or fill:
            self._call(self.strategy.on_block, BlockView(block, ts_ms, swaps, fill))
        self._sample(ts_ms)

    def _sample(self, ts_ms: float) -> None:
        """Called after every event: equity curve, drawdown and the daily results."""
        eq = self._equity()
        res = self.res
        # Equity changes only at events, so the equity after the previous event is the equity at
        # every moment up to this one, a day boundary included.
        while self._day_end_ms <= ts_ms and self._day_end_ms < res.end_ms:
            res.daily_pnl.append((self._day_end_ms - DAY_MS, self._last_equity - self._day_open))
            self._day_open = self._last_equity
            self._day_end_ms += DAY_MS
        self._track_drawdown(eq, ts_ms)
        self._last_equity = eq
        if ts_ms >= self._next_sample_ms:
            res.equity_curve.append((int(ts_ms), eq))
            self._next_sample_ms = ts_ms - ts_ms % 60_000 + 60_000

    def _track_drawdown(self, eq: float, ts_ms: float) -> None:
        res = self.res
        if eq > self._peak[0]:
            self._peak = (eq, int(ts_ms))
        elif self._peak[0] - eq > res.max_drawdown_usd:
            res.max_drawdown_usd = self._peak[0] - eq
            res.max_drawdown_peak_ms, res.max_drawdown_trough_ms = self._peak[1], int(ts_ms)

    def _advance(self, ts_ms: float, before_block: int | None = None, inclusive: bool = False) -> None:
        """Runs what the strategy itself scheduled before the next recorded event at `ts_ms`, in time
        order: its landing in a block without recorded events (up to `ts_ms`, below `before_block`)
        and its wake-up (before `ts_ms`; at it with `inclusive`). A block goes before a wake-up at
        the same moment. One loop, because each callback may send or set a wake-up again."""
        while True:
            land_ms = None
            if self._pending is not None:
                block = self._pending[0]
                if block <= self.data.end_block and (before_block is None or block < before_block):
                    t = self.data.block_ts_ms(block)
                    land_ms = t if t <= ts_ms else None
            wake_ms = self._wake_ms
            if wake_ms is not None and not (wake_ms < ts_ms or (inclusive and wake_ms == ts_ms)):
                wake_ms = None
            if land_ms is not None and (wake_ms is None or land_ms <= wake_ms):
                self._process_block(self._pending[0], [])
            elif wake_ms is not None:
                self._wake_ms = None
                self.now_ms = wake_ms
                self._call(self.strategy.on_wake)
                self._sample(wake_ms)
            else:
                return

    # ---- the run ----------------------------------------------------------------------------

    def _stream(self):
        delay = self.rules["binance_delay_ms"]

        def blocks():
            for block, events in self.data.events():
                yield self.data.block_ts_ms(block), 0, block, events

        def quotes():
            for ts, bid, ask in self.data.binance():
                yield ts + delay, 1, (bid, ask, ts)

        return heapq.merge(blocks(), quotes(), key=lambda x: (x[0], x[1]))

    def run(self) -> Result:
        res = self.res
        start_ms = self.data.block_ts_ms(self.data.start_block)
        end_ms = self.data.block_ts_ms(self.data.end_block)
        self.now_ms = start_ms
        res.end_ms = end_ms
        started = False
        for item in self._stream():
            t = item[0]
            if t > end_ms:
                break
            is_block = item[1] == 0
            if not is_block and t < start_ms:  # a quote from before the start: seen, no callback
                self.now_ms, self.quote = t, item[2]
                continue
            if not started:  # the book is set before the first callback
                started = self._start(start_ms)
            if is_block:
                _, _, block, events = item
                self._advance(t, before_block=block)
                self._process_block(block, events)
            else:
                _, _, quote = item
                self._advance(t)
                self.now_ms = t
                self.quote = quote
                self._call(self.strategy.on_binance, quote[0], quote[1])
                self._sample(t)
        if not started:
            self._start(start_ms)
        self._advance(end_ms, inclusive=True)
        self.now_ms = end_ms
        res.never_landed = 1 if self._pending else 0
        res.equity_end = self._equity()
        res.pnl_usd = res.equity_end - res.equity_start
        self._track_drawdown(res.equity_end, end_ms)
        while self._day_end_ms < end_ms:  # days without a single event after their start
            res.daily_pnl.append((self._day_end_ms - DAY_MS, self._last_equity - self._day_open))
            self._day_open = self._last_equity
            self._day_end_ms += DAY_MS
        res.daily_pnl.append((self._day_end_ms - DAY_MS, res.equity_end - self._day_open))  # the last day, or part of one
        res.balances = self._plain_balances()
        res.equity_curve.append((int(end_ms), res.equity_end))
        return res

    def _start(self, start_ms: float) -> bool:
        """Sets the starting book at the first mid."""
        if self.quote is None:
            raise RuntimeError("no perpetual quote reached the engine before the start: the dataset is incomplete")
        mid = self._mid()
        self.balances["USDC"] = self.pool.quote_raw(self.start_book["usdc"])
        self.balances["WETH"] = self.pool.asset_raw(self.start_book["weth_usd"] / mid)
        self.hedge_coins = self.pool.asset_tokens(self.balances["WETH"])  # short exactly the WETH you hold
        self.hedge_entry = mid
        self.res.equity_start = self._equity()
        self._last_equity = self._day_open = self.res.equity_start
        self._peak = (self.res.equity_start, int(start_ms))
        self._day_end_ms = int(start_ms) + DAY_MS
        self.now_ms = max(self.now_ms, start_ms)
        return True


def run_backtest(data, strategy: Strategy, seed: int | None = None, keep_fills: bool = True) -> Result:
    """One run. Without a seed every run draws different landings, so results differ run to run."""
    return Backtest(data, strategy, seed, keep_fills).run()
