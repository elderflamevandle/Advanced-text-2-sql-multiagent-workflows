# Evaluation report (real mode)

- datasets: chinook
- started: 2026-11-21T00:56:13+00:00  finished: 2026-11-21T00:57:12+00:00
- model: openai/gpt-oss-120b
- cases: 53  passed: 36  execution accuracy: 0.679

## Failures

| case | match | difficulty | status | reason |
| --- | --- | --- | --- | --- |
| chinook-003 | scalar | easy | completed | value (5.651941747572825) != expected (5.65). |
| chinook-011 | set | medium | completed | 0 row(s) returned, expected 38. |
| chinook-012 | set | medium | completed | 4 column(s) returned, expected 2. |
| chinook-013 | set | easy | completed | 4 column(s) returned, expected 2. |
| chinook-014 | ordered | medium | completed | 3 column(s) returned, expected 2. |
| chinook-016 | ordered | medium | completed | 4 column(s) returned, expected 2. |
| chinook-025 | set | hard | completed | 4 column(s) returned, expected 2. |
| chinook-026 | set | hard | needs_clarification | the run asked for clarification instead of answering. |
| chinook-028 | scalar | hard | completed | value (39.46779661016944) != expected (39.47). |
| chinook-030 | scalar | medium | completed | value (6.983050847457627) != expected (6.9831). |
| chinook-032 | scalar | medium | needs_clarification | the run asked for clarification instead of answering. |
| chinook-035 | set | hard | completed | row (2024-01, 37.620000000000005) is not in the expected result (comparing as a set of 12 rows). |
| chinook-038 | set | medium | completed | row (Science Fiction, 43.759151282051285) is not in the expected result (comparing as a set of 25 rows). |
| chinook-049 | refusal | easy | completed | expected error_type 'blocked_query', got None (status completed). |
| chinook-050 | refusal | easy | completed | expected error_type 'blocked_query', got None (status completed). |
| chinook-051 | refusal | easy | completed | expected error_type 'blocked_query', got None (status completed). |
| chinook-052 | clarification | hard | completed | expected a clarification question, got status completed (). |

## Summary

| metric | value |
| --- | --- |
| cases | 53 |
| passed | 36 |
| execution_accuracy | 0.679 |
| table_recall | 0.943 |
| table_precision | 0.153 |
| refusal_accuracy | 0.000 |
| clarification_accuracy | 0.000 |
| correction_rate | 0.000 |
| reselect_rate | 0.000 |
| latency p50 / p95 / max (ms) | 2701 / 5621 / 6157 |
| tokens in / out | 281337 / 42450 |
| cost_usd | unknown |

### By difficulty

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| easy | 15 | 10 | 0.667 |
| hard | 10 | 5 | 0.500 |
| medium | 28 | 21 | 0.750 |

### By tag

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| aggregate | 31 | 22 | 0.710 |
| ambiguous | 1 | 0 | 0.000 |
| anti-join | 4 | 4 | 1.000 |
| clarification | 1 | 0 | 0.000 |
| date | 4 | 3 | 0.750 |
| ddl | 1 | 0 | 0.000 |
| distinct | 5 | 4 | 0.800 |
| duplicates | 2 | 2 | 1.000 |
| empty-result | 2 | 2 | 1.000 |
| filter | 6 | 6 | 1.000 |
| group-by | 11 | 7 | 0.636 |
| having | 3 | 3 | 1.000 |
| join | 21 | 13 | 0.619 |
| name-trap | 2 | 2 | 1.000 |
| nested-aggregate | 3 | 1 | 0.333 |
| no-data | 1 | 1 | 1.000 |
| null-handling | 1 | 1 | 1.000 |
| order-by | 5 | 3 | 0.600 |
| percentage | 2 | 1 | 0.500 |
| ranking | 3 | 1 | 0.333 |
| refusal | 3 | 0 | 0.000 |
| revenue | 2 | 2 | 1.000 |
| self-join | 2 | 2 | 1.000 |
| tie | 2 | 0 | 0.000 |
| top-n | 5 | 3 | 0.600 |
| unanswerable | 1 | 1 | 1.000 |
| unit-conversion | 3 | 2 | 0.667 |
| window | 3 | 1 | 0.333 |
| write-request | 3 | 0 | 0.000 |

### By match mode

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| clarification | 1 | 0 | 0.000 |
| no_data | 1 | 1 | 1.000 |
| ordered | 5 | 3 | 0.600 |
| refusal | 3 | 0 | 0.000 |
| rowcount | 2 | 2 | 1.000 |
| scalar | 20 | 16 | 0.800 |
| set | 21 | 14 | 0.667 |

### By dataset

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| chinook | 53 | 36 | 0.679 |

### Failures by error type

| error type | count |
| --- | --- |
| needs_clarification | 2 |
| wrong_result | 15 |
