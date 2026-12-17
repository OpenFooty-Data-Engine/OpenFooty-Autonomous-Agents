# AI data completion report

- Queue: `3f1ed56e161862a8d364e81b66e1eda4faf5dd9fbe717d691f02b467cc9d5249`
- Season: `None`
- Queue items total: 20
- Investigated this run: 20
- Deferred to later runs: 0
- Queued incomplete: 20
- Proposed: 20
- Accepted: 0
- Rejected: 12
- Abstained: 8

Abstain reasons: `NO_PUBLISHED_KICKOFF_TIME` 7, `NO_SUPPLIED_EVIDENCE` 1
Reject reasons: `ADJUDICATION_REQUIRES_TWO_SOURCES` 6, `QUOTE_DOES_NOT_CONTAIN_VALUE;ADJUDICATION_REQUIRES_TWO_SOURCES` 6

| Competition | Dataset | Field | Provider | Queued | Proposed | Accepted | Rejected | Abstained |
|---|---|---|---|---:|---:|---:|---:|---:|
| de-bundesliga | fixtures | kickoff_time_local | canonical,raw | 2 | 2 | 0 | 2 | 0 |
| eng-pl | fixtures | kickoff_time_local | canonical,raw | 1 | 1 | 0 | 1 | 0 |
| eng-pl | fixtures | kickoff_utc | canonical,database,football-data-org,goal-api | 6 | 6 | 0 | 6 | 0 |
| es-laliga | fixtures | kickoff_time_local | canonical,raw | 4 | 4 | 0 | 0 | 4 |
| it-serie-a | fixtures | kickoff_time_local | canonical,raw | 4 | 4 | 0 | 0 | 4 |
| nl-eredivisie | fixtures | kickoff_time_local | canonical,raw | 3 | 3 | 0 | 3 | 0 |

> verified_completeness_after_if_promoted counts accepted candidates only. No candidate is promoted by this report; canonical fixtures and results are unchanged.
