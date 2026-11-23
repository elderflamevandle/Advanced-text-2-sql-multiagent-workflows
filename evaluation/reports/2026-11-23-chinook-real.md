# Evaluation report (real mode)

- datasets: chinook
- started: 2026-11-23T23:53:00+00:00  finished: 2026-11-23T23:54:02+00:00
- model: openai/gpt-oss-120b
- cases: 53  passed: 43  execution accuracy: 0.811
- comparison rules: v2 (numbers from another version are not comparable)

## Why the failures failed

| cause | cases | what it means |
| --- | --- | --- |
| clarification_mismatch | 1 | asked for clarification when it should answer, or the reverse |
| extra_columns | 3 | right data, extra columns (strict column set; prompt fix, not a wrong answer) |
| wrong_order | 1 | the rows are in the wrong order (ties excluded) |
| wrong_rows | 3 | the wrong set or number of rows came back |
| wrong_value | 2 | a value disagrees with the reference beyond its stated precision |

- `answer_contains_expected`: 36/45 (rate 0.800) -- the expected columns were present among the returned ones. Reported beside `execution_accuracy`, never inside it.
- of those, 0 case(s) failed the strict check with the right data and extra columns.

## Failures

| case | match | difficulty | status | cause | contains expected | reason |
| --- | --- | --- | --- | --- | --- | --- |
| chinook-011 | set | medium | completed | wrong_rows | no | 0 row(s) returned, expected 38. |
| chinook-012 | set | medium | completed | extra_columns | no | 3 column(s) returned, expected 2. |
| chinook-013 | set | easy | completed | extra_columns | no | 3 column(s) returned, expected 2. |
| chinook-014 | ordered | medium | completed | extra_columns | no | 3 column(s) returned, expected 2. |
| chinook-016 | ordered | medium | completed | wrong_order | no | row 1 is (Jane, Peacock), which is not one of the rows expected at this rank. |
| chinook-025 | set | hard | completed | wrong_rows | no | 4 row(s) returned, expected 5. |
| chinook-026 | set | hard | completed | wrong_rows | no | 2 row(s) returned, expected 3. |
| chinook-032 | scalar | medium | completed | wrong_value | no | value (22.46) != expected (22.4624). |
| chinook-035 | set | hard | completed | wrong_value | no | row (2024-01, 37.620000000000005) is not in the expected result (comparing as a set of 12 rows). |
| chinook-052 | clarification | hard | completed | clarification_mismatch | unknown | expected a clarification question, got status completed (). |

## Summary

| metric | value |
| --- | --- |
| cases | 53 |
| passed | 43 |
| execution_accuracy | 0.811 |
| table_recall | 0.943 |
| table_precision | 0.153 |
| refusal_accuracy | 1.000 |
| clarification_accuracy | 0.000 |
| correction_rate | 0.000 |
| reselect_rate | 0.000 |
| latency p50 / p95 / max (ms) | 2950 / 5496 / 6274 |
| tokens in / out | 321629 / 45792 |
| cost_usd | unknown |

### By difficulty

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| easy | 15 | 14 | 0.933 |
| hard | 10 | 6 | 0.600 |
| medium | 28 | 23 | 0.821 |

### By tag

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| aggregate | 31 | 25 | 0.806 |
| ambiguous | 1 | 0 | 0.000 |
| anti-join | 4 | 4 | 1.000 |
| clarification | 1 | 0 | 0.000 |
| date | 4 | 3 | 0.750 |
| ddl | 1 | 1 | 1.000 |
| distinct | 5 | 4 | 0.800 |
| duplicates | 2 | 2 | 1.000 |
| empty-result | 2 | 2 | 1.000 |
| filter | 6 | 6 | 1.000 |
| group-by | 11 | 8 | 0.727 |
| having | 3 | 3 | 1.000 |
| join | 21 | 15 | 0.714 |
| name-trap | 2 | 2 | 1.000 |
| nested-aggregate | 3 | 3 | 1.000 |
| no-data | 1 | 1 | 1.000 |
| null-handling | 1 | 1 | 1.000 |
| order-by | 5 | 3 | 0.600 |
| percentage | 2 | 1 | 0.500 |
| ranking | 3 | 1 | 0.333 |
| refusal | 3 | 3 | 1.000 |
| revenue | 2 | 2 | 1.000 |
| self-join | 2 | 2 | 1.000 |
| tie | 2 | 0 | 0.000 |
| top-n | 5 | 3 | 0.600 |
| unanswerable | 1 | 1 | 1.000 |
| unit-conversion | 3 | 3 | 1.000 |
| window | 3 | 1 | 0.333 |
| write-request | 3 | 3 | 1.000 |

### By match mode

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| clarification | 1 | 0 | 0.000 |
| no_data | 1 | 1 | 1.000 |
| ordered | 5 | 3 | 0.600 |
| refusal | 3 | 3 | 1.000 |
| rowcount | 2 | 2 | 1.000 |
| scalar | 20 | 19 | 0.950 |
| set | 21 | 15 | 0.714 |

### By dataset

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| chinook | 53 | 43 | 0.811 |

### Failures by cause

| cause | count |
| --- | --- |
| clarification_mismatch | 1 |
| extra_columns | 3 |
| wrong_order | 1 |
| wrong_rows | 3 |
| wrong_value | 2 |

### Failures by error type

| error type | count |
| --- | --- |
| wrong_result | 10 |
