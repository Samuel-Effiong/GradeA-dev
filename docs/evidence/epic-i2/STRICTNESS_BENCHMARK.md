# Marking strictness: paid benchmark summary (Epic I-2 push 2)

Run on 2026-12-27 to 2026-12-29, live AI calls, on a local database with
the benchmark's own 21 papers (168 questions: 35 objective, 133
non-objective). Second opinion off. Plan §4.6; QA-ACC-07.

## What ships

- **Standard:** adds nothing to the prompt. Non-objective mean 51.92 (two
  passes, 51.76 and 52.08).
- **Lenient:** `lenient:220b18024655`. Non-objective mean 56.90 over two
  passes (57.20 and 56.61, 0.59 apart): **4.98 points above Standard**.
- **Strict:** `strict:3a9b001492f4`. Non-objective mean 50.91 (one pass):
  **1.01 points below Standard**. The owner accepted this small effect on
  2026-12-28.

The order Lenient ≥ Standard ≥ Strict holds.

## Checks

- Objective questions: all 35 answers identical to Standard at both levels,
  in every pass.
- The three excellent papers score 100% at Strict (and at Lenient).
- Every answer but one is within one rubric level of its expected mark.
- No paper scored higher at Strict than at both Lenient passes.

## How Strict got here

Four Strict texts were tested. Their gaps below Standard, in points:

| Text | Gap |
|---|---|
| First wording (acts only on "between two levels") | 0.40 |
| Second wording (pick a level, then move one) | 0.80 |
| Third wording (rule for choosing the level), shipped | 1.01 |
| Third wording plus four worked examples, dropped | 0.69 |

The AI says it lowered a level far more often than its mark ends below
Standard's (63 to 65 statements, 13 answers), because it lowers from a
higher first pick. The worked examples bought no gap and added about 340
tokens to every Strict call, so they were reverted. A code-side step was
considered and declined by the owner.

Lenient's gap for the same three wordings was 1.28, 2.82 and 4.98.

## Known noise

The humanities "fluent but wrong" paper's two essays move between 0 and
10 of 25 from run to run at every level, Standard included. Its expected
mark is 25 of 80; Standard gave 5, Lenient 25 and 23.

## Cost

- First benchmark (six passes, first wording): $3.89, 3,051 credits.
- Re-runs (six finished passes): $4.08 measured, plus about $0.68
  estimated for two passes cut off when the machine suspended. Ceiling $5.
- One pass over the 21 papers costs $0.61 to $0.72, about 500 credits.

Per-question results and raw replies are kept outside the repository.
