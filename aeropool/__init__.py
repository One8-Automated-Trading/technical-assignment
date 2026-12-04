"""aeropool: exact swap results on the WETH/USDC pool. You do not need to read this file: USAGE.md shows how to use it.

`PoolView` (coins and USD) is what a strategy gets as `engine.pool`; `Pool` (raw units) is the engine's own.
"""

from .pool import Pool, RawQuote
from .view import PoolView, Quote
from . import math

__all__ = ["Pool", "RawQuote", "PoolView", "Quote", "math"]
