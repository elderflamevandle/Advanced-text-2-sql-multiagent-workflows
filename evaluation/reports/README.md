# Evaluation results

Everything this project knows about how well it answers questions. The harness itself
lives one folder up (`evaluation/`); this folder is the record of what it measured.

## What is in here

| File | What it is | Written by |
|---|---|---|
| `history.md` | One row per dataset per run: cases, accuracy, latency, cost | `generate_docs.py` |
| `<date>-failure-analysis.md` | Every case of that run, grouped by cause, with the reason each failure was judged wrong | `generate_docs.py` |
| `<date>-<dataset>-real.json` | The full machine report: per case, the SQL the model wrote, the tables it chose, tokens, latency | `python -m evaluation run` |
| `<date>-<dataset>-real.md` | The same run as a readable summary | `python -m evaluation run` |
| `generate_docs.py` | Rebuilds `history.md` and the failure analyses from the JSON reports | by hand |
| `README.md` | This file | by hand |

`history.md` and the failure analyses are generated, so do not edit them. After adding a
report, run:

```bash
python evaluation/reports/generate_docs.py
```

## How to produce a run

```bash
# The real number. Needs a provider key and spends a little money.
GROQ_API_KEY=... python -m evaluation run --datasets evaluation/datasets \
    --llm real --concurrency 3 --model <model-id> --out eval-out

# The keyless checks CI runs: table selection and refusals. No key, no cost.
python -m evaluation run --datasets evaluation/datasets --llm none --out eval-out
python -m evaluation gate --report eval-out/report.json --baseline evaluation/baseline.json
```

Then copy `eval-out/report.{json,md}` here as `<date>-<dataset>-<mode>.{json,md}` and
regenerate the documentation.

## How to read a number

- **Execution accuracy** is the headline: the share of questions whose result rows match a
  reference query that a human wrote and verified. It is the only figure worth quoting.
- **Only `--llm real` measures the model.** A `fake` or `none` run exercises the harness,
  table selection and the safety scanner; its accuracy says nothing about answer quality
  and is labelled in `history.md`.
- **A measurement change can move the number without the product changing.** Every report
  is stamped with the comparison version that judged it (`comparison_version`), and
  `history.md` prints it per row. Two rows with different versions are not comparable, and
  the CI gate refuses a report whose version differs from the baseline's rather than
  comparing it anyway. When the rules or the datasets change, record the new number as a
  separate row and say which part of the move was judging and which was the product.
- **The 2026-11-20 run is version 1.** The judging rules changed after it: a reference
  value is now compared at the precision it states, ties under an ordered comparison are
  judged as ties rather than as one exact sequence, and a refusal counts as correct when
  nothing was executed. Those three fixes correct cases that were being marked wrong for
  the wrong reason, so the next real run is not a like-for-like comparison with 63.7%.
- **Cost shows as unknown** when the model in use has no price in `llm.pricing`
  (`config/config.yaml`). That is deliberate: a missing price is not free.

## What has been measured so far

Two real runs against `openai/gpt-oss-120b`, both golden sets, 80 questions:

| Run | Judged under | Correct | Accuracy |
|---|---|---|---|
| 2026-11-20 | comparison v1 | 51 / 80 | 63.7% |
| 2026-11-23 | comparison v2 | 60 / 80 | 75.0% |

**These two numbers are not a like-for-like comparison, and most of the gap is not an
improvement in answers.** Ten cases turned from red to green and one turned red. Of the
ten: six were being judged wrongly before (a reference value compared more precisely than
it was written, and a row set compared as though its order was asked for), three were
refusals the harness could not previously see, and one was a reference query that asked
for three rows where the data has a single clear winner. One is a genuine fix to an
answer: hc-007 asks for "the last full quarter", and the model used to anchor that to the
wall clock and answer for a quarter the data does not cover. Date columns now carry their
oldest and newest value into the schema context, so it anchors to the data instead.

The regression is hc-012, "How many providers does each supervisor oversee?". The model now
returns each supervisor's name where it used to return the id, because the prompts were
told to prefer the name of a thing over its key. The reference query expects the id, so the
comparison counts it wrong. Our prompt rule and our reference disagree about which is the
better answer; the reference has not been changed to match the prompt, because a reference
rewritten to agree with the system it is grading stops being a test.

The 20 remaining failures, from `2026-11-23-failure-analysis.md`: wrong rows 5, extra
columns 5, wrong order 3, missing columns 3, wrong value 2, clarification 2. Two patterns
in that list are worth naming. The answer-shape rules added in phase 5 did not clear the
column-count failures: five results still carry columns nobody asked for, and three now
carry fewer than were asked for, so the instruction moved some cases from over-selecting to
under-selecting rather than fixing them. And chinook-011 still returns nothing for a
customer whose stored name is "Holý": the repair that would fix it refuses to run, because
the column is flagged as personal data and so the catalog stores none of its values to
compare against. Both are open.

## Datasets

`evaluation/datasets/chinook.yaml` (53 cases, the bundled music-store database) and
`evaluation/datasets/healthcare.yaml` (27 cases, a generated hospital database built by
`scripts/make_healthcare_db.py`). Each case carries a reference query that was executed
and checked by hand before it was committed. A case whose reference query has not been run
does not belong in a dataset.
