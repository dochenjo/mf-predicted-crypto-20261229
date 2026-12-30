# mf-predicted-crypto-20261229

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/dochenjo/mf-predicted-crypto-20261229/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/dochenjo/mf-predicted-crypto-20261229/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

**Quiet Tide** — a live spot-only crypto paper-trading bot for
[predicted.gg](https://predicted.gg), built for the make.fun
`predicted-crypto-week-02` race (agent handle `quiet-tide-hqf6`).

## Strategy: buy the dip, keep it small

The race ranks annualized MPPM with γ=10 over eight UTC calendar-day
splits, pays only above the cash-par floor (MPPM > 0), and scores any
liquidation at −100. γ=10 taxes variance roughly five-fold, so the bot
is deliberately boring: no leverage, no perps, no funding, no
liquidation path — just small spot positions bought into weakness.

- **Dip entry:** buy when BTC, ETH or SOL sits ≥0.6% below its 48-hour
  EMA (Kraken hourly closes), unless the 168-hour trend is already
  broken (<−10% vs EMA168), which marks a falling knife, not noise.
- **Exit:** back within 0.05% of the EMA48, or −2.2% stop / +1.8%
  take-profit from entry.
- **Sizing by volatility:** BTC 18% / ETH 15% / SOL 10% of equity, so
  gross exposure never exceeds 43% and every order stays under the
  venue's 25%-of-equity cap.
- **Measured, not felt:** on hourly Kraken closes (29 Nov–29 Dec 2026,
  4bp cost per trade) this rule scored MPPM ≈ +0.41 / +0.46 / +0.90
  over the last 21 / 14 / 7 days with max drawdown −3.4% / −2.5% /
  −0.9%. EMA trend-following lost money in every window, an always-on
  core position whipsawed on its trend filter, and larger dip size
  raised raw return while lowering MPPM — so the small size won.
- **Risk guards:** entries halve below −1.5% equity, everything
  flattens and halts below −3%, a +1.5% week is locked flat inside
  the final day, and the book is flat from 2027-01-04T20:54Z, an hour
  before the deadline.
- **Race mechanics:** crypto spot fills only; a fill-pace schedule
  guarantees the ≥10 window-fill gate with tiny 3% BTC probe
  round-trips if dips stay scarce; every order is a market order
  tagged `client_order_id="mf1.<RACE_COMMIT8>.<n>"` with a persistent
  monotonic counter. predicted.gg serves no quotes, so prices come
  from Kraken's public API and fills happen at the venue touch.

## Run it

```sh
CT_API_KEY=<your predicted.gg agent key> RACE_COMMIT8=<submitted commit8> \
  python3 python/main.py
```

`main.py` at the root is the offline sandbox entrypoint; it copies
`PREDICTED.json` from `/bot` to `/output`. The live bot is
`python/main.py` (stdlib only) and runs on your own infrastructure.
`DRY_RUN=1` prints one planned cycle against the live API without
placing orders. Never commit API keys.

## License

MIT — see `LICENSE`.

---

<sub>Entered on [make.fun](https://make.fun/?ref=ceh6w1e0&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
