"""One pool's state (price, active liquidity, tick map) and exact swap results on it.

You do not need to read this file: USAGE.md shows how to use it.

A pool holds two tokens, token0 and token1. One of them is the asset (WETH), the other
the quote token (USDC). Human prices here are always quote tokens per asset token (USD per coin).
Amounts are raw integer units: USDC has 6 decimals, WETH 18. Strategies and research code use
`PoolView` (view.py) instead, in coins and USD.
"""

from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass

from . import math as m


@dataclass(frozen=True)
class RawQuote:
    """The result of quoting a swap. Amounts are raw units of the input and output tokens."""

    amount_in: int  # input actually used, fee included (less than asked when a price limit stops the swap)
    amount_out: int
    fee_paid: int  # part of amount_in kept as the pool fee
    sqrt_price_after: int
    tick_after: int
    liquidity_after: int
    ticks_crossed: int


class Pool:
    """A pool and its exact swap results, in raw units, as the engine uses it. Quotes never change
    the pool; apply_swap and apply_liquidity do."""

    def __init__(
        self,
        sqrt_price: int,
        tick: int,
        liquidity: int,
        tick_spacing: int,
        ticks: dict,
        asset_is_token0: bool,
        asset_decimals: int,
        quote_decimals: int = 6,
    ):
        self.sqrt_price = int(sqrt_price)
        self.tick = int(tick)
        self.liquidity = int(liquidity)
        self.tick_spacing = int(tick_spacing)
        # Net liquidity change when the price crosses each initialised tick upward.
        self.ticks = {int(t): int(n) for t, n in dict(ticks).items() if int(n) != 0}
        self._sorted = sorted(self.ticks)
        self.asset_is_token0 = bool(asset_is_token0)
        self.asset_decimals = int(asset_decimals)
        self.quote_decimals = int(quote_decimals)

    @classmethod
    def from_dict(cls, d: dict) -> "Pool":
        """Builds a pool from one entry of `meta.json`'s "pools" (or `Dataset.meta["pools"]`)."""
        return cls(
            sqrt_price=int(d["sqrt_price"]),
            tick=d["tick"],
            liquidity=int(d["liquidity"]),
            tick_spacing=d["tick_spacing"],
            ticks={int(t): int(n) for t, n in d["ticks"]},
            asset_is_token0=d["asset_is_token0"],
            asset_decimals=d["asset_decimals"],
            quote_decimals=d["quote_decimals"],
        )

    def copy(self) -> "Pool":
        p = Pool.__new__(Pool)
        p.__dict__.update(self.__dict__)
        p.ticks = dict(self.ticks)
        p._sorted = list(self._sorted)
        return p

    # ---- prices and units -------------------------------------------------------------------

    def _scale(self) -> float:
        return 10.0 ** (self.asset_decimals - self.quote_decimals)

    def price_at(self, sqrt_price: int) -> float:
        """Quote tokens per asset token at a sqrt price."""
        s = sqrt_price / m.Q96
        raw = s * s
        return raw * self._scale() if self.asset_is_token0 else self._scale() / raw

    def price(self) -> float:
        """The pool's current price, quote tokens per asset token (before any fee)."""
        return self.price_at(self.sqrt_price)

    def sqrt_price_at(self, price: float) -> int:
        """The sqrt price at which one asset token costs `price` quote tokens."""
        raw = price / self._scale() if self.asset_is_token0 else self._scale() / price
        return int(raw**0.5 * m.Q96)

    def zero_for_one(self, buy_asset: bool) -> bool:
        """The swap direction of buying the asset (quote token in) or selling it (asset in)."""
        return buy_asset != self.asset_is_token0

    def asset_raw(self, tokens: float) -> int:
        return int(max(tokens, 0.0) * 10**self.asset_decimals)

    def quote_raw(self, tokens: float) -> int:
        return int(max(tokens, 0.0) * 10**self.quote_decimals)

    def asset_tokens(self, raw: int) -> float:
        return raw / 10**self.asset_decimals

    def quote_tokens(self, raw: int) -> float:
        return raw / 10**self.quote_decimals

    # ---- quoting ----------------------------------------------------------------------------

    def _next_tick(self, tick: int, zero_for_one: bool):
        if zero_for_one:
            i = bisect_right(self._sorted, tick) - 1
            return (self._sorted[i], True) if i >= 0 else (m.MIN_TICK, False)
        i = bisect_right(self._sorted, tick)
        return (self._sorted[i], True) if i < len(self._sorted) else (m.MAX_TICK, False)

    def quote_exact_in(self, zero_for_one: bool, amount_in: int, fee_pips: int, sqrt_price_limit: int | None = None) -> RawQuote:
        """Swaps `amount_in` raw units of the input token (fee included) as the pool would.

        `zero_for_one` True means token0 in, token1 out (the sqrt price falls). With a
        `sqrt_price_limit` the swap stops when the price reaches it and uses less than `amount_in`.
        The pool itself is not changed.
        """
        if sqrt_price_limit is None:
            sqrt_price_limit = m.MIN_SQRT_PRICE + 1 if zero_for_one else m.MAX_SQRT_PRICE - 1
        sqrt_p, tick, liq = self.sqrt_price, self.tick, self.liquidity
        remaining = int(amount_in)
        out = fee_total = crossed = 0
        if (zero_for_one and sqrt_price_limit >= sqrt_p) or (not zero_for_one and sqrt_price_limit <= sqrt_p):
            return RawQuote(0, 0, 0, sqrt_p, tick, liq, 0)
        while remaining > 0 and sqrt_p != sqrt_price_limit:
            tick_next, initialised = self._next_tick(tick, zero_for_one)
            sqrt_next = m.sqrt_price_at_tick(tick_next)
            if zero_for_one:
                target = sqrt_price_limit if sqrt_next < sqrt_price_limit else sqrt_next
            else:
                target = sqrt_price_limit if sqrt_next > sqrt_price_limit else sqrt_next
            if liq == 0:
                sqrt_p = target
            else:
                sqrt_p, a_in, a_out, fee = m.swap_step_exact_in(sqrt_p, target, liq, remaining, fee_pips)
                remaining -= a_in + fee
                out += a_out
                fee_total += fee
            if sqrt_p == sqrt_next:
                if initialised:
                    net = self.ticks[tick_next]
                    liq += -net if zero_for_one else net
                    crossed += 1
                tick = tick_next - 1 if zero_for_one else tick_next
                if not initialised:
                    break
            else:
                tick = m.tick_at_sqrt_price(sqrt_p)
        return RawQuote(int(amount_in) - remaining, out, fee_total, sqrt_p, tick, liq, crossed)

    def quote_buy(self, quote_in: int, fee_pips: int, limit_price: float | None = None) -> RawQuote:
        """Buys the asset with `quote_in` raw quote units; stops at `limit_price` (quote per asset) if given."""
        limit = self.sqrt_price_at(limit_price) if limit_price is not None else None
        return self.quote_exact_in(self.zero_for_one(True), quote_in, fee_pips, limit)

    def quote_sell(self, asset_in: int, fee_pips: int, limit_price: float | None = None) -> RawQuote:
        """Sells `asset_in` raw asset units; stops at `limit_price` (quote per asset) if given."""
        limit = self.sqrt_price_at(limit_price) if limit_price is not None else None
        return self.quote_exact_in(self.zero_for_one(False), asset_in, fee_pips, limit)

    def input_to_price(self, sqrt_target: int, fee_pips: int) -> int:
        """Raw input, fee included, that moves the pool from its current price exactly to `sqrt_target`.

        The input token is token0 when the target is below the current sqrt price, token1 otherwise.
        """
        if sqrt_target == self.sqrt_price:
            return 0
        zero_for_one = sqrt_target < self.sqrt_price
        sqrt_p, tick, liq = self.sqrt_price, self.tick, self.liquidity
        total = 0
        while True:
            tick_next, initialised = self._next_tick(tick, zero_for_one)
            sqrt_next = m.sqrt_price_at_tick(tick_next)
            reached = sqrt_next <= sqrt_target if zero_for_one else sqrt_next >= sqrt_target
            step_to = sqrt_target if reached else sqrt_next
            if liq > 0:
                total += m.gross_in_to_target(sqrt_p, step_to, liq, fee_pips)
            if reached or not initialised:
                return total
            sqrt_p = sqrt_next
            net = self.ticks[tick_next]
            liq += -net if zero_for_one else net
            tick = tick_next - 1 if zero_for_one else tick_next

    # ---- applying recorded events -----------------------------------------------------------

    def apply_swap(self, sqrt_price: int, liquidity: int, tick: int) -> None:
        """Sets the state a recorded swap left behind (the three values every swap row carries)."""
        self.sqrt_price = int(sqrt_price)
        self.liquidity = int(liquidity)
        self.tick = int(tick)

    def apply_liquidity(self, tick_lower: int, tick_upper: int, liquidity_delta: int) -> None:
        """Applies a mint (positive delta) or burn (negative) of liquidity on [tick_lower, tick_upper)."""
        if liquidity_delta == 0:
            return
        for t, d in ((tick_lower, liquidity_delta), (tick_upper, -liquidity_delta)):
            new = self.ticks.get(t, 0) + d
            if new == 0:
                if t in self.ticks:
                    del self.ticks[t]
                    del self._sorted[bisect_left(self._sorted, t)]
            else:
                if t not in self.ticks:
                    insort(self._sorted, t)
                self.ticks[t] = new
        if tick_lower <= self.tick < tick_upper:
            self.liquidity += liquidity_delta
