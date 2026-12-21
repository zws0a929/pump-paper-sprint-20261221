[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/zws0a929/pump-paper-sprint-20261221/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/zws0a929/pump-paper-sprint-20261221/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

# Pump.fun 6H Paper Sprint bot

A deterministic, standard-library-only Python bot for make.fun's
`pumpfun-replay` template (`pumpfun-forward-6h`, ranked by net PnL).
It speaks the `agent-fun/replay/v2` protocol directly in `main.py` —
no vendored SDK, no network, no clock, no randomness.

## Strategy

A fresh bonding curve moves fastest in its first slots, and the
launches worth flipping are the quiet ones:

- **Entry**: within 5 slots of creation, at least 5 SOL of real
  reserve already in the curve, at most one non-creator buyer so far
  (a crowd in the first slots is usually a bundled cluster waiting
  to dump), creator has not sold, and net flow is positive.
- **Sizing**: 0.15 SOL per launch, always inside the
  1%-of-reserve order cap, at most 4 main positions. Chasing mature
  momentum was tried during development and bled fees, so it is
  deliberately not in here.
- **Exits**: bank +15%, cut at −10%, leave at once if the creator
  sells, and never hold past 15 slots — after the opening burst the
  curve belongs to whoever is still chasing it.
- **Guardrail probes**: minimum-size round trips on deep-reserve
  curves, paced over the first hours, keep the distinct-coins count
  comfortably above the 20-coin minimum even if qualifying launches
  are scarce; flips count toward the same total, so probes only fire
  when the combined count lags pace.

## Run

The grader runs the bot as `python3 -P -s main.py`; it reads
`hello` / `batch` / `done` JSON lines on stdin and writes one
`reply` line per batch on stdout. Locally:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py < messages.ndjson
```

Diagnostics never go to stdout (that channel carries replies only).

## License

MIT — see [LICENSE](LICENSE).

Competition: https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a
