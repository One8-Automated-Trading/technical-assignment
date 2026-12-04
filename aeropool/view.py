"""The pool in coins and USD: what `engine.pool` and `replay`'s `snap.pool` are.

You do not need to read this file: USAGE.md shows how to use it.
"""

import math
from dataclasses import dataclass

from .pool import Pool, RawQuote


@dataclass(frozen=True)
class Quote:
    """What a swap would do. The pool fee is inside `usd` and `coins`, as the pool takes it."""

    buy: bool  # True: USDC in, WETH out. False: WETH in, USDC out
    usd: float  # buy: USDC paid. sell: USDC received
    coins: float  # buy: WETH received. sell: WETH paid
    price: float  # usd / coins, USD per WETH, pool fee included; 0.0 when nothing fills
    fee_usd: float  # the pool fee inside it, in USD
    price_after: float  # the pool price after the swap, USD per WETH


def fee_pips(fee_bp: float) -> int:
    return int(round(fee_bp * 100))


def raw_in(pool: Pool, buy: bool, amount: float) -> int:
    """`amount` USD (buy) or coins (sell) as raw units of the input token."""
    return pool.quote_raw(amount) if buy else pool.asset_raw(amount)


def plain(pool: Pool, buy: bool, q: RawQuote) -> Quote:
    """A raw quote in coins and USD."""
    if q.amount_in == 0 or q.amount_out == 0:
        return Quote(buy, 0.0, 0.0, 0.0, 0.0, pool.price_at(q.sqrt_price_after))
    if buy:
        usd, coins = pool.quote_tokens(q.amount_in), pool.asset_tokens(q.amount_out)
        fee_usd = usd * q.fee_paid / q.amount_in
    else:
        usd, coins = pool.quote_tokens(q.amount_out), pool.asset_tokens(q.amount_in)
        fee_usd = usd * q.fee_paid / (q.amount_in - q.fee_paid)  # the fee is in coins, worth usd per coin swapped
    return Quote(buy, usd, coins, usd / coins, fee_usd, pool.price_at(q.sqrt_price_after))


def _price(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a price above 0: {value}")
    return float(value)


class PoolView:
    """Read-only: the pool's price and exact swap quotes, in coins and USD. A quote never changes the pool.

    `fee_now` gives the pool fee a quote uses when it is not given (`fee_bp=`): in a strategy the fee
    of the block a send now aims at, in `replay` the fee of the snapshot's block.
    """

    __slots__ = ("_pool", "_fee_now")

    def __init__(self, pool: Pool, fee_now):
        object.__setattr__(self, "_pool", pool)
        object.__setattr__(self, "_fee_now", fee_now)

    def __setattr__(self, name, value):
        raise AttributeError("the pool is read-only")

    def _fee(self, fee_bp: float | None) -> int:
        fee = self._fee_now() if fee_bp is None else fee_bp
        if isinstance(fee, bool) or not isinstance(fee, (int, float)) or not math.isfinite(fee) or fee < 0:
            raise ValueError(f"fee_bp must be a fee in bp, 0 or more: {fee}")
        return fee_pips(fee)

    def price(self) -> float:
        """The pool price now, USD per WETH, before the pool fee."""
        return self._pool.price()

    def quote_buy(self, *, usd: float, limit_price: float | None = None, fee_bp: float | None = None) -> Quote:
        """What buying WETH with `usd` USDC would do now. With `limit_price` it stops there, and `usd`
        of the quote is what it used, at most what you asked."""
        limit = None if limit_price is None else _price("limit_price", limit_price)
        p = self._pool
        return plain(p, True, p.quote_buy(raw_in(p, True, usd), self._fee(fee_bp), limit))

    def quote_sell(self, *, coins: float, limit_price: float | None = None, fee_bp: float | None = None) -> Quote:
        """What selling `coins` WETH would do now. With `limit_price` it stops there, and `coins` of the
        quote is what it used, at most what you asked."""
        limit = None if limit_price is None else _price("limit_price", limit_price)
        p = self._pool
        return plain(p, False, p.quote_sell(raw_in(p, False, coins), self._fee(fee_bp), limit))

    def quote_to_price(self, price: float, fee_bp: float | None = None) -> Quote:
        """The swap that moves the pool exactly to `price`: a buy when `price` is above the pool price,
        a sell when it is below. Nothing fills when the pool is already there."""
        price = _price("price", price)
        p = self._pool
        fee = self._fee(fee_bp)
        buy = price > p.price()
        raw = p.input_to_price(p.sqrt_price_at(price), fee)
        q = p.quote_buy(raw, fee, price) if buy else p.quote_sell(raw, fee, price)
        return plain(p, buy, q)
