# v1 post-mortem (2026-05-20 to 2026-12-02)

v1 mirrored Situational Awareness LP's Q1 2026 13F with $1,000 of paper money.
It was retired after 143 days.

| | v1 as recorded | v1 marked correctly | SPY, same $1,000 |
|---|---|---|---|
| Value on 2026-12-02 | $851.19 | ~$863.80 | ~$1,002 |
| Return | -14.88% | ~-13.6% | +0.23% |

Realized stats from the last journal: Sharpe -0.90, max drawdown -24.5%,
beta 1.21, up capture 1.40, down capture 1.53.

## What went wrong

1. **It never traded.** The seed bought the 13F weights on day one. Every night
   after that, Black-Litterman produced a rebalance list (by December it wanted
   MSFT +12pp and GOOG +11pp) and the journal printed it. No code ever executed
   it. For 143 days v1 was a buy-and-hold of a stale filing.
2. **Idle cash.** `CASH_TARGET_PCT = 16` left $160 earning 0% the whole time.
3. **One concentrated, high-beta bet.** All 13 names were AI, power or crypto
   miners. When that trade turned, nothing reduced it. Biggest drags: CLSK -64%,
   NVDA -32%, GOOG -24%, BE -22%, GEV -22%.
4. **Stale inputs.** The 13F was dated 2026-03-31 and filed 2026-05-18, and it
   was never refreshed.
5. **The BITF cliff was partly a bookkeeping bug.** On 2026-06-05 Bitfarms
   changed its ticker to KEEL. yfinance returned nothing for BITF, and
   `mark_to_market` silently dropped the position: $43.82 left the book that
   day. The same day, the other 12 names fell about 5%. Together they made the
   $1,022 to $936 cliff after the early high of $1,038. The data-quality guard
   flagged `BITF` every day afterwards, but nothing acted on the flag. Marked at
   KEEL's $1.77 the position is worth $12.61, so the true loss is about -13.6%.
6. **Decorative machinery.** The conviction-bias "learning loop" and the NVDA
   put overlay wrote numbers to state that no decision ever used.

## What the early run-up was

The climb from $1,000 to $1,038 in the first two weeks was the AI/power names
rallying. v1 made no decisions after the seed, so the strategy didn't cause the
gain or the loss that followed. v2 keeps the "ride what is working" part on
purpose: momentum selection buys into rallies like that one, and the trend
filter plus weekly rebalance sell out when they break.

## What v2 changes

See the README. In short: a 50% SPY/QQQ core, a momentum and trend-filtered
AI satellite that is actually traded weekly, T-bills instead of idle cash,
missing prices carried forward instead of dropped, and parameters backtested
before launch.

## Files

- `state/` holds the final v1 `portfolio.json`, `history.csv` and `learning.json`.
- `journal/` holds all 134 daily journal entries.
- `planner.py` holds the v1 thesis priors and Black-Litterman views.
- `DISCOVERY.md` is the June 2026 pipeline audit.
- `prompts/system.md` is the original APEX master prompt.
- The full v1 code is at git tag `v1-final`.
