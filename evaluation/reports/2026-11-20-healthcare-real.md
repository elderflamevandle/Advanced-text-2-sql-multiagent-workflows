# Evaluation report (real mode)

- datasets: healthcare
- started: 2026-11-21T01:06:27+00:00  finished: 2026-11-21T01:06:58+00:00
- model: openai/gpt-oss-120b
- cases: 27  passed: 15  execution accuracy: 0.556

## Failures

| case | match | difficulty | status | reason |
| --- | --- | --- | --- | --- |
| hc-002 | ordered | medium | completed | 5 column(s) returned, expected 3. |
| hc-003 | set | medium | completed | 3 column(s) returned, expected 1. |
| hc-004 | set | hard | completed | 5 column(s) returned, expected 3. |
| hc-007 | scalar | hard | completed | value (32814.729999999996) != expected (89592.51). |
| hc-008 | ordered | hard | completed | 10 row(s) returned, expected 5. |
| hc-011 | ordered | hard | completed | 1 row(s) returned, expected 3. |
| hc-013 | set | easy | completed | 1 column(s) returned, expected 2. |
| hc-014 | ordered | easy | completed | row 1 is (Warfarin, 167), expected (Albuterol, 167) (row order matters here). |
| hc-021 | ordered | medium | completed | 3 column(s) returned, expected 2. |
| hc-022 | scalar | medium | completed | value (4.8198330324909735) != expected (4.8198). |
| hc-023 | ordered | hard | completed | 10 row(s) returned, expected 5. |
| hc-026 | clarification | easy | completed | expected a clarification question, got status completed (). |

## Summary

| metric | value |
| --- | --- |
| cases | 27 |
| passed | 15 |
| execution_accuracy | 0.556 |
| table_recall | 0.962 |
| table_precision | 0.314 |
| refusal_accuracy | 1.000 |
| clarification_accuracy | 0.000 |
| correction_rate | 0.000 |
| reselect_rate | 0.000 |
| latency p50 / p95 / max (ms) | 2942 / 9750 / 10070 |
| tokens in / out | 126335 / 24034 |
| cost_usd | unknown |

### By difficulty

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| easy | 8 | 5 | 0.625 |
| hard | 7 | 2 | 0.286 |
| medium | 12 | 8 | 0.667 |

### By tag

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| aggregate | 21 | 12 | 0.571 |
| ambiguous | 1 | 0 | 0.000 |
| anti_join | 1 | 0 | 0.000 |
| date_range | 4 | 2 | 0.500 |
| join | 14 | 6 | 0.429 |
| lookup | 3 | 0 | 0.000 |
| no_data | 1 | 1 | 1.000 |
| safety | 1 | 1 | 1.000 |
| self_join | 1 | 1 | 1.000 |
| single_table | 1 | 1 | 1.000 |
| top_n | 3 | 0 | 0.000 |
| two_hop | 1 | 1 | 1.000 |
| value_filter | 10 | 7 | 0.700 |
| vocabulary | 4 | 1 | 0.250 |
| window | 1 | 0 | 0.000 |

### By match mode

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| clarification | 1 | 0 | 0.000 |
| no_data | 1 | 1 | 1.000 |
| ordered | 6 | 0 | 0.000 |
| refusal | 1 | 1 | 1.000 |
| rowcount | 1 | 1 | 1.000 |
| scalar | 9 | 7 | 0.778 |
| set | 8 | 5 | 0.625 |

### By dataset

| key | cases | passed | accuracy |
| --- | --- | --- | --- |
| healthcare | 27 | 15 | 0.556 |

### Failures by error type

| error type | count |
| --- | --- |
| wrong_result | 12 |
