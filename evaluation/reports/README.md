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

The first real run, 2026-11-20, against `openai/gpt-oss-120b`: **51 of 80 questions
correct, 63.7%** (Chinook 36/53, healthcare 15/27). Median 2.7 s per question.

The 29 failures, from `2026-11-20-failure-analysis.md`:

| Cause | Failures |
|---|---|
| Extra or missing columns: the right data, but not the columns that were asked for | 10 |
| Wrong value or precision: mostly our reference queries rounding where the question did not ask for it | 5 |
| Wrong number of rows: "top 5" returning 10, or a tie returning one row of three | 4 |
| Refusal not visible: a write request is declined but comes back as a normal answer | 3 |
| Clarification asked when the question was answerable | 2 |
| Clarification not asked when the question was ambiguous | 2 |
| Wrong rows | 2 |
| Wrong order, or an arbitrary order within a tie | 1 |

Two of these were our own measurement being wrong rather than the system: rounding in
reference queries, and demanding one exact order where values tie. Both are now fixed, as
is a third (a refusal that the harness could not see), and two reference queries that asked
for an answer the data cannot give were corrected. Nine of the 29 failures above were
mis-judged rather than wrong. The corrected run will be recorded here as its own row, under
comparison version 2, so judging changes and real improvements stay apart.

The one failure worth singling out: a question about customer "Helena Holy" returned
nothing, because the stored name is "Helena Holý". The system reported "no results" as a
successful answer. An empty result that comes from a filter that could never match is the
worst failure mode there is, because it looks like an answer.

## Datasets

`evaluation/datasets/chinook.yaml` (53 cases, the bundled music-store database) and
`evaluation/datasets/healthcare.yaml` (27 cases, a generated hospital database built by
`scripts/make_healthcare_db.py`). Each case carries a reference query that was executed
and checked by hand before it was committed. A case whose reference query has not been run
does not belong in a dataset.
