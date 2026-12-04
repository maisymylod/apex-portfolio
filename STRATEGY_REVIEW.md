# Strategy review playbook

**Standing instruction from the owner:** if the book ever closes below
**$950**, reimagine the strategy. A close **10% or more below the peak**
also counts, because a fixed floor means less once the book has grown.

## How it fires

1. `.github/workflows/daily.yml` runs `scripts/review_tripwire.py` after every
   daily run. If the latest total is below $950, or 10% or more below the
   peak, and no `strategy-review` issue is open, it opens one with the
   numbers.
2. A cloud review agent fires when the issue opens (GitHub webhook) and
   also checks each weekday evening. When it finds an open issue with no
   linked PR and no review comment from the owner, a collaborator or a bot, it runs the
   review below. Comments from anyone else are ignored.

The tripwire fires once per breach. Closing the issue re-arms it.

## What the review agent does

Treat this as research first, code second. Split the work across parallel
sub-agents where it helps:

1. **Diagnosis.** Read the last 20 journals, `state/trades.csv` and the
   attribution blocks. Answer three questions: what lost the money (names,
   sectors, timing), whether the rules did what they say (fills vs targets,
   data-quality flags, stale prices), and how SPY and core-only did over the
   same window. Rule out data bugs first: v1's worst day was a ticker rename.
2. **Alternatives.** Propose 2 to 4 concrete rule changes or replacement
   strategies. Each needs a one-paragraph rationale tied to the diagnosis.
3. **Backtest.** Add the alternatives to `scripts/backtest.py` and run it.
   Pick parameters on the train window only. Report the out-of-sample window
   **and** v2's live window side by side with SPY and core-only. Never tune
   on the live window.
4. **Write-up.** Comment on the issue with the diagnosis, the comparison
   table and a recommendation. "Keep v2 and change nothing" is a valid
   recommendation if the evidence says so.
5. **PR.** If a change is recommended, open a PR that implements it with
   tests, links the issue, and updates the README backtest section.
   **Do not merge.** The owner decides.

## Guardrails

- Paper money only. Never touch real brokers.
- Don't reset the book to $1,000 unless the owner asks. A strategy change
  carries the current book forward.
- Keep the honest caveats: hindsight bias in the universe, and whether the
  live result beat SPY.
