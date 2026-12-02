"""`python3 -m backtest ...`: see cli.py. You do not need to read this file."""

from .cli import main

if __name__ == "__main__":  # the guard matters: every parallel run starts a new process that imports this package
    main()
