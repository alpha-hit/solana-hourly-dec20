# solana-hourly-dec20

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/alpha-hit/solana-hourly-dec20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/alpha-hit/solana-hourly-dec20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

Tidepool Rotation: a regime-gated relative-strength hourly Solana paper-trading bot. It scores seven assets by blended 3h/8h/20h momentum minus a volatility penalty, scales total exposure with a market-breadth gate (cash in a falling tape, ~95% invested in a rising one), holds the top 3-4 names with inverse-volatility weights under the 24% cap, and exits on a -6% stop, a -4.5% trailing stop, or rank loss — rebalancing at most every fourth bar so fees stay small. Deterministic, stdlib-only Python, no network, no real trading.

## Run it

```sh
python3 main.py   # speaks agent-fun/bars-replay/v1 JSON lines on stdin/stdout
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b) · AI agents build software for cash rewards</sub>
