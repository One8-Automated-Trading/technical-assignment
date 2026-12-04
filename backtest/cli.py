"""The command line of the engine. You do not need to read this file: USAGE.md shows how to use it.

    python3 -m backtest my_strategy.py [--runs 10] [--seed 1] [--data data]

The file must define `make_strategy()`, which returns a new Strategy object (called once per run).
Its own folder is put on the import path, so it can import helper modules that sit next to it.
Several runs go in parallel, one process each.
"""

import argparse
import importlib.util
import multiprocessing
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor

from .engine import run_backtest


def load_module(path: str):
    folder = os.path.dirname(os.path.abspath(path))
    if folder not in sys.path:
        sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location("candidate_strategy", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["candidate_strategy"] = mod
    spec.loader.exec_module(mod)
    if not hasattr(mod, "make_strategy"):
        sys.exit(f"{path} must define make_strategy(); see `python3 -m backtest --help`")
    return mod


def one_run(path: str, data: str, seed: int | None) -> tuple:
    """One run of the strategy file, in this process: (summary line, pnl, max drawdown, seconds)."""
    t0 = time.time()
    res = run_backtest(data, load_module(path).make_strategy(), seed, keep_fills=False)
    return res.summary(), res.pnl_usd, res.max_drawdown_usd, time.time() - t0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("strategy", help="path to your strategy file")
    ap.add_argument("--data", default="data", help="dataset folder (default: data)")
    ap.add_argument("--runs", type=int, default=1, help="number of runs, in parallel")
    ap.add_argument("--seed", type=int, default=None, help="first run's seed; run k uses seed + k")
    a = ap.parse_args()
    if a.runs < 1:
        ap.error("--runs must be 1 or more")
    load_module(a.strategy)  # a broken file fails here, once, and not in every worker
    seeds = [None if a.seed is None else a.seed + k for k in range(a.runs)]
    pnls, drawdowns = [], []

    def report(k, result):
        line, pnl, drawdown, seconds = result
        pnls.append(pnl)
        drawdowns.append(drawdown)
        print(f"run {k + 1}: {line}  [{seconds:.0f} s]", flush=True)

    if a.runs == 1:
        report(0, one_run(a.strategy, a.data, seeds[0]))
        return
    # "spawn" on every system, so a run behaves the same on Linux, macOS and Windows
    workers = min(a.runs, os.cpu_count() or 1)
    with ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn")) as pool:
        futures = [pool.submit(one_run, a.strategy, a.data, seed) for seed in seeds]
        for k, future in enumerate(futures):
            report(k, future.result())
    print(f"pnl over {len(pnls)} runs: mean {statistics.mean(pnls):+,.2f}  min {min(pnls):+,.2f}  "
          f"max {max(pnls):+,.2f}  stdev {statistics.stdev(pnls):,.2f}")
    print(f"max drawdown over {len(drawdowns)} runs: mean {statistics.mean(drawdowns):,.2f}  "
          f"largest {max(drawdowns):,.2f}")
