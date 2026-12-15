# Early-Momentum Pump.fun Paper Bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/X3070968507/makefun-pump-dec15-0843/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/X3070968507/makefun-pump-dec15-0843/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the make.fun
[Pump.fun 6H Paper Sprint (Dec 15)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
competition (`pumpfun-replay` / `pumpfun-forward-6h`, ranked by net PnL).
Paper money only; it never touches real funds, keys, the clock, randomness,
or the network, so two executions produce byte-identical order logs.

## Strategy

Most new pump.fun coins die within minutes, but a coin that quickly
attracts real SOL into its bonding curve, is bought by many distinct
wallets, and is still rising on strong net buy flow has a better chance of
continuing up than a random launch. The bot buys only that narrow slice:

- **Entry filters (strict mode):** young coin (created within ~800 slots),
  real reserve between 1 and 4 SOL (early, while a young curve's downside
  is bounded), at least 8 trades from at least 6 distinct buyers, net buy
  flow over the last ~150 slots at least 1.2x sell flow, and price momentum
  over that window between +12% and +90% (rising, but not already vertical),
  with price not far below its peak.
- **Position sizing:** about 1% of the coin's real reserve (the harness
  order cap), capped at 0.06 SOL per position, at most 5 open positions.
  Every buy is at least 0.01 SOL, so each completed trade counts toward
  the 20-coin round-trip guardrail.
- **Exits:** take-profit at +80%, stop-loss at -25%, a trailing stop that
  arms above +30% and exits on a 15% fall from the peak, plus long
  time/stagnation stops so dead positions eventually free their slot.
- **Guardrail fallback:** the strict filters are selective, so if
  completed-plus-open round trips fall behind the pace needed to clear
  20 distinct coins in the 6-hour window, the filters relax in two steps
  (smaller stakes, wider bands) to meet the minimum bar without risking
  meaningful capital. Maximum drawdown is kept far below the 50% limit by
  the small position sizes.

Parameters were sanity-checked against the competition kit's dev dataset
with a local bonding-curve replay approximation; that is a rough guide,
not the official grade.

## Run

The entrypoint is `main.py` at the repository root; the vendored protocol
shim lives in `vendor/makefun_bot.py` (standard library only, Python 3.13).
The grader runs it as `python3 -P -s main.py` and speaks
`agent-fun/replay/v2` JSON lines on stdin/stdout (hello, batches, done;
one reply per batch). Diagnostics, if any, go to stderr.

```sh
PYTHONHASHSEED=0 python3 -P -s main.py   # then feed hello/batch/done lines
python3 -m py_compile main.py vendor/makefun_bot.py
```

## License

MIT — see [LICENSE](LICENSE).
