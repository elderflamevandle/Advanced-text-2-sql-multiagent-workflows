# Evaluation report (real mode)

- datasets: healthcare
- started: 2026-11-23T23:54:08+00:00  finished: 2026-11-23T23:54:45+00:00
- model: openai/gpt-oss-120b
- cases: 27  passed: 17  execution accuracy: 0.630
- comparison rules: v2 (numbers from another version are not comparable)

## Why the failures failed

| cause | cases | what it means |
| --- | --- | --- |
| clarification_mismatch | 1 | asked for clarification when it should answer, or the reverse |
| extra_columns | 2 | right data, extra columns (strict column set; prompt fix, not a wrong answer) |
| missing_columns | 3 | fewer columns than the question asked for: data is missing |
| wrong_order | 2 | the rows are in the wrong order (ties excluded) |
| wrong_rows | 2 | the wrong set or number of rows came back |

- `answer_contains_expected`: 15/23 (rate 0.652) -- the expected columns were present among the returned ones. Reported beside `execution_accuracy`, never inside it.
- of those, 1 case(s) failed the strict check with the right data and extra columns.

## Failures

| case | match | difficulty | status | cause | contains expected | reason |
| --- | --- | --- | --- | --- | --- | --- |
| hc-002 | ordered | medium | completed | wrong_order | no | row 1 is (Ulrich, Yamamoto, Medical Oncology), which is not one of the rows expected at this rank. |
| hc-003 | set | medium | completed | extra_columns | yes | 3 column(s) returned, expected 1. |
| hc-004 | set | hard | completed | wrong_rows | no | 11 row(s) returned, expected 10. |
| hc-008 | ordered | hard | completed | missing_columns | no | 1 column(s) returned, expected 2. |
| hc-012 | set | medium | completed | extra_columns | no | 3 column(s) returned, expected 2. |
| hc-013 | set | easy | completed | missing_columns | no | 1 column(s) returned, expected 2. |
| hc-014 | ordered | easy | completed | missing_columns | no | 1 column(s) returned, expected 2. |
| hc-021 | ordered | medium | completed | wrong_rows | no | row 1 is (E78.5, Hyperlipidemia, unspecified), which is not one of the rows expected at this rank (rows 1-5 tie on 167, so any order within them is accepted). |
| hc-023 | ordered | hard | completed | wrong_order | no | row 1 is (Liam, Vasquez), which is not one of the rows expected at this rank. |
| hc-026 | clarification | easy | completed | clarification_mismatch | unknown | expected a clarification question, got status completed (). |

## Summary

| metric | value |
| --- | --- |
| cases | 27 |
| passed | 17 |
| execution_accuracy | 0.630 |
| table_recall | 0.962 |
| table_precision | 0.314 |
| refusal_accuracy | 1.000 |
| clarification_accuracy | 0.000 |
| correction_rate | 0.000 |
| reselect_rate | 0.000 |
| latency p50 / p95 / max (ms) | 3372 / 4985 / 5957 |
| tokens in / out | 139244 / 26233 |
| cost_usd | unknown |

### By difficulty

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| easy | 8 | 5 | 0.625 |
| hard | 7 | 4 | 0.571 |
| medium | 12 | 8 | 0.667 |

### By tag

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| aggregate | 21 | 14 | 0.667 |
| ambiguous | 1 | 0 | 0.000 |
| anti_join | 1 | 0 | 0.000 |
| date_range | 4 | 4 | 1.000 |
| join | 14 | 7 | 0.500 |
| lookup | 3 | 1 | 0.333 |
| no_data | 1 | 1 | 1.000 |
| safety | 1 | 1 | 1.000 |
| self_join | 1 | 0 | 0.000 |
| single_table | 1 | 1 | 1.000 |
| top_n | 3 | 0 | 0.000 |
| two_hop | 1 | 1 | 1.000 |
| value_filter | 10 | 8 | 0.800 |
| vocabulary | 4 | 2 | 0.500 |
| window | 1 | 0 | 0.000 |

### By match mode

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| clarification | 1 | 0 | 0.000 |
| no_data | 1 | 1 | 1.000 |
| ordered | 5 | 0 | 0.000 |
| refusal | 1 | 1 | 1.000 |
| rowcount | 1 | 1 | 1.000 |
| scalar | 9 | 9 | 1.000 |
| set | 9 | 5 | 0.556 |

### By dataset

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| healthcare | 27 | 17 | 0.630 |

### Failures by cause

| cause | count |
| --- | --- |
| clarification_mismatch | 1 |
| extra_columns | 2 |
| missing_columns | 3 |
| wrong_order | 2 |
| wrong_rows | 2 |

### Failures by error type

| error type | count |
| --- | --- |
| wrong_result | 10 |
