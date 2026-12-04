# Technical assignment

## The task

You trade the WETH/USDC pool of Aerodrome on Base in a backtest over 13 days and 3 hours of its
recorded history, 2026-11-06 21:00 to 11-20 00:00 UTC. This seemingly arbitrary time window is
chosen for its consistent pool contract settings. Alongside it you get the best bid and ask of the
Binance ETHUSDT perpetual for the same period. You trade only by swapping on the pool; Binance is
information only.

You start with 100,000 USDC, WETH worth 100,000 USD and a short of that WETH on the perpetual,
which keeps its size until the end. Your result is the change in value of all three, minus gas
(`RULES.md`, "Your book and your result"). Only this start is fixed: how much risk you take from
there is yours to choose, and to justify in your report.

We ask for three things:

1. **A strategy** that runs on the backtest engine.
2. **Strategy performance review** How well does your strategy perform? What tradeoffs did you make?
3. **Continuity review** Thirteen days is a small sample of one market. How much of your
   strategy performance do you expect to hold beyond these days, and why?

We evaluate your strategy, as you hand it in, on a holdout: data of the same pool and perpetual
that is not in `data/`.

## What we are looking for

This is a test of how you think, not a contest for the highest result. We want to see how you
reason: what you look at first, what you choose to do and what to leave out, and why. What you
hand in is the starting point of a short conversation with us, in which you walk us through it.

Plan for 2 to 3 hours, and stop there. You will not get to everything, and you are not expected
to: prioritise. Assumptions are fine; state them. Where something needed more time, say so, and
say what you would have done with it: the ideas you did not get to and the directions you would
have pursued, most important first.

The method is yours, and so are the tools. AI tools are allowed and expected.

## What to read, what to use, what to ignore

| | |
|---|---|
| **Read** | This page, `USAGE.md` (how to use the tools), `RULES.md` (what the engine does), `DATA.md` (the columns) |
| **Start from** | `examples/strategy_example.py` (a complete strategy), `data/swaps.csv.gz` and `data/pool.csv.gz` (the pool as plain tables) |
| **Use, do not read** | `backtest/` (the backtest engine) and `aeropool/` (the pool code: computes exact swap results). `USAGE.md` shows everything you need from them |
| **Run once, at the end** | `skills/session-log/` (see "What you hand in") |

## Getting started

The engine needs Python 3.10 or later and nothing else; your research code may use any package.
From this folder (on Windows `py -3` instead of `python3`):

```
python3 -m backtest examples/strategy_example.py
```

If it prints a result line within a minute, everything works.

## What you hand in

1. **Your strategy**: a file with `make_strategy()`, like the example. It runs with
   `python3 -m backtest <file>` from this folder, on the engine as shipped. It may import your own
   modules from the same folder; include them.
2. **A report**, PDF or Markdown, at most 2 pages: the three points of "The task", and what you
   would do next with more time or more data.
3. **Your research code**, in a folder `research/`: the scripts and notebooks behind every number,
   table and chart in the report, dead ends included. A short `README.md` in it says which file
   produces which result, how to run it, and what it needs beyond the standard library. Leave the
   data out; we have it.
4. **Your AI sessions, whole**: the `submission/` folder that the session-log skill writes. At the
   end, ask your AI tool to follow `skills/session-log/SKILL.md`, or run
   `python3 skills/session-log/scripts/export_sessions.py --project .` yourself. It copies every
   session that worked on the assignment as your AI app stored it (your prompts, the AI's replies,
   the tools it ran and their output) and lists anything in them that looks like a password or
   key, for you to check. If you used no AI tool, say so in the report.

## Questions

If something in the data or the engine looks wrong or unclear, ask us.
