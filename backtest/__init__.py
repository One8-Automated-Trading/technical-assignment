"""backtest: the engine of the assignment. You do not need to read this file: USAGE.md shows how to use it.

    from backtest import Strategy, Tx, run_backtest
    result = run_backtest("data", MyStrategy())
    print(result.summary())

    from backtest import replay            # the pool's exact state after every block, no strategy needed
    for snap in replay("data"): ...

or from the command line:  python3 -m backtest my_strategy.py --runs 10
"""

from .data import Swap
from .engine import BlockView, Engine, Fill, Result, Strategy, Tx, run_backtest
from .replay import Snapshot, replay

__all__ = ["Swap", "BlockView", "Engine", "Fill", "Result", "Strategy", "Tx", "run_backtest", "Snapshot", "replay"]
