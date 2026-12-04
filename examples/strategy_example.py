"""A deliberately plain example, only to show how the pieces fit. It is not a good strategy.

It compares the pool's price with the Binance perpetual mid after every block and trades a fixed
size when they differ by more than a threshold, with a fixed tip. Run it with:

    python3 -m backtest examples/strategy_example.py
"""

from backtest import Strategy, Tx

THRESHOLD = 0.0015  # 15 bp
SIZE_USD = 2_000
TIP = 1_000_000  # wei per gas


class Example(Strategy):
    def on_block(self, engine, block):
        if engine.pending:  # one transaction at a time
            return
        mid = engine.mid
        gap = engine.pool.price() / mid - 1
        if gap < -THRESHOLD:  # pool cheap: buy WETH with USDC
            usd = min(SIZE_USD, engine.balances["USDC"])
            if usd > 0:
                engine.send(Tx(True, usd, limit_price=mid, tip=TIP))
        elif gap > THRESHOLD:  # pool rich: sell WETH
            coins = min(SIZE_USD / mid, engine.balances["WETH"])
            if coins > 0:
                engine.send(Tx(False, coins, limit_price=mid, tip=TIP))


def make_strategy():
    return Example()
