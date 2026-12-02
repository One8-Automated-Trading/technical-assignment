"""Exact concentrated-liquidity swap math in Python integers.

You do not need to read or use this file: aeropool.Pool does (USAGE.md).

The same arithmetic the pool contracts use (TickMath, SqrtPriceMath, SwapMath, FullMath): every
result is exact to the last unit. Prices are square roots in Q64.96 fixed point ("sqrt price"):
sqrt_price = sqrt(token1 per token0, in raw units) * 2**96. Fees are in pips: 1 pip = 1e-6, so
100 pips = 1 bp.
"""

MIN_TICK = -887_272
MAX_TICK = 887_272
PIPS = 1_000_000
Q96 = 1 << 96
MIN_SQRT_PRICE = 4_295_128_739
MAX_SQRT_PRICE = 1461446703485210103287273052203988822378723970342
_U256_MAX = (1 << 256) - 1

_TICK_FACTORS = (
    (0x2, 0xFFF97272373D413259A46990580E213A),
    (0x4, 0xFFF2E50F5F656932EF12357CF3C7FDCC),
    (0x8, 0xFFE5CACA7E10E4E61C3624EAA0941CD0),
    (0x10, 0xFFCB9843D60F6159C9DB58835C926644),
    (0x20, 0xFF973B41FA98C081472E6896DFB254C0),
    (0x40, 0xFF2EA16466C96A3843EC78B326B52861),
    (0x80, 0xFE5DEE046A99A2A811C461F1969C3053),
    (0x100, 0xFCBE86C7900A88AEDCFFC83B479AA3A4),
    (0x200, 0xF987A7253AC413176F2B074CF7815E54),
    (0x400, 0xF3392B0822B70005940C7A398E4B70F3),
    (0x800, 0xE7159475A2C29B7443B29C7FA6E889D9),
    (0x1000, 0xD097F3BDFD2022B8845AD8F792AA5825),
    (0x2000, 0xA9F746462D870FDF8A65DC1F90E061E5),
    (0x4000, 0x70D869A156D2A1B890BB3DF62BAF32F7),
    (0x8000, 0x31BE135F97D08FD981231505542FCFA6),
    (0x10000, 0x9AA508B5B7A84E1C677DE54F3E99BC9),
    (0x20000, 0x5D6AF8DEDB81196699C329225EE604),
    (0x40000, 0x2216E584F5FA1EA926041BEDFE98),
    (0x80000, 0x48A170391F7DC42444E8FA2),
)


def mul_div(a: int, b: int, d: int) -> int:
    """floor(a * b / d)."""
    return a * b // d


def mul_div_up(a: int, b: int, d: int) -> int:
    """ceil(a * b / d)."""
    return -(-(a * b) // d)


def sqrt_price_at_tick(tick: int) -> int:
    """The sqrt price at a tick boundary (TickMath.getSqrtRatioAtTick)."""
    a = abs(tick)
    if a > MAX_TICK:
        raise ValueError("tick out of range")
    ratio = 0xFFFCB933BD6FAD37AA2D162D1A594001 if a & 1 else 1 << 128
    for bit, factor in _TICK_FACTORS:
        if a & bit:
            ratio = (ratio * factor) >> 128
    if tick > 0:
        ratio = _U256_MAX // ratio
    return (ratio >> 32) + (1 if ratio & 0xFFFFFFFF else 0)


def tick_at_sqrt_price(sqrt_price: int) -> int:
    """The greatest tick whose sqrt price is <= `sqrt_price` (TickMath.getTickAtSqrtRatio)."""
    lo, hi = MIN_TICK, MAX_TICK
    while lo < hi:
        mid = lo + (hi - lo + 1) // 2
        if sqrt_price_at_tick(mid) <= sqrt_price:
            lo = mid
        else:
            hi = mid - 1
    return lo


def amount0_delta(a: int, b: int, liquidity: int, round_up: bool) -> int:
    """Token0 between two sqrt prices at a given liquidity."""
    if a > b:
        a, b = b, a
    num1 = liquidity << 96
    num2 = b - a
    if round_up:
        return -(-mul_div_up(num1, num2, b) // a)
    return mul_div(num1, num2, b) // a


def amount1_delta(a: int, b: int, liquidity: int, round_up: bool) -> int:
    """Token1 between two sqrt prices at a given liquidity."""
    if a > b:
        a, b = b, a
    if round_up:
        return mul_div_up(liquidity, b - a, Q96)
    return mul_div(liquidity, b - a, Q96)


def _next_sqrt_from_amount0(sqrt_price: int, liquidity: int, amount: int) -> int:
    if amount == 0:
        return sqrt_price
    num1 = liquidity << 96
    return -(-(num1 * sqrt_price) // (num1 + amount * sqrt_price))


def _next_sqrt_from_amount1(sqrt_price: int, liquidity: int, amount: int) -> int:
    return sqrt_price + mul_div(amount, Q96, liquidity)


def swap_step_exact_in(sqrt_cur: int, sqrt_target: int, liquidity: int, amount_remaining: int, fee_pips: int):
    """One step of an exact-input swap inside one liquidity range (SwapMath.computeSwapStep).

    Returns (sqrt_next, amount_in, amount_out, fee_amount); amount_in excludes the fee.
    """
    zero_for_one = sqrt_cur >= sqrt_target
    less_fee = mul_div(amount_remaining, PIPS - fee_pips, PIPS)
    if zero_for_one:
        to_target = amount0_delta(sqrt_target, sqrt_cur, liquidity, True)
    else:
        to_target = amount1_delta(sqrt_cur, sqrt_target, liquidity, True)
    if less_fee >= to_target:
        sqrt_next = sqrt_target
    elif zero_for_one:
        sqrt_next = _next_sqrt_from_amount0(sqrt_cur, liquidity, less_fee)
    else:
        sqrt_next = _next_sqrt_from_amount1(sqrt_cur, liquidity, less_fee)
    is_max = sqrt_next == sqrt_target
    if zero_for_one:
        amount_in = to_target if is_max else amount0_delta(sqrt_next, sqrt_cur, liquidity, True)
        amount_out = amount1_delta(sqrt_next, sqrt_cur, liquidity, False)
    else:
        amount_in = to_target if is_max else amount1_delta(sqrt_cur, sqrt_next, liquidity, True)
        amount_out = amount0_delta(sqrt_cur, sqrt_next, liquidity, False)
    if is_max:
        fee = mul_div_up(amount_in, fee_pips, PIPS - fee_pips)
    else:
        fee = amount_remaining - amount_in
    return sqrt_next, amount_in, amount_out, fee


def gross_in_to_target(sqrt_cur: int, sqrt_target: int, liquidity: int, fee_pips: int) -> int:
    """Input, fee included, that moves one range of `liquidity` from `sqrt_cur` exactly to `sqrt_target`."""
    if sqrt_cur >= sqrt_target:
        net = amount0_delta(sqrt_target, sqrt_cur, liquidity, True)
    else:
        net = amount1_delta(sqrt_cur, sqrt_target, liquidity, True)
    return net + mul_div_up(net, fee_pips, PIPS - fee_pips)
